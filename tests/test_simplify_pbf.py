import unittest
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from simplify_pbf import (  # noqa: E402
    is_simplifiable_road,
    simplify_chain_dp,
    simplify_way_nodes,
)


class TestSimplifyPbf(unittest.TestCase):
    def test_collinear_points_collapsed(self):
        # Straight line along lat=52.5 with collinear intermediate points
        coords = [(13.400 + i * 0.001, 52.500) for i in range(6)]
        kept = simplify_chain_dp(coords, tolerance_m=1.5)
        self.assertEqual(kept, [0, 5])

    def test_sharp_bend_preserved(self):
        coords = [
            (13.400, 52.500),
            (13.401, 52.500),
            (13.402, 52.5005),  # ~55 m deviation
            (13.403, 52.500),
        ]
        kept = simplify_chain_dp(coords, tolerance_m=1.5)
        self.assertIn(2, kept)
        self.assertEqual(kept[0], 0)
        self.assertEqual(kept[-1], 3)

    def test_pinned_junction_never_removed(self):
        node_ids = [10, 11, 12, 13, 14]
        coords = [(13.400 + i * 0.001, 52.500) for i in range(5)]
        # Node 12 is an intersection / traffic signal on a straight line -> MUST stay
        kept = simplify_way_nodes(node_ids, coords, pinned={10, 12, 14}, tolerance_m=1.5)
        self.assertEqual(kept, [10, 12, 14])

    def test_closed_loop_preserved(self):
        # Start == end (degenerate segment length 0) with a point ~55 m away
        coords = [
            (13.400, 52.500),
            (13.401, 52.5005),
            (13.400, 52.500),
        ]
        kept = simplify_chain_dp(coords, tolerance_m=1.5)
        self.assertEqual(kept, [0, 1, 2])

    def test_is_simplifiable_road_matches_moped_filter(self):
        self.assertTrue(is_simplifiable_road({"highway": "residential"}))
        self.assertTrue(is_simplifiable_road({"highway": "primary"}))
        self.assertTrue(is_simplifiable_road({"highway": "service"}))
        self.assertFalse(is_simplifiable_road({"highway": "service", "service": "driveway"}))
        self.assertFalse(is_simplifiable_road({"highway": "service", "service": "parking_aisle"}))
        self.assertFalse(is_simplifiable_road({"highway": "motorway"}))
        self.assertFalse(is_simplifiable_road({"highway": "footway"}))
        self.assertFalse(is_simplifiable_road({"highway": "track"}))
        self.assertFalse(is_simplifiable_road({"building": "yes"}))


if __name__ == "__main__":
    unittest.main()
