"""BM25 OEM inverted index, vehicle platform fitment recall, and TRAP-43 safe evaluator."""

from __future__ import annotations

import math
from collections import Counter
from typing import Any, Iterable, Sequence

from ..vin_damage_parser.facade import tokenize_part_text
from ..vin_damage_parser.models import ParsedClaimBundle
from .models import (
    CatalogPartDoc,
    LexicalRecallHit,
    LexicalRecallOutcome,
    RecallBucketMetrics,
    RecallStatus,
)

GENERIC_PART_STOPWORDS: frozenset[str] = frozenset({"总成", "配件", "零件", "组件", "安装"})


class OemLexicalRecallEngine:
    """Inverted lexical recall (BM25 + OEM prefix) and EV platform-panel fitment matcher."""

    def __init__(
        self,
        catalog_rows: Sequence[dict[str, Any]],
        bm25_k1: float = 1.4,
        bm25_b: float = 0.72,
    ) -> None:
        self._k1 = max(0.1, float(bm25_k1))
        self._b = min(1.0, max(0.0, float(bm25_b)))
        self._docs: dict[str, CatalogPartDoc] = {}
        self._postings: dict[str, dict[str, int]] = {}
        self._doc_lengths: dict[str, int] = {}
        self._avg_doc_len: float = 1.0
        self._build_index(catalog_rows)

    def _build_index(self, catalog_rows: Sequence[dict[str, Any]]) -> None:
        total_tokens = 0
        for row in catalog_rows:
            oem_code = str(row["oem_part_no"]).strip().upper()
            part_name = str(row["part_name"]).strip()
            aliases = tuple(str(alias).strip() for alias in row.get("aliases", []) if str(alias).strip())
            platform_code = str(row.get("platform_code", "")).strip().upper()
            panel_zone = str(row.get("panel_zone", "")).strip().upper()
            paint_group = str(row.get("paint_group", "UNPAINTED")).strip().upper()
            fitment_years = tuple(int(yr) for yr in row.get("fitment_years", [2025, 2026]))

            combined_text = " ".join([oem_code, part_name, *aliases, panel_zone, paint_group])
            tokens = tokenize_part_text(combined_text)
            doc = CatalogPartDoc(
                oem_part_no=oem_code,
                part_name=part_name,
                aliases=aliases,
                platform_code=platform_code,
                panel_zone=panel_zone,
                paint_group=paint_group,
                unit_price_cny=float(row.get("unit_price_cny", 0.0)),
                hist_display_slot=max(1, int(row.get("hist_display_slot", 1))),
                fitment_years=fitment_years,
                indexed_tokens=tokens,
            )
            self._docs[oem_code] = doc
            term_counts = Counter(tokens)
            self._doc_lengths[oem_code] = max(1, sum(term_counts.values()))
            total_tokens += self._doc_lengths[oem_code]
            for term, freq in term_counts.items():
                self._postings.setdefault(term, {})[oem_code] = freq

        doc_count = len(self._docs)
        self._avg_doc_len = (total_tokens / doc_count) if doc_count > 0 else 1.0

    def get_part(self, oem_part_no: str) -> CatalogPartDoc | None:
        return self._docs.get(oem_part_no.strip().upper())

    def catalog_size(self) -> int:
        return len(self._docs)

    def list_parts(self) -> tuple[CatalogPartDoc, ...]:
        return tuple(self._docs[key] for key in sorted(self._docs))

    def _idf(self, term: str) -> float:
        total_docs = len(self._docs)
        doc_freq = len(self._postings.get(term, ()))
        if total_docs == 0 or doc_freq == 0:
            return 0.0
        return math.log(1.0 + (total_docs - doc_freq + 0.5) / (doc_freq + 0.5))

    def recall_for_claim(self, bundle: ParsedClaimBundle, max_per_channel: int = 15) -> LexicalRecallOutcome:
        """Run OEM lexical BM25 recall and platform-panel fitment recall safely (TRAP-43)."""
        if not bundle.valid_lines:
            return LexicalRecallOutcome(
                status=RecallStatus.EMPTY_QUERY,
                lexical_hits=(),
                fitment_hits=(),
                query_token_count=0,
                empty_query_flag=True,
            )

        query_tokens: list[str] = []
        requested_oems: set[str] = set()
        requested_zones: set[str] = set()
        requested_paints: set[str] = set()

        for line in bundle.valid_lines:
            requested_oems.add(line.oem_part_no.upper())
            requested_zones.add(line.panel_side.upper())
            requested_paints.add(line.paint_code.upper())
            query_tokens.extend(line.query_tokens)

        unique_tokens = tuple(dict.fromkeys(query_tokens))
        if not unique_tokens:
            return LexicalRecallOutcome(
                status=RecallStatus.EMPTY_QUERY,
                lexical_hits=(),
                fitment_hits=(),
                query_token_count=0,
                empty_query_flag=True,
            )

        scores_by_doc: dict[str, float] = {}
        matched_terms_by_doc: dict[str, list[str]] = {}
        for token in unique_tokens:
            if token in GENERIC_PART_STOPWORDS:
                continue
            postings = self._postings.get(token)
            if not postings:
                continue
            idf_val = self._idf(token)
            for oem_code, term_freq in postings.items():
                doc_len = self._doc_lengths[oem_code]
                denom = term_freq + self._k1 * (1.0 - self._b + self._b * (doc_len / self._avg_doc_len))
                bm25_contrib = idf_val * ((term_freq * (self._k1 + 1.0)) / max(denom, 1e-9))
                scores_by_doc[oem_code] = scores_by_doc.get(oem_code, 0.0) + bm25_contrib
                matched_terms_by_doc.setdefault(oem_code, []).append(token)

        for oem_code, doc in self._docs.items():
            for req_oem in requested_oems:
                if oem_code == req_oem:
                    scores_by_doc[oem_code] = scores_by_doc.get(oem_code, 0.0) + 12.0
                    matched_terms_by_doc.setdefault(oem_code, []).append(f"exact:{req_oem}")
                elif len(req_oem) >= 8 and (oem_code.startswith(req_oem) or req_oem.startswith(oem_code)):
                    scores_by_doc[oem_code] = scores_by_doc.get(oem_code, 0.0) + 6.5
                    matched_terms_by_doc.setdefault(oem_code, []).append(f"prefix:{req_oem}")

        lexical_hits: list[LexicalRecallHit] = []
        for oem_code, raw_score in scores_by_doc.items():
            if raw_score <= 0.0:
                continue
            doc = self._docs[oem_code]
            platform_ok = doc.platform_code == bundle.vin_meta.platform_code
            lexical_hits.append(
                LexicalRecallHit(
                    oem_part_no=oem_code,
                    channel="oem_lexical",
                    raw_score=raw_score,
                    matched_terms=tuple(dict.fromkeys(matched_terms_by_doc.get(oem_code, []))),
                    exact_oem_hit=oem_code in requested_oems,
                    platform_matched=platform_ok,
                    hist_display_slot=doc.hist_display_slot,
                )
            )
        lexical_hits.sort(key=lambda item: (-item.raw_score, item.oem_part_no))
        lexical_hits = lexical_hits[:max_per_channel]

        fitment_hits: list[LexicalRecallHit] = []
        for oem_code, doc in self._docs.items():
            if doc.platform_code != bundle.vin_meta.platform_code:
                continue
            if bundle.vin_meta.model_year not in doc.fitment_years:
                continue
            zone_match = doc.panel_zone in requested_zones
            paint_match = doc.paint_group in requested_paints or doc.paint_group == "UNPAINTED"
            if not zone_match and oem_code not in scores_by_doc:
                continue
            fit_score = 0.45
            tags = [f"platform:{doc.platform_code}"]
            if zone_match:
                fit_score += 0.35
                tags.append(f"zone:{doc.panel_zone}")
            if paint_match:
                fit_score += 0.15
                tags.append(f"paint:{doc.paint_group}")
            if oem_code in requested_oems:
                fit_score += 0.05
            fitment_hits.append(
                LexicalRecallHit(
                    oem_part_no=oem_code,
                    channel="platform_fitment",
                    raw_score=min(1.0, fit_score),
                    matched_terms=tuple(tags),
                    exact_oem_hit=oem_code in requested_oems,
                    platform_matched=True,
                    hist_display_slot=doc.hist_display_slot,
                )
            )
        fitment_hits.sort(key=lambda item: (-item.raw_score, item.oem_part_no))
        fitment_hits = fitment_hits[:max_per_channel]

        if not lexical_hits and not fitment_hits:
            return LexicalRecallOutcome(
                status=RecallStatus.NO_CANDIDATE_HIT,
                lexical_hits=(),
                fitment_hits=(),
                query_token_count=len(unique_tokens),
                empty_query_flag=False,
            )

        return LexicalRecallOutcome(
            status=RecallStatus.OK,
            lexical_hits=tuple(lexical_hits),
            fitment_hits=tuple(fitment_hits),
            query_token_count=len(unique_tokens),
            empty_query_flag=False,
        )


def evaluate_recall_bucket(
    ranked_predictions: Sequence[Sequence[tuple[str, float]]],
    ground_truth_sets: Sequence[Iterable[str]],
) -> RecallBucketMetrics:
    """Compute PR-AUC and macro/micro F1 with explicit empty-positive & zero-hit protection (TRAP-43)."""
    if len(ranked_predictions) != len(ground_truth_sets):
        raise ValueError("ranked_predictions and ground_truth_sets must have identical length")
    query_count = len(ranked_predictions)
    if query_count == 0:
        return RecallBucketMetrics(
            status=RecallStatus.EMPTY_QUERY,
            query_count=0,
            empty_positive_queries=0,
            no_hit_queries=0,
            macro_f1=0.0,
            micro_f1=0.0,
            pr_auc=0.0,
        )

    empty_positive_queries = 0
    no_hit_queries = 0
    per_query_f1: list[float] = []
    total_tp = 0
    total_fp = 0
    total_fn = 0
    scored_pairs: list[tuple[float, int]] = []

    for preds, positives in zip(ranked_predictions, ground_truth_sets):
        pos_set = {str(item).strip().upper() for item in positives if str(item).strip()}
        pred_items = [(str(oem).strip().upper(), float(score)) for oem, score in preds]
        if not pred_items:
            no_hit_queries += 1
        if not pos_set:
            empty_positive_queries += 1
            for _, score in pred_items:
                scored_pairs.append((score, 0))
            total_fp += len(pred_items)
            continue

        pred_ids = {oem for oem, _ in pred_items}
        tp_count = len(pred_ids & pos_set)
        fp_count = len(pred_ids - pos_set)
        fn_count = len(pos_set - pred_ids)
        total_tp += tp_count
        total_fp += fp_count
        total_fn += fn_count

        denom_f1 = (2 * tp_count) + fp_count + fn_count
        per_query_f1.append((2.0 * tp_count / denom_f1) if denom_f1 > 0 else 0.0)
        for oem, score in pred_items:
            scored_pairs.append((score, 1 if oem in pos_set else 0))

    if empty_positive_queries == query_count:
        return RecallBucketMetrics(
            status=RecallStatus.EMPTY_POSITIVE_SET,
            query_count=query_count,
            empty_positive_queries=empty_positive_queries,
            no_hit_queries=no_hit_queries,
            macro_f1=0.0,
            micro_f1=0.0,
            pr_auc=0.0,
        )

    macro_f1 = sum(per_query_f1) / len(per_query_f1) if per_query_f1 else 0.0
    micro_denom = (2 * total_tp) + total_fp + total_fn
    micro_f1 = (2.0 * total_tp / micro_denom) if micro_denom > 0 else 0.0

    total_positives = total_tp + total_fn
    pr_auc = 0.0
    if total_positives > 0 and scored_pairs:
        scored_pairs.sort(key=lambda pair: -pair[0])
        running_tp = 0
        prev_recall = 0.0
        for rank_idx, (_, label) in enumerate(scored_pairs, start=1):
            running_tp += label
            precision = running_tp / rank_idx
            recall = running_tp / total_positives
            pr_auc += precision * max(0.0, recall - prev_recall)
            prev_recall = recall

    final_status = RecallStatus.NO_CANDIDATE_HIT if no_hit_queries == query_count else RecallStatus.OK
    return RecallBucketMetrics(
        status=final_status,
        query_count=query_count,
        empty_positive_queries=empty_positive_queries,
        no_hit_queries=no_hit_queries,
        macro_f1=macro_f1,
        micro_f1=micro_f1,
        pr_auc=min(1.0, max(0.0, pr_auc)),
    )
