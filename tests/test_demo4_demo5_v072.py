"""Check that the frontier is reported before a routing attempt."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from demo.run_acceptance import DEMO4_BYTE_NETS, demo4_acceptance_issues
from scripts.run_pipeline import run_pipeline


class TestDemo4Acceptance(unittest.TestCase):
    def test_acceptance_checks_actual_measurements_and_fab_audits(self):
        with TemporaryDirectory() as tmp:
            svg = Path(tmp) / "orientation.svg"
            svg.write_text("<svg/>", encoding="utf8")
            si = {
                "summary": {"split_plane_crossings": 0, "power_copper_necking": 3},
                "length_groups": {"groups": [{
                    "name": "DDR3L_BYTE0", "within_limit": True, "skew_mm": 0.25,
                    "lengths_mm": {net: 50 for net in DEMO4_BYTE_NETS},
                }]},
            }
            pack = {
                "bom_audit": {"summary": {"error_count": 0, "warning_count": 0}},
                "cpl_audit": {"findings": []},
                "cpl_orientation_svg": str(svg),
            }
            self.assertEqual(demo4_acceptance_issues(si, pack), [])
            si["summary"] = {"split_plane_crossings": 1, "power_copper_necking": 4}
            si["length_groups"]["groups"][0]["skew_mm"] = 0.26
            self.assertEqual(len(demo4_acceptance_issues(si, pack)), 3)
            self.assertEqual(len(demo4_acceptance_issues({}, {})), 5)


class TestFrontier(unittest.TestCase):
    def test_demo5_emits_capability_limits(self):
        spec = Path(__file__).resolve().parents[1] / "demo/demo5_fpga_sfp_frontier/design.json"
        with TemporaryDirectory() as tmp:
            rc, report = run_pipeline(spec, Path(tmp), skip_kicad_cli=True)
            self.assertEqual(rc, 1)
            self.assertEqual(report["stages"]["routing"]["status"], "skipped")
            self.assertEqual({i["code"] for i in report["repair_suggestions"]},
                             {"LIMIT-BGA", "LIMIT-DDR", "LIMIT-VTT"})
            self.assertTrue(Path(report["files"]["frontier_preflight"]).is_file())
