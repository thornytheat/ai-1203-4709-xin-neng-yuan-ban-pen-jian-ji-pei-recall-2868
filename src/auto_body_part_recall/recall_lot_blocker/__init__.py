"""M5: Defective-lot recall blacklist gate with TRAP-54 DAG cycle guard and digest cache invalidation."""

from .facade import RecallLotBlockerService, verify_replacement_dag
from .models import (
    BlockerCacheStats,
    BlockerGraphCycleError,
    BlockedLotEvent,
    CompiledBlockerIndex,
    LotScreeningOutcome,
    RecallBlacklistEntry,
)

__all__ = [
    "BlockedLotEvent",
    "BlockerCacheStats",
    "BlockerGraphCycleError",
    "CompiledBlockerIndex",
    "LotScreeningOutcome",
    "RecallBlacklistEntry",
    "RecallLotBlockerService",
    "verify_replacement_dag",
]
