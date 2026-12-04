"""Readiness, liveness, and persistence integrity diagnostics for HTTP and CLI probes."""

from __future__ import annotations

from typing import Any

from .recall_engine import AutoBodyPartRecallEngine


def build_liveness_payload(engine: AutoBodyPartRecallEngine) -> dict[str, Any]:
    """Return lightweight service liveness status for container healthchecks."""
    stock_ver, stock_dig = engine.stock_service.current_snapshot_meta()
    bl_ver, bl_dig = engine.blocker_service.current_blacklist_meta()
    return {
        "status": "ok",
        "service": engine.options.engine_defaults.get("service_name", "auto_body_part_recall"),
        "code_version": engine.options.code_version(),
        "journal_mode": engine.repo.journal_mode(),
        "stock_snapshot_version": stock_ver,
        "stock_snapshot_digest": stock_dig,
        "blacklist_version": bl_ver,
        "blacklist_digest": bl_dig,
        "config_hash": engine.options.config_hash,
    }


def build_diagnostics_payload(engine: AutoBodyPartRecallEngine) -> dict[str, Any]:
    """Return deep diagnostic metrics covering storage counts, TRAP-21 links, and TRAP-54 cache."""
    liveness = build_liveness_payload(engine)
    link_audit = engine.stock_service.audit_bidirectional_links()
    cache_stats = engine.blocker_service.cache_stats()
    cooccur_snap = engine.cooccur_engine.fit_historical_snapshot(engine.options.default_cutoff_utc())
    return {
        "liveness": liveness,
        "catalog_parts": engine.lexical_engine.catalog_size(),
        "table_counts": engine.repo.table_counts(),
        "interchange_link_audit": link_audit.to_dict(),
        "blocker_cache_stats": cache_stats.to_dict(),
        "cooccur_snapshot": cooccur_snap.summary_dict(),
    }


def verify_engine_readiness(engine: AutoBodyPartRecallEngine) -> tuple[bool, list[str]]:
    """Check WAL mode, non-empty catalog, initialized snapshots, and bidirectional link integrity."""
    issues: list[str] = []
    if engine.repo.journal_mode() != "wal":
        issues.append(f"SQLite journal_mode is {engine.repo.journal_mode()}, expected wal")
    if engine.lexical_engine.catalog_size() <= 0:
        issues.append("OEM part catalog is empty")
    stock_ver, _ = engine.stock_service.current_snapshot_meta()
    if stock_ver <= 0:
        issues.append("Warehouse stock snapshot has not been initialized")
    bl_ver, _ = engine.blocker_service.current_blacklist_meta()
    if bl_ver <= 0:
        issues.append("Recall blacklist version has not been initialized")
    link_report = engine.stock_service.audit_bidirectional_links()
    if not link_report.is_consistent:
        issues.append(f"Detected {len(link_report.missing_reverse_edges)} asymmetric interchange links")
    return (len(issues) == 0), issues
