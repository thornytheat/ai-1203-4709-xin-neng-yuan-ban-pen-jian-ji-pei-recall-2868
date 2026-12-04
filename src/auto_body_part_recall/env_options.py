"""Runtime environment options and deterministic configuration digest loader."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def _read_json_mapping(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"Required configuration file not found: {path}")
    loaded = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError(f"Configuration file must contain a JSON object: {path}")
    return loaded


@dataclass(slots=True)
class EngineRuntimeOptions:
    """Aggregated configuration bundle loaded from JSON files and environment variables."""

    config_dir: Path
    seed_dir: Path
    runtime_dir: Path
    db_path: Path
    host: str
    port: int
    engine_defaults: dict[str, Any]
    urgency_weights: dict[str, Any]
    warehouse_regions: dict[str, Any]
    recall_policy: dict[str, Any]
    config_hash: str = field(default="", init=False)

    def __post_init__(self) -> None:
        self.refresh_config_hash()

    def refresh_config_hash(self) -> str:
        """Compute deterministic SHA-256 fingerprint over all active configuration tables."""
        payload = {
            "engine_defaults": self.engine_defaults,
            "urgency_weights": self.urgency_weights,
            "warehouse_regions": self.warehouse_regions,
            "recall_policy": self.recall_policy,
        }
        canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        self.config_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
        return self.config_hash

    def code_version(self) -> str:
        return str(self.engine_defaults.get("code_version", "1.0.0"))

    def default_cutoff_utc(self) -> str:
        return str(self.engine_defaults.get("default_cutoff_utc", "2026-12-01T00:00:00Z"))

    def hub_priority_for_region(self, region_code: str) -> tuple[str, ...]:
        """Return ordered warehouse hub IDs for a given regional dispatch zone."""
        regions = self.warehouse_regions.get("regions", {})
        default_key = str(self.warehouse_regions.get("default_region", "EAST_CN"))
        entry = regions.get(region_code.upper()) or regions.get(default_key) or {}
        primary = str(entry.get("primary_hub", "")).strip()
        backups = [str(item).strip() for item in entry.get("backup_hubs", []) if str(item).strip()]
        ordered: list[str] = []
        if primary:
            ordered.append(primary)
        for backup_hub in backups:
            if backup_hub not in ordered:
                ordered.append(backup_hub)
        return tuple(ordered)

    def summary_dict(self) -> dict[str, Any]:
        return {
            "service_name": str(self.engine_defaults.get("service_name", "auto_body_part_recall")),
            "code_version": self.code_version(),
            "config_hash": self.config_hash,
            "default_cutoff_utc": self.default_cutoff_utc(),
            "db_path": str(self.db_path),
            "runtime_dir": str(self.runtime_dir),
        }


def resolve_project_root() -> Path:
    """Resolve project root directory containing configs/ and sample_data/."""
    return Path(__file__).resolve().parents[2]


def load_runtime_options(
    config_dir: str | Path | None = None,
    seed_dir: str | Path | None = None,
    runtime_dir: str | Path | None = None,
    db_path: str | Path | None = None,
) -> EngineRuntimeOptions:
    """Load all JSON configs and apply optional CLI/environment overrides."""
    root = resolve_project_root()
    cfg_root = Path(config_dir or os.environ.get("ABPR_CONFIG_DIR", root / "configs")).resolve()
    seed_root = Path(seed_dir or os.environ.get("ABPR_SEED_DIR", root / "sample_data")).resolve()
    run_root = Path(runtime_dir or os.environ.get("ABPR_RUNTIME_DIR", root / "runtime")).resolve()
    sqlite_file = Path(db_path or os.environ.get("ABPR_DB_PATH", run_root / "recall_ledger.db")).resolve()

    return EngineRuntimeOptions(
        config_dir=cfg_root,
        seed_dir=seed_root,
        runtime_dir=run_root,
        db_path=sqlite_file,
        host=os.environ.get("ABPR_HOST", "0.0.0.0"),
        port=int(os.environ.get("ABPR_PORT", "8000")),
        engine_defaults=_read_json_mapping(cfg_root / "engine_defaults.json"),
        urgency_weights=_read_json_mapping(cfg_root / "urgency_weights.json"),
        warehouse_regions=_read_json_mapping(cfg_root / "warehouse_regions.json"),
        recall_policy=_read_json_mapping(cfg_root / "recall_policy.json"),
    )
