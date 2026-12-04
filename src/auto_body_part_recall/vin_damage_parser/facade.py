"""VIN parser, damage line normalizer, and TRAP-14 duplicate business-key conflict resolver."""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path
from typing import Any

from ..storage_repo import write_atomic_json
from .models import (
    DamageLineRecord,
    DamageSeverity,
    KeyConflictEntry,
    ParsedClaimBundle,
    QuarantinedLine,
    VinMetadata,
)

VIN_ALLOWED_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")
TOKEN_SPLIT_RE = re.compile(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*|[\u4e00-\u9fff]+")

VIN_YEAR_TABLE: dict[str, int] = {
    "N": 2022,
    "P": 2023,
    "R": 2024,
    "S": 2025,
    "T": 2026,
    "V": 2027,
}

WMI_PLATFORM_TABLE: dict[str, str] = {
    "LNB": "EV-P1-SEDAN",
    "LSG": "EV-P2-SUV",
    "LZW": "EV-P3-MPV",
}

COMPARABLE_CONFLICT_FIELDS: tuple[str, ...] = (
    "part_text",
    "paint_code",
    "damage_level",
    "qty",
)


def tokenize_part_text(raw_text: str) -> tuple[str, ...]:
    """Normalize NFKC text into deterministic CJK n-grams and ASCII/OEM tokens."""
    normalized = unicodedata.normalize("NFKC", raw_text or "").strip()
    if not normalized:
        return ()
    collected: list[str] = []
    seen: set[str] = set()
    for segment in TOKEN_SPLIT_RE.findall(normalized):
        lowered = segment.lower()
        if lowered not in seen:
            seen.add(lowered)
            collected.append(lowered)
        if re.fullmatch(r"[\u4e00-\u9fff]{3,}", segment):
            for idx in range(len(segment) - 1):
                bigram = segment[idx : idx + 2]
                if bigram not in seen:
                    seen.add(bigram)
                    collected.append(bigram)
    return tuple(collected)


class VinDamageParser:
    """Validates EV VINs, quarantines dirty rows, and resolves duplicate business-key conflicts."""

    def __init__(self, default_region: str = "EAST_CN", default_cutoff_utc: str = "2026-12-01T00:00:00Z") -> None:
        self._default_region = default_region
        self._default_cutoff_utc = default_cutoff_utc

    def parse_vin(self, raw_vin: str, explicit_platform: str = "") -> VinMetadata:
        """Validate 17-char VIN format (excluding I/O/Q) and resolve EV platform code."""
        cleaned = unicodedata.normalize("NFKC", raw_vin or "").strip().upper()
        is_valid = bool(VIN_ALLOWED_RE.match(cleaned))
        wmi_code = cleaned[:3] if len(cleaned) >= 3 else ""
        year_char = cleaned[9] if len(cleaned) >= 10 else ""
        model_year = VIN_YEAR_TABLE.get(year_char, 2026)
        inferred_platform = WMI_PLATFORM_TABLE.get(wmi_code, "EV-GENERIC")
        resolved_platform = explicit_platform.strip().upper() or inferred_platform
        note = "OK" if is_valid else f"INVALID_VIN_FORMAT:len={len(cleaned)}"
        return VinMetadata(
            raw_vin=raw_vin or "",
            normalized_vin=cleaned,
            wmi_code=wmi_code,
            model_year=model_year,
            platform_code=resolved_platform,
            is_valid=is_valid,
            validation_note=note,
        )

    def _coerce_severity(self, raw_level: Any) -> DamageSeverity:
        token = str(raw_level or "REPLACE").strip().upper()
        try:
            return DamageSeverity(token)
        except ValueError:
            return DamageSeverity.REPLACE

    def _compare_conflicting_rows(
        self,
        incumbent: DamageLineRecord,
        incoming: DamageLineRecord,
    ) -> tuple[DamageLineRecord, DamageLineRecord, str]:
        """Pick deterministic winner between duplicate business-key rows and state winning rationale (TRAP-14)."""
        if incoming.inspector_rank != incumbent.inspector_rank:
            if incoming.inspector_rank > incumbent.inspector_rank:
                return (
                    incoming,
                    incumbent,
                    f"higher_inspector_rank:{incoming.inspector_rank}>{incumbent.inspector_rank}",
                )
            return (
                incumbent,
                incoming,
                f"higher_inspector_rank:{incumbent.inspector_rank}>{incoming.inspector_rank}",
            )

        if incoming.updated_utc != incumbent.updated_utc:
            if incoming.updated_utc > incumbent.updated_utc:
                return (
                    incoming,
                    incumbent,
                    f"newer_updated_utc:{incoming.updated_utc}>{incumbent.updated_utc}",
                )
            return (
                incumbent,
                incoming,
                f"newer_updated_utc:{incumbent.updated_utc}>{incoming.updated_utc}",
            )

        if incoming.damage_level.rank() != incumbent.damage_level.rank():
            if incoming.damage_level.rank() > incumbent.damage_level.rank():
                return (
                    incoming,
                    incumbent,
                    f"higher_damage_severity:{incoming.damage_level.value}>{incumbent.damage_level.value}",
                )
            return (
                incumbent,
                incoming,
                f"higher_damage_severity:{incumbent.damage_level.value}>{incoming.damage_level.value}",
            )

        if incoming.line_id < incumbent.line_id:
            return incoming, incumbent, f"deterministic_line_id:{incoming.line_id}<{incumbent.line_id}"
        return incumbent, incoming, f"deterministic_line_id:{incumbent.line_id}<={incoming.line_id}"

    def parse_claim(self, raw_claim: dict[str, Any]) -> ParsedClaimBundle:
        """Parse claim payload into validated lines, TRAP-14 conflict entries, and quarantined rows."""
        claim_id = str(raw_claim.get("claim_id", "")).strip() or "CLM-UNSPECIFIED"
        vin_meta = self.parse_vin(
            str(raw_claim.get("vin", "")),
            str(raw_claim.get("platform_code", "")),
        )
        region_code = str(raw_claim.get("region_code", self._default_region)).strip().upper() or self._default_region
        urgency_tier = str(raw_claim.get("urgency_tier", "STANDARD_72H")).strip().upper() or "STANDARD_72H"
        cutoff_utc = str(raw_claim.get("cutoff_utc", self._default_cutoff_utc)).strip() or self._default_cutoff_utc
        dispatcher_id = str(raw_claim.get("dispatcher_id", "DSP-UNKNOWN")).strip() or "DSP-UNKNOWN"

        raw_lines = raw_claim.get("damage_lines", [])
        if not isinstance(raw_lines, list):
            raw_lines = []

        retained_by_key: dict[tuple[str, str, str], DamageLineRecord] = {}
        conflicts: list[KeyConflictEntry] = []
        quarantined: list[QuarantinedLine] = []

        for row_idx, item in enumerate(raw_lines, start=1):
            if not isinstance(item, dict):
                quarantined.append(
                    QuarantinedLine(
                        line_id=f"ROW-{row_idx}",
                        reason_code="MALFORMED_ROW_TYPE",
                        detail="Damage line entry is not a JSON object",
                        raw_payload={"raw": str(item)},
                    )
                )
                continue

            line_id = str(item.get("line_id", f"LN-{row_idx:02d}")).strip() or f"LN-{row_idx:02d}"
            oem_part_no = unicodedata.normalize("NFKC", str(item.get("oem_part_no", ""))).strip().upper()
            part_text = unicodedata.normalize("NFKC", str(item.get("part_text", ""))).strip()
            panel_side = str(item.get("panel_side", "UNSPECIFIED")).strip().upper() or "UNSPECIFIED"
            paint_code = str(item.get("paint_code", "UNPAINTED")).strip().upper() or "UNPAINTED"

            try:
                qty_val = int(item.get("qty", 1))
            except (TypeError, ValueError):
                qty_val = 0

            if qty_val <= 0:
                quarantined.append(
                    QuarantinedLine(
                        line_id=line_id,
                        reason_code="INVALID_QUANTITY",
                        detail=f"Quantity must be positive, received {item.get('qty')!r}",
                        raw_payload=dict(item),
                    )
                )
                continue

            if not oem_part_no and not part_text:
                quarantined.append(
                    QuarantinedLine(
                        line_id=line_id,
                        reason_code="EMPTY_PART_DESCRIPTOR",
                        detail="Both oem_part_no and part_text are blank",
                        raw_payload=dict(item),
                    )
                )
                continue

            tokens = tokenize_part_text(f"{oem_part_no} {part_text} {panel_side}")
            record = DamageLineRecord(
                line_id=line_id,
                claim_id=claim_id,
                oem_part_no=oem_part_no or f"TEXT-{line_id}",
                part_text=part_text or oem_part_no,
                panel_side=panel_side,
                paint_code=paint_code,
                damage_level=self._coerce_severity(item.get("damage_level")),
                qty=qty_val,
                inspector_rank=int(item.get("inspector_rank", 1)),
                updated_utc=str(item.get("updated_utc", "")).strip(),
                query_tokens=tokens,
            )

            biz_key = record.business_key()
            if biz_key not in retained_by_key:
                retained_by_key[biz_key] = record
                continue

            incumbent = retained_by_key[biz_key]
            diff_fields = tuple(
                field_name
                for field_name in COMPARABLE_CONFLICT_FIELDS
                if getattr(incumbent, field_name) != getattr(record, field_name)
            )
            winner, loser, reason = self._compare_conflicting_rows(incumbent, record)
            retained_by_key[biz_key] = winner
            if diff_fields:
                conflicts.append(
                    KeyConflictEntry(
                        business_key=biz_key,
                        retained_line_id=winner.line_id,
                        rejected_line_id=loser.line_id,
                        diff_fields=diff_fields,
                        winning_reason=reason,
                        retained_snapshot=winner.to_dict(),
                        rejected_snapshot=loser.to_dict(),
                    )
                )

        ordered_lines = tuple(sorted(retained_by_key.values(), key=lambda rec: (rec.line_id, rec.oem_part_no)))
        return ParsedClaimBundle(
            claim_id=claim_id,
            vin_meta=vin_meta,
            region_code=region_code,
            urgency_tier=urgency_tier,
            cutoff_utc=cutoff_utc,
            dispatcher_id=dispatcher_id,
            valid_lines=ordered_lines,
            conflicts=tuple(conflicts),
            quarantined=tuple(quarantined),
        )


def export_conflict_table(bundle: ParsedClaimBundle, output_path: Path) -> Path:
    """Atomically export TRAP-14 duplicate business-key conflicts and quarantined rows as JSON."""
    payload = {
        "claim_id": bundle.claim_id,
        "conflict_count": len(bundle.conflicts),
        "quarantined_count": len(bundle.quarantined),
        "conflicts": [entry.to_dict() for entry in bundle.conflicts],
        "quarantined": [row.to_dict() for row in bundle.quarantined],
    }
    return write_atomic_json(output_path, payload)
