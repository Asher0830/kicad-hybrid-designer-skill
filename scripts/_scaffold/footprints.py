"""KiCad footprint library discovery, parametric fallback, and AST adaptation."""

from __future__ import annotations

import copy
import glob
import math
import os
import re
from pathlib import Path
from typing import Any

if __package__ == "scripts._scaffold":
    from .._kicad_env import _version_sort_key
    from .._sexp import QuotedStr, find_sub
else:
    from _kicad_env import _version_sort_key
    from _sexp import QuotedStr, find_sub

from .contract import _SMD_2PIN_PRESETS, _rf, _sort_pin_key, new_uuid

_ENV_FP_DIR_RE = re.compile(r"^KICAD(\d*)_FOOTPRINT_DIR$", re.IGNORECASE)


def find_footprint_dirs(explicit_dirs: list[str | Path] | str | Path | None = None) -> list[Path]:
    """Discover KiCad footprint library directories across Windows, macOS, and Linux."""
    dirs: list[Path] = []
    seen: set[Path] = set()

    def _add(p: Path) -> None:
        try:
            resolved = p.resolve()
        except OSError:
            resolved = p
        if resolved.exists() and resolved.is_dir() and resolved not in seen:
            seen.add(resolved)
            dirs.append(resolved)

    if explicit_dirs is not None:
        items = [explicit_dirs] if isinstance(explicit_dirs, (str, Path)) else list(explicit_dirs)
        for item in items:
            _add(Path(item))

    env_matches: list[tuple[int, str, str]] = []
    for key, val in os.environ.items():
        m = _ENV_FP_DIR_RE.match(key)
        if m and val:
            ver = int(m.group(1)) if m.group(1) else 0
            env_matches.append((ver, key, val))
    env_matches.sort(key=lambda t: (t[0], t[1]), reverse=True)
    for _, _, raw_val in env_matches:
        for part in raw_val.split(os.pathsep):
            if part.strip():
                _add(Path(part.strip()))

    std_patterns = [
        # Windows
        r"C:\Program Files\KiCad\*\share\kicad\footprints",
        r"C:\Program Files (x86)\KiCad\*\share\kicad\footprints",
        str(Path.home() / "AppData" / "Local" / "Programs" / "KiCad" / "*" / "share" / "kicad" / "footprints"),
        # Linux (system, Flatpak, Homebrew)
        "/usr/share/kicad/footprints",
        "/usr/local/share/kicad/footprints",
        "/usr/share/kicad-nightly/footprints",
        "/var/lib/flatpak/app/org.kicad.KiCad/*/active/files/share/kicad/footprints",
        str(Path.home() / ".local" / "share" / "kicad" / "*" / "footprints"),
        # macOS (KiCad.app bundles & Homebrew)
        "/Applications/KiCad/KiCad.app/Contents/SharedSupport/footprints",
        "/Applications/KiCad*/KiCad.app/Contents/SharedSupport/footprints",
        "/opt/homebrew/share/kicad/footprints",
    ]
    for pat in std_patterns:
        for match in sorted(glob.glob(pat), key=_version_sort_key, reverse=True):
            _add(Path(match))

    return dirs


_LIB_DIR_ALIASES: dict[str, tuple[str, ...]] = {
    "Connector_Video": ("Connector_HDMI",),
    "Connector_HDMI": ("Connector_Video",),
}


def resolve_footprint_file(fp_spec: str, search_dirs: list[Path]) -> Path | None:
    """Resolve 'Lib:Footprint', 'Footprint', or a direct '.kicad_mod' path to an existing file."""
    spec = fp_spec.strip()
    if not spec:
        return None
    direct = Path(spec)
    if direct.suffix.lower() == ".kicad_mod" and direct.is_file():
        return direct.resolve()
    if ":" in spec:
        lib_name, fp_name = spec.split(":", 1)
    else:
        lib_name, fp_name = None, spec

    if not fp_name:
        return None

    lib_candidates = (lib_name, *_LIB_DIR_ALIASES.get(lib_name, ())) if lib_name is not None else (None,)
    for cand_lib in lib_candidates:
        for d in search_dirs:
            if not d.is_dir():
                continue
            if d.name.endswith(".pretty"):
                if cand_lib is None or d.stem == cand_lib:
                    cand = d / f"{fp_name}.kicad_mod"
                    if cand.is_file():
                        return cand
            else:
                if cand_lib is not None:
                    cand = d / f"{cand_lib}.pretty" / f"{fp_name}.kicad_mod"
                    if cand.is_file():
                        return cand
                else:
                    for pretty_dir in sorted(d.glob("*.pretty")):
                        cand = pretty_dir / f"{fp_name}.kicad_mod"
                        if cand.is_file():
                            return cand
    return None


def _flip_layer_name(layer: str) -> str:
    if layer.startswith("F."):
        return "B." + layer[2:]
    if layer.startswith("B."):
        return "F." + layer[2:]
    return layer


def _flip_node_layers_recursive(node: Any) -> None:
    if not isinstance(node, list) or not node:
        return
    tag = node[0]
    if tag in ("layer", "layers"):
        for idx in range(1, len(node)):
            if isinstance(node[idx], str):
                flipped = _flip_layer_name(str(node[idx]))
                node[idx] = QuotedStr(flipped) if isinstance(node[idx], QuotedStr) else flipped
    else:
        for child in node[1:]:
            if isinstance(child, list):
                _flip_node_layers_recursive(child)


def _negate_y_in_geom_recursive(node: Any) -> None:
    if not isinstance(node, list) or not node:
        return
    tag = node[0]
    if tag in ("start", "end", "mid", "center", "xy") and len(node) >= 3:
        if not isinstance(node[2], bool):
            try:
                node[2] = _rf(-float(node[2]))
            except (TypeError, ValueError):
                pass
    else:
        for child in node[1:]:
            if isinstance(child, list):
                _negate_y_in_geom_recursive(child)


def _ensure_justify_mirror(node: list) -> None:
    effects = find_sub(node, "effects")
    if effects is None:
        node.append(["effects", ["font", ["size", 1.0, 1.0], ["thickness", 0.15]], ["justify", "mirror"]])
        return
    justify = find_sub(effects, "justify")
    if justify is None:
        effects.append(["justify", "mirror"])
    elif not any(str(tok) == "mirror" for tok in justify[1:]):
        justify.append("mirror")


def _transform_child_at(at_node: list | None, rot_deg: float, is_back: bool) -> None:
    if not isinstance(at_node, list) or len(at_node) < 3:
        return
    if not isinstance(at_node[2], bool):
        try:
            ly = float(at_node[2])
            at_node[2] = _rf(-ly if is_back else ly)
        except (TypeError, ValueError):
            pass

    local_rot = 0.0
    has_rot_slot = False
    rot_idx = 3
    if len(at_node) >= 4 and not isinstance(at_node[3], bool):
        try:
            local_rot = float(at_node[3])
            has_rot_slot = True
        except (TypeError, ValueError):
            local_rot = 0.0

    if is_back:
        local_rot = -local_rot
    new_rot = _rf((local_rot + rot_deg) % 360.0)
    if new_rot >= 360.0:
        new_rot = 0.0

    if has_rot_slot:
        at_node[rot_idx] = new_rot
    elif abs(new_rot) > 1e-9:
        at_node.insert(3, new_rot)


def _ensure_uuid_child(node: list) -> None:
    uuid_sub = find_sub(node, "uuid")
    if uuid_sub is not None and len(uuid_sub) >= 2:
        uuid_sub[1] = new_uuid()
    else:
        node.append(["uuid", new_uuid()])


def _ensure_property_hidden(node: list) -> None:
    """Ensure a KiCad footprint property or fp_text node is hidden (works on KiCad 8/9/10)."""
    tag = str(node[0]) if node else ""
    if tag == "property":
        for sub in node[1:]:
            if isinstance(sub, list) and sub and sub[0] == "hide":
                if len(sub) >= 2:
                    sub[1] = "yes"
                else:
                    sub.append("yes")
                return
        # Insert before effects/uuid when present so S-exp layout stays idiomatic
        insert_at = len(node)
        for idx, sub in enumerate(node[1:], start=1):
            if isinstance(sub, list) and sub and sub[0] in ("uuid", "effects"):
                insert_at = idx
                break
        node.insert(insert_at, ["hide", "yes"])
    elif tag == "fp_text":
        for sub in node[1:]:
            if sub == "hide" or (isinstance(sub, list) and sub and sub[0] == "hide"):
                return
        eff = find_sub(node, "effects")
        if eff is not None:
            for sub in eff[1:]:
                if sub == "hide" or (isinstance(sub, list) and sub and sub[0] == "hide"):
                    return
            eff.append(["hide", "yes"])
        else:
            node.append(["effects", ["font", ["size", 0.8, 0.8], ["thickness", 0.15]], ["hide", "yes"]])


def _normalize_reference_font(node: list, *, size: float = 0.8, thickness: float = 0.15) -> None:
    """Scale Reference silkscreen font down to compact SMT size (0.8x0.8mm, 0.15mm stroke)."""
    eff = find_sub(node, "effects")
    if eff is None:
        node.append(["effects", ["font", ["size", size, size], ["thickness", thickness]]])
        return
    font = find_sub(eff, "font")
    if font is None:
        eff.insert(1, ["font", ["size", size, size], ["thickness", thickness]])
        return
    sz = find_sub(font, "size")
    if sz is not None and len(sz) >= 3:
        sz[1] = size
        sz[2] = size
    else:
        font.append(["size", size, size])
    th = find_sub(font, "thickness")
    if th is not None and len(th) >= 2:
        th[1] = thickness
    else:
        font.append(["thickness", thickness])


def _make_property_node(
    name: str,
    value: str,
    x: float,
    y: float,
    layer: str,
    *,
    hide: bool = False,
    size: float = 0.8,
) -> list:
    node: list[Any] = [
        "property",
        QuotedStr(name),
        QuotedStr(value),
        ["at", _rf(x), _rf(y), 0],
        ["layer", QuotedStr(layer)],
    ]
    if hide:
        node.append(["hide", "yes"])
    node.append(["uuid", new_uuid()])
    node.append(["effects", ["font", ["size", size, size], ["thickness", 0.15]]])
    return node


def _build_mounting_hole_if_needed(is_mounting_hole, display_name, pins, pad_mm, drill_mm):
    if is_mounting_hole or ("mountinghole" in display_name.lower() and len(pins) <= 1):
        eff_pad = pad_mm if pad_mm is not None else drill_mm
        is_pth = bool(pins) or eff_pad > drill_mm + 1e-6
        crtyd_r = _rf(max(drill_mm, eff_pad) * 0.5 + 1.85)
        hole_r = _rf(drill_mm)
        pad_num = next(iter(pins), "1") if is_pth else ""
        pad_type = "thru_hole" if is_pth else "np_thru_hole"
        pad_node: list[Any] = [
            "pad",
            QuotedStr(pad_num),
            pad_type,
            "circle",
            ["at", 0, 0],
            ["size", _rf(eff_pad), _rf(eff_pad)],
            ["drill", _rf(drill_mm)],
            ["layers", QuotedStr("*.Cu"), QuotedStr("*.Mask")],
        ]
        return [
            "footprint",
            QuotedStr(display_name),
            ["layer", QuotedStr("F.Cu")],
            _make_property_node("Reference", "REF**", 0, -(crtyd_r + 0.7), "F.SilkS", size=0.8),
            _make_property_node("Value", display_name, 0, crtyd_r + 0.7, "F.Fab", hide=True, size=0.8),
            ["attr", "exclude_from_pos_files", "exclude_from_bom"],
            [
                "fp_circle",
                ["center", 0, 0],
                ["end", hole_r, 0],
                ["stroke", ["width", 0.15], ["type", "solid"]],
                ["fill", "no"],
                ["layer", QuotedStr("Cmts.User")],
            ],
            [
                "fp_circle",
                ["center", 0, 0],
                ["end", crtyd_r, 0],
                ["stroke", ["width", 0.05], ["type", "solid"]],
                ["fill", "no"],
                ["layer", QuotedStr("F.CrtYd")],
            ],
            pad_node,
        ]


def _build_fiducial_if_needed(fp_upper, pins, display_name):
    if "FIDUCIAL" in fp_upper and len(pins) <= 1:
        fid_pin = next(iter(pins.keys()), "")
        return [
            "footprint",
            QuotedStr(display_name),
            ["layer", QuotedStr("F.Cu")],
            _make_property_node("Reference", "REF**", 0, -2.0, "F.SilkS", size=0.8),
            _make_property_node("Value", display_name, 0, 2.0, "F.Fab", hide=True, size=0.8),
            ["attr", "smd", "exclude_from_pos_files", "exclude_from_bom"],
            [
                "fp_circle",
                ["center", 0, 0],
                ["end", 1.25, 0],
                ["stroke", ["width", 0.05], ["type", "solid"]],
                ["fill", "no"],
                ["layer", QuotedStr("F.CrtYd")],
            ],
            [
                "pad",
                QuotedStr(fid_pin),
                "smd",
                "circle",
                ["at", 0, 0],
                ["size", 1.0, 1.0],
                ["layers", QuotedStr("F.Cu"), QuotedStr("F.Mask")],
            ],
        ]


def _build_two_pin_if_needed(pin_list, is_tht_conn, is_ic_pkg, fp_upper, display_name):
    if len(pin_list) == 2 and not is_tht_conn and not is_ic_pkg:
        preset = _SMD_2PIN_PRESETS["0805"]
        for pkg_key, pkg_vals in _SMD_2PIN_PRESETS.items():
            if pkg_key in fp_upper:
                preset = pkg_vals
                break
        hp, pw, ph, bw, bh = preset
        cx_pad = _rf(hp + pw * 0.5 + 0.25)
        cy_pad = _rf(max(ph * 0.5, bh) + 0.25)
        return [
            "footprint",
            QuotedStr(display_name),
            ["layer", QuotedStr("F.Cu")],
            _make_property_node("Reference", "REF**", 0, -(cy_pad + 0.7), "F.SilkS", size=0.8),
            _make_property_node("Value", display_name, 0, cy_pad + 0.7, "F.Fab", hide=True, size=0.8),
            ["attr", "smd"],
            [
                "fp_rect",
                ["start", -bw, -bh],
                ["end", bw, bh],
                ["stroke", ["width", 0.1], ["type", "solid"]],
                ["fill", "no"],
                ["layer", QuotedStr("F.Fab")],
            ],
            [
                "fp_line",
                ["start", -bw * 0.4, -bh - 0.15],
                ["end", bw * 0.4, -bh - 0.15],
                ["stroke", ["width", 0.12], ["type", "solid"]],
                ["layer", QuotedStr("F.SilkS")],
            ],
            [
                "fp_line",
                ["start", -bw * 0.4, bh + 0.15],
                ["end", bw * 0.4, bh + 0.15],
                ["stroke", ["width", 0.12], ["type", "solid"]],
                ["layer", QuotedStr("F.SilkS")],
            ],
            [
                "fp_rect",
                ["start", -cx_pad, -cy_pad],
                ["end", cx_pad, cy_pad],
                ["stroke", ["width", 0.05], ["type", "solid"]],
                ["fill", "no"],
                ["layer", QuotedStr("F.CrtYd")],
            ],
            [
                "pad",
                QuotedStr(pin_list[0]),
                "smd",
                "roundrect",
                ["at", -hp, 0],
                ["size", pw, ph],
                ["layers", QuotedStr("F.Cu"), QuotedStr("F.Mask"), QuotedStr("F.Paste")],
                ["roundrect_rratio", 0.25],
            ],
            [
                "pad",
                QuotedStr(pin_list[1]),
                "smd",
                "roundrect",
                ["at", hp, 0],
                ["size", pw, ph],
                ["layers", QuotedStr("F.Cu"), QuotedStr("F.Mask"), QuotedStr("F.Paste")],
                ["roundrect_rratio", 0.25],
            ],
        ]


def _build_package_pad_specs(pin_list, fp_upper, is_tht_conn):
    pad_specs: list[tuple[str, str, str, float, float, float, float, float]] = []
    n_pins = len(pin_list)

    if any(tok in fp_upper for tok in ("QFP", "QFN", "TQFP", "LQFP")) and n_pins >= 4:
        pitch = 0.8 if "TQFP" in fp_upper else 0.5
        per_side = math.ceil(n_pins / 4.0)
        span = max(per_side - 1, 1) * pitch
        offset = _rf(span * 0.5 + 1.8)
        pw_s, ph_s = 1.2, max(0.28, pitch * 0.6)
        for idx, pnum in enumerate(pin_list):
            side = idx // per_side
            pos = idx % per_side
            along = _rf((pos - (per_side - 1) * 0.5) * pitch)
            if side == 0:
                pad_specs.append((pnum, "smd", "roundrect", -offset, along, pw_s, ph_s, 0.0))
            elif side == 1:
                pad_specs.append((pnum, "smd", "roundrect", along, offset, ph_s, pw_s, 0.0))
            elif side == 2:
                pad_specs.append((pnum, "smd", "roundrect", offset, -along, pw_s, ph_s, 0.0))
            else:
                pad_specs.append((pnum, "smd", "roundrect", -along, -offset, ph_s, pw_s, 0.0))
        attr_tokens = ["smd"]
        body_hw = _rf(max(offset - 1.0, 1.0))
        body_hh = body_hw
    elif is_tht_conn:
        if "DIP" in fp_upper and n_pins >= 4:
            left_n = (n_pins + 1) // 2
            pitch = 2.54
            row_x = 3.81
            for idx, pnum in enumerate(pin_list):
                if idx < left_n:
                    px = -row_x
                    py = _rf((idx - (left_n - 1) * 0.5) * pitch)
                else:
                    r_idx = idx - left_n
                    right_n = n_pins - left_n
                    px = row_x
                    py = _rf(((right_n - 1) * 0.5 - r_idx) * pitch)
                shape = "rect" if idx == 0 else "oval"
                pad_specs.append((pnum, "thru_hole", shape, px, py, 1.6, 1.6, 0.8))
            body_hw = 2.8
            body_hh = _rf(max(left_n - 1, 1) * pitch * 0.5 + 1.2)
        elif re.search(r"2X\d+", fp_upper) and n_pins >= 4:
            rows = (n_pins + 1) // 2
            pitch = 2.54
            for idx, pnum in enumerate(pin_list):
                col = idx % 2
                row = idx // 2
                px = -1.27 if col == 0 else 1.27
                py = _rf((row - (rows - 1) * 0.5) * pitch)
                shape = "rect" if idx == 0 else "oval"
                pad_specs.append((pnum, "thru_hole", shape, px, py, 1.7, 1.7, 1.0))
            body_hw = 2.54
            body_hh = _rf(max(rows - 1, 1) * pitch * 0.5 + 1.27)
        else:
            pitch = 2.54
            for idx, pnum in enumerate(pin_list):
                py = _rf((idx - (n_pins - 1) * 0.5) * pitch)
                shape = "rect" if idx == 0 else "oval"
                pad_specs.append((pnum, "thru_hole", shape, 0.0, py, 1.7, 1.7, 1.0))
            body_hw = 1.27
            body_hh = _rf(max(n_pins - 1, 1) * pitch * 0.5 + 1.27)
        attr_tokens = ["through_hole"]
    elif n_pins == 1:
        pad_specs.append((pin_list[0], "smd", "rect", 0.0, 0.0, 1.5, 1.5, 0.0))
        attr_tokens = ["smd"]
        body_hw, body_hh = 0.75, 0.75
    else:
        pitch = 0.65 if any(tok in fp_upper for tok in ("TSSOP", "MSOP", "SSOP")) else 1.27
        left_n = (n_pins + 1) // 2
        row_x = 2.5
        pw_s, ph_s = 1.6, max(0.35, min(0.6, pitch * 0.55))
        for idx, pnum in enumerate(pin_list):
            if idx < left_n:
                px = -row_x
                py = _rf((idx - (left_n - 1) * 0.5) * pitch)
            else:
                r_idx = idx - left_n
                right_n = n_pins - left_n
                px = row_x
                py = _rf(((right_n - 1) * 0.5 - r_idx) * pitch)
            pad_specs.append((pnum, "smd", "roundrect", px, py, pw_s, ph_s, 0.0))
        attr_tokens = ["smd"]
        body_hw = 1.6
        body_hh = _rf(max(left_n - 1, 1) * pitch * 0.5 + 0.6)
    return pad_specs, body_hw, body_hh, attr_tokens


def build_parametric_footprint_ast(
    fp_spec: str,
    pins: dict[str, str],
    *,
    is_mounting_hole: bool = False,
    drill_mm: float = 3.2,
    pad_mm: float | None = None,
) -> list:
    """Generate a KiCad .kicad_mod-equivalent S-expression AST on F.Cu."""
    display_name = fp_spec or "Custom:Parametric"
    if (special := _build_mounting_hole_if_needed(is_mounting_hole, display_name, pins, pad_mm, drill_mm)) is not None:
        return special

    fp_upper = display_name.upper()
    if (special := _build_fiducial_if_needed(fp_upper, pins, display_name)) is not None:
        return special

    pin_list = sorted(pins.keys(), key=_sort_pin_key)
    if not pin_list:
        pin_list = ["1"]

    is_tht_conn = any(tok in fp_upper for tok in ("PINHEADER", "CONN", "HEADER", "SOCKET", "JST", "TERMINAL", "DIP", "THT"))
    is_ic_pkg = any(tok in fp_upper for tok in ("SOIC", "SOP", "TSSOP", "MSOP", "SSOP", "QFN", "DFN", "QFP", "LQFP", "TQFP", "BGA", "SOT"))

    if (special := _build_two_pin_if_needed(pin_list, is_tht_conn, is_ic_pkg, fp_upper, display_name)) is not None:
        return special

    pad_specs, body_hw, body_hh, attr_tokens = _build_package_pad_specs(pin_list, fp_upper, is_tht_conn)

    min_x = min(p[3] - p[5] * 0.5 for p in pad_specs)
    max_x = max(p[3] + p[5] * 0.5 for p in pad_specs)
    min_y = min(p[4] - p[6] * 0.5 for p in pad_specs)
    max_y = max(p[4] + p[6] * 0.5 for p in pad_specs)
    cy_min_x = _rf(min(min_x, -body_hw) - 0.3)
    cy_max_x = _rf(max(max_x, body_hw) + 0.3)
    cy_min_y = _rf(min(min_y, -body_hh) - 0.3)
    cy_max_y = _rf(max(max_y, body_hh) + 0.3)

    fp_ast: list[Any] = [
        "footprint",
        QuotedStr(display_name),
        ["layer", QuotedStr("F.Cu")],
        _make_property_node("Reference", "REF**", 0, cy_min_y - 0.7, "F.SilkS", size=0.8),
        _make_property_node("Value", display_name, 0, cy_max_y + 0.7, "F.Fab", hide=True, size=0.8),
        ["attr", *attr_tokens],
        [
            "fp_rect",
            ["start", -body_hw, -body_hh],
            ["end", body_hw, body_hh],
            ["stroke", ["width", 0.1], ["type", "solid"]],
            ["fill", "no"],
            ["layer", QuotedStr("F.Fab")],
        ],
        [
            "fp_rect",
            ["start", cy_min_x, cy_min_y],
            ["end", cy_max_x, cy_max_y],
            ["stroke", ["width", 0.05], ["type", "solid"]],
            ["fill", "no"],
            ["layer", QuotedStr("F.CrtYd")],
        ],
    ]

    for pnum, ptype, pshape, px, py, pw, ph, pdrill in pad_specs:
        pad_node = [
            "pad",
            QuotedStr(pnum),
            ptype,
            pshape,
            ["at", _rf(px), _rf(py)],
            ["size", _rf(pw), _rf(ph)],
        ]
        if ptype == "thru_hole":
            pad_node.append(["drill", _rf(pdrill)])
            pad_node.append(["layers", QuotedStr("*.Cu"), QuotedStr("*.Mask")])
        else:
            pad_node.append(["layers", QuotedStr("F.Cu"), QuotedStr("F.Mask"), QuotedStr("F.Paste")])
            if pshape == "roundrect":
                pad_node.append(["roundrect_rratio", 0.25])
        fp_ast.append(pad_node)

    return fp_ast


def _adapt_footprint_children(
    out, ref, value, fp_display, datasheet, lcsc, mpn, rot_deg, is_back, new_children, dnp, pins, net_to_id,
):
    seen_props: set[str] = set()
    seen_attr = False

    for child in out[2:]:
        if not isinstance(child, list) or not child:
            continue
        ctag = child[0]
        if ctag in ("version", "generator", "generator_version", "embedded_fonts", "layer", "uuid", "at", "locked", "path"):
            continue

        if ctag == "property":
            pname = str(child[1]) if len(child) >= 2 else ""
            if len(child) >= 3:
                if pname == "Reference":
                    child[2] = QuotedStr(ref)
                    _normalize_reference_font(child, size=0.8, thickness=0.15)
                    seen_props.add("Reference")
                elif pname == "Value":
                    child[2] = QuotedStr(value)
                    _ensure_property_hidden(child)
                    seen_props.add("Value")
                elif pname == "Footprint":
                    child[2] = QuotedStr(fp_display)
                    seen_props.add("Footprint")
                elif pname == "Datasheet" and datasheet:
                    child[2] = QuotedStr(datasheet)
                    seen_props.add("Datasheet")
                elif pname == "LCSC" and lcsc:
                    child[2] = QuotedStr(lcsc)
                    seen_props.add("LCSC")
                elif pname == "MPN" and mpn:
                    child[2] = QuotedStr(mpn)
                    seen_props.add("MPN")
                if isinstance(child[1], str):
                    child[1] = QuotedStr(pname)
            _transform_child_at(find_sub(child, "at"), rot_deg, is_back)
            if is_back:
                _flip_node_layers_recursive(child)
                _ensure_justify_mirror(child)
            _ensure_uuid_child(child)
            new_children.append(child)
        elif ctag == "fp_text":
            ftype = str(child[1]) if len(child) >= 2 else ""
            if len(child) >= 3:
                if ftype == "reference":
                    child[2] = QuotedStr(ref)
                    _normalize_reference_font(child, size=0.8, thickness=0.15)
                    seen_props.add("Reference")
                elif ftype == "value":
                    child[2] = QuotedStr(value)
                    _ensure_property_hidden(child)
                    seen_props.add("Value")
            _transform_child_at(find_sub(child, "at"), rot_deg, is_back)
            if is_back:
                _flip_node_layers_recursive(child)
                _ensure_justify_mirror(child)
            _ensure_uuid_child(child)
            new_children.append(child)
        elif ctag == "attr":
            seen_attr = True
            tokens = [str(tok) for tok in child[1:] if str(tok).lower() != "dnp"]
            if dnp:
                tokens.append("dnp")
            if tokens:
                new_children.append(["attr", *tokens])
        elif ctag in ("fp_line", "fp_rect", "fp_circle", "fp_arc", "fp_poly", "fp_curve", "zone"):
            if is_back:
                _negate_y_in_geom_recursive(child)
                _flip_node_layers_recursive(child)
            _ensure_uuid_child(child)
            new_children.append(child)
        elif ctag == "pad":
            pad_num = str(child[1]) if len(child) >= 2 else ""
            pad_type = str(child[2]) if len(child) >= 3 else ""
            if len(child) >= 2 and not isinstance(child[1], QuotedStr):
                child[1] = QuotedStr(pad_num)

            _transform_child_at(find_sub(child, "at"), rot_deg, is_back)
            if is_back:
                _negate_y_in_geom_recursive(find_sub(child, "primitives"))
                _flip_node_layers_recursive(child)

            child[:] = [sub for sub in child if not (isinstance(sub, list) and sub and sub[0] == "net")]
            net_name = pins.get(pad_num, "")
            if net_name:
                net_id = net_to_id.get(net_name, 0)
                child.append(["net", net_id, QuotedStr(net_name)])
            elif pad_type != "np_thru_hole":
                child.append(["net", 0, QuotedStr("")])

            _ensure_uuid_child(child)
            new_children.append(child)
        else:
            new_children.append(child)
    return seen_props, seen_attr


def adapt_footprint_ast(
    fp_ast: list,
    *,
    fp_spec: str,
    ref: str,
    value: str,
    x_mm: float,
    y_mm: float,
    rot_deg: float,
    layer: str,
    pins: dict[str, str],
    net_to_id: dict[str, int],
    sch_uuid: str | None = None,
    dnp: bool = False,
    locked: bool = False,
    lcsc: str = "",
    mpn: str = "",
    datasheet: str = "",
) -> list:
    """Adapt a parsed or parametric .kicad_mod AST for embedding in .kicad_pcb."""
    out = copy.deepcopy(fp_ast)
    is_back = layer == "B.Cu"
    fp_display = fp_spec or str(out[1]) if len(out) >= 2 else (fp_spec or "Custom:Footprint")
    out[0] = "footprint"
    if len(out) >= 2:
        out[1] = QuotedStr(fp_display)
    else:
        out.append(QuotedStr(fp_display))

    new_children: list[Any] = []
    if locked:
        new_children.append(["locked", "yes"])
    new_children.append(["layer", QuotedStr(layer)])
    new_children.append(["uuid", new_uuid()])
    new_children.append(["at", _rf(x_mm), _rf(y_mm), _rf(rot_deg % 360.0)])

    seen_props, seen_attr = _adapt_footprint_children(
        out, ref, value, fp_display, datasheet, lcsc, mpn, rot_deg, is_back, new_children, dnp, pins, net_to_id,
    )

    insert_idx = 4 if locked else 3
    extra_props: list[list] = []
    prop_layer = "B.SilkS" if is_back else "F.SilkS"
    fab_layer = "B.Fab" if is_back else "F.Fab"

    if "Reference" not in seen_props:
        p = _make_property_node("Reference", ref, 0.0, 2.0 if is_back else -2.0, prop_layer, size=0.8)
        if is_back:
            _ensure_justify_mirror(p)
        extra_props.append(p)
    if "Value" not in seen_props:
        p = _make_property_node("Value", value, 0.0, -2.0 if is_back else 2.0, fab_layer, hide=True, size=0.8)
        if is_back:
            _ensure_justify_mirror(p)
        extra_props.append(p)
    if "Footprint" not in seen_props:
        p = _make_property_node("Footprint", fp_display, 0.0, 0.0, fab_layer, hide=True, size=1.27)
        if is_back:
            _ensure_justify_mirror(p)
        extra_props.append(p)
    if datasheet and "Datasheet" not in seen_props:
        p = _make_property_node("Datasheet", datasheet, 0.0, 0.0, fab_layer, hide=True, size=1.27)
        if is_back:
            _ensure_justify_mirror(p)
        extra_props.append(p)
    if lcsc and "LCSC" not in seen_props:
        p = _make_property_node("LCSC", lcsc, 0.0, 0.0, fab_layer, hide=True, size=1.27)
        if is_back:
            _ensure_justify_mirror(p)
        extra_props.append(p)
    if mpn and "MPN" not in seen_props:
        p = _make_property_node("MPN", mpn, 0.0, 0.0, fab_layer, hide=True, size=1.27)
        if is_back:
            _ensure_justify_mirror(p)
        extra_props.append(p)

    for offset, pnode in enumerate(extra_props):
        new_children.insert(insert_idx + offset, pnode)
    insert_idx += len(extra_props)

    if sch_uuid:
        path_val = sch_uuid if sch_uuid.startswith("/") else f"/{sch_uuid}"
        new_children.insert(insert_idx, ["path", QuotedStr(path_val)])

    if dnp and not seen_attr:
        has_tht = any(
            isinstance(c, list) and c and c[0] == "pad" and len(c) >= 3 and str(c[2]) == "thru_hole"
            for c in new_children
        )
        new_children.append(["attr", "through_hole" if has_tht else "smd", "dnp"])

    return ["footprint", QuotedStr(fp_display), *new_children]
