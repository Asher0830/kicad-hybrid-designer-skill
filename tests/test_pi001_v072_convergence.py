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
