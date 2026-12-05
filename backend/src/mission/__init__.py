"""
Mission definitions: per-satellite TOML files that describe the downlink
frame layout, so a team adds its satellite without changing code.

    from src.mission import load_directory

    definitions = load_directory(Path("missions"))
"""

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
    "DefinitionError",
    "FieldDefinition",
    "FrameDefinition",
    "Limits",
    "MissionDefinition",
    "load_definition",
    "load_directory",
    "parse_definition",
]
