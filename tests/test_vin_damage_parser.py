"""Unit tests for M1 vin_damage_parser covering VIN parsing, quarantine, and TRAP-14 conflicts."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from auto_body_part_recall.vin_damage_parser import (
    DamageSeverity,
    VinDamageParser,
    export_conflict_table,
)


class TestVinDamageParser(unittest.TestCase):
    def setUp(self) -> None:
        self.parser = VinDamageParser()

    def test_valid_vin_extracts_wmi_year_and_platform(self) -> None:
        """Valid 17-char VIN infers WMI, model year, and EV platform accurately."""
        meta = self.parser.parse_vin("lnbscu3h9rt104821")
        self.assertTrue(meta.is_valid)
        self.assertEqual(meta.wmi_code, "LNB")
        self.assertEqual(meta.model_year, 2024)
        self.assertEqual(meta.platform_code, "EV-P1-SEDAN")

    def test_invalid_vin_with_forbidden_letters_or_wrong_length_flagged(self) -> None:
        """VIN containing forbidden letters I/O/Q or short length sets is_valid=False without crashing."""
        bad_letter = self.parser.parse_vin("LNBSCU3I9RT104821")
        short_vin = self.parser.parse_vin("LNB12345")
        self.assertFalse(bad_letter.is_valid)
        self.assertFalse(short_vin.is_valid)
        self.assertIn("INVALID_VIN_FORMAT", short_vin.validation_note)

    def test_trap14_duplicate_business_key_conflict_attributed_and_exported(self) -> None:
        """TRAP-14: Duplicate (claim_id, oem_part_no, panel_side) keeps higher-ranked inspector with reason and exports conflict table."""
        raw_claim = {
            "claim_id": "CLM-T14-01",
            "vin": "LNBSCU3H9RT104821",
            "damage_lines": [
                {
                    "line_id": "LN-1",
                    "oem_part_no": "EVB-1010-FB-01",
                    "part_text": "前杠皮",
                    "panel_side": "FRONT_CENTER",
                    "paint_code": "PEARL_WHITE",
                    "damage_level": "REPAIR_PAINT",
                    "qty": 1,
                    "inspector_rank": 1,
                    "updated_utc": "2026-12-02T01:00:00Z",
                },
                {
                    "line_id": "LN-2",
                    "oem_part_no": "EVB-1010-FB-01",
                    "part_text": "前保险杠蒙皮总成",
                    "panel_side": "FRONT_CENTER",
                    "paint_code": "PEARL_WHITE",
                    "damage_level": "REPLACE",
                    "qty": 1,
                    "inspector_rank": 3,
                    "updated_utc": "2026-12-02T01:05:00Z",
                },
            ],
        }
        bundle = self.parser.parse_claim(raw_claim)
        self.assertEqual(len(bundle.valid_lines), 1)
        self.assertEqual(bundle.valid_lines[0].line_id, "LN-2")
        self.assertEqual(bundle.valid_lines[0].damage_level, DamageSeverity.REPLACE)
        self.assertEqual(len(bundle.conflicts), 1)
        self.assertIn("higher_inspector_rank:3>1", bundle.conflicts[0].winning_reason)
        self.assertIn("damage_level", bundle.conflicts[0].diff_fields)

        with tempfile.TemporaryDirectory() as tmp_dir:
            exported = export_conflict_table(bundle, Path(tmp_dir) / "conflicts.json")
            doc = json.loads(exported.read_text(encoding="utf-8"))
            self.assertEqual(doc["conflict_count"], 1)
            self.assertEqual(doc["conflicts"][0]["retained_line_id"], "LN-2")

    def test_trap14_tie_breakers_use_updated_utc_then_severity(self) -> None:
        """TRAP-14: Equal inspector rank falls back to newer updated_utc, then higher severity."""
        raw_claim = {
            "claim_id": "CLM-T14-02",
            "vin": "LNBSCU3H9RT104821",
            "damage_lines": [
                {
                    "line_id": "LN-EARLY",
                    "oem_part_no": "EVB-1012-HL-L1",
                    "part_text": "左大灯",
                    "panel_side": "FRONT_LEFT",
                    "damage_level": "REPAIR_POLISH",
                    "qty": 1,
                    "inspector_rank": 2,
                    "updated_utc": "2026-12-02T01:00:00Z",
                },
                {
                    "line_id": "LN-LATE",
                    "oem_part_no": "EVB-1012-HL-L1",
                    "part_text": "左前矩阵LED大灯",
                    "panel_side": "FRONT_LEFT",
                    "damage_level": "REPLACE",
                    "qty": 1,
                    "inspector_rank": 2,
                    "updated_utc": "2026-12-02T02:00:00Z",
                },
            ],
        }
        bundle = self.parser.parse_claim(raw_claim)
        self.assertEqual(bundle.valid_lines[0].line_id, "LN-LATE")
        self.assertIn("newer_updated_utc", bundle.conflicts[0].winning_reason)

    def test_quarantine_isolates_negative_qty_and_blank_descriptor(self) -> None:
        """Dirty lines with negative qty or empty descriptor are quarantined while valid lines proceed."""
        raw_claim = {
            "claim_id": "CLM-DIRTY-01",
            "vin": "LNBSCU3H9RT104821",
            "damage_lines": [
                {"line_id": "LN-OK", "oem_part_no": "EVB-1020-FN-L1", "part_text": "左翼子板", "qty": 1},
                {"line_id": "LN-NEG", "oem_part_no": "EVB-1022-HD-01", "part_text": "前盖", "qty": -1},
                {"line_id": "LN-EMPTY", "oem_part_no": "  ", "part_text": "  ", "qty": 1},
            ],
        }
        bundle = self.parser.parse_claim(raw_claim)
        self.assertEqual(len(bundle.valid_lines), 1)
        self.assertEqual(len(bundle.quarantined), 2)
        reason_codes = {item.reason_code for item in bundle.quarantined}
        self.assertEqual(reason_codes, {"INVALID_QUANTITY", "EMPTY_PART_DESCRIPTOR"})

    def test_fullwidth_nfkc_normalization_and_cjk_tokenization(self) -> None:
        """Fullwidth OEM code and Chinese part description normalize into clean query tokens."""
        raw_claim = {
            "claim_id": "CLM-NFKC-01",
            "vin": "LNBSCU3H9RT104821",
            "damage_lines": [
                {
                    "line_id": "LN-01",
                    "oem_part_no": "ｅｖｂ－１０１５－ｒｂ－０１",
                    "part_text": "前毫米波雷达安装支架",
                    "panel_side": "FRONT_CENTER",
                    "qty": 1,
                }
            ],
        }
        bundle = self.parser.parse_claim(raw_claim)
        line = bundle.valid_lines[0]
        self.assertEqual(line.oem_part_no, "EVB-1015-RB-01")
        self.assertIn("evb-1015-rb-01", line.query_tokens)
        self.assertIn("雷达", line.query_tokens)


if __name__ == "__main__":
    unittest.main()
