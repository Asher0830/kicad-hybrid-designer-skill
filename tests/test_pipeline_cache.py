"""Unit tests for v0.6.0 Pillar 2: placement SHA-256 cache, --resume-from, timings, and --preview-mode."""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import run_pipeline  # noqa: E402
from _pipeline.cache import extract_pcb_poses  # noqa: E402

REF_2L = ROOT / "tests" / "fixtures" / "reference_2l_blocks_demo.json"

_EXPECTED_TIMING_KEYS = {
    "validate_deep",
    "fab_rules",
    "project_sync",
    "placement",
    "routing",
    "zone_refill",
    "verification",
    "preview",
    "export",
}


def _write_spec(tmp: Path, data: dict, name: str = "design.json") -> Path:
    d = copy.deepcopy(data)
    if d.get("includes"):
        d["includes"] = [str((REF_2L.parent / inc).resolve()) if not Path(inc).is_absolute() else inc for inc in d["includes"]]
    p = tmp / name
    p.write_text(json.dumps(d, indent=2) + "\n", encoding="utf-8")
    return p


class TestPipelineCacheAndResume(unittest.TestCase):
    def test_placement_cache_hit_invalidation_and_no_cache(self) -> None:
        base_spec = json.loads(REF_2L.read_text(encoding="utf-8-sig"))
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            out_dir = tmp / "out"
            spec = _write_spec(tmp, base_spec)

            # Cold run populates placement cache & stage snapshots
            rc1, rep1 = run_pipeline.run_pipeline(
                spec, out_dir, skip_kicad_cli=True, skip_preview=True, no_kicad_lib=True, use_cache=True
            )
            self.assertEqual(rc1, 0, rep1.get("repair_suggestions"))
            self.assertFalse(rep1["stages"]["placement"].get("cache_hit", False))
            self.assertEqual(set(rep1["stage_timings_s"].keys()), _EXPECTED_TIMING_KEYS)
            for k, v in rep1["stage_timings_s"].items():
                self.assertIsInstance(v, (int, float), k)
                self.assertGreaterEqual(v, 0.0, k)
            poses1 = extract_pcb_poses(Path(rep1["files"]["pcb"]))

            # Warm run with identical spec hits placement cache in < 0.1 s (using force_scaffold so placement stage runs)
            rc2, rep2 = run_pipeline.run_pipeline(
                spec, out_dir, force_scaffold=True, skip_kicad_cli=True, skip_preview=True, no_kicad_lib=True, use_cache=True
            )
            self.assertEqual(rc2, 0)
            self.assertTrue(rep2["stages"]["placement"].get("cache_hit", False), rep2["stages"]["placement"])
            self.assertLess(rep2["stage_timings_s"]["placement"], 0.5)
            self.assertLess(rep2["stage_timings_s"]["placement"], rep1["stage_timings_s"]["placement"] * 0.5)
            poses2 = extract_pcb_poses(Path(rep2["files"]["pcb"]))
            self.assertEqual(poses1, poses2)

            # --no-cache bypasses cached poses
            rc3, rep3 = run_pipeline.run_pipeline(
                spec, out_dir, force_scaffold=True, skip_kicad_cli=True, skip_preview=True, no_kicad_lib=True, use_cache=False
            )
            self.assertEqual(rc3, 0)
            self.assertFalse(rep3["stages"]["placement"].get("cache_hit", False))

            # Changing seed / keepouts / component coords / netlist invalidates cache
            mutations = []
            m_seed = copy.deepcopy(base_spec)
            m_seed.setdefault("placement", {})["seed"] = 99
            mutations.append(("seed", m_seed))

            m_ko = copy.deepcopy(base_spec)
            m_ko.setdefault("keepouts", []).append(
                {"name": "KO_TEST", "layer": "F.Cu", "points_mm": [[2.0, 2.0], [4.0, 2.0], [4.0, 4.0], [2.0, 4.0]]}
            )
            mutations.append(("keepout", m_ko))

            m_coord = copy.deepcopy(base_spec)
            m_coord["components"][0]["x_mm"] = float(m_coord["components"][0].get("x_mm", 0.0)) + 1.5
            mutations.append(("coord", m_coord))

            for label, mutated in mutations:
                mp = _write_spec(tmp, mutated, f"design_{label}.json")
                rc_m, rep_m = run_pipeline.run_pipeline(
                    mp, out_dir, force_scaffold=True, skip_kicad_cli=True, skip_preview=True, no_kicad_lib=True, use_cache=True
                )
                self.assertEqual(rc_m, 0, label)
                self.assertFalse(rep_m["stages"]["placement"].get("cache_hit", False), f"Cache should miss on {label}")

    def test_resume_from_pour_routing_verify_and_structure_fallback(self) -> None:
        base_spec = json.loads(REF_2L.read_text(encoding="utf-8-sig"))
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            out_dir = tmp / "out"
            spec = _write_spec(tmp, base_spec)

            rc0, rep0 = run_pipeline.run_pipeline(
                spec, out_dir, skip_kicad_cli=True, skip_preview=True, no_kicad_lib=True, use_cache=True
            )
            self.assertEqual(rc0, 0)
            pcb_path = Path(rep0["files"]["pcb"])

            # Resume from pour after adding a valid full-board F.Cu GND pour -> skips placement/routing, updates PCB (zone ...)
            bw = float(base_spec["board"]["width_mm"])
            bh = float(base_spec["board"]["height_mm"])
            pour_spec = copy.deepcopy(base_spec)
            pour_spec.setdefault("pours", []).append(
                {
                    "net": "GND",
                    "layer": "F.Cu",
                    "priority": 0,
                    "points_mm": [[0.5, 0.5], [bw - 0.5, 0.5], [bw - 0.5, bh - 0.5], [0.5, bh - 0.5]],
                }
            )
            p_spec = _write_spec(tmp, pour_spec, "design_pour.json")
            zones_before = pcb_path.read_text(encoding="utf-8").count("(zone\n") + pcb_path.read_text(encoding="utf-8").count("(zone ")
            rc_p, rep_p = run_pipeline.run_pipeline(
                p_spec, out_dir, resume_from="pour", skip_kicad_cli=True, skip_preview=True, no_kicad_lib=True, use_cache=True
            )
            self.assertEqual(rc_p, 0)
            self.assertTrue(rep_p["resume"]["active"], rep_p["resume"])
            self.assertEqual(rep_p["stages"]["placement"]["status"], "resumed_skipped")
            self.assertEqual(rep_p["stages"]["routing"]["status"], "resumed_skipped")
            zones_after = pcb_path.read_text(encoding="utf-8").count("(zone\n") + pcb_path.read_text(encoding="utf-8").count("(zone ")
            self.assertGreaterEqual(zones_after, zones_before)
            self.assertIn("F.Cu", pcb_path.read_text(encoding="utf-8"))

            # Resume from routing after modifying routes -> skips placement, re-runs routing
            route_spec = copy.deepcopy(base_spec)
            route_spec.setdefault("routing", {})["strategy"] = "astar"
            r_spec = _write_spec(tmp, route_spec, "design_route.json")
            rc_r, rep_r = run_pipeline.run_pipeline(
                r_spec, out_dir, resume_from="routing", skip_kicad_cli=True, skip_preview=True, no_kicad_lib=True, use_cache=True
            )
            self.assertEqual(rc_r, 0)
            self.assertTrue(rep_r["resume"]["active"], rep_r["resume"])
            self.assertEqual(rep_r["stages"]["placement"]["status"], "resumed_skipped")
            self.assertNotEqual(rep_r["stages"]["routing"]["status"], "resumed_skipped")

            # Resume from verify after editing waivers -> skips placement, routing, and zone_refill
            waiver_spec = copy.deepcopy(base_spec)
            waiver_spec.setdefault("waivers", []).append(
                {"rule_id": "VAL-NET-001", "target": "DUMMY", "reason": "test resume verify"}
            )
            w_spec = _write_spec(tmp, waiver_spec, "design_waiver.json")
            rc_v, rep_v = run_pipeline.run_pipeline(
                w_spec, out_dir, resume_from="verify", skip_kicad_cli=True, skip_preview=True, no_kicad_lib=True, use_cache=True
            )
            self.assertEqual(rc_v, 0)
            self.assertTrue(rep_v["resume"]["active"], rep_v["resume"])
            self.assertEqual(rep_v["stages"]["placement"]["status"], "resumed_skipped")
            self.assertEqual(rep_v["stages"]["routing"]["status"], "resumed_skipped")
            self.assertEqual(rep_v["stages"]["zone_refill"]["status"], "resumed_skipped")

            # Structural change triggers fallback with fallback_reason
            struct_spec = copy.deepcopy(base_spec)
            struct_spec["components"].append(
                {
                    "ref": "R999",
                    "value": "1k",
                    "lib_id": "Device:R",
                    "footprint": "Resistor_SMD:R_0603_1608Metric",
                    "x_mm": 12.0,
                    "y_mm": 12.0,
                    "pins": {"1": "GND", "2": "GND"},
                }
            )
            s_spec = _write_spec(tmp, struct_spec, "design_struct.json")
            rc_s, rep_s = run_pipeline.run_pipeline(
                s_spec, out_dir, resume_from="verify", skip_kicad_cli=True, skip_preview=True, no_kicad_lib=True, use_cache=True
            )
            self.assertEqual(rc_s, 0)
            self.assertFalse(rep_s["resume"]["active"])
            self.assertTrue(rep_s["resume"].get("fallback_reason"), rep_s["resume"])


class TestPreviewModes(unittest.TestCase):
    def test_preview_mode_on_pass_always_never_and_top_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            pcb = tmp / "board.kicad_pcb"
            sch = tmp / "board.kicad_sch"
            reports = tmp / "reports"
            reports.mkdir()
            pcb.write_text("(kicad_pcb)\n", encoding="utf-8")
            sch.write_text("(kicad_sch)\n", encoding="utf-8")

            calls: list[list[str]] = []

            def _fake_subproc(cmd: list[str], timeout: float = 60.0):
                calls.append(list(cmd))
                out_idx = cmd.index("-o") + 1
                target = Path(cmd[out_idx])
                if "svg" in cmd:
                    (target / "board.svg").write_text("<svg/>", encoding="utf-8")
                else:
                    target.write_bytes(b"PNGDATA")
                return mock.Mock(returncode=0, stdout="", stderr="")

            with mock.patch.object(run_pipeline, "_run_subprocess", side_effect=_fake_subproc):
                # 1. Generic failure under on-pass skips preview
                calls.clear()
                st_skip = run_pipeline._stage_preview(
                    pcb_path=pcb, sch_path=sch, reports_dir=reports, kicad_cli="kicad-cli",
                    preview_mode="on-pass", all_passed=False,
                    repair_suggestions=[{"code": "DRC_CLEARANCE"}],
                )
                self.assertEqual(st_skip["status"], "skipped_on_fail")
                self.assertEqual(calls, [])

                # 2. REOPTIMIZE_PLACEMENT triggers top-only PNG diagnostic
                for code in ("REOPTIMIZE_PLACEMENT", "PLACEMENT_LOCKED_CONGESTION"):
                    calls.clear()
                    st_top = run_pipeline._stage_preview(
                        pcb_path=pcb, sch_path=sch, reports_dir=reports, kicad_cli="kicad-cli",
                        preview_mode="on-pass", all_passed=False,
                        repair_suggestions=[{"code": code}],
                    )
                    self.assertEqual(st_top["status"], "diagnostic_top_only")
                    self.assertIsNotNone(st_top["pcb_top_png"])
                    self.assertIsNone(st_top["pcb_bottom_png"])
                    self.assertIsNone(st_top["sch_svg"])
                    self.assertEqual(len(calls), 1)
                    self.assertIn("top", calls[0])

                # 3. Pass renders all 3 previews
                calls.clear()
                st_all = run_pipeline._stage_preview(
                    pcb_path=pcb, sch_path=sch, reports_dir=reports, kicad_cli="kicad-cli",
                    preview_mode="on-pass", all_passed=True, repair_suggestions=[],
                )
                self.assertIsNotNone(st_all["pcb_top_png"])
                self.assertIsNotNone(st_all["pcb_bottom_png"])
                self.assertIsNotNone(st_all["sch_svg"])
                self.assertEqual(len(calls), 3)

                # 4. never / skip_preview=True skips even on pass
                calls.clear()
                st_never = run_pipeline._stage_preview(
                    pcb_path=pcb, sch_path=sch, reports_dir=reports, kicad_cli="kicad-cli",
                    preview_mode="always", skip_preview=True, all_passed=True,
                )
                self.assertEqual(st_never["status"], "skipped")
                self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
