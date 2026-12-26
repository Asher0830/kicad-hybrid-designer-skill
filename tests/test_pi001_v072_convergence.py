"""Power-island widening may grow copper on free cells only."""
import unittest

from scripts._routing.auto_island import _expand_narrow_cells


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
