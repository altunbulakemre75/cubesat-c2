"""
Command scheduler & executor.

Three coroutines run in parallel:

1. _scheduler_loop  — pulls PENDING commands, finds the next pass window
   from `pass_schedule`, transitions them to SCHEDULED with
   scheduled_at = pass.aos (or NOW() if the user supplied a manual
   scheduled_at in the past — operator override).

2. _executor_loop  — pulls SCHEDULED commands whose scheduled_at <= NOW(),
   transitions to TRANSMITTING, publishes the command payload to
   `commands.{satellite_id}` on NATS, then transitions to SENT.

3. _ack_listener   — subscribes to `commands.ack.>` for satellite-side
   ack messages. Matches by command_id, transitions SENT → ACKED.
   Also runs a timeout sweep: SENT commands older than ACK_TIMEOUT_S
   move to TIMEOUT, then RETRY (if safe_retry) or DEAD.

Design notes:
- All three loops are crash-isolated; one cycle's exception logs and
  continues, no exception kills the scheduler.
- We DO NOT auto-cancel commands when a satellite has no upcoming pass —
  the operator can either wait (TLE update will refresh pass_schedule)
  or DELETE the command. This avoids losing operator intent on stale TLEs.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta

import asyncpg
from nats.js import JetStreamContext
from nats.js.api import ConsumerConfig, DeliverPolicy

from src.commands.mode import current_mode
from src.commands.models import MAX_RETRIES, UNSAFE_RETRY_TYPES
from src.commands.policy import evaluate

logger = logging.getLogger(__name__)

_SCHEDULE_INTERVAL_S = 5.0    # how often to poll PENDING commands
_EXECUTE_INTERVAL_S = 1.0     # how often to poll SCHEDULED commands ready to fire
_TIMEOUT_INTERVAL_S = 10.0    # how often to scan SENT commands for ACK timeout
ACK_TIMEOUT_S = 60.0          # how long to wait for an ACK after publishing
# A pass that ends sooner than this is not worth starting an uplink in.
_MIN_WINDOW_LEFT_S = 30.0
# docs/MIMARI.md: exponential backoff between retries.
RETRY_BACKOFF_S = (1, 4, 16)

# A satellite answer (ACK or NACK) is valid for any command that has been
# transmitted at least once and isn't finished yet. Matching only
# status = 'sent' dropped ACKs that overtook the executor's own
# 'transmitting' → 'sent' update, and late ACKs that arrived after a
# timeout had already scheduled a retry.
_ANSWERABLE = """
    id = $1
    AND status NOT IN ('acked', 'dead')
    AND (status = 'transmitting' OR sent_at IS NOT NULL)
"""


def _cmd_subject(satellite_id: str) -> str:
    return f"commands.{satellite_id}"


def _ack_subject_pattern() -> str:
    return "commands.ack.>"


# A satellite we have no orbit for at all — no NORAD id, no TLE and no
# computed passes — is on a continuous link: the bundled simulator, or a
# satellite on a lab bench. There is no pass to wait for, so its commands go
# out as soon as they are ready. Anything with orbital data keeps waiting for
# a pass over an uplink station, even before its first TLE arrives. FDIR
# treats satellites without passes the same way (see fdir/monitor.py).
_CONTINUOUS_LINK = """
    NOT EXISTS (SELECT 1 FROM satellites WHERE id = $1 AND norad_id IS NOT NULL)
    AND NOT EXISTS (SELECT 1 FROM tle_history WHERE satellite_id = $1)
    AND NOT EXISTS (SELECT 1 FROM pass_schedule WHERE satellite_id = $1)
"""

_STREAM = "cubesat"
# One durable consumer that survives restarts, so ACKs that arrive while the
# backend is down are still processed afterwards. v0.1.0 used
# "scheduler-ack-<random>" per start: consumers accumulated in JetStream and
# each new one replayed the stream's whole ACK history.
_ACK_DURABLE = "scheduler-ack"


class CommandScheduler:
    """Owns the three coroutines and the shared connection pool / NATS."""

    def __init__(self, pool: asyncpg.Pool, js: JetStreamContext) -> None:
        self._pool = pool
        self._js = js
        # Counters for /metrics + tests
        self.scheduled_count = 0
        self.transmitted_count = 0
        self.acked_count = 0
        self.timed_out_count = 0
        self.dead_count = 0

    async def run(self) -> None:
        logger.info(
            "CommandScheduler started (schedule=%.1fs, execute=%.1fs, timeout=%.1fs, "
            "ack_timeout=%.0fs)",
            _SCHEDULE_INTERVAL_S, _EXECUTE_INTERVAL_S, _TIMEOUT_INTERVAL_S, ACK_TIMEOUT_S,
        )
        await asyncio.gather(
            self._scheduler_loop(),
            self._executor_loop(),
            self._ack_listener(),
            self._timeout_loop(),
            return_exceptions=False,
        )

    # ─────────────────────────────────────────────────────────────────────
    # PENDING → SCHEDULED
    # ─────────────────────────────────────────────────────────────────────

    async def _scheduler_loop(self) -> None:
        while True:
            await asyncio.sleep(_SCHEDULE_INTERVAL_S)
            try:
                await self._schedule_once()
            except Exception as exc:  # noqa: BLE001
                logger.error("Scheduler cycle error: %s", exc, exc_info=True)

    async def _schedule_once(self) -> None:
        async with self._pool.acquire() as conn:
            # Operator-supplied scheduled_at takes precedence. Otherwise we
            # look up the next AOS in pass_schedule. If the satellite has no
            # upcoming pass we leave the command PENDING and try again next
            # cycle (TLE refresh may add a pass later).
            rows = await conn.fetch(
                """
                SELECT id, satellite_id, scheduled_at, command_type, priority
                FROM commands
                WHERE status = 'pending'
                ORDER BY priority ASC, created_at ASC
                LIMIT 50
                """
            )
            for row in rows:
                target_at = row["scheduled_at"]
                if target_at is None:
                    target_at = await self._next_pass_aos(conn, row["satellite_id"])
                    if target_at is None:
                        # No pass available yet — leave it pending.
                        continue

                result = await conn.execute(
                    """
                    UPDATE commands
                       SET status = 'scheduled',
                           scheduled_at = $2,
                           updated_at = NOW()
                     WHERE id = $1 AND status = 'pending'
                    """,
                    row["id"], target_at,
                )
                if result == "UPDATE 1":
                    self.scheduled_count += 1
                    logger.info(
                        "SCHEDULED | cmd=%s sat=%s type=%s at=%s",
                        row["id"], row["satellite_id"], row["command_type"],
                        target_at.isoformat(),
                    )

    async def _next_pass_aos(self, conn: asyncpg.Connection, satellite_id: str) -> datetime | None:
        """Start of the next usable uplink window: the current pass if one is
        in progress (with time left), otherwise the next AOS. Only stations
        that can transmit count — SatNOGS stations are receive-only. A
        satellite on a continuous link can be commanded now."""
        start: datetime | None = await conn.fetchval(
            """
            SELECT GREATEST(p.aos, NOW())
              FROM pass_schedule p
              JOIN ground_stations g ON g.id = p.station_id
             WHERE p.satellite_id = $1
               AND g.uplink_capable AND g.active
               AND p.los > NOW() + make_interval(secs => $2)
             ORDER BY p.aos ASC
             LIMIT 1
            """,
            satellite_id, _MIN_WINDOW_LEFT_S,
        )
        if start is None:
            start = await conn.fetchval(f"SELECT NOW() WHERE {_CONTINUOUS_LINK}", satellite_id)
        return start

    # ─────────────────────────────────────────────────────────────────────
    # SCHEDULED → TRANSMITTING → SENT
    # ─────────────────────────────────────────────────────────────────────

    async def _executor_loop(self) -> None:
        while True:
            await asyncio.sleep(_EXECUTE_INTERVAL_S)
            try:
                await self._execute_once()
            except Exception as exc:  # noqa: BLE001
                logger.error("Executor cycle error: %s", exc, exc_info=True)

    async def _execute_once(self) -> None:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT id, satellite_id, command_type, params, retry_count,
                       scheduled_manually
                FROM commands
                WHERE status = 'scheduled'
                  AND scheduled_at <= NOW()
                ORDER BY scheduled_at ASC
                LIMIT 50
                """
            )

        for row in rows:
            cmd_id = row["id"]
            sat_id = row["satellite_id"]

            # A pass-planned command only goes out while the satellite is in
            # view of an uplink station. If its window was missed (e.g. the
            # backend was down during the pass) re-plan instead of
            # transmitting into an empty sky. Operator-set times override.
            if not row["scheduled_manually"] and await self._replan_if_window_missed(row):
                continue

            # Re-check the mode policy at transmission time: a command queued
            # hours ago for the next pass may no longer be allowed.
            if await self._drop_if_policy_denies(cmd_id, sat_id, row["command_type"]):
                continue

            # Move to TRANSMITTING — guard against double-pickup
            async with self._pool.acquire() as conn:
                claimed = await conn.execute(
                    """
                    UPDATE commands
                       SET status = 'transmitting', updated_at = NOW()
                     WHERE id = $1 AND status = 'scheduled'
                    """,
                    cmd_id,
                )
            if claimed != "UPDATE 1":
                # Lost the race — another scheduler picked this up
                continue

            payload = json.dumps({
                "command_id": str(cmd_id),
                "satellite_id": sat_id,
                "command_type": row["command_type"],
                "params": dict(row["params"]) if row["params"] else {},
                "retry_count": row["retry_count"],
                "issued_at": datetime.now(UTC).isoformat(),
            }).encode()

            try:
                await self._js.publish(_cmd_subject(sat_id), payload)
            except Exception as exc:  # noqa: BLE001
                # Publish failed — bounce back to SCHEDULED so we retry next tick.
                logger.error("Command publish failed | cmd=%s sat=%s: %s",
                             cmd_id, sat_id, exc)
                async with self._pool.acquire() as conn:
                    await conn.execute(
                        """
                        UPDATE commands
                           SET status = 'scheduled',
                               error_message = $2,
                               updated_at = NOW()
                         WHERE id = $1 AND status = 'transmitting'
                        """,
                        cmd_id, f"publish failed: {exc}",
                    )
                continue

            # Successful publish → SENT
            async with self._pool.acquire() as conn:
                await conn.execute(
                    """
                    UPDATE commands
                       SET status = 'sent',
                           sent_at = NOW(),
                           updated_at = NOW()
                     WHERE id = $1 AND status = 'transmitting'
                    """,
                    cmd_id,
                )
            self.transmitted_count += 1
            logger.info("SENT | cmd=%s sat=%s type=%s",
                        cmd_id, sat_id, row["command_type"])

    async def _replan_if_window_missed(self, row: asyncpg.Record) -> bool:
        async with self._pool.acquire() as conn:
            if await self._window_open(conn, row["satellite_id"]):
                return False
            await conn.execute(
                """
                UPDATE commands
                   SET status = 'pending', scheduled_at = NULL, updated_at = NOW()
                 WHERE id = $1 AND status = 'scheduled'
                """,
                row["id"],
            )
        logger.warning("Missed uplink window → re-planned | cmd=%s sat=%s",
                       row["id"], row["satellite_id"])
        return True

    async def _drop_if_policy_denies(self, cmd_id: str, sat_id: str, command_type: str) -> bool:
        reading = await current_mode(self._pool, sat_id)
        if reading is None or reading.stale:
            return False  # unverifiable — the creator confirmed at queue time
        decision = evaluate(command_type, reading.mode)
        if decision:
            return False
        async with self._pool.acquire() as conn:
            dropped = await conn.execute(
                """
                UPDATE commands
                   SET status = 'dead', error_message = $2, updated_at = NOW()
                 WHERE id = $1 AND status = 'scheduled'
                """,
                cmd_id, f"Policy denied at transmission: {decision.reason}",
            )
        if dropped == "UPDATE 1":
            self.dead_count += 1
            logger.warning("DROPPED | cmd=%s sat=%s mode=%s: %s",
                           cmd_id, sat_id, reading.mode.value, decision.reason)
        return True

    # ─────────────────────────────────────────────────────────────────────
    # SENT → ACKED  (via NATS commands.ack.>)
    # ─────────────────────────────────────────────────────────────────────

    async def _ack_listener(self) -> None:
        """
        Subscribe to commands.ack.> and mark commands ACKED.

        Expected payload: {"command_id": "<uuid>", "ok": true|false, "error": "..."}
        Subject: commands.ack.{satellite_id}
        """
        await self._remove_legacy_ack_consumers()
        durable = _ACK_DURABLE
        try:
            sub = await self._js.subscribe(
                _ack_subject_pattern(),
                durable=durable,
                manual_ack=True,
                # Only applies when the consumer is first created: start from
                # now instead of replaying every ACK ever recorded.
                config=ConsumerConfig(deliver_policy=DeliverPolicy.NEW),
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("Ack listener subscribe failed: %s", exc)
            return

        logger.info("Ack listener subscribed to %s (durable=%s)",
                    _ack_subject_pattern(), durable)

        try:
            await self._consume_acks(sub)
        finally:
            # Release the durable so a restarted listener can bind again.
            try:
                await sub.unsubscribe()
            except Exception:  # noqa: BLE001
                pass

    async def _remove_legacy_ack_consumers(self) -> None:
        try:
            for info in await self._js.consumers_info(_STREAM):
                if info.name.startswith(_ACK_DURABLE + "-"):
                    await self._js.delete_consumer(_STREAM, info.name)
                    logger.info("Removed legacy ACK consumer %s", info.name)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Legacy ACK consumer cleanup failed: %s", exc)

    async def _consume_acks(self, sub: object) -> None:
        async for msg in sub.messages:  # type: ignore[attr-defined]
            try:
                data = json.loads(msg.data.decode())
            except Exception as exc:  # noqa: BLE001
                logger.warning("Ack parse error: %s", exc)
                try:
                    await msg.term()
                except Exception:  # noqa: BLE001
                    pass
                continue

            cmd_id = data.get("command_id")
            ok = bool(data.get("ok", True))
            error = data.get("error")
            if not cmd_id:
                try:
                    await msg.term()
                except Exception:  # noqa: BLE001
                    pass
                continue

            try:
                if ok:
                    await self._mark_acked(cmd_id)
                else:
                    await self._mark_rejected(cmd_id, error or "satellite returned an error")
            except Exception as exc:  # noqa: BLE001
                logger.warning("Ack apply failed | cmd=%s: %s", cmd_id, exc)
                try:
                    await msg.nak()
                except Exception:  # noqa: BLE001
                    pass
                continue

            try:
                await msg.ack()
            except Exception:  # noqa: BLE001
                pass

    async def _mark_acked(self, cmd_id: str) -> None:
        async with self._pool.acquire() as conn:
            result = await conn.execute(
                """
                UPDATE commands
                   SET status = 'acked',
                       acked_at = NOW(),
                       sent_at = COALESCE(sent_at, NOW()),
                       updated_at = NOW()
                 WHERE """ + _ANSWERABLE,
                cmd_id,
            )
        if result == "UPDATE 1":
            self.acked_count += 1
            logger.info("ACKED | cmd=%s", cmd_id)

    async def _mark_timed_out(self, cmd_id: str, reason: str) -> None:
        """SENT → TIMEOUT, then (docs/MIMARI.md section C):
        - LOS protection: if the uplink window has closed, the timeout is the
          pass's fault, not the command's — re-plan for the next pass
          without consuming a retry;
        - otherwise retry after an exponential backoff (1 s, 4 s, 16 s),
          at most MAX_RETRIES times, and only for safe_retry commands;
        - else DEAD."""
        async with self._pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                """
                UPDATE commands
                   SET status = 'timeout', error_message = $2, updated_at = NOW()
                 WHERE id = $1 AND status = 'sent'
                RETURNING satellite_id, command_type, safe_retry, retry_count,
                          scheduled_manually
                """,
                cmd_id, reason,
            )
            if row is None:
                return  # already ACKed / handled elsewhere
            self.timed_out_count += 1

            retryable = row["safe_retry"] and row["command_type"] not in UNSAFE_RETRY_TYPES
            window_lost = (
                not row["scheduled_manually"]
                and not await self._window_open(conn, row["satellite_id"])
            )

            if retryable and window_lost:
                await conn.execute(
                    "UPDATE commands SET status = 'retry', updated_at = NOW() WHERE id = $1",
                    cmd_id,
                )
                await conn.execute(
                    """
                    UPDATE commands
                       SET status = 'pending', scheduled_at = NULL, updated_at = NOW()
                     WHERE id = $1 AND status = 'retry'
                    """,
                    cmd_id,
                )
                logger.warning("TIMEOUT after LOS → re-planned for next pass | cmd=%s", cmd_id)
            elif retryable and row["retry_count"] < MAX_RETRIES:
                delay = RETRY_BACKOFF_S[min(row["retry_count"], len(RETRY_BACKOFF_S) - 1)]
                await conn.execute(
                    """
                    UPDATE commands
                       SET status = 'retry', retry_count = retry_count + 1, updated_at = NOW()
                     WHERE id = $1
                    """,
                    cmd_id,
                )
                await conn.execute(
                    """
                    UPDATE commands
                       SET status = 'scheduled',
                           scheduled_at = NOW() + make_interval(secs => $2),
                           updated_at = NOW()
                     WHERE id = $1 AND status = 'retry'
                    """,
                    cmd_id, float(delay),
                )
                logger.warning("TIMEOUT→RETRY in %ss | cmd=%s reason=%s", delay, cmd_id, reason)
            else:
                await conn.execute(
                    "UPDATE commands SET status = 'dead', updated_at = NOW() "
                    "WHERE id = $1 AND status = 'timeout'",
                    cmd_id,
                )
                self.dead_count += 1
                logger.warning("TIMEOUT→DEAD | cmd=%s reason=%s", cmd_id, reason)

    async def _mark_rejected(self, cmd_id: str, error: str) -> None:
        """The satellite received the command and refused it. Retrying can't
        change its answer, so the command ends here."""
        async with self._pool.acquire() as conn:
            result = await conn.execute(
                """
                UPDATE commands
                   SET status = 'dead', error_message = $2,
                       sent_at = COALESCE(sent_at, NOW()), updated_at = NOW()
                 WHERE """ + _ANSWERABLE,
                cmd_id, f"Satellite rejected: {error}",
            )
        if result == "UPDATE 1":
            self.dead_count += 1
            logger.warning("NACK→DEAD | cmd=%s: %s", cmd_id, error)

    async def _window_open(self, conn: asyncpg.Connection, satellite_id: str) -> bool:
        """Is the satellite inside a pass over an uplink-capable station now?
        A satellite on a continuous link always is."""
        return bool(await conn.fetchval(
            f"""
            SELECT EXISTS (
                SELECT 1 FROM pass_schedule p
                  JOIN ground_stations g ON g.id = p.station_id
                 WHERE p.satellite_id = $1
                   AND g.uplink_capable AND g.active
                   AND p.aos <= NOW() AND p.los > NOW()
            ) OR ({_CONTINUOUS_LINK})
            """,
            satellite_id,
        ))

    # ─────────────────────────────────────────────────────────────────────
    # SENT timeout sweep (in case satellite never replies)
    # ─────────────────────────────────────────────────────────────────────

    async def _timeout_loop(self) -> None:
        while True:
            await asyncio.sleep(_TIMEOUT_INTERVAL_S)
            try:
                await self._timeout_once()
            except Exception as exc:  # noqa: BLE001
                logger.error("Timeout sweep error: %s", exc, exc_info=True)

    async def _timeout_once(self) -> None:
        cutoff = datetime.now(UTC) - timedelta(seconds=ACK_TIMEOUT_S)
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT id FROM commands
                 WHERE status = 'sent' AND sent_at < $1
                 LIMIT 50
                """,
                cutoff,
            )
        for row in rows:
            await self._mark_timed_out(str(row["id"]), f"no ACK within {ACK_TIMEOUT_S:.0f}s")
