"""
Load mission definition files and turn validation failures into messages a
student team can act on: every problem at once, each with the file and the
path of the offending key (e.g. `downlink.frames[0].fields[2].type`).
"""

from __future__ import annotations

import difflib
import tomllib
from pathlib import Path

from pydantic import BaseModel, ValidationError

from src.mission import definition as d
from src.mission.definition import MissionDefinition

_MODELS: tuple[type[BaseModel], ...] = (
    d.MissionDefinition, d.SatelliteInfo, d.DownlinkDefinition, d.FrameDefinition,
    d.FrameMatch, d.Discriminator, d.FieldDefinition, d.Limits,
)
# Every key the format knows, for "did you mean ...?" on a misspelled one.
_KNOWN_KEYS = sorted({key for model in _MODELS for key in model.model_fields})


class DefinitionError(Exception):
    """One or more mission definitions are invalid."""

    def __init__(self, source: str, problems: list[str]) -> None:
        self.source = source
        self.problems = problems
        lines = "\n".join(f"  - {p}" for p in problems)
        super().__init__(f"{source}: invalid mission definition\n{lines}")


def parse_definition(text: str, source: str = "<string>") -> MissionDefinition:
    """Parse and validate one definition from TOML text."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise DefinitionError(source, [f"TOML syntax error: {exc}"]) from None
    try:
        return MissionDefinition.model_validate(data)
    except ValidationError as exc:
        raise DefinitionError(source, _describe(exc)) from None


def load_definition(path: Path) -> MissionDefinition:
    """Read and validate one definition file."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise DefinitionError(str(path), [f"cannot read file: {exc}"]) from None
    return parse_definition(text, source=str(path))


def load_directory(directory: Path) -> dict[str, MissionDefinition]:
    """Load every *.toml file in `directory`, keyed by satellite ID.

    Also checks what no single file can: one file per satellite, and no AX.25
    callsign claimed by two satellites (callsigns are licensed to one station;
    CCSDS APIDs are mission-scoped, so two satellites may reuse one)."""
    if not directory.is_dir():
        raise DefinitionError(str(directory), ["not a directory"])

    problems: list[str] = []
    loaded: dict[str, tuple[MissionDefinition, Path]] = {}
    for path in sorted(directory.glob("*.toml")):
        try:
            definition = load_definition(path)
        except DefinitionError as exc:
            problems.extend(f"{path.name}: {p}" for p in exc.problems)
            continue
        sat_id = definition.satellite.id
        if sat_id in loaded:
            other = loaded[sat_id][1]
            problems.append(f"satellite {sat_id} is defined in both {other.name} and {path.name}")
            continue
        loaded[sat_id] = (definition, path)

    callsign_owner: dict[str, tuple[str, Path]] = {}
    for sat_id, (definition, path) in loaded.items():
        callsigns = {f.match.src_callsign for f in definition.downlink.frames}
        for callsign in sorted(c for c in callsigns if c is not None):
            owner = callsign_owner.setdefault(callsign, (sat_id, path))
            if owner[0] != sat_id:
                problems.append(
                    f"callsign {callsign} is claimed by {owner[0]} ({owner[1].name}) "
                    f"and {sat_id} ({path.name})"
                )

    if problems:
        raise DefinitionError(str(directory), problems)
    return {sat_id: definition for sat_id, (definition, _) in loaded.items()}


def _describe(exc: ValidationError) -> list[str]:
    problems = []
    for error in exc.errors():
        where = _path(error["loc"])
        if error["type"] == "extra_forbidden" and error["loc"]:
            message = _unknown_key(str(error["loc"][-1]))
        else:
            message = str(error["msg"]).removeprefix("Value error, ")
        problems.append(f"{where}: {message}" if where else message)
    return problems


def _unknown_key(key: str) -> str:
    close = difflib.get_close_matches(key, _KNOWN_KEYS, n=1, cutoff=0.75)
    hint = f"; did you mean {close[0]!r}?" if close else ""
    return f"unknown key {key!r}{hint}"


def _path(loc: tuple[int | str, ...]) -> str:
    out = ""
    for part in loc:
        if isinstance(part, int):
            out += f"[{part}]"
        else:
            out += f".{part}" if out else part
    return out
