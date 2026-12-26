"""Synthetic reference planes and stitching cases for SI-007/008."""
import unittest

from scripts._pipeline.return_path import analyze_return_paths


def plane(layer, x1=0, x2=20):
    polygon = [(x1, 0), (x2, 0), (x2, 10), (x1, 10)]
    return {"net": "GND", "layers": [layer], "filled_polygons": [{"layer": layer, "points": polygon}]}


def track(layer, start, end):
    return {"net": "USB_P", "layer": layer, "start": start, "end": end, "width": 0.2}


def run(segments, zones, vias=()):
    return analyze_return_paths(
        {"copper_layers": ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"], "segments": segments,
         "arcs": [], "vias": list(vias), "copper_zones": zones},
        classes={"USB_P": {"USB_DIFF"}}, pairs=set(), supply={"GND"}, groups=set(), sample_arc=None,
    )


class TestReturnPath(unittest.TestCase):
    def test_split_reference_plane_is_a_differential_error(self):
        gaps, _, _ = run([track("F.Cu", (1, 4), (19, 4))],
                         [plane("In1.Cu", x2=9), plane("In1.Cu", x1=10)])
        self.assertEqual([item["gap_mm"] for item in gaps], [1.0])
        self.assertEqual(gaps[0]["severity"], "error")

    def test_same_net_stitch_must_span_both_reference_planes(self):
        segs = [track("F.Cu", (1, 4), (6, 4)), track("B.Cu", (6, 4), (12, 4))]
        zones = [plane("In1.Cu"), plane("In2.Cu")]
        via = {"net": "USB_P", "at": (6, 4), "layers": ["F.Cu", "B.Cu"], "size": 0.4}
        stitch = {"net": "GND", "at": (6, 5), "layers": ["F.Cu", "In1.Cu"], "size": 0.4}
        self.assertEqual(len(run(segs, zones, [via, stitch])[1]), 1)
        self.assertEqual(run(segs, zones, [via, {**stitch, "layers": ["F.Cu", "B.Cu"]}])[1], [])

    def test_local_launch_is_distinct_from_through_gap(self):
        zones = [plane("In1.Cu", x1=1)]
        launch = {"net": "USB_P", "at": (0.25, 4), "size": 0.4, "layers": ["F.Cu", "B.Cu"]}
        gap = run([track("F.Cu", (0.25, 4), (5, 4))], zones, [launch])[0]
        self.assertEqual(gap, [])
        changed = {**launch, "net": "FOREIGN"}
        self.assertEqual(len(run([track("F.Cu", (0.25, 4), (5, 4))], zones, [changed])[0]), 1)

    def test_single_ended_term_n_is_not_classified_as_diff_pair(self):
        zones = [plane("In2.Cu", x2=9), plane("In2.Cu", x1=10.2)]
        seg = {"net": "CAN1_TERM_N", "layer": "B.Cu", "start": (1, 4), "end": (19, 4), "width": 0.2}
        gaps, stitches, _ = analyze_return_paths(
            {"copper_layers": ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"], "segments": [seg],
             "arcs": [], "vias": [], "copper_zones": zones},
            classes={"CAN1_TERM_N": {"DEFAULT"}}, pairs=set(), supply={"GND"}, groups=set(), sample_arc=None,
        )
        self.assertEqual(gaps, [])
        self.assertEqual(stitches, [])

    def test_two_overlapping_via_antipads_forgiven_but_three_flagged(self):
        # Two overlapping via antipads (r = 0.5/2 + 0.4 = 0.65 each) span x=9.15..10.85 (gap 1.70 mm)
        zones = [plane("In2.Cu", x2=9.15), plane("In2.Cu", x1=10.85)]
        v1 = {"net": "ETH_RX_P", "at": (9.7, 4), "size": 0.5, "layers": ["F.Cu", "B.Cu"]}
        v2 = {"net": "ETH_RX_P", "at": (10.3, 4), "size": 0.5, "layers": ["F.Cu", "B.Cu"]}
        seg = {"net": "ETH_RX_P", "layer": "B.Cu", "start": (1, 4), "end": (19, 4), "width": 0.15}
        gaps, _, _ = analyze_return_paths(
            {"copper_layers": ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"], "segments": [seg],
             "arcs": [], "vias": [v1, v2], "copper_zones": zones},
            classes={"ETH_RX_P": {"ETH_DIFF"}}, pairs={"ETH_RX_P"}, supply={"GND"}, groups=set(), sample_arc=None,
        )
        self.assertEqual(gaps, [])

        # Three-via slot spanning x=8.5..11.5 (gap 3.0 mm) must still be flagged
        zones3 = [plane("In2.Cu", x2=8.5), plane("In2.Cu", x1=11.5)]
        v3 = {"net": "ETH_RX_P", "at": (9.0, 4), "size": 0.5, "layers": ["F.Cu", "B.Cu"]}
        v4 = {"net": "ETH_RX_P", "at": (10.0, 4), "size": 0.5, "layers": ["F.Cu", "B.Cu"]}
        v5 = {"net": "ETH_RX_P", "at": (11.0, 4), "size": 0.5, "layers": ["F.Cu", "B.Cu"]}
        gaps3, _, _ = analyze_return_paths(
            {"copper_layers": ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"], "segments": [seg],
             "arcs": [], "vias": [v3, v4, v5], "copper_zones": zones3},
            classes={"ETH_RX_P": {"ETH_DIFF"}}, pairs={"ETH_RX_P"}, supply={"GND"}, groups=set(), sample_arc=None,
        )
        self.assertEqual(len(gaps3), 1)

