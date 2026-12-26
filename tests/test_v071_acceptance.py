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
        try:
            from tests.test_si002_ac_coupling import _make_fp, _seg
        except ModuleNotFoundError:
            from test_si002_ac_coupling import _make_fp, _seg

        footprints = [
            _make_fp("U1", "TX", [("1", 0, 0, "TX_P"), ("2", 0, 2, "TX_N")]),
            _make_fp("C1", "100nF", [("1", 10, 0, "TX_P"), ("2", 11, 0, "TX_AC_P")]),
            _make_fp("C2", "100nF", [("1", 10, 2, "TX_N"), ("2", 11, 2, "TX_AC_N")]),
            _make_fp("J1", "RX", [("1", 21, 0, "TX_AC_P"), ("2", 24.2, 2, "TX_AC_N")]),
        ]
        segs = [
            _seg("TX_P", 0, 0, 3, 0), _seg("TX_P", 3, 0, 7, 0, "B.Cu"),
            _seg("TX_P", 7, 0, 10, 0), _seg("TX_N", 0, 2, 10, 2),
            _seg("TX_AC_P", 11, 0, 21, 0), _seg("TX_AC_N", 11, 2, 24.2, 2),
        ]
        vias = [dict(net="TX_P", at=(x, 0), layers=["F.Cu", "B.Cu"]) for x in (3, 7)]
        metrics, issues = audit_si_emc.analyze_diff_pair_skews(segs, vias=vias, footprints=footprints)
        self.assertEqual(issues[0]["skew_mm"], 0)
        self.assertEqual(issues[0]["via_diff"], 2)
        self.assertFalse(metrics[0]["within_limit"])

    def test_skip_cli_does_not_probe_kicad(self):
        spec = Path(__file__).parent / "fixtures/t4_02_usb_spi_mcu.json"
        with tempfile.TemporaryDirectory() as tmp, patch.object(_kicad_env, "detect_kicad_version", return_value=None) as probe:
            run_pipeline.run_pipeline(spec, Path(tmp), skip_kicad_cli=True, no_kicad_lib=True,
                                      skip_placement=True, routing_strategy="skip")
            probe.assert_not_called()
            _kicad_env.kicad_format_profile()
            probe.assert_called_once()
