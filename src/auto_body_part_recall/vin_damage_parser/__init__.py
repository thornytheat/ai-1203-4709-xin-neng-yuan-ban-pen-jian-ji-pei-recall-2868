"""M1: EV VIN validation, collision damage parsing, and duplicate business-key conflict attribution."""

from .facade import VinDamageParser, export_conflict_table
from .models import (
    DamageLineRecord,
    DamageSeverity,
    KeyConflictEntry,
    ParsedClaimBundle,
    QuarantinedLine,
    VinMetadata,
)

__all__ = [
    "DamageLineRecord",
    "DamageSeverity",
    "KeyConflictEntry",
    "ParsedClaimBundle",
    "QuarantinedLine",
    "VinDamageParser",
    "VinMetadata",
    "export_conflict_table",
]
