"""SI-007/008. Project high-speed paths onto KiCad reference-plane copper."""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from itertools import pairwise

if __package__ == "scripts._pipeline":
    from .._sexp import is_gnd_name
    from .._scaffold.netclasses import DIFF_PAIR_NETCLASSES
else:
    from _sexp import is_gnd_name
    from _scaffold.netclasses import DIFF_PAIR_NETCLASSES

SAMPLE_MM = 0.5
GAP_LIMIT_MM = 0.5
VIA_RADIUS_MM = 2.5
EPS = 1e-7
Point = tuple[float, float]


def _point(a: Point, b: Point, t: float) -> Point:
    return a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t


def _coords(p: Point) -> list[float]:
    return [round(q, 3) for q in p]


def _poly_area(pts: list[Point]) -> float:
    return abs(sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(pts, [*pts[1:], pts[0]]))) * 0.5


class _Island:
    """Even-odd scanlines preserve KiCad's keyhole cuts through filled polygons."""

    def __init__(self, net: str, priority: int, pts: list[Point], filled: bool):
        self.net, self.priority, self.filled = net, priority, filled
        self.area = _poly_area(pts)
        xs, ys = zip(*pts)
        self.bounds = min(xs), min(ys), max(xs), max(ys)
        self.rows = defaultdict(list)
        self.long_edges = []
        for a, b in zip(pts, [*pts[1:], pts[0]]):
            lo, hi = sorted((math.floor(a[1]), math.floor(b[1])))
            if hi - lo > 512:
                self.long_edges.append((a, b))
                continue
            for key in range(lo, hi + 1):
                self.rows[key].append((a, b))

    def contains(self, x: float, y: float) -> bool:
        x0, y0, x1, y1 = self.bounds
        if x < x0 or x >= x1 or y < y0 or y >= y1:
            return False
        inside = False
        for (x1, y1), (x2, y2) in (*self.rows.get(math.floor(y), ()), *self.long_edges):
            if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
                inside = not inside
        return inside

    def cuts(self, a: Point, b: Point):
        """Refine fixed samples at exact copper boundaries, including sub-step gaps."""
        dx, dy = b[0] - a[0], b[1] - a[1]
        lo, hi = sorted((math.floor(a[1]), math.floor(b[1])))
        rows = (self.rows.get(k, ()) for k in range(lo, hi + 1))
        for edges in (*rows, self.long_edges):
            for (x, y), (x2, y2) in edges:
                ex, ey = x2 - x, y2 - y
                cross = dx * ey - dy * ex
                if abs(cross) < 1e-12:
                    continue
                t = ((x - a[0]) * ey - (y - a[1]) * ex) / cross
                u = ((x - a[0]) * dy - (y - a[1]) * dx) / cross
                if 0 < t < 1 and -EPS <= u <= 1 + EPS:
                    yield t


def _planes(data: dict, supply: set[str]) -> dict[str, list[_Island]]:
    planes = defaultdict(list)
    for zone in data.get("copper_zones", []):
        net = zone["net"]
        if net not in supply and not is_gnd_name(net):
            continue
        filled = zone.get("filled_polygons") or []
        polygons = filled or [{"layer": layer, "points": zone.get("polygon")} for layer in zone["layers"]]
        for poly in polygons:
            if len(poly.get("points") or ()) >= 3:
                planes[poly["layer"]].append(_Island(net, zone.get("priority", 0), poly["points"], bool(filled)))
    for layer, islands in planes.items():
        # Never fill holes in a refilled layer with stale outlines of empty zones.
        if any(i.filled for i in islands):
            islands = [i for i in islands if i.filled]
        planes[layer] = sorted(islands, key=lambda i: -i.priority)
    return dict(planes)


def _reference_map(layers: list[str], planes: dict, depths: dict) -> dict:
    """Prefer nearest by stack-up depth, then GND on equally distant planes."""
    position = depths if all(layer in depths for layer in layers) else dict(zip(layers, range(len(layers))))
    references = {}
    for signal in layers:
        eligible = [layer for layer in planes if layer in position and layer != signal]
        if eligible:
            references[signal] = min(eligible, key=lambda layer: (
                round(abs(position[layer] - position[signal]), 6),
                not any(is_gnd_name(i.net) for i in planes[layer]), position[layer],
            ))
    return references


def _paths(items: list[dict], sample_arc):
    """Follow degree-two joints so a trace split at a bend cannot hide a gap."""
    joints = defaultdict(list)
    edges = {}
    for i, item in enumerate(items):
        a, b = tuple(item["start"]), tuple(item["end"])
        points = sample_arc(a, item["mid"], b) if "mid" in item else [a, b]
        edges[i] = (a, b, points)
        joints[a].append(i)
        joints[b].append(i)
    starts = [pt for pt in joints if len(joints[pt]) != 2]
    for pt in starts + list(joints):
        for i in joints[pt]:
            if i not in edges:
                continue
            current, path = pt, [pt]
            while i in edges:
                a, b, pts = edges.pop(i)
                path.extend(pts[1:] if a == current else pts[-2::-1])
                current = b if current == a else a
                if len(joints[current]) != 2:
                    break
                first, second = joints[current]
                i = first if first != i else second
            yield path


def _runs(path: list[Point], islands: list[_Island]):
    """Yield consecutive intervals of like copper under a trace."""
    prev, run = None, 0.0
    start = path[0]
    for a, b in pairwise(path):
        length = math.dist(a, b)
        if length <= EPS:
            continue
        if not math.isfinite(length) or length > 100_000:
            raise ValueError("Invalid trace length in SI-007 projection")
        steps = math.ceil(length / SAMPLE_MM)
        cuts = {i / steps for i in range(steps + 1)}
        x0, x1 = sorted((a[0], b[0]))
        y0, y1 = sorted((a[1], b[1]))
        candidates = [
            island for island in islands
            if island.bounds[0] <= x1 and island.bounds[1] <= y1
            and island.bounds[2] >= x0 and island.bounds[3] >= y0
        ]
        for island in candidates:
            cuts.update(island.cuts(a, b))
        for left, right in pairwise(sorted(cuts)):
            width = (right - left) * length
            if width < EPS:
                continue
            xy = _point(a, b, (left + right) / 2)
            net = next((p.net for p in candidates if p.contains(*xy)), None)
            if run and net != prev:
                end = _point(a, b, left)
                yield prev, start, end, run
                start, run = end, 0.0
            run += width
            prev = net
    if run:
        yield prev, start, path[-1], run


def _small_openings(data: dict, layer: str):
    """Only forgive local relief up to 0.4 mm beyond a pad, never between rails."""
    layers = data["copper_layers"]
    for via in data.get("vias", []):
        ends = via.get("layers") or []
        if len(ends) == 2 and all(ly in layers for ly in ends):
            lo, hi = sorted(layers.index(ly) for ly in ends)
            if layer not in layers[lo:hi + 1]:
                continue
        yield via["at"], via.get("size", 0) / 2 + 0.4
    for fp in data.get("footprints", []):
        for pad in fp["pads"]:
            if pad.get("type") in ("thru_hole", "np_thru_hole") or layer in pad.get("layers", []):
                yield pad["at"], min(pad.get("size", (0, 0))) / 2 + 0.4


def _adjoins_own_launch(a, b, width, before, after, launches):
    # A pad or via launch enters one local opening. A crossing has copper at both ends.
    if width > 1.0 or bool(before) == bool(after):
        return False
    edge = b if before else a
    return any(math.dist(edge, pos) <= radius + EPS for pos, radius in launches)


def _covered_by_local_openings(a: Point, b: Point, width: float, openings) -> bool:
    """Forgive a gap caused by one local opening or two overlapping local openings."""
    covering_a = []
    covering_b = []
    for pt, radius in openings:
        da = math.dist(a, pt)
        db = math.dist(b, pt)
        if max(da, db) <= radius + EPS and width <= 2 * radius + EPS:
            return True
        if da <= radius + EPS:
            covering_a.append((pt, radius))
        if db <= radius + EPS:
            covering_b.append((pt, radius))
    for p1, r1 in covering_a:
        for p2, r2 in covering_b:
            if p1 == p2:
                continue
            if math.dist(p1, p2) <= r1 + r2 + EPS and width <= 2 * (r1 + r2) + EPS:
                return True
    return False


def _within_own_pth_antipad(
    a: Point, b: Point, width: float, before, after, own_pth: list[tuple[Point, float]]
) -> bool:
    """Exempt a pad-launch gap inside the net's own thru_hole pad antipad (corner/drill radius + 0.45 mm)."""
    if not own_pth or bool(before) == bool(after):
        return False
    for pos, r_eff in own_pth:
        if max(math.dist(a, pos), math.dist(b, pos)) <= r_eff + EPS and width <= 2.0 * r_eff + EPS:
            return True
    return False


def _crossings(path, islands, openings, launches=(), own_pth=()):
    runs = list(_runs(path, islands))
    for idx, (net, a, b, width) in enumerate(runs):
        before = runs[idx - 1][0] if idx else None
        after = runs[idx + 1][0] if idx + 1 < len(runs) else None
        if net and before and net != before:
            yield a, 0.0, before, net
        elif not net:
            transition = before and after and before != after
            if _adjoins_own_launch(a, b, width, before, after, launches):
                continue
            if not transition and _within_own_pth_antipad(a, b, width, before, after, own_pth):
                continue
            if not transition and width <= GAP_LIMIT_MM + EPS:
                continue
            if not transition and _covered_by_local_openings(a, b, width, openings):
                continue
            yield _point(a, b, 0.5), width, before, after


def _severity(net: str, classes: set[str], pairs: set[str], groups: set[str]) -> str | None:
    tags = {name.upper() for name in classes}
    if net in pairs or tags & (DIFF_PAIR_NETCLASSES | {"HS_CLK", "CLK_HS"}):
        return "error"
    name = net.upper().rsplit("/", 1)[-1]
    if not (tags - {"DEFAULT"}) and re.search(
        r"(?:^|_)(?:CLK|SCLK|CLOCK|REFCLK|CK(?:_?[PN])?$)", name
    ):
        return "error"
    if net in groups or tags & {"DDR", "DDR3", "DDR3L", "HIGH_SPEED"} or re.match(r"^(DDR3?L?_)?(DQ\d|DQS|DM\d)", name):
        return "warning"
    return None


def _local_plane_net(at: Point, via_size: float, islands: list[_Island], fallback: str) -> str:
    hits = [i.net for i in islands if i.contains(*at)]
    if hits:
        return next((n for n in hits if is_gnd_name(n)), hits[0])
    vx, vy = at
    base_r = max(0.0, float(via_size or 0.6)) / 2.0
    max_r = base_r + 1.5
    cands = [
        i for i in islands
        if i.bounds[0] <= vx + max_r and i.bounds[2] >= vx - max_r
        and i.bounds[1] <= vy + max_r and i.bounds[3] >= vy - max_r
    ]
    for extra in (0.5, 1.0, 1.5):
        r = base_r + extra
        found: Counter[str] = Counter()
        for k in range(8):
            ang = k * (math.pi / 4.0)
            px, py = vx + r * math.cos(ang), vy + r * math.sin(ang)
            for isl in cands:
                if isl.contains(px, py):
                    found[isl.net] += 1
                    break
        if found:
            gnd_found = {n: c for n, c in found.items() if is_gnd_name(n)}
            pool = gnd_found or found
            return max(pool, key=pool.__getitem__)
    return fallback


def _via_checks(data, paths, planes, refs, severity):
    layers = data["copper_layers"]
    dominant: dict[str, str] = {}
    for ly, isls in planes.items():
        areas: dict[str, float] = defaultdict(float)
        for isl in isls:
            areas[isl.net] += isl.area
        dominant[ly] = max(areas, key=areas.__getitem__) if areas else ""
    by_terminal = defaultdict(set)
    for (net, layer), tracks in paths.items():
        for track in tracks:
            for key in ("start", "end"):
                by_terminal[net, tuple(track[key])].add(layer)
    for fp in data.get("footprints", []):
        for pad in fp["pads"]:
            if pad["type"] == "smd":
                by_terminal[pad["net"], tuple(pad["at"])].add(fp["layer"])
    for via in data["vias"]:
        net, at = via["net"], via["at"]
        if net not in severity:
            continue
        # A through-via may only be used on two inner layers. Prefer actual terminals.
        contacts = by_terminal[net, tuple(at)]
        touched = contacts if len(contacts) >= 2 else via.get("layers", [])
        planes_used = sorted({refs[ly] for ly in touched if ly in refs}, key=layers.index)
        if len(planes_used) < 2:
            continue
        nearby = [_local_plane_net(at, via.get("size", 0.6), planes[ly], dominant[ly]) for ly in planes_used]
        nearby = [n for n in nearby if n]
        if not nearby:
            continue
        return_net = next((n for n in nearby if is_gnd_name(n)), nearby[0])
        matches = []
        for hole in data["vias"]:
            if hole["net"] != return_net:
                continue
            ends = hole.get("layers") or [layers[0], layers[-1]]
            if not all(ly in layers for ly in ends):
                continue
            indices = [layers.index(ly) for ly in ends]
            if min(indices) <= layers.index(planes_used[0]) and max(indices) >= layers.index(planes_used[-1]):
                matches.append(math.dist(hole["at"], at))
        if matches and min(matches) <= VIA_RADIUS_MM + EPS:
            continue
        yield {"net": net, "via_at_mm": _coords(at), "reference_layers": planes_used,
               "reference_net": return_net, "limit_mm": VIA_RADIUS_MM,
               "nearest_return_via_mm": round(min(matches), 3) if matches else None,
               "suggested_at_mm": _coords((at[0] + max(1.0, via.get("size", 0.6)), at[1]))}


def analyze_return_paths(data, *, classes, pairs, supply, groups, sample_arc, depths=None):
    """Analyze reference changes and gaps. An absent plane is unknown, not proof of a gap."""
    layers = data.get("copper_layers", [])
    planes = _planes(data, supply)
    refs = _reference_map(layers, planes, depths or {})
    paths = defaultdict(list)
    severity = {}
    for item in (*data["segments"], *data["arcs"], *data["vias"]):
        net = item["net"]
        if not net or net in supply:
            continue
        level = _severity(net, classes.get(net, set()), pairs, groups)
        if level:
            severity[net] = level
            if "start" in item:
                paths[net, item["layer"]].append(item)
    source = {ly: "filled_polygon" if islands[0].filled else "zone_outline" for ly, islands in planes.items()}
    coverage = {"reference_layers": refs, "sources": source, "sample_mm": SAMPLE_MM,
                "unknown_layers": sorted({ly for _, ly in paths if ly not in refs})}
    if not refs:
        coverage["skipped_reason"] = "No adjacent ground or supply plane geometry"
        return [], [], coverage
    openings = {ly: list(_small_openings(data, ly)) for ly in set(refs.values())}
    launches = defaultdict(list)
    own_pth_openings = defaultdict(list)
    for via in data.get("vias", ()):
        launches[via["net"]].append((via["at"], via.get("size", 0.0) / 2))
    for fp in data.get("footprints", ()):
        for pad in fp.get("pads", ()):
            if pad.get("net"):
                launches[pad["net"]].append((pad["at"], min(pad.get("size", (0.0, 0.0))) / 2))
                if pad.get("type") == "thru_hole":
                    pw, ph = pad.get("size", (0.0, 0.0))
                    pad_r = math.hypot(float(pw), float(ph)) / 2.0
                    drill_r = float(pad.get("drill", 0.0) or 0.0) / 2.0
                    own_pth_openings[pad["net"]].append((pad["at"], max(pad_r, drill_r) + 0.45))
    gaps = []
    for (net, layer), tracks in paths.items():
        if layer not in refs:
            continue
        ref = refs[layer]
        for path in _paths(tracks, sample_arc):
            for at, width, before, after in _crossings(
                path, planes[ref], openings[ref], launches[net], own_pth_openings[net]
            ):
                gaps.append({"net": net, "layer": layer, "reference_layer": ref, "at_mm": _coords(at),
                             "gap_mm": round(width, 4), "limit_mm": GAP_LIMIT_MM,
                             "before_net": before, "after_net": after, "severity": severity[net]})
    return gaps, list(_via_checks(data, paths, planes, refs, severity)), coverage
