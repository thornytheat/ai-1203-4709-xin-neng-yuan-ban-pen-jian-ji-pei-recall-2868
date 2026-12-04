"""Time-guarded historical co-occurrence recall with exact masked batch invariance (TRAP-42 & TRAP-53)."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence

from ..vin_damage_parser.models import ParsedClaimBundle
from .models import (
    CooccurCandidate,
    CooccurMatrixSnapshot,
    CooccurQuerySpec,
    HistoricalClaimSample,
)

PAD_TOKEN = "__PAD__"


def _parse_utc_timestamp(raw_ts: str) -> datetime:
    cleaned = str(raw_ts or "").strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    parsed = datetime.fromisoformat(cleaned)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class DefectCooccurRecallEngine:
    """Computes collision-part co-occurrence strictly prior to cutoff_utc with batch=1 == batch=N invariance."""

    def __init__(
        self,
        historical_rows: Sequence[dict[str, Any]],
        lookback_days: int = 180,
        min_support: int = 1,
    ) -> None:
        self._lookback_days = max(1, int(lookback_days))
        self._min_support = max(1, int(min_support))
        self._samples: list[HistoricalClaimSample] = []
        for row in historical_rows:
            parts = tuple(
                sorted(
                    {
                        str(part).strip().upper()
                        for part in row.get("parts", [])
                        if str(part).strip()
                    }
                )
            )
            if not parts:
                continue
            self._samples.append(
                HistoricalClaimSample(
                    hist_claim_id=str(row.get("hist_claim_id", "")).strip(),
                    platform_code=str(row.get("platform_code", "")).strip().upper(),
                    settled_utc=str(row.get("settled_utc", "")).strip(),
                    parts=parts,
                )
            )

    def add_historical_sample(self, row: dict[str, Any]) -> None:
        """Append an additional historical claim record (tested for TRAP-42 leakage immunity)."""
        parts = tuple(sorted({str(part).strip().upper() for part in row.get("parts", []) if str(part).strip()}))
        if not parts:
            return
        self._samples.append(
            HistoricalClaimSample(
                hist_claim_id=str(row.get("hist_claim_id", "")).strip(),
                platform_code=str(row.get("platform_code", "")).strip().upper(),
                settled_utc=str(row.get("settled_utc", "")).strip(),
                parts=parts,
            )
        )

    def fit_historical_snapshot(self, cutoff_utc: str) -> CooccurMatrixSnapshot:
        """Fit co-occurrence counts & IDF strictly on claims with window_start <= settled_utc < cutoff_utc (TRAP-42)."""
        cutoff_dt = _parse_utc_timestamp(cutoff_utc)
        window_start_dt = cutoff_dt - timedelta(days=self._lookback_days)

        included = 0
        excluded_future = 0
        excluded_expired = 0
        part_df: dict[str, int] = {}
        pair_freq: dict[tuple[str, str], int] = {}
        platform_freq: dict[tuple[str, str], int] = {}

        for sample in self._samples:
            settled_dt = _parse_utc_timestamp(sample.settled_utc)
            if settled_dt >= cutoff_dt:
                excluded_future += 1
                continue
            if settled_dt < window_start_dt:
                excluded_expired += 1
                continue
            included += 1
            unique_parts = sample.parts
            for part_code in unique_parts:
                part_df[part_code] = part_df.get(part_code, 0) + 1
                plat_key = (sample.platform_code, part_code)
                platform_freq[plat_key] = platform_freq.get(plat_key, 0) + 1
            for left_idx, left_part in enumerate(unique_parts):
                for right_part in unique_parts[left_idx + 1 :]:
                    pair_freq[(left_part, right_part)] = pair_freq.get((left_part, right_part), 0) + 1
                    pair_freq[(right_part, left_part)] = pair_freq.get((right_part, left_part), 0) + 1

        part_idf: dict[str, float] = {}
        for part_code, freq in part_df.items():
            part_idf[part_code] = math.log((included + 1.0) / (freq + 1.0)) + 1.0

        return CooccurMatrixSnapshot(
            cutoff_utc=cutoff_utc,
            lookback_days=self._lookback_days,
            included_claim_count=included,
            excluded_future_count=excluded_future,
            excluded_expired_count=excluded_expired,
            part_doc_freq=part_df,
            pair_cooccur_freq=pair_freq,
            platform_part_freq=platform_freq,
            part_idf=part_idf,
        )

    def _score_masked_row(
        self,
        padded_seeds: Sequence[str],
        valid_mask: Sequence[int],
        platform_code: str,
        snapshot: CooccurMatrixSnapshot,
        top_k: int,
    ) -> tuple[CooccurCandidate, ...]:
        """Score one sample using ONLY valid_mask==1 slots so padding never perturbs scores (TRAP-53)."""
        active_seeds = [
            seed_part
            for seed_part, mask_bit in zip(padded_seeds, valid_mask)
            if mask_bit == 1 and seed_part != PAD_TOKEN
        ]
        active_seed_set = set(active_seeds)
        if not active_seeds or snapshot.included_claim_count == 0:
            return ()

        valid_weight_denom = sum(snapshot.part_idf.get(seed, 1.0) for seed in active_seeds)
        if valid_weight_denom <= 0.0:
            return ()

        candidate_scores: dict[str, float] = {}
        candidate_support: dict[str, int] = {}
        candidate_triggers: dict[str, list[str]] = {}

        for seed_part in active_seeds:
            seed_df = snapshot.part_doc_freq.get(seed_part, 0)
            if seed_df == 0:
                continue
            seed_idf = snapshot.part_idf.get(seed_part, 1.0)
            for (src_part, dst_part), co_count in snapshot.pair_cooccur_freq.items():
                if src_part != seed_part or dst_part in active_seed_set:
                    continue
                if co_count < self._min_support:
                    continue
                dst_df = snapshot.part_doc_freq.get(dst_part, 1)
                cosine_lift = co_count / math.sqrt(float(seed_df * dst_df))
                plat_bonus = 1.15 if snapshot.platform_part_freq.get((platform_code, dst_part), 0) > 0 else 0.85
                contrib = (seed_idf / valid_weight_denom) * cosine_lift * plat_bonus
                candidate_scores[dst_part] = candidate_scores.get(dst_part, 0.0) + contrib
                candidate_support[dst_part] = candidate_support.get(dst_part, 0) + co_count
                candidate_triggers.setdefault(dst_part, []).append(seed_part)

        ranked: list[CooccurCandidate] = []
        for oem_part_no, score_val in candidate_scores.items():
            ranked.append(
                CooccurCandidate(
                    oem_part_no=oem_part_no,
                    channel="defect_cooccur",
                    raw_score=score_val,
                    support_count=candidate_support.get(oem_part_no, 0),
                    trigger_parts=tuple(sorted(set(candidate_triggers.get(oem_part_no, [])))),
                )
            )
        ranked.sort(key=lambda cand: (-cand.raw_score, cand.oem_part_no))
        return tuple(ranked[:top_k])

    def score_batch(self, queries: Sequence[CooccurQuerySpec]) -> list[tuple[CooccurCandidate, ...]]:
        """Execute padded mixed-length batch inference with exact single-sample invariance (TRAP-53)."""
        if not queries:
            return []
        max_len = max((len(query.seed_parts) for query in queries), default=0)
        snapshot_cache: dict[str, CooccurMatrixSnapshot] = {}
        padded_matrix: list[list[str]] = []
        mask_matrix: list[list[int]] = []

        for query in queries:
            deduped = list(dict.fromkeys(part.strip().upper() for part in query.seed_parts if part.strip()))
            pad_needed = max(0, max_len - len(deduped))
            padded_matrix.append(deduped + [PAD_TOKEN] * pad_needed)
            mask_matrix.append(([1] * len(deduped)) + ([0] * pad_needed))

        outputs: list[tuple[CooccurCandidate, ...]] = []
        for query, padded_row, mask_row in zip(queries, padded_matrix, mask_matrix):
            snapshot = snapshot_cache.get(query.cutoff_utc)
            if snapshot is None:
                snapshot = self.fit_historical_snapshot(query.cutoff_utc)
                snapshot_cache[query.cutoff_utc] = snapshot
            outputs.append(
                self._score_masked_row(
                    padded_seeds=padded_row,
                    valid_mask=mask_row,
                    platform_code=query.platform_code.upper(),
                    snapshot=snapshot,
                    top_k=query.top_k,
                )
            )
        return outputs

    def recall_for_claim(
        self,
        bundle: ParsedClaimBundle,
        top_k: int = 10,
    ) -> tuple[tuple[CooccurCandidate, ...], CooccurMatrixSnapshot]:
        """Convenience wrapper recalling co-occurring body parts for one parsed claim."""
        snapshot = self.fit_historical_snapshot(bundle.cutoff_utc)
        spec = CooccurQuerySpec(
            claim_id=bundle.claim_id,
            platform_code=bundle.vin_meta.platform_code,
            seed_parts=tuple(line.oem_part_no for line in bundle.valid_lines),
            cutoff_utc=bundle.cutoff_utc,
            top_k=top_k,
        )
        results = self.score_batch([spec])
        return (results[0] if results else ()), snapshot
