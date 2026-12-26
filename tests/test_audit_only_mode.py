"""The PCB-only entry point must preserve the source board."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from scripts._pipeline.audit_only import run_audit_only


class TestAuditOnly(unittest.TestCase):
    def test_offline_audit_reports_scope_and_preserves_board(self):
        pcb = Path(__file__).parent / "fixtures/golden_clean_hs_4l.kicad_pcb"
        original = pcb.read_bytes()
        with TemporaryDirectory() as tmp:
            report = run_audit_only(pcb, out_dir=tmp, skip_kicad_cli=True)
            bundle = json.loads(Path(report["files"]["review_bundle"]).read_text(encoding="utf8"))
            self.assertEqual(report["mode"], "audit_only")
            self.assertEqual(bundle["mode"], "audit_only")
            self.assertTrue(Path(report["files"]["actionable_fixes"]).is_file())
            self.assertEqual(pcb.read_bytes(), original)
