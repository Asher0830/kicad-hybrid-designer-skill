"""Pure-Python Specctra (.dsn / .ses) parser, serializer, and KiCad PCB bridge (stdlib only)."""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

if __package__ == "scripts._routing":
    from .._placement.geometry import _is_finite_float
    from .._scaffold.contract import _rf
    from .._sexp import QuotedStr, find_all_sub, find_sub
    from .common import (
        RoutingRules,
        detect_pad_fanout_clearance,
        extract_pcb_pours,
        extract_routing_context,
        make_segment_node,
        make_via_node,
    )
else:
    from _placement.geometry import _is_finite_float
    from _scaffold.contract import _rf
    from _sexp import QuotedStr, find_all_sub, find_sub
    from _routing.common import (
        RoutingRules,
        detect_pad_fanout_clearance,
        extract_pcb_pours,
        extract_routing_context,
        make_segment_node,
        make_via_node,
    )

_SPECCTRA_ESCAPES = {
    "n": "\n",
    "r": "\r",
    "t": "\t",
    '"': '"',
    "\\": "\\",
}

# Specctra DSN resolution: (resolution um 10) => 1 unit = 0.1 um = 0.0001 mm => 1 mm = 10000 units.
_DSN_UNITS_PER_MM = 10000.0

_UNIT_TO_MM: dict[str, float] = {
    "um": 0.001,
    "mm": 1.0,
    "mil": 0.0254,
    "inch": 25.4,
    "in": 25.4,
}

_VIA_NAME_RE = re.compile(r"_(\d+(?:\.\d+)?):(\d+(?:\.\d+)?)_([a-zA-Z]+)$")
_QUOTE_NEEDED_CHARS = set('()"\\')

# Tags whose string arguments (beyond index 0) represent user identifiers that
# should always be double-quoted by dump_specctra_sexp even when passed as plain str.
_QUOTED_FIRST_ARG_TAGS = frozenset(
    {
        "pcb",
        "session",
        "base_design",
        "host_cad",
        "host_version",
        "layer",
        "keepout",
        "via_keepout",
        "component",
        "place",
        "image",
        "padstack",
        "plane",
        "use_via",
        "net",
    }
)
_QUOTED_ALL_STR_TAGS = frozenset({"class", "classes", "use_net"})
_DIFF_CLASS_NAMES = frozenset({"DIFF_PAIR", "USB_DIFF", "ETH_DIFF"})


class _RawSpecctraToken(str):
    """Unquoted composite Specctra token (e.g. `J_USBC-A4` or `\"J 1\"-A4`)."""


def _format_dsn_pin_ref(ref: str, pnum: str) -> _RawSpecctraToken:
    """Format `<ref>-<pin>` with the hyphen outside quotes for Specctra / FreeRouting 2.6 compatibility."""
    def _tok(val: str) -> str:
        s = str(val)
        if s == "" or any(ch.isspace() or ch in _QUOTE_NEEDED_CHARS for ch in s):
            return _quote_specctra_str(s)
        return s

    return _RawSpecctraToken(f"{_tok(ref)}-{_tok(pnum)}")


def _mm_to_u(val_mm: float) -> int:
    return int(round(float(val_mm) * _DSN_UNITS_PER_MM))


def _xy_mm_to_dsn(x_mm: float, y_mm: float) -> tuple[int, int]:
    """Convert KiCad Y-down mm coordinates to Specctra DSN Y-up integer units."""
    return _mm_to_u(x_mm), -_mm_to_u(y_mm)


def specctra_to_mm(val: float, unit: str, mult: float) -> float:
    """Convert a Specctra coordinate or length value to millimeters."""
    u_key = str(unit).strip().lower()
    if u_key not in _UNIT_TO_MM:
        raise ValueError(f"Unsupported Specctra resolution unit: {unit!r}")
    m = float(mult)
    if not math.isfinite(m) or m <= 0.0:
        raise ValueError(f"Invalid Specctra resolution multiplier: {mult!r}")
    v = float(val)
    if not math.isfinite(v):
        raise ValueError(f"Non-finite Specctra coordinate: {val!r}")
    return (v / m) * _UNIT_TO_MM[u_key]


def parse_specctra_sexp_all(text: str) -> list[list]:
    """Parse all top-level Specctra S-expression forms without treating '#' or ';' as comments."""
    if text.startswith("\ufeff"):
        text = text.lstrip("\ufeff")

    stack: list[list] = [[]]
    i = 0
    n = len(text)
    quote_char = '"'

    while i < n:
        c = text[i]
        if c in " \t\r\n":
            i += 1
            continue

        # Handle Specctra's unquoted single-character argument in `(string_quote ")`.
        cur_list = stack[-1]
        if (
            len(cur_list) == 1
            and cur_list[0] == "string_quote"
            and c not in "()"
            and (i + 1 >= n or text[i + 1] in " \t\r\n)")
        ):
            quote_char = c
            cur_list.append(c)
            i += 1
            continue

        if c == "(":
            new_list: list = []
            stack[-1].append(new_list)
            stack.append(new_list)
            i += 1
        elif c == ")":
            if len(stack) <= 1:
                raise ValueError(f"Unbalanced parentheses in Specctra S-expression at index {i}")
            stack.pop()
            i += 1
        elif c == quote_char:
            j = i + 1
            buf: list[str] = []
            closed = False
            while j < n:
                ch = text[j]
                if ch == "\\":
                    if j + 1 >= n:
                        raise ValueError(f"Unterminated quoted string in Specctra S-expression at index {i}")
                    esc = text[j + 1]
                    buf.append(_SPECCTRA_ESCAPES.get(esc, esc))
                    j += 2
                elif ch == quote_char:
                    closed = True
                    j += 1
                    break
                else:
                    buf.append(ch)
                    j += 1
            if not closed:
                raise ValueError(f"Unterminated quoted string in Specctra S-expression at index {i}")
            stack[-1].append(QuotedStr("".join(buf)))
            i = j
        else:
            j = i
            while j < n and text[j] not in " \t\r\n()" and text[j] != quote_char:
                j += 1
            stack[-1].append(text[i:j])
            i = j

    if len(stack) != 1:
        raise ValueError("Unbalanced parentheses in Specctra S-expression: unclosed '('")

    return stack[0]


def parse_specctra_sexp(text: str) -> list:
    """Parse the first top-level Specctra S-expression form; return [] on empty input."""
    forms = parse_specctra_sexp_all(text)
    return forms[0] if forms else []


def _quote_specctra_str(s: str) -> str:
    escaped = (
        s.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def _format_specctra_atom(atom: Any, *, force_quote: bool = False) -> str:
    if isinstance(atom, _RawSpecctraToken):
        return str(atom)
    if isinstance(atom, QuotedStr):
        return _quote_specctra_str(str(atom))
    if isinstance(atom, bool):
        return "on" if atom else "off"
    if isinstance(atom, int):
        return str(atom)
    if isinstance(atom, float):
        if not math.isfinite(atom):
            raise ValueError(f"Non-finite float in Specctra S-expression: {atom!r}")
        if atom == 0.0:
            return "0"
        formatted = f"{atom:.6f}".rstrip("0").rstrip(".")
        return "0" if formatted in ("", "-0") else formatted

    s = str(atom)
    if force_quote or s == "" or any(ch.isspace() or ch in _QUOTE_NEEDED_CHARS for ch in s):
        return _quote_specctra_str(s)
    return s


def _child_force_quote(parent_tag: str | None, child_idx: int, atom: Any) -> bool:
    if isinstance(atom, (int, float, bool)) or parent_tag is None:
        return False
    if parent_tag in _QUOTED_ALL_STR_TAGS and child_idx >= 1:
        return True
    if parent_tag in _QUOTED_FIRST_ARG_TAGS and child_idx == 1:
        return True
    if parent_tag == "pin" and child_idx in (1, 2):
        return True
    if parent_tag == "via" and child_idx == 1:
        return True
    if parent_tag in ("path", "rect", "circle", "polygon") and child_idx == 1:
        return str(atom) != "pcb"
    return False


def dump_specctra_sexp(node: list, indent: int = 0) -> str:
    """Serialize a Specctra S-expression AST, cleanly quoting names and preserving `(string_quote ")`."""
    pad = "  " * indent
    if not isinstance(node, list):
        return f"{pad}{_format_specctra_atom(node)}"
    if not node:
        return f"{pad}()"

    if len(node) == 2 and str(node[0]) == "string_quote" and str(node[1]) == '"':
        return f'{pad}(string_quote ")'

    tag = str(node[0]) if not isinstance(node[0], list) else None

    if not any(isinstance(child, list) for child in node):
        parts = [
            _format_specctra_atom(
                child,
                force_quote=_child_force_quote(tag, idx, child),
            )
            for idx, child in enumerate(node)
        ]
        return f"{pad}({' '.join(parts)})"

    leading: list[str] = []
    idx = 0
    while idx < len(node) and not isinstance(node[idx], list):
        leading.append(
            _format_specctra_atom(
                node[idx],
                force_quote=_child_force_quote(tag, idx, node[idx]),
            )
        )
        idx += 1

    header = f"{pad}({' '.join(leading)}" if leading else f"{pad}("
    lines = [header]
    child_pad = "  " * (indent + 1)
    for c_idx, child in enumerate(node[idx:], start=idx):
        if isinstance(child, list):
            lines.append(dump_specctra_sexp(child, indent + 1))
        else:
            lines.append(
                f"{child_pad}{_format_specctra_atom(child, force_quote=_child_force_quote(tag, c_idx, child))}"
            )
    lines.append(f"{pad})")
    return "\n".join(lines)


def _outline_polygon_mm(ctx: dict[str, Any]) -> list[tuple[float, float]]:
    outline = ctx.get("board_outline") or {}
    if outline.get("has_outline"):
        if outline.get("outline") == "poly" and len(outline.get("outline_points_mm") or ()) >= 3:
            return [(float(p[0]), float(p[1])) for p in outline["outline_points_mm"]]
        ox, oy = outline.get("origin_mm") or [0.0, 0.0]
        w = float(outline.get("width_mm") or 100.0)
        h = float(outline.get("height_mm") or 80.0)
        return [
            (float(ox), float(oy)),
            (float(ox) + w, float(oy)),
            (float(ox) + w, float(oy) + h),
            (float(ox), float(oy) + h),
        ]

    # Fallback bounding box from board geometry if Edge.Cuts is absent.
    xs: list[float] = []
    ys: list[float] = []
    for fp in ctx.get("footprints") or ():
        xs.append(float(fp["x_mm"]))
        ys.append(float(fp["y_mm"]))
    for pad in ctx.get("pads") or ():
        xs.append(float(pad["x_mm"]))
        ys.append(float(pad["y_mm"]))
    for seg in ctx.get("segments") or ():
        xs.extend([float(seg["start"][0]), float(seg["end"][0])])
        ys.extend([float(seg["start"][1]), float(seg["end"][1])])
    if xs and ys:
        x1, x2 = min(xs) - 5.0, max(xs) + 5.0
        y1, y2 = min(ys) - 5.0, max(ys) + 5.0
        return [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
    return [(0.0, 0.0), (100.0, 0.0), (100.0, 80.0), (0.0, 80.0)]


def _poly_mm_to_flat_dsn(pts_mm: list[tuple[float, float]], close: bool = True) -> list[int]:
    coords: list[int] = []
    for x_mm, y_mm in pts_mm:
        xu, yu = _xy_mm_to_dsn(x_mm, y_mm)
        coords.extend([xu, yu])
    if close and pts_mm:
        xu0, yu0 = _xy_mm_to_dsn(pts_mm[0][0], pts_mm[0][1])
        coords.extend([xu0, yu0])
    return coords


def _expand_layers(raw_layers: list[str], copper_layers: list[str]) -> list[str]:
    if not raw_layers:
        return list(copper_layers)
    out: list[str] = []
    for ly in raw_layers:
        if ly == "*.Cu":
            for cly in copper_layers:
                if cly not in out:
                    out.append(cly)
        elif ly in copper_layers and ly not in out:
            out.append(ly)
    return out


def _via_padstack_name(size_mm: float, drill_mm: float, copper_layers: list[str]) -> str:
    max_idx = max(1, len(copper_layers) - 1)
    size_um = int(round(float(size_mm) * 1000.0))
    drill_um = int(round(float(drill_mm) * 1000.0))
    return f"Via[0-{max_idx}]_{size_um}:{drill_um}_um"


def _rotate_kicad_local_to_dsn(lx_mm: float, ly_mm: float, rot_deg: float) -> tuple[int, int]:
    """Rotate a pad-local offset by KiCad Y-down CCW `rot_deg` and convert to DSN Y-up units."""
    rad = -math.radians(rot_deg)
    ca, sa = math.cos(rad), math.sin(rad)
    bx = lx_mm * ca - ly_mm * sa
    by = lx_mm * sa + ly_mm * ca
    return _mm_to_u(bx), -_mm_to_u(by)


def _pad_copper_layers(pad: dict[str, Any], fp_layer: str, copper_layers: list[str]) -> list[str]:
    raw = pad.get("layers") or []
    if "*.Cu" in raw or (not raw and pad.get("type") in ("thru_hole", "np_thru_hole")):
        return list(copper_layers)
    matched = [ly for ly in raw if ly in copper_layers]
    if matched:
        return matched
    if pad.get("type") == "thru_hole":
        return list(copper_layers)
    if fp_layer in copper_layers:
        return [fp_layer]
    return [copper_layers[0]]


def _pad_shape_spec(
    pad: dict[str, Any],
    pad_layers: list[str],
) -> tuple[tuple[Any, ...], list[list[Any]]]:
    """Build a canonical deduplication key and Specctra `(shape ...)` nodes for a pad."""
    sw = float(pad.get("size_w_mm") or 0.0)
    sh = float(pad.get("size_h_mm") or 0.0)
    drill = float(pad.get("drill_mm") or 0.0)
    shape = str(pad.get("shape") or "rect").lower()
    rot_deg = float(pad.get("rot_deg") or 0.0) % 360.0

    if shape == "circle" or (sw <= 0.0 and sh <= 0.0):
        diam_u = max(1, _mm_to_u(max(sw, sh, drill)))
        key = ("circle", tuple(pad_layers), diam_u)
        shapes = [["shape", ["circle", QuotedStr(ly), diam_u]] for ly in pad_layers]
        return key, shapes

    if shape == "oval":
        if abs(sw - sh) <= 1e-6:
            diam_u = max(1, _mm_to_u(max(sw, sh, drill)))
            key = ("circle", tuple(pad_layers), diam_u)
            shapes = [["shape", ["circle", QuotedStr(ly), diam_u]] for ly in pad_layers]
            return key, shapes
        if sw > sh:
            width_u = max(1, _mm_to_u(sh))
            half_span = 0.5 * (sw - sh)
            p1 = _rotate_kicad_local_to_dsn(-half_span, 0.0, rot_deg)
            p2 = _rotate_kicad_local_to_dsn(half_span, 0.0, rot_deg)
        else:
            width_u = max(1, _mm_to_u(sw))
            half_span = 0.5 * (sh - sw)
            p1 = _rotate_kicad_local_to_dsn(0.0, -half_span, rot_deg)
            p2 = _rotate_kicad_local_to_dsn(0.0, half_span, rot_deg)
        key = ("oval", tuple(pad_layers), width_u, p1, p2)
        shapes = [
            ["shape", ["path", QuotedStr(ly), width_u, p1[0], p1[1], p2[0], p2[1]]]
            for ly in pad_layers
        ]
        return key, shapes

    # rect, roundrect, trapezoid, or custom: axis-aligned rect for 0/90/180/270 deg, rotated polygon otherwise.
    mod180 = rot_deg % 180.0
    if abs(mod180) <= 1e-3 or abs(mod180 - 180.0) <= 1e-3:
        w_u, h_u = max(1, _mm_to_u(sw)), max(1, _mm_to_u(sh))
        x1, y1, x2, y2 = -(w_u // 2), -(h_u // 2), w_u - (w_u // 2), h_u - (h_u // 2)
        key = ("rect", tuple(pad_layers), x1, y1, x2, y2)
        shapes = [["shape", ["rect", QuotedStr(ly), x1, y1, x2, y2]] for ly in pad_layers]
        return key, shapes
    if abs(mod180 - 90.0) <= 1e-3:
        w_u, h_u = max(1, _mm_to_u(sh)), max(1, _mm_to_u(sw))
        x1, y1, x2, y2 = -(w_u // 2), -(h_u // 2), w_u - (w_u // 2), h_u - (h_u // 2)
        key = ("rect", tuple(pad_layers), x1, y1, x2, y2)
        shapes = [["shape", ["rect", QuotedStr(ly), x1, y1, x2, y2]] for ly in pad_layers]
        return key, shapes

    hw, hh = 0.5 * sw, 0.5 * sh
    corners_local = [(-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh)]
    pts_dsn = [_rotate_kicad_local_to_dsn(cx, cy, rot_deg) for cx, cy in corners_local]
    flat = [coord for pt in pts_dsn for coord in pt] + [pts_dsn[0][0], pts_dsn[0][1]]
    key = ("poly", tuple(pad_layers), tuple(flat))
    shapes = [["shape", ["polygon", QuotedStr(ly), 0, *flat]] for ly in pad_layers]
    return key, shapes


def _find_specctra_power_planes(pcb_root, ctx, copper_layers):
    inner_pours_by_layer: dict[str, list[dict[str, Any]]] = {}
    for _, pour_meta in extract_pcb_pours(pcb_root, ctx["nets"]["id_to_name"]):
        p_layer = str(pour_meta.get("layer") or "").strip()
        p_net = str(pour_meta.get("net") or "").strip()
        if p_net and p_layer in copper_layers and p_layer not in ("F.Cu", "B.Cu"):
            inner_pours_by_layer.setdefault(p_layer, []).append(pour_meta)

    power_plane_layers: dict[str, tuple[str, list[dict[str, Any]]]] = {}
    for p_layer, p_list in inner_pours_by_layer.items():
        distinct_nets = sorted({str(p["net"]) for p in p_list if p.get("net")})
        if len(distinct_nets) == 1:
            power_plane_layers[p_layer] = (distinct_nets[0], p_list)
    return power_plane_layers


def _emit_specctra_drill_keepouts(
    ctx, copper_layers, single_sided, power_plane_layers, structure_node, keepout_count,
):
    npth_count = 0
    # Inflate NPTH keepout radius so FreeRouting's default copper clearance clears KiCad's 0.25 mm hole_clearance.
    npth_hole_pad_mm = 0.16
    for idx_npth, pad in enumerate(ctx["pads"]):
        if not pad.get("is_npth"):
            continue
        r_mm = 0.5 * max(
            float(pad.get("size_w_mm") or 0.0),
            float(pad.get("size_h_mm") or 0.0),
            float(pad.get("drill_mm") or 0.0),
        )
        if r_mm <= 0.0:
            continue
        r_eff = r_mm + npth_hole_pad_mm
        px, py = float(pad["x_mm"]), float(pad["y_mm"])
        circle_pts = [
            (
                px + r_eff * math.cos(2.0 * math.pi * k / 16.0),
                py + r_eff * math.sin(2.0 * math.pi * k / 16.0),
            )
            for k in range(16)
        ]
        cflat = _poly_mm_to_flat_dsn(circle_pts, close=True)
        ko_name = f"{pad.get('ref') or 'HOLE'}_NPTH_{pad.get('num') or idx_npth + 1}"
        for ly in copper_layers:
            if not single_sided and ly in power_plane_layers:
                continue
            structure_node.append(["keepout", QuotedStr(ko_name), ["polygon", QuotedStr(ly), 0, *cflat]])
            keepout_count += 1
        npth_count += 1
    return npth_count, keepout_count


def _build_specctra_structure(
    copper_layers, power_plane_layers, single_sided, boundary_coords, rules, ctx, def_via_ps,
):
    structure_node: list[Any] = ["structure"]
    for idx, lname in enumerate(copper_layers):
        if lname in power_plane_layers and not single_sided:
            p_net = power_plane_layers[lname][0]
            structure_node.append(
                [
                    "layer",
                    QuotedStr(lname),
                    ["type", "power"],
                    ["use_net", QuotedStr(p_net)],
                    ["property", ["index", idx]],
                ]
            )
        else:
            structure_node.append(
                ["layer", QuotedStr(lname), ["type", "signal"], ["property", ["index", idx]]]
            )
    structure_node.append(["boundary", ["path", "pcb", 0, *boundary_coords]])

    keepout_count = 0
    if single_sided:
        if "F.Cu" in copper_layers:
            structure_node.append(
                ["keepout", QuotedStr(""), ["polygon", QuotedStr("F.Cu"), 0, *boundary_coords]]
            )
            structure_node.append(
                ["via_keepout", QuotedStr(""), ["polygon", QuotedStr("F.Cu"), 0, *boundary_coords]]
            )
            keepout_count += 2
        for ly in copper_layers:
            if ly not in ("B.Cu", "F.Cu"):
                structure_node.append(
                    ["keepout", QuotedStr(""), ["polygon", QuotedStr(ly), 0, *boundary_coords]]
                )
                keepout_count += 1
    else:
        for ly in sorted(rules.disallowed_track_layers):
            if ly in copper_layers and ly not in power_plane_layers:
                structure_node.append(
                    ["keepout", QuotedStr(""), ["polygon", QuotedStr(ly), 0, *boundary_coords]]
                )
                keepout_count += 1

    for zone in ctx["keepout_zones"]:
        zpts = [(float(p[0]), float(p[1])) for p in (zone.get("points") or ())]
        if len(zpts) < 3:
            continue
        zflat = _poly_mm_to_flat_dsn(zpts, close=True)
        zlayers = _expand_layers(list(zone.get("layers") or ()), copper_layers)
        zname = str(zone.get("name") or "")
        for ly in zlayers:
            if zone.get("disallow_tracks") and (single_sided or ly not in power_plane_layers):
                structure_node.append(["keepout", QuotedStr(zname), ["polygon", QuotedStr(ly), 0, *zflat]])
                keepout_count += 1
            if zone.get("disallow_vias"):
                structure_node.append(["via_keepout", QuotedStr(zname), ["polygon", QuotedStr(ly), 0, *zflat]])
                keepout_count += 1

    npth_count, keepout_count = _emit_specctra_drill_keepouts(
        ctx, copper_layers, single_sided, power_plane_layers, structure_node, keepout_count,
    )

    planes_exported = 0
    if not single_sided:
        for ly in copper_layers:
            if ly not in power_plane_layers:
                continue
            p_net, p_list = power_plane_layers[ly]
            for pour in p_list:
                poly_list = pour.get("filled_polygons") or (
                    [pour["points_mm"]] if len(pour.get("points_mm") or ()) >= 3 else []
                )
                for pts in poly_list:
                    if len(pts) < 3:
                        continue
                    pts_mm = [(float(pt[0]), float(pt[1])) for pt in pts]
                    pflat = _poly_mm_to_flat_dsn(pts_mm, close=True)
                    structure_node.append(
                        ["plane", QuotedStr(p_net), ["polygon", QuotedStr(ly), 0, *pflat]]
                    )
                    planes_exported += 1

    pad_fanout_clr = detect_pad_fanout_clearance(rules)
    def_c_mm = rules.clearance_mm("")
    if pad_fanout_clr is not None:
        def_c_mm = min(def_c_mm, pad_fanout_clr)
    def_w_u = max(1, _mm_to_u(rules.track_width_mm("")))
    def_c_u = max(1, _mm_to_u(def_c_mm))
    structure_node.append(["via", QuotedStr(def_via_ps)])
    structure_node.append(["rule", ["width", def_w_u], ["clearance", def_c_u]])
    return structure_node, keepout_count, npth_count, planes_exported, pad_fanout_clr


def _build_specctra_placement(ctx, copper_layers, padstack_by_key, padstack_nodes):
    image_nodes: list[list[Any]] = []
    image_by_sig: dict[tuple[Any, ...], str] = {}
    component_places: dict[str, list[tuple[str, int, int]]] = {}
    net_pins: dict[str, list[tuple[str, str]]] = {}
    used_refs: set[str] = set()

    for fp_idx, fp in enumerate(ctx["footprints"]):
        ref = str(fp.get("ref") or "").strip() or f"FP_{fp_idx + 1}"
        if ref in used_refs:
            ref = f"{ref}_{fp_idx + 1}"
        used_refs.add(ref)

        fx = float(fp["x_mm"])
        fy = float(fp["y_mm"])
        fx_u, fy_u = _xy_mm_to_dsn(fx, fy)
        fp_layer = str(fp.get("layer") or "F.Cu")

        pin_entries: list[tuple[str, str, int, int]] = []
        for pad in fp.get("pads") or ():
            if pad.get("is_npth"):
                continue
            pnum = str(pad.get("num") or "").strip()
            if not pnum:
                continue
            p_layers = _pad_copper_layers(pad, fp_layer, copper_layers)
            s_key, s_nodes = _pad_shape_spec(pad, p_layers)
            if s_key not in padstack_by_key:
                ps_id = f"Pad_{len(padstack_by_key) + 1}_{s_key[0]}"
                padstack_by_key[s_key] = ps_id
                padstack_nodes.append(["padstack", QuotedStr(ps_id), *s_nodes, ["attach", "off"]])
            ps_id = padstack_by_key[s_key]

            dx_u = _mm_to_u(float(pad["x_mm"]) - fx)
            dy_u = -_mm_to_u(float(pad["y_mm"]) - fy)
            pin_entries.append((ps_id, pnum, dx_u, dy_u))

            pnet = str(pad.get("net") or "")
            if pnet:
                net_pins.setdefault(pnet, []).append((ref, pnum))

        fp_spec = str(fp.get("footprint") or "Footprint").strip() or "Footprint"
        img_sig = (fp_spec, tuple(pin_entries))
        if img_sig not in image_by_sig:
            img_id = f"{fp_spec}#{len(image_by_sig) + 1}"
            image_by_sig[img_sig] = img_id
            img_node: list[Any] = ["image", QuotedStr(img_id)]
            for ps_id, pnum, dx_u, dy_u in pin_entries:
                img_node.append(["pin", QuotedStr(ps_id), QuotedStr(pnum), dx_u, dy_u])
            image_nodes.append(img_node)
        else:
            img_id = image_by_sig[img_sig]

        component_places.setdefault(img_id, []).append((ref, fx_u, fy_u))

    placement_node: list[Any] = ["placement"]
    for img_id, places in component_places.items():
        comp_node: list[Any] = ["component", QuotedStr(img_id)]
        for ref, fx_u, fy_u in places:
            comp_node.append(["place", QuotedStr(ref), fx_u, fy_u, "front", 0, ["lock_type", "position"]])
        placement_node.append(comp_node)
    return image_nodes, placement_node, net_pins


def _build_specctra_wiring(
    ctx, locked_nets, protect_existing, ripup_unlocked, rules, _ensure_via_padstack, def_via_ps,
):
    existing_copper_nets: set[str] = set()
    for seg in ctx["segments"]:
        if seg.get("net"):
            existing_copper_nets.add(str(seg["net"]))
    for via in ctx["vias"]:
        if via.get("net"):
            existing_copper_nets.add(str(via["net"]))

    locked_net_set = set(locked_nets or ())
    wiring_node: list[Any] = ["wiring"]
    wires_protected = 0
    wires_routed = 0
    wires_ripped = 0
    vias_protected = 0
    vias_routed = 0
    vias_ripped = 0
    wiring_nets: set[str] = set()

    for seg in ctx["segments"]:
        sname = str(seg.get("net") or "")
        if not sname:
            continue
        is_prot = bool(seg.get("locked")) or protect_existing or (sname in locked_net_set)
        if not is_prot and ripup_unlocked:
            wires_ripped += 1
            continue
        x1_u, y1_u = _xy_mm_to_dsn(float(seg["start"][0]), float(seg["start"][1]))
        x2_u, y2_u = _xy_mm_to_dsn(float(seg["end"][0]), float(seg["end"][1]))
        w_mm = float(seg.get("width_mm") or 0.0) or rules.track_width_mm(sname)
        w_u = max(1, _mm_to_u(w_mm))
        wtype = "protect" if is_prot else "route"
        wiring_node.append(
            [
                "wire",
                ["path", QuotedStr(str(seg["layer"])), w_u, x1_u, y1_u, x2_u, y2_u],
                ["net", QuotedStr(sname)],
                ["type", wtype],
            ]
        )
        wiring_nets.add(sname)
        if is_prot:
            wires_protected += 1
        else:
            wires_routed += 1

    for via in ctx["vias"]:
        vname = str(via.get("net") or "")
        if not vname:
            continue
        is_prot = bool(via.get("locked")) or protect_existing or (vname in locked_net_set)
        if not is_prot and ripup_unlocked:
            vias_ripped += 1
            continue
        vx_u, vy_u = _xy_mm_to_dsn(float(via["at"][0]), float(via["at"][1]))
        v_sz = float(via.get("size_mm") or 0.0)
        v_dr = float(via.get("drill_mm") or 0.0)
        if v_sz > 0.0:
            v_ps = _ensure_via_padstack(v_sz, v_dr if v_dr > 0.0 else 0.5 * v_sz)
        else:
            v_ps = def_via_ps
        vtype = "protect" if is_prot else "route"
        wiring_node.append(
            [
                "via",
                QuotedStr(v_ps),
                vx_u,
                vy_u,
                ["net", QuotedStr(vname)],
                ["type", vtype],
            ]
        )
        wiring_nets.add(vname)
        if is_prot:
            vias_protected += 1
        else:
            vias_routed += 1
    return wiring_node, wiring_nets, wires_protected, wires_routed, wires_ripped, vias_protected, vias_routed, vias_ripped, existing_copper_nets


def _build_specctra_network(single_sided, power_plane_layers, ctx, net_pins, wiring_nets, existing_copper_nets):
    plane_nets_set = {p_net for p_net, _ in power_plane_layers.values()} if not single_sided else set()
    exported_nets: list[str] = []
    seen_nets: set[str] = set()
    ordered_candidates = [n for n in ctx["nets"]["name_to_id"].keys() if n]
    for n in sorted(set(net_pins.keys()) | wiring_nets | plane_nets_set):
        if n and n not in seen_nets and n not in ordered_candidates:
            ordered_candidates.append(n)

    for nname in ordered_candidates:
        if not nname or nname in seen_nets:
            continue
        pins = net_pins.get(nname, [])
        if (
            len(pins) >= 2
            or (len(pins) >= 1 and nname in existing_copper_nets)
            or (nname in wiring_nets)
            or (nname in plane_nets_set)
        ):
            exported_nets.append(nname)
            seen_nets.add(nname)

    network_node: list[Any] = ["network"]
    for nname in exported_nets:
        pins = net_pins.get(nname, [])
        if pins:
            network_node.append(["net", QuotedStr(nname), ["pins", *[_format_dsn_pin_ref(r, p) for r, p in pins]]])
        else:
            network_node.append(["net", QuotedStr(nname)])
    return network_node, exported_nets


def _emit_specctra_classes(exported_nets, rules, _ensure_via_padstack, pad_fanout_clr, network_node):
    class_groups: dict[str, list[str]] = {}
    for nname in exported_nets:
        explicit = sorted(rules._explicit_classes(nname))
        nc_name = explicit[0] if explicit else "Default"
        class_groups.setdefault(nc_name, []).append(nname)

    class_base_clr: dict[str, float] = {}
    for nc_name, nc_nets in class_groups.items():
        w_mm = max(rules.track_width_mm(n) for n in nc_nets)
        raw_c_mm = max(rules.clearance_mm(n) for n in nc_nets)
        v_sizes_drills = [rules.via_spec(n) for n in nc_nets]
        v_sz = max(sz for sz, _ in v_sizes_drills)
        v_dr = max(dr for _, dr in v_sizes_drills)
        if v_sz <= v_dr:
            v_sz = _rf(v_dr + 0.3)
        via_ps = _ensure_via_padstack(v_sz, v_dr)

        if pad_fanout_clr is not None:
            base_c_mm = min(raw_c_mm, pad_fanout_clr)
            wire_c_mm = base_c_mm if nc_name.upper() in _DIFF_CLASS_NAMES else raw_c_mm
            rule_node: list[Any] = [
                "rule",
                ["width", max(1, _mm_to_u(w_mm))],
                ["clearance", max(1, _mm_to_u(base_c_mm))],
                [
                    "clearance",
                    max(1, _mm_to_u(base_c_mm)),
                    ["type", "smd_smd", "smd_wire", "smd_via", "smd_pin", "pin_pin", "pin_wire", "pin_via"],
                ],
                [
                    "clearance",
                    max(1, _mm_to_u(wire_c_mm)),
                    ["type", "wire_wire", "wire_via", "via_via"],
                ],
            ]
            class_base_clr[nc_name] = base_c_mm
        else:
            rule_node = [
                "rule",
                ["width", max(1, _mm_to_u(w_mm))],
                ["clearance", max(1, _mm_to_u(raw_c_mm))],
            ]
            class_base_clr[nc_name] = raw_c_mm

        network_node.append(
            [
                "class",
                QuotedStr(nc_name),
                *[QuotedStr(n) for n in nc_nets],
                ["circuit", ["use_via", QuotedStr(via_ps)]],
                rule_node,
            ]
        )

    class_class_count = 0
    sorted_classes = sorted(class_groups.keys())
    for idx_a in range(len(sorted_classes)):
        cls_a = sorted_classes[idx_a]
        nets_a = class_groups[cls_a]
        for idx_b in range(idx_a + 1, len(sorted_classes)):
            cls_b = sorted_classes[idx_b]
            nets_b = class_groups[cls_b]
            pair_c_mm = max(rules.clearance_mm(na, nb) for na in nets_a for nb in nets_b)
            if pad_fanout_clr is not None:
                if pair_c_mm > pad_fanout_clr + 1e-6:
                    pad_pair_c_mm = min(pair_c_mm, pad_fanout_clr)
                    network_node.append(
                        [
                            "class_class",
                            ["classes", QuotedStr(cls_a), QuotedStr(cls_b)],
                            [
                                "rule",
                                ["clearance", max(1, _mm_to_u(pad_pair_c_mm))],
                                [
                                    "clearance",
                                    max(1, _mm_to_u(pad_pair_c_mm)),
                                    ["type", "smd_smd", "smd_wire", "smd_via", "smd_pin", "pin_pin", "pin_wire", "pin_via"],
                                ],
                                ["clearance", max(1, _mm_to_u(pair_c_mm)), ["type", "wire_wire", "wire_via", "via_via"]],
                            ],
                        ]
                    )
                    class_class_count += 1
            else:
                base_pair = max(class_base_clr[cls_a], class_base_clr[cls_b])
                if pair_c_mm > base_pair + 1e-6:
                    network_node.append(
                        [
                            "class_class",
                            ["classes", QuotedStr(cls_a), QuotedStr(cls_b)],
                            ["rule", ["clearance", max(1, _mm_to_u(pair_c_mm))]],
                        ]
                    )
                    class_class_count += 1
    return class_groups, class_class_count


def _create_specctra_padstack_library(copper_layers):
    padstack_nodes: list[list[Any]] = []
    padstack_by_key: dict[tuple[Any, ...], str] = {}
    via_padstacks: dict[tuple[int, int], str] = {}

    def _ensure_via_padstack(size_mm: float, drill_mm: float) -> str:
        s_mm = size_mm if size_mm > 0.0 else 0.6
        d_mm = drill_mm if drill_mm > 0.0 else 0.3
        s_u = max(1, _mm_to_u(s_mm))
        d_u = max(1, _mm_to_u(d_mm))
        vkey = (s_u, d_u)
        if vkey in via_padstacks:
            return via_padstacks[vkey]
        ps_name = _via_padstack_name(s_mm, d_mm, copper_layers)
        if ps_name in via_padstacks.values():
            ps_name = f"{ps_name}_{len(via_padstacks) + 1}"
        ps_node: list[Any] = ["padstack", QuotedStr(ps_name)]
        for ly in copper_layers:
            ps_node.append(["shape", ["circle", QuotedStr(ly), s_u]])
        ps_node.append(["attach", "off"])
        padstack_nodes.append(ps_node)
        via_padstacks[vkey] = ps_name
        return ps_name
    return padstack_nodes, padstack_by_key, _ensure_via_padstack


def export_pcb_to_dsn(
    pcb_root: list,
    *,
    pcb_path: Path | None = None,
    pro_path: Path | None = None,
    dru_path: Path | None = None,
    contract: dict[str, Any] | None = None,
    protect_existing: bool = False,
    ripup_unlocked: bool = False,
    locked_nets: set[str] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Export a KiCad `.kicad_pcb` AST to a Specctra `.dsn` string and metadata summary."""
    ctx = extract_routing_context(pcb_root)
    rules = RoutingRules.from_sources(
        pcb_path,
        dru_path=dru_path,
        pro_path=pro_path,
        contract=contract,
    )

    copper_layers: list[str] = list(ctx["copper_layers"]) or ["F.Cu", "B.Cu"]
    single_sided = rules.is_single_sided_bcu()
    outline_pts_mm = _outline_polygon_mm(ctx)
    boundary_coords = _poly_mm_to_flat_dsn(outline_pts_mm, close=True)

    # Padstack registry (deduplicated)
    padstack_nodes, padstack_by_key, _ensure_via_padstack = _create_specctra_padstack_library(copper_layers)

    def_via_size, def_via_drill = rules.via_spec("")
    def_via_ps = _ensure_via_padstack(def_via_size, def_via_drill)

    # Identify single-net inner copper pours for Specctra (type power) + (plane ...) export.
    # Split planes (>1 distinct net on the same inner layer) remain (type signal) for safety.
    power_plane_layers = _find_specctra_power_planes(pcb_root, ctx, copper_layers)

    # 1. Structure
    structure_node, keepout_count, npth_count, planes_exported, pad_fanout_clr = _build_specctra_structure(
        copper_layers, power_plane_layers, single_sided, boundary_coords, rules, ctx, def_via_ps,
    )

    # 2. Placement & Library (images + padstacks)
    image_nodes, placement_node, net_pins = _build_specctra_placement(
        ctx, copper_layers, padstack_by_key, padstack_nodes,
    )

    # 3. Wiring (export existing segments & vias)
    wiring_node, wiring_nets, wires_protected, wires_routed, wires_ripped, vias_protected, vias_routed, vias_ripped, existing_copper_nets = _build_specctra_wiring(
        ctx, locked_nets, protect_existing, ripup_unlocked, rules, _ensure_via_padstack, def_via_ps,
    )

    # 4. Network & Classes
    network_node, exported_nets = _build_specctra_network(
        single_sided, power_plane_layers, ctx, net_pins, wiring_nets, existing_copper_nets,
    )

    class_groups, class_class_count = _emit_specctra_classes(
        exported_nets, rules, _ensure_via_padstack, pad_fanout_clr, network_node,
    )

    library_node: list[Any] = ["library", *image_nodes, *padstack_nodes]
    pcb_name = pcb_path.name if pcb_path is not None else "board.kicad_pcb"
    dsn_ast: list[Any] = [
        "pcb",
        QuotedStr(pcb_name),
        [
            "parser",
            ["string_quote", '"'],
            ["space_in_quoted_tokens", "on"],
            ["host_cad", QuotedStr("KiCad")],
            ["host_version", QuotedStr("8.0")],
        ],
        ["resolution", "um", 10],
        ["unit", "um"],
        structure_node,
        placement_node,
        library_node,
        network_node,
        wiring_node,
    ]

    meta: dict[str, Any] = {
        "resolution_unit": "um",
        "resolution_mult": 10,
        "copper_layers": copper_layers,
        "single_sided_bcu": single_sided,
        "footprints_exported": len(ctx["footprints"]),
        "images_exported": len(image_nodes),
        "padstacks_exported": len(padstack_nodes),
        "nets_exported": len(exported_nets),
        "net_names": exported_nets,
        "classes_exported": len(class_groups),
        "class_class_rules_exported": class_class_count,
        "planes_exported": planes_exported,
        "power_plane_layers": sorted(power_plane_layers.keys()) if not single_sided else [],
        "keepouts_exported": keepout_count,
        "npth_keepouts": npth_count,
        "wires_exported": wires_protected + wires_routed,
        "wires_protected": wires_protected,
        "wires_routed": wires_routed,
        "wires_ripped_up": wires_ripped,
        "vias_exported": vias_protected + vias_routed,
        "vias_protected": vias_protected,
        "vias_routed": vias_routed,
        "vias_ripped_up": vias_ripped,
    }
    return dump_specctra_sexp(dsn_ast) + "\n", meta


def _parse_ses_via_padstacks(
    library_out: list | None,
    unit: str,
    mult: float,
    default_via_layers: list[str],
) -> dict[str, tuple[float, float, list[str]]]:
    specs: dict[str, tuple[float, float, list[str]]] = {}
    if not library_out:
        return specs
    for ps_node in find_all_sub(library_out, "padstack"):
        if len(ps_node) < 2:
            continue
        ps_name = str(ps_node[1])
        size_mm: float | None = None
        layers: list[str] = []
        for shape_node in find_all_sub(ps_node, "shape"):
            for geom in shape_node[1:]:
                if not isinstance(geom, list) or len(geom) < 3:
                    continue
                gtag = str(geom[0]).lower()
                ly = str(geom[1])
                if ly not in layers and ly.endswith(".Cu"):
                    layers.append(ly)
                if gtag == "circle":
                    ok, val = _is_finite_float(geom[2])
                    if ok and val > 0.0:
                        cand = _rf(specctra_to_mm(val, unit, mult))
                        size_mm = cand if size_mm is None else max(size_mm, cand)
                elif gtag == "rect" and len(geom) >= 6:
                    ok1, x1 = _is_finite_float(geom[2])
                    ok2, y1 = _is_finite_float(geom[3])
                    ok3, x2 = _is_finite_float(geom[4])
                    ok4, y2 = _is_finite_float(geom[5])
                    if ok1 and ok2 and ok3 and ok4:
                        cand = _rf(specctra_to_mm(max(abs(x2 - x1), abs(y2 - y1)), unit, mult))
                        if cand > 0.0:
                            size_mm = cand if size_mm is None else max(size_mm, cand)

        drill_mm: float | None = None
        m = _VIA_NAME_RE.search(ps_name)
        if m:
            ps_unit = m.group(3).lower()
            if ps_unit in _UNIT_TO_MM:
                drill_mm = _rf(float(m.group(2)) * _UNIT_TO_MM[ps_unit])
                if size_mm is None:
                    size_mm = _rf(float(m.group(1)) * _UNIT_TO_MM[ps_unit])

        if size_mm is None:
            size_mm = 0.6
        if drill_mm is None or drill_mm <= 0.0:
            drill_mm = _rf(0.5 * size_mm)
        via_layers = (
            [layers[0], layers[-1]]
            if len(layers) >= 2
            else list(default_via_layers)
        )
        specs[ps_name] = (size_mm, drill_mm, via_layers)
    return specs


def _fallback_via_spec_from_name(
    ps_name: str,
    default_via_layers: list[str],
) -> tuple[float, float, list[str]]:
    m = _VIA_NAME_RE.search(ps_name)
    if m:
        ps_unit = m.group(3).lower()
        if ps_unit in _UNIT_TO_MM:
            sz = _rf(float(m.group(1)) * _UNIT_TO_MM[ps_unit])
            dr = _rf(float(m.group(2)) * _UNIT_TO_MM[ps_unit])
            if sz > 0.0 and dr > 0.0:
                return sz, dr, list(default_via_layers)
    return 0.6, 0.3, list(default_via_layers)


def _matches_locked_segment(
    layer: str,
    net_id: int,
    p1: tuple[float, float],
    p2: tuple[float, float],
    locked_segments: list[dict[str, Any]],
    tol_mm: float = 0.01,
) -> bool:
    for lseg in locked_segments:
        if lseg["net_id"] != net_id or lseg["layer"] != layer:
            continue
        ls = lseg["start"]
        le = lseg["end"]
        d_fwd = max(
            math.hypot(p1[0] - ls[0], p1[1] - ls[1]),
            math.hypot(p2[0] - le[0], p2[1] - le[1]),
        )
        if d_fwd <= tol_mm:
            return True
        d_rev = max(
            math.hypot(p1[0] - le[0], p1[1] - le[1]),
            math.hypot(p2[0] - ls[0], p2[1] - ls[1]),
        )
        if d_rev <= tol_mm:
            return True
    return False


def _matches_locked_via(
    net_id: int,
    pt: tuple[float, float],
    locked_vias: list[dict[str, Any]],
    tol_mm: float = 0.01,
) -> bool:
    for lvia in locked_vias:
        if lvia["net_id"] != net_id:
            continue
        lat = lvia["at"]
        if math.hypot(pt[0] - lat[0], pt[1] - lat[1]) <= tol_mm:
            return True
    return False


def _calibrate_ses_multiplier(
    ses_ast: list,
    ctx: dict[str, Any],
    unit: str,
    mult: float,
) -> float:
    """Detect and correct FreeRouting 2.6.x `SesNumbers.sessionScale` resolution over-scaling.

    FreeRouting 2.6.0 divides `.ses` coordinates by `communication.resolution` while still
    emitting the unscaled `(resolution <unit> <mult>)` header (e.g. writing 10x values under
    `(resolution um 10)`). Calibrating `(place ...)` coordinates against PCB footprints detects
    an exact integer factor (`k >= 2`) cleanly without affecting compliant `.ses` files.
    """
    placement_node = find_sub(ses_ast, "placement")
    if placement_node is None:
        return mult
    fp_xy = {
        str(fp["ref"]): (float(fp["x_mm"]), float(fp["y_mm"]))
        for fp in (ctx.get("footprints") or ())
        if fp.get("ref")
    }
    if not fp_xy:
        return mult

    ratios: list[float] = []
    for comp in find_all_sub(placement_node, "component"):
        for place in find_all_sub(comp, "place"):
            if len(place) < 4:
                continue
            ref = str(place[1])
            if ref not in fp_xy:
                continue
            ok_x, xv = _is_finite_float(place[2])
            ok_y, yv = _is_finite_float(place[3])
            if not (ok_x and ok_y):
                continue
            fx, fy = fp_xy[ref]
            if abs(fx) >= 1.0:
                sx_mm = specctra_to_mm(xv, unit, mult)
                if abs(sx_mm) > 0.0:
                    ratios.append(abs(sx_mm / fx))
            if abs(fy) >= 1.0:
                sy_mm = -specctra_to_mm(yv, unit, mult)
                if abs(sy_mm) > 0.0:
                    ratios.append(abs(sy_mm / fy))
    if not ratios:
        return mult
    ratios.sort()
    med = ratios[len(ratios) // 2]
    if med > 1.5:
        k = int(round(med))
        if k >= 2 and all(abs(r - k) <= 0.02 * k for r in ratios):
            return float(mult) * float(k)
    return mult


def _read_specctra_net_routes(ctx, network_out, name_to_id, unit, mult, keep_locked, via_specs, default_via_layers):
    locked_segments = [s for s in ctx["segments"] if s["locked"]]
    locked_vias = [v for v in ctx["vias"] if v["locked"]]

    imported_nets: set[str] = set()
    unknown_nets: list[str] = []
    unknown_seen: set[str] = set()
    new_nodes: list[list[Any]] = []
    segments_added = 0
    vias_added = 0

    for net_node in find_all_sub(network_out, "net"):
        if len(net_node) < 2:
            continue
        net_name = str(net_node[1])
        if net_name not in name_to_id:
            if net_name not in unknown_seen:
                unknown_seen.add(net_name)
                unknown_nets.append(net_name)
            continue
        net_id = int(name_to_id[net_name])
        imported_nets.add(net_name)

        for wire_node in find_all_sub(net_node, "wire"):
            type_sub = find_sub(wire_node, "type")
            wtype = str(type_sub[1]).lower() if type_sub and len(type_sub) >= 2 else ""
            is_protected = wtype in ("protect", "fix")

            path_sub = find_sub(wire_node, "path")
            if path_sub is None or len(path_sub) < 7:
                continue
            layer = str(path_sub[1])
            ok_w, w_raw = _is_finite_float(path_sub[2])
            if not ok_w or w_raw <= 0.0:
                continue
            width_mm = _rf(specctra_to_mm(w_raw, unit, mult))
            coords = path_sub[3:]
            if len(coords) % 2 != 0:
                coords = coords[:-1]

            pts_mm: list[tuple[float, float]] = []
            for k in range(0, len(coords), 2):
                ok_x, xv = _is_finite_float(coords[k])
                ok_y, yv = _is_finite_float(coords[k + 1])
                if not (ok_x and ok_y):
                    continue
                x_mm = _rf(specctra_to_mm(xv, unit, mult))
                y_mm = _rf(-specctra_to_mm(yv, unit, mult))
                pts_mm.append((x_mm, y_mm))

            for k in range(len(pts_mm) - 1):
                p1, p2 = pts_mm[k], pts_mm[k + 1]
                if math.hypot(p2[0] - p1[0], p2[1] - p1[1]) < 1e-4:
                    continue
                if keep_locked and _matches_locked_segment(
                    layer, net_id, p1, p2, locked_segments
                ):
                    continue
                new_nodes.append(
                    make_segment_node(
                        p1,
                        p2,
                        width_mm,
                        layer,
                        net_id,
                        locked=False if keep_locked else is_protected,
                    )
                )
                segments_added += 1

        for via_node in find_all_sub(net_node, "via"):
            if len(via_node) < 4:
                continue
            ps_name = str(via_node[1])
            ok_x, xv = _is_finite_float(via_node[2])
            ok_y, yv = _is_finite_float(via_node[3])
            if not (ok_x and ok_y):
                continue
            vx_mm = _rf(specctra_to_mm(xv, unit, mult))
            vy_mm = _rf(-specctra_to_mm(yv, unit, mult))

            type_sub = find_sub(via_node, "type")
            vtype = str(type_sub[1]).lower() if type_sub and len(type_sub) >= 2 else ""
            is_protected = vtype in ("protect", "fix")

            if keep_locked and _matches_locked_via(
                net_id, (vx_mm, vy_mm), locked_vias
            ):
                continue

            sz_mm, dr_mm, v_layers = via_specs.get(ps_name) or _fallback_via_spec_from_name(
                ps_name, default_via_layers
            )
            new_nodes.append(
                make_via_node(
                    (vx_mm, vy_mm),
                    sz_mm,
                    dr_mm,
                    v_layers,
                    net_id,
                    locked=False if keep_locked else is_protected,
                )
            )
            vias_added += 1
    return locked_segments, locked_vias, imported_nets, unknown_nets, new_nodes, segments_added, vias_added


def import_ses_into_pcb(
    pcb_root: list,
    ses_text: str,
    *,
    keep_locked: bool = True,
    replace_routed_nets: bool = True,
) -> dict[str, Any]:
    """Import routed wires and vias from a Specctra `.ses` file into a KiCad `.kicad_pcb` AST."""
    ses_ast = parse_specctra_sexp(ses_text)
    if not ses_ast:
        raise ValueError("Empty Specctra .ses input")

    routes_node = ses_ast if ses_ast[0] == "routes" else find_sub(ses_ast, "routes")
    if routes_node is None:
        raise ValueError("Specctra .ses is missing (routes ...) section")

    res_sub = find_sub(routes_node, "resolution") or find_sub(ses_ast, "resolution")
    if res_sub and len(res_sub) >= 3:
        unit = str(res_sub[1])
        ok_m, m_val = _is_finite_float(res_sub[2])
        if not ok_m or m_val <= 0.0:
            raise ValueError(f"Invalid resolution multiplier in .ses: {res_sub[2]!r}")
        mult = m_val
    else:
        unit, mult = "um", 10.0

    ctx = extract_routing_context(pcb_root)
    mult = _calibrate_ses_multiplier(ses_ast, ctx, unit, mult)
    name_to_id: dict[str, int] = ctx["nets"]["name_to_id"]
    copper_layers: list[str] = ctx["copper_layers"] or ["F.Cu", "B.Cu"]
    default_via_layers = (
        [copper_layers[0], copper_layers[-1]]
        if len(copper_layers) >= 2
        else ["F.Cu", "B.Cu"]
    )

    library_out = find_sub(routes_node, "library_out")
    via_specs = _parse_ses_via_padstacks(library_out, unit, mult, default_via_layers)

    network_out = find_sub(routes_node, "network_out")
    if network_out is None:
        raise ValueError("Specctra .ses is missing (network_out ...) section")

    locked_segments, locked_vias, imported_nets, unknown_nets, new_nodes, segments_added, vias_added = _read_specctra_net_routes(
        ctx, network_out, name_to_id, unit, mult, keep_locked, via_specs, default_via_layers,
    )

    # Remove replaced segments/vias while preserving all zones, footprints, other nets, and locked copper.
    remove_indices: set[int] = set()
    unlocked_replaced = 0
    if replace_routed_nets and imported_nets:
        for seg in ctx["segments"]:
            if seg["net"] in imported_nets and (not keep_locked or not seg["locked"]):
                remove_indices.add(int(seg["index"]))
                unlocked_replaced += 1
        for via in ctx["vias"]:
            if via["net"] in imported_nets and (not keep_locked or not via["locked"]):
                remove_indices.add(int(via["index"]))
                unlocked_replaced += 1

    kept_nodes = [item for idx, item in enumerate(pcb_root) if idx not in remove_indices]
    pcb_root[:] = kept_nodes + new_nodes

    locked_preserved = sum(1 for s in locked_segments if int(s["index"]) not in remove_indices) + sum(
        1 for v in locked_vias if int(v["index"]) not in remove_indices
    )

    return {
        "nets_imported": len(imported_nets),
        "segments_added": segments_added,
        "vias_added": vias_added,
        "locked_total_before": len(locked_segments) + len(locked_vias),
        "locked_preserved": locked_preserved,
        "unlocked_replaced": unlocked_replaced,
        "unknown_nets": unknown_nets,
    }


__all__ = [
    "dump_specctra_sexp",
    "export_pcb_to_dsn",
    "import_ses_into_pcb",
    "parse_specctra_sexp",
    "parse_specctra_sexp_all",
    "specctra_to_mm",
]
