"""Focused regressions for v0.7.2 repair summaries and cache boundaries."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from scripts._pipeline.actionable_fixes import format_actionable_fixes
from scripts._pipeline.cache import compute_pipeline_hashes, generated_project_fingerprints, same_generated_project, save_stage_snapshot


class TestSpeedAndFixes(unittest.TestCase):
    def test_summary_bounds_and_aggregation(self):
        repeated = {"code": "PI-001", "target": "+5V", "priority": "high", "suggested_action": "Widen trace"}
        others = [{"code": "CPL-001", "target": f"U{i}", "priority": "medium"} for i in range(45)]
        lines = format_actionable_fixes({"repair_suggestions": [*others, repeated, repeated]}).splitlines()
        self.assertEqual(len(lines), 30)
        self.assertIn("+5V x2", lines[0])
        self.assertIn("more groups", lines[-1])

    def test_only_route_cache_depends_on_length_groups(self):
        original = compute_pipeline_hashes({}, fab_mode="jlcpcb-2l")
        updated = compute_pipeline_hashes({"length_groups": [{"members": ["DQ0"]}]}, fab_mode="jlcpcb-2l")
        self.assertEqual(original["placement_sha256"], updated["placement_sha256"])
        self.assertNotEqual(original["routing_sha256"], updated["routing_sha256"])

    def test_changed_board_disables_automatic_snapshot_restore(self):
        with TemporaryDirectory() as dir_name:
            root = Path(dir_name)
            pcb = root / "board.kicad_pcb"
            pcb.write_text("original", encoding="utf8")
            cache = root / ".cache"
            extra = {"generated_project": generated_project_fingerprints((pcb,))}
            save_stage_snapshot(cache, "pour", pcb, {}, extra=extra)
            self.assertTrue(same_generated_project(cache, (pcb,)))
            pcb.write_text("external edit", encoding="utf8")
            self.assertFalse(same_generated_project(cache, (pcb,)))
