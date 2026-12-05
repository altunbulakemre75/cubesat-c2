"""
Mission definitions: per-satellite TOML files that describe the downlink
frame layout, so a team adds its satellite without changing code.

    from src.mission import FrameDecoder, load_directory

    definitions = load_directory(Path("missions"))
    decoder = FrameDecoder(definitions["TRSAT1"].downlink.frames[0])
    decoded = decoder.decode(payload)
"""

from src.mission.decoder import DecodedFrame, DecodedValue, FrameDecoder
from src.mission.definition import (
    FieldDefinition,
    FrameDefinition,
    Limits,
    MissionDefinition,
)
from src.mission.loader import (
    DefinitionError,
    load_definition,
    load_directory,
    parse_definition,
)

__all__ = [
    "DecodedFrame",
    "DecodedValue",
    "DefinitionError",
    "FieldDefinition",
    "FrameDecoder",
    "FrameDefinition",
    "Limits",
    "MissionDefinition",
    "load_definition",
    "load_directory",
    "parse_definition",
]
