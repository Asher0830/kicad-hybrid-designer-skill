"""Power-island widening may grow copper on free cells only."""
import unittest
from unittest.mock import patch

from scripts._routing.auto_island import _expand_narrow_cells
from scripts._routing.astar import BoardRouter
from scripts._routing.common import RoutingRules
from scripts._sexp import parse_sexp


class TestIslandWidth(unittest.TestCase):
    def test_corridor_widens_without_touching_claimed_cells(self):
        nx, ny, step = 8, 8, 0.5
        mask = bytearray(nx * ny)
        blocked = bytearray(nx * ny)
        claimed = bytearray(nx * ny)
        for x in range(2, 6):
            mask[x * ny + 3] = 1
            claimed[x * ny + 2] = 1
        blocked[3 * ny + 4] = 1
        _expand_narrow_cells(mask, (0.0, 0.0, nx, ny, step), (blocked, claimed), 0.75, [], 0.18)
        self.assertEqual(sum(mask[2 * ny + 2:2 * ny + 5]), 2)
        self.assertFalse(mask[3 * ny + 4])
        self.assertFalse(any(value and claimed[i] for i, value in enumerate(mask)))

    def test_micro_shift_keeps_endpoints_or_restores_original_copper(self):
        pcb = parse_sexp("""(kicad_pcb (version 20240108)
            (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
            (net 1 "SIG") (net 2 "+5V")
            (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts"))
        )""")
        for candidate in (None, (10.0, 11.4)):
            with self.subTest(candidate=candidate):
                router = BoardRouter(pcb, RoutingRules())
                a, b = (8.0, 12.0), (12.0, 12.0)
                router.commit_polyline("SIG", "F.Cu", [a, b], 0.2)
                entry = router.new_segments[0]
                segment = router.segs["F.Cu"][0]
                with patch.object(router, "_find_parallel_via_spot", return_value=candidate):
                    result = router._try_displace_via_blocker(entry, segment, "+5V", (10, 11), ["F.Cu"], 0.3)
                self.assertEqual(result, candidate)
                self.assertEqual(router.new_segments[0]["start"], a)
                self.assertEqual(router.new_segments[-1]["end"], b)
                if candidate is None:
                    self.assertEqual(router.segs["F.Cu"], [segment])
                    self.assertEqual(router.new_segments, [entry])
                else:
                    self.assertEqual(len(router.new_segments), 3)

    def test_plane_recovery_preserves_measured_copper_groups(self):
        pcb = parse_sexp('(kicad_pcb (version 20240108) (net 1 "+5V"))')
        router = BoardRouter(pcb, RoutingRules())
        nodes = [{"ref": ref, "num": "1"} for ref in ("J1", "J2", "J3")]
        router.measured_plane_islands = {"+5V": [["J1.1", "J2.1"], ["J3.1"]]}
        self.assertEqual(router._net_connected_islands("+5V", nodes), [nodes[:2], nodes[2:]])

    def test_plane_recovery_avoids_foreign_filled_plane_polygons(self):
        pcb = parse_sexp("""(kicad_pcb (version 20240108)
            (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal) (3 "In3.Cu" signal) (31 "B.Cu" signal))
            (net 1 "+1V0") (net 2 "+1V8")
            (zone (net 1) (net_name "+1V0") (layer "In3.Cu")
                (polygon (pts (xy 2 2) (xy 10 2) (xy 10 10) (xy 2 10)))
            )
            (gr_rect (start 0 0) (end 20 20) (layer "Edge.Cuts"))
        )""")
        router = BoardRouter(pcb, RoutingRules())
        self.assertFalse(router._hits_foreign_plane_zone("+1V8", "In3.Cu", 6.0, 6.0))
        router.measured_plane_islands = {"+1V8": [["U1.1"], ["U1.2"]]}
        self.assertTrue(router._hits_foreign_plane_zone("+1V8", "In3.Cu", 6.0, 6.0))
        self.assertFalse(router._hits_foreign_plane_zone("+1V0", "In3.Cu", 6.0, 6.0))
        self.assertFalse(router._hits_foreign_plane_zone("+1V8", "In3.Cu", 15.0, 15.0))
        self.assertFalse(router.seg_ok("+1V8", "In3.Cu", 1.0, 6.0, 11.0, 6.0, 0.15))

    def test_plane_recovery_retries_once_if_still_split(self):
        import tempfile
        from pathlib import Path
        from scripts import run_pipeline

        pcb_text = """(kicad_pcb (version 20240108)
            (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal) (3 "In3.Cu" signal) (31 "B.Cu" signal))
            (net 1 "+1V8")
        )"""
        with tempfile.TemporaryDirectory() as tmp:
            pcb = Path(tmp) / "board.kicad_pcb"
            pcb.write_text(pcb_text, encoding="utf-8")
            calls = []

            def fake_astar(*args, **kwargs):
                calls.append(kwargs.get("target_nets"))
                return {"status": "passed"}

            def fake_conn(_root):
                if len(calls) < 2:
                    return {"incomplete_nets": [{"net": "+1V8", "islands": [{"pads": ["U1.1"]}, {"pads": ["C1.1"]}]}]}
                return {"incomplete_nets": []}

            contract = {"pours": [{"net": "+1V8", "layer": "In3.Cu"}]}
            routing_stage = {"astar": {"plane_nets_via_only": ["+1V8"]}}
            refill_ok = {"status": "refilled_pcbnew", "unfilled_after": 0, "ast_unfilled_zones_skipped": False}
            with patch.object(run_pipeline, "_stage_refill_zones", return_value=refill_ok), \
                 patch.object(run_pipeline, "check_pcb_connectivity", side_effect=fake_conn), \
                 patch.object(run_pipeline, "route_pcb_astar", side_effect=fake_astar):
                run_pipeline._stage_refill_and_recover(
                    pcb_path=pcb, pro_path=Path(tmp) / "x.kicad_pro", dru_path=Path(tmp) / "x.kicad_dru",
                    eff_contract=contract, fab_mode="jlcpcb-4l-highspeed", routing_stage=routing_stage,
                    kicad_cli=None, skip_kicad_cli=True, forbid_diff_vias=False, power_widening=True,
                )
            self.assertEqual(calls, [{"+1V8"}, {"+1V8"}])
            self.assertEqual(routing_stage["plane_island_recovery"]["fallback_recovered_nets"], ["+1V8"])

    def test_recovery_pathfinder_keeps_expansion_cap_and_stops_on_flat_round(self):
        from scripts._routing.astar import _run_pathfinder_reroute

        pcb = parse_sexp("""(kicad_pcb (version 20240108)
            (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal) (31 "B.Cu" signal))
            (net 1 "+3V3")
            (gr_rect (start 0 0) (end 20 20) (layer "Edge.Cuts"))
        )""")
        router = BoardRouter(pcb, RoutingRules())
        router.has_ultra_fine_pitch = True
        router.max_expansions_override = 15000
        router.failed_connections = [{"net": "+3V3", "from_xy": [2.0, 2.0], "to_xy": [4.0, 4.0]}]
        seen_caps = []

        def fake_reroute(*_args, **_kwargs):
            seen_caps.append(router.max_expansions_override)

        with patch("scripts._routing.astar._reroute_pathfinder_selection", side_effect=fake_reroute):
            rounds, rec = _run_pathfinder_reroute(
                router, RoutingRules(), ["F.Cu", "In2.Cu", "B.Cu"], "F.Cu",
                {"+3V3": {"width": 0.2}}, {}, {}, is_recovery_mode=True,
            )
        self.assertEqual(rounds, 1)
        self.assertEqual(rec, 0)
        self.assertEqual(seen_caps, [15000])
        self.assertEqual(router.max_expansions_override, 15000)

