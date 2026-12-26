"""Regressions for offline use, manufacturing and differential path checks."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from scripts import _kicad_env, audit_si_emc, run_pipeline
from scripts._pipeline.bom_audit import audit_bom


class TestAcceptance(unittest.TestCase):
    def test_http_not_found_and_service_failures(self):
        for code, kind in [(404, "not_found"), (429, "online_check_skipped"), (503, "online_check_skipped")]:
            with self.subTest(code=code), tempfile.TemporaryDirectory() as tmp:
                def error(req, timeout):
                    raise HTTPError(req.full_url, code, "failure", {}, None)
                parts = [{"ref": "U1", "lcsc": "C123", "footprint": "Package_SO:SOIC-8"}]
                rep = audit_bom({"components": parts}, None, check_online=True,
                                cache_path=Path(tmp) / "cache.json", opener=error)
                self.assertEqual(rep["findings"][0]["kind"], kind)
                self.assertEqual(rep["summary"]["error_count"], int(code == 404))

    def test_equal_length_with_asymmetric_vias(self):
        segs = [dict(net="TX_P", start=(0, 0), end=(10, 0), layer="F.Cu", width=0.2),
                dict(net="TX_N", start=(0, 1), end=(11.6, 1), layer="F.Cu", width=0.2)]
        vias = [dict(net="TX_P", at=(10, 0), layers=["F.Cu", "B.Cu"])]
        metrics, issues = audit_si_emc.analyze_diff_pair_skews(segs, vias=vias)
        self.assertEqual(issues[0]["skew_mm"], 0)
        self.assertEqual(issues[0]["via_diff"], 1)
        self.assertFalse(metrics[0]["within_limit"])

    def test_skip_cli_does_not_probe_kicad(self):
        spec = Path(__file__).parent / "fixtures/t4_02_usb_spi_mcu.json"
        with tempfile.TemporaryDirectory() as tmp, patch.object(_kicad_env, "detect_kicad_version", return_value=None) as probe:
            run_pipeline.run_pipeline(spec, Path(tmp), skip_kicad_cli=True, no_kicad_lib=True,
                                      skip_placement=True, routing_strategy="skip")
            probe.assert_not_called()
            _kicad_env.kicad_format_profile()
            probe.assert_called_once()
