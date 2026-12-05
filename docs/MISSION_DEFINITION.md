# Mission Definition Files

A mission definition is one TOML file per satellite. It describes how the
satellite's downlink frames are laid out, so the C2 can decode your beacon
without code changes.

> **Status (v0.2, in progress):** the format, its validation and the decoder
> exist and are tested. The C2 does **not read these files yet**. Ingestion,
> storage, FDIR limits and the command list will move onto them in the next
> steps; see [ONERILER.md](ONERILER.md). Until then, telemetry still comes from
> the simulator's built-in format.

A complete, commented example lives in [`missions/cubesat1.toml`](../missions/cubesat1.toml).

## Layout

```toml
schema_version = 1

[satellite]
id = "TRSAT1"                 # letters, digits, '_' and '-'; becomes part of NATS subjects
name = "Example University CubeSat"
norad_id = 99999              # optional

[[downlink.frames]]
name = "beacon"               # lowercase letters, digits, '_'
protocol = "ax25"             # ax25 | kiss | ccsds
match = { src_callsign = "TA1SAT" }

  [[downlink.frames.fields]]
  name = "battery_voltage_v"
  type = "u16be"
  offset = 0                  # bytes from the start of the payload
  scale = 0.001               # engineering value = raw * scale + bias
  unit = "V"
  role = "battery_voltage"
  limits = { crit_low = 3.3, warn_low = 3.5, warn_high = 4.2, crit_high = 4.25 }
```

Unknown keys are errors, so a typo such as `ofset` is reported (with a
"did you mean `offset`?") instead of being silently ignored.

## Frames and matching

| Protocol | Payload (where offsets start) | `match` keys |
|---|---|---|
| `ax25`, `kiss` | the AX.25 information field | `src_callsign` (1–6 letters/digits, no SSID) |
| `ccsds` | the Space Packet user data field | `apid` (0–2047) |

If several frames share an address (the same callsign or APID), each needs a
`discriminator`: a value inside the payload that tells them apart.

```toml
match = { src_callsign = "TA1SAT", discriminator = { offset = 0, type = "u8", value = 2 } }
```

A callsign may belong to only one satellite. APIDs are mission-scoped, so two
satellites may use the same APID.

## Field types

| Type | Meaning |
|---|---|
| `u8`, `i8` | unsigned / signed byte |
| `u16be`, `u16le`, `i16be`, `i16le` | 16-bit integer, big- or little-endian |
| `u32be`, `u32le`, `i32be`, `i32le` | 32-bit integer |
| `u64be`, `u64le`, `i64be`, `i64le` | 64-bit integer |
| `f32be`, `f32le`, `f64be`, `f64le` | IEEE 754 float |
| `bits` | unsigned bit field: needs `bit_length` (1–64), optional `bit_offset` |

**Bit numbering:** bit 0 is the most significant bit of the byte at `offset`,
as in CCSDS documents. A bit field may cross byte boundaries. For example,
`offset = 5, bit_offset = 6, bit_length = 3` reads the two lowest bits of byte 5
and the highest bit of byte 6.

## Field options

| Key | Purpose |
|---|---|
| `scale`, `bias` | Linear calibration: `raw * scale + bias`. `scale` cannot be 0. |
| `unit` | Display unit, e.g. `"V"`, `"C"`, `"W"`. |
| `enum` | Maps integer values to names: `{ 0 = "beacon", 0x10 = "safe" }`. Hex keys are allowed. An enum field cannot be scaled or limited. |
| `limits` | `crit_low`, `warn_low`, `warn_high`, `crit_high`, in engineering units. Give any subset; the ones you give must be in that order. |
| `role` | Ties the field to a quantity the C2 understands (see below). |
| `description` | Free text. |

### Roles

| Role | Required unit | Used for |
|---|---|---|
| `mode` | (needs an `enum`) | the command policy engine |
| `battery_voltage` | `V` | battery display and FDIR |
| `temperature_obc` | `C` or `°C` | OBC temperature |
| `temperature_eps` | `C` or `°C` | EPS temperature |
| `solar_power` | `W` | power display |
| `uptime` | `s` | reboot detection |

A role may appear only once per frame. A field name is one telemetry series:
if two frames carry the same field name, they must agree on its unit, enum and
role (the encoding may differ).

## Decoding behaviour

- A payload shorter than the frame needs is rejected. Trailing bytes, such as
  padding or a CRC, are ignored.
- An enum value that is not in the mapping keeps its numeric value, gets no
  label, and is reported as a warning.
- A float that decodes to NaN or infinity is dropped and reported. The rest of
  the frame is kept.

## Not supported yet

- Variable-length or conditional fields, text fields, arrays.
- Non-linear calibration (polynomials, lookup tables).
- Uplink commands (`[uplink]`). These are planned together with authenticated
  commands; see [ONERILER.md](ONERILER.md) §3.
- Satellites that already have a decoder in SatNOGS: for those, the plan is to
  use SatNOGS DB's decoded output instead of writing a definition.
