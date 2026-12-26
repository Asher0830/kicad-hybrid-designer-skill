#!/usr/bin/env python3
"""Unit tests for v0.7.1 7.1C (SI-002 cross-series AC coupling capacitor merging)."""

from __future__ import annotations

import ast
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from scripts import audit_si_emc  # noqa: E402


def _make_fp(ref: str, value: str, pads: list[tuple[str, float, float, str]]) -> dict:
    return {
        "ref": ref,
        "at": (0.0, 0.0),
        "rot": 0.0,
        "layer": "F.Cu",
        "value": value,
        "dnp": False,
        "nets": sorted({p[3] for p in pads if p[3]}),
        "pads": [
            {"num": num, "at": (x, y), "net": net, "type": "smd", "size": (0.5, 0.5), "layers": ["F.Cu"], "drill": 0.0}
            for num, x, y, net in pads
        ],
    }


def _seg(net: str, x1: float, y1: float, x2: float, y2: float, layer: str = "F.Cu") -> dict:
    return {"net": net, "layer": layer, "start": (x1, y1), "end": (x2, y2), "width": 0.15}


class TestSi002AcCoupling(unittest.TestCase):
    def test_ac_coupled_opposite_segment_skews_cancel_out(self) -> None:
        # P: 10 + 12 = 22 mm; N: 12 + 10 = 22 mm -> merged skew = 0.0 mm
        fps = [
            _make_fp("U1", "TX", [("1", 0.0, 0.0, "PCIE_TX_P"), ("2", 0.0, 2.0, "PCIE_TX_N")]),
            _make_fp("C10", "100nF", [("1", 10.0, 0.0, "PCIE_TX_P"), ("2", 11.0, 0.0, "PCIE_TX_AC_P")]),
            _make_fp("C11", "100nF", [("1", 12.0, 2.0, "PCIE_TX_N"), ("2", 13.0, 2.0, "PCIE_TX_AC_N")]),
            _make_fp("J1", "CONN", [("1", 23.0, 0.0, "PCIE_TX_AC_P"), ("2", 23.0, 2.0, "PCIE_TX_AC_N")]),
        ]
        segs = [
            _seg("PCIE_TX_P", 0.0, 0.0, 10.0, 0.0),
            _seg("PCIE_TX_AC_P", 11.0, 0.0, 23.0, 0.0),
            _seg("PCIE_TX_N", 0.0, 2.0, 12.0, 2.0),
            _seg("PCIE_TX_AC_N", 13.0, 2.0, 23.0, 2.0),
        ]
        vias = [
            {"at": (5.0, 0.0), "net": "PCIE_TX_P", "layers": ["F.Cu", "B.Cu"], "size": 0.45, "drill": 0.2},
            {"at": (18.0, 2.0), "net": "PCIE_TX_AC_N", "layers": ["F.Cu", "B.Cu"], "size": 0.45, "drill": 0.2},
        ]
        metrics, warns = audit_si_emc.analyze_diff_pair_skews(
            segs, max_skew_mm=0.5, vias=vias, footprints=fps, copper_layers=["F.Cu", "B.Cu"]
        )
        self.assertEqual(len(metrics), 1)
        self.assertEqual(warns, [])
        m = metrics[0]
        self.assertEqual(m["pair"], "PCIE_TX")
        self.assertEqual(m["p_nets"], ["PCIE_TX_P", "PCIE_TX_AC_P"])
        self.assertEqual(m["n_nets"], ["PCIE_TX_N", "PCIE_TX_AC_N"])
        self.assertAlmostEqual(m["len_p_mm"], 22.0, places=2)
        self.assertAlmostEqual(m["len_n_mm"], 22.0, places=2)
        self.assertEqual(m["vias_p"], 1)
        self.assertEqual(m["vias_n"], 1)
        self.assertEqual(m["via_diff"], 0)
        self.assertEqual({e["ref"] for e in m["series_elements"]}, {"C10", "C11"})
        self.assertIn("PCIE_TX_AC_P", m["segments_by_net"])

    def test_ac_coupled_total_mismatch_reports_single_merged_error(self) -> None:
        fps = [
            _make_fp("U1", "TX", [("1", 0.0, 0.0, "SAT_P"), ("2", 0.0, 2.0, "SAT_N")]),
            _make_fp("C1", "10nF", [("1", 10.0, 0.0, "SAT_P"), ("2", 11.0, 0.0, "SAT_AC_P")]),
            _make_fp("C2", "10nF", [("1", 10.0, 2.0, "SAT_N"), ("2", 11.0, 2.0, "SAT_AC_N")]),
            _make_fp("J1", "CONN", [("1", 21.0, 0.0, "SAT_AC_P"), ("2", 24.0, 2.0, "SAT_AC_N")]),
        ]
        segs = [
            _seg("SAT_P", 0.0, 0.0, 10.0, 0.0),
            _seg("SAT_AC_P", 11.0, 0.0, 21.0, 0.0),
            _seg("SAT_N", 0.0, 2.0, 10.0, 2.0),
            _seg("SAT_AC_N", 11.0, 2.0, 24.0, 2.0),
        ]
        metrics, warns = audit_si_emc.analyze_diff_pair_skews(segs, max_skew_mm=0.5, footprints=fps)
        self.assertEqual(len(metrics), 1)
        self.assertEqual(len(warns), 1)
        self.assertEqual(warns[0]["pair"], "SAT")
        self.assertAlmostEqual(warns[0]["skew_mm"], 3.0, places=2)

    def test_zero_ohm_merged_while_shunt_termination_and_power_excluded(self) -> None:
        fps = [
            _make_fp("U1", "TX", [("1", 0.0, 0.0, "USB_D_P"), ("2", 0.0, 2.0, "USB_D_N")]),
            # Valid 0R series jumper
            _make_fp("R1", "0R", [("1", 5.0, 0.0, "USB_D_P"), ("2", 6.0, 0.0, "USB_D_P_OUT")]),
            _make_fp("R2", "0.0", [("1", 5.0, 2.0, "USB_D_N"), ("2", 6.0, 2.0, "USB_D_N_OUT")]),
            # Shunt 100R termination across P/N (must be excluded)
            _make_fp("R3", "100R", [("1", 10.0, 0.0, "USB_D_P_OUT"), ("2", 10.0, 2.0, "USB_D_N_OUT")]),
            # Shunt 0R to GND & C to +3V3 (must be excluded)
            _make_fp("R4", "0R", [("1", 11.0, 0.0, "USB_D_P_OUT"), ("2", 11.0, 1.0, "GND")]),
            _make_fp("C9", "10pF", [("1", 11.0, 2.0, "USB_D_N_OUT"), ("2", 11.0, 3.0, "+3V3")]),
            _make_fp("J1", "USB", [("1", 15.0, 0.0, "USB_D_P_OUT"), ("2", 15.0, 2.0, "USB_D_N_OUT")]),
        ]
        segs = [
            _seg("USB_D_P", 0.0, 0.0, 5.0, 0.0),
            _seg("USB_D_P_OUT", 6.0, 0.0, 15.0, 0.0),
            _seg("USB_D_N", 0.0, 2.0, 5.0, 2.0),
            _seg("USB_D_N_OUT", 6.0, 2.0, 15.0, 2.0),
        ]
        metrics, warns = audit_si_emc.analyze_diff_pair_skews(segs, max_skew_mm=0.5, footprints=fps)
        self.assertEqual(warns, [])
        self.assertEqual(len(metrics), 1)
        self.assertEqual(metrics[0]["p_nets"], ["USB_D_P", "USB_D_P_OUT"])
        self.assertEqual(metrics[0]["n_nets"], ["USB_D_N", "USB_D_N_OUT"])
        self.assertEqual({e["ref"] for e in metrics[0]["series_elements"]}, {"R1", "R2"})

    def test_shunt_cap_across_downstream_diff_pair_excluded(self) -> None:
        # Mirrors HackRF One: RXBBI+ -> R20 (0R) -> IA+ --[C101 22pF]--> IA-
        fps = [
            _make_fp("U1", "BB", [("1", 0.0, 0.0, "/baseband/RXBBI+"), ("2", 0.0, 2.0, "/baseband/RXBBI-")]),
            _make_fp("R20", "0R", [("1", 5.0, 0.0, "/baseband/RXBBI+"), ("2", 6.0, 0.0, "/baseband/IA+")]),
            _make_fp("R21", "0R", [("1", 5.0, 2.0, "/baseband/RXBBI-"), ("2", 6.0, 2.0, "/baseband/IA-")]),
            _make_fp("C101", "22pF", [("1", 8.0, 0.0, "/baseband/IA+"), ("2", 8.0, 2.0, "/baseband/IA-")]),
            _make_fp("U2", "ADC", [("1", 12.0, 0.0, "/baseband/IA+"), ("2", 12.0, 2.0, "/baseband/IA-")]),
        ]
        segs = [
            _seg("/baseband/RXBBI+", 0.0, 0.0, 5.0, 0.0),
            _seg("/baseband/IA+", 6.0, 0.0, 12.0, 0.0),
            _seg("/baseband/RXBBI-", 0.0, 2.0, 5.0, 2.0),
            _seg("/baseband/IA-", 6.0, 2.0, 12.0, 2.0),
        ]
        metrics, warns = audit_si_emc.analyze_diff_pair_skews(segs, max_skew_mm=0.5, footprints=fps)
        self.assertEqual(warns, [])
        self.assertEqual(len(metrics), 1)
        self.assertEqual(set(metrics[0]["p_nets"]), {"/baseband/RXBBI+", "/baseband/IA+"})
        self.assertEqual(set(metrics[0]["n_nets"]), {"/baseband/RXBBI-", "/baseband/IA-"})
        self.assertAlmostEqual(metrics[0]["len_p_mm"], 11.0, places=2)
        self.assertAlmostEqual(metrics[0]["len_n_mm"], 11.0, places=2)

    def test_shunt_cap_across_dp_dn_continuation_excluded(self) -> None:
        # Mirrors Bitaxe Gamma: /Fan/TEMP_P -> R23 -> /Fan/TEMP_DP --[C50]--> /Fan/TEMP_DN
        fps = [
            _make_fp("U8", "ASIC", [("1", 0.0, 0.0, "/Fan/TEMP_P"), ("2", 0.0, 2.0, "/Fan/TEMP_N")]),
            _make_fp("R23", "100", [("1", 4.0, 0.0, "/Fan/TEMP_P"), ("2", 5.0, 0.0, "/Fan/TEMP_DP")]),
            _make_fp("R22", "100", [("1", 4.0, 2.0, "/Fan/TEMP_N"), ("2", 5.0, 2.0, "/Fan/TEMP_DN")]),
            _make_fp("C50", "470pF", [("1", 6.0, 0.0, "/Fan/TEMP_DP"), ("2", 6.0, 2.0, "/Fan/TEMP_DN")]),
            _make_fp("U10", "TEMP", [("1", 8.0, 0.0, "/Fan/TEMP_DP"), ("2", 8.0, 2.0, "/Fan/TEMP_DN")]),
        ]
        segs = [
            _seg("/Fan/TEMP_P", 0.0, 0.0, 4.0, 0.0),
            _seg("/Fan/TEMP_DP", 5.0, 0.0, 8.0, 0.0),
            _seg("/Fan/TEMP_N", 0.0, 2.0, 4.0, 2.0),
            _seg("/Fan/TEMP_DN", 5.0, 2.0, 8.0, 2.0),
        ]
        metrics, warns = audit_si_emc.analyze_diff_pair_skews(segs, max_skew_mm=0.5, footprints=fps)
        self.assertEqual(warns, [])
        self.assertEqual(len(metrics), 2)
        by_pair = {m["pair"]: m for m in metrics}
        self.assertEqual(by_pair["/Fan/TEMP"]["p_nets"], ["/Fan/TEMP_P"])
        self.assertEqual(by_pair["/Fan/TEMP"]["n_nets"], ["/Fan/TEMP_N"])
        self.assertEqual(by_pair["/Fan/TEMP_D"]["p_nets"], ["/Fan/TEMP_DP"])
        self.assertEqual(by_pair["/Fan/TEMP_D"]["n_nets"], ["/Fan/TEMP_DN"])
        # 100-ohm R23/R22 are NOT 0-ohm couplers; ensure C50 shunt across TEMP_DP/TEMP_DN is excluded too
        fps_0r = [
            _make_fp("U8", "ASIC", [("1", 0.0, 0.0, "/Fan/TEMP_P"), ("2", 0.0, 2.0, "/Fan/TEMP_N")]),
            _make_fp("R23", "0R", [("1", 4.0, 0.0, "/Fan/TEMP_P"), ("2", 5.0, 0.0, "/Fan/TEMP_DP")]),
            _make_fp("R22", "0R", [("1", 4.0, 2.0, "/Fan/TEMP_N"), ("2", 5.0, 2.0, "/Fan/TEMP_DN")]),
            _make_fp("C50", "470pF", [("1", 6.0, 0.0, "/Fan/TEMP_DP"), ("2", 6.0, 2.0, "/Fan/TEMP_DN")]),
            _make_fp("U10", "TEMP", [("1", 8.0, 0.0, "/Fan/TEMP_DP"), ("2", 8.0, 2.0, "/Fan/TEMP_DN")]),
        ]
        metrics_0r, warns_0r = audit_si_emc.analyze_diff_pair_skews(segs, max_skew_mm=0.5, footprints=fps_0r)
        self.assertEqual(warns_0r, [])
        self.assertEqual(len(metrics_0r), 1)
        self.assertEqual(set(metrics_0r[0]["p_nets"]), {"/Fan/TEMP_P", "/Fan/TEMP_DP"})
        self.assertEqual(set(metrics_0r[0]["n_nets"]), {"/Fan/TEMP_N", "/Fan/TEMP_DN"})

    def test_multi_drop_continuation_excluded_and_json_output(self) -> None:
        fps = [
            _make_fp("U1", "TX", [("1", 0.0, 0.0, "LVDS_P"), ("2", 0.0, 2.0, "LVDS_N")]),
            _make_fp("C1", "100nF", [("1", 5.0, 0.0, "LVDS_P"), ("2", 6.0, 0.0, "LVDS_FAN_P")]),
            # Two active IC pads on continuation -> excluded
            _make_fp("U2", "RX1", [("1", 10.0, 0.0, "LVDS_FAN_P")]),
            _make_fp("U3", "RX2", [("1", 12.0, 0.0, "LVDS_FAN_P")]),
        ]
        segs = [_seg("LVDS_P", 0.0, 0.0, 5.0, 0.0), _seg("LVDS_N", 0.0, 2.0, 5.0, 2.0)]
        metrics, _ = audit_si_emc.analyze_diff_pair_skews(segs, max_skew_mm=0.5, footprints=fps)
        self.assertEqual(metrics[0]["p_nets"], ["LVDS_P"])

        # CLI outputs top-level diff_pair_skews
        with tempfile.TemporaryDirectory() as tmp:
            pcb = Path(tmp) / "ac.kicad_pcb"
            out_json = Path(tmp) / "si.json"
            pcb.write_text(
                """(kicad_pcb (version 20260206) (generator "test")
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
  (net 0 "") (net 1 "TX_P") (net 2 "TX_N")
  (segment (start 0 0) (end 10 0) (width 0.15) (layer "F.Cu") (net 1))
  (segment (start 0 2) (end 10 2) (width 0.15) (layer "F.Cu") (net 2))
)""",
                encoding="utf-8",
            )
            rc = audit_si_emc.main(["--pcb", str(pcb), "--out-json", str(out_json)])
            self.assertEqual(rc, 0)
            rep = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertIn("diff_pair_skews", rep)
            self.assertEqual(len(rep["diff_pair_skews"]), 1)

    def test_new_audit_helpers_max_120_lines(self) -> None:
        tree = ast.parse((SCRIPTS_DIR / "audit_si_emc.py").read_text(encoding="utf-8"))
        names = {
            "_is_zero_ohm_resistor_value",
            "_is_power_or_gnd_net",
            "_build_series_passive_graph",
            "_trace_series_chain",
            "_measure_chain_length_and_vias",
            "analyze_diff_pair_skews",
            "check_diff_skew",
        }
        bad = [
            f"{n.name}={(n.end_lineno or n.lineno) - n.lineno + 1}"
            for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names
            and (n.end_lineno or n.lineno) - n.lineno + 1 > 120
        ]
        self.assertEqual(bad, [], msg=bad)

    def test_zero_ohm_vendor_prefixed_values_and_pcie_merge(self) -> None:
        for val in (
            "0", "0.0", "0R", "0R0", "0ohm", "0 Ω",
            "R_0R_0402", "R_0R_22.4A_0603", "0R_0402", "0R 0402", "RES-0R0-0402",
        ):
            self.assertTrue(audit_si_emc._is_zero_ohm_resistor_value(val), msg=val)
        for val in (
            "R_470R_0402", "R_200R_0402", "R_4x100R_0402_array",
            "0.1R", "0.05R", "1.0R", "10.0R", "0R1", "0R05", "0402", "100ohm",
        ):
            self.assertFalse(audit_si_emc._is_zero_ohm_resistor_value(val), msg=val)

        fps = [
            _make_fp("U1", "CM4", [("1", 0.0, 0.0, "NVMe.TX1_P"), ("2", 0.0, 2.0, "NVMe.TX1_N")]),
            _make_fp("R216", "R_0R_0402", [("1", 10.0, 0.0, "NVMe.TX1_P"), ("2", 11.0, 0.0, "T1_P")]),
            _make_fp("R217", "R_0R_0402", [("1", 10.0, 2.0, "NVMe.TX1_N"), ("2", 11.0, 2.0, "T1_N")]),
            _make_fp("J2", "M2", [("1", 21.0, 0.0, "T1_P"), ("2", 21.0, 2.0, "T1_N")]),
        ]
        segs = [
            _seg("NVMe.TX1_P", 0.0, 0.0, 10.0, 0.0),
            _seg("T1_P", 11.0, 0.0, 21.0, 0.0),
            _seg("NVMe.TX1_N", 0.0, 2.0, 10.0, 2.0),
            _seg("T1_N", 11.0, 2.0, 21.0, 2.0),
        ]
        metrics, warns = audit_si_emc.analyze_diff_pair_skews(segs, max_skew_mm=0.5, footprints=fps)
        self.assertEqual(warns, [])
        self.assertEqual(len(metrics), 1)
        self.assertEqual(metrics[0]["p_nets"], ["NVMe.TX1_P", "T1_P"])
        self.assertEqual(metrics[0]["n_nets"], ["NVMe.TX1_N", "T1_N"])
        self.assertEqual({e["ref"] for e in metrics[0]["series_elements"]}, {"R216", "R217"})


if __name__ == "__main__":
    unittest.main()
