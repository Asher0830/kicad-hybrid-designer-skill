"""Official KiCad .kicad_sym single-unit and multi-unit symbol discovery, (extends ...) resolution, and PWR_FLAG helpers."""

from __future__ import annotations

import copy
import glob
import os
import re
from pathlib import Path
from typing import Any

if __package__ == "scripts._scaffold":
    from .._kicad_env import _version_sort_key
    from .._sexp import QuotedStr, find_all_sub, find_sub, parse_sexp
else:
    from _kicad_env import _version_sort_key
    from _sexp import QuotedStr, find_all_sub, find_sub, parse_sexp

from .contract import _rf, new_uuid

_ENV_SYM_DIR_RE = re.compile(r"^KICAD(\d*)_SYMBOL_DIR$", re.IGNORECASE)
_INVERT_WRAPPER_RE = re.compile(r"~\{([^}]+)\}")

# Optional KiCad 9/10-only metadata tags stripped from embedded lib_symbols for KiCad 8/9/10 compatibility.
_SYMBOL_STRIP_TAGS = frozenset(
    {
        "in_pos_files",
        "duplicate_pin_numbers_are_jumpers",
        "embedded_fonts",
        "extends",
    }
)
_PROPERTY_STRIP_TAGS = frozenset({"show_name", "do_not_autoplace"})


def find_symbol_dirs(explicit_dirs: list[str | Path] | str | Path | None = None) -> list[Path]:
    """Discover KiCad .kicad_sym symbol library directories across Windows, macOS, and Linux."""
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
        m = _ENV_SYM_DIR_RE.match(key)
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
        r"C:\Program Files\KiCad\*\share\kicad\symbols",
        r"C:\Program Files (x86)\KiCad\*\share\kicad\symbols",
        str(Path.home() / "AppData" / "Local" / "Programs" / "KiCad" / "*" / "share" / "kicad" / "symbols"),
        # Linux (system, Flatpak, Homebrew)
        "/usr/share/kicad/symbols",
        "/usr/local/share/kicad/symbols",
        "/usr/share/kicad-nightly/symbols",
        "/var/lib/flatpak/app/org.kicad.KiCad/*/active/files/share/kicad/symbols",
        str(Path.home() / ".local" / "share" / "kicad" / "*" / "symbols"),
        # macOS (KiCad.app bundles & Homebrew)
        "/Applications/KiCad/KiCad.app/Contents/SharedSupport/symbols",
        "/Applications/KiCad*/KiCad.app/Contents/SharedSupport/symbols",
        "/opt/homebrew/share/kicad/symbols",
    ]
    for pat in std_patterns:
        for match in sorted(glob.glob(pat), key=_version_sort_key, reverse=True):
            _add(Path(match))

    return dirs


def resolve_symbol_dirs(
    symbols_dirs: list[Path] | None,
    *,
    no_kicad_lib: bool = False,
) -> list[Path]:
    """Resolve symbol library dirs: prepend custom dirs ahead of system dirs unless disabled."""
    if no_kicad_lib or (symbols_dirs is not None and len(symbols_dirs) == 0):
        return []
    return find_symbol_dirs(symbols_dirs)


def resolve_symbol_file(lib_name: str, search_dirs: list[Path]) -> Path | None:
    """Resolve `LibName` to `<LibName>.kicad_sym` in `search_dirs`."""
    cleaned = lib_name.strip()
    if not cleaned:
        return None
    target_name = cleaned if cleaned.endswith(".kicad_sym") else f"{cleaned}.kicad_sym"
    for d in search_dirs:
        if d.is_file() and d.name == target_name:
            return d
        if d.is_dir():
            cand = d / target_name
            if cand.is_file():
                return cand
    return None


def _extract_symbol_slice(text: str, sym_name: str) -> str | None:
    """Slice a single top-level `(symbol "<sym_name>" ...)` block without parsing the whole library file."""
    needle = f'(symbol "{sym_name}"'
    pos = 0
    n_len = len(text)
    while True:
        idx = text.find(needle, pos)
        if idx < 0:
            return None
        after = idx + len(needle)
        if after < n_len and text[after] not in " \t\r\n)":
            pos = after
            continue
        # Only match top-level symbols (preceded solely by whitespace on its line)
        line_start = text.rfind("\n", 0, idx) + 1
        prefix = text[line_start:idx]
        if prefix.strip(" \t"):
            pos = after
            continue
        depth = 0
        in_str = False
        esc = False
        i = idx
        while i < n_len:
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        return text[idx : i + 1]
            i += 1
        return None


class _LazySymLib(dict):
    """Dict-like symbol table that lazily parses individual `(symbol ...)` blocks on demand."""

    def __init__(self, path: Path) -> None:
        super().__init__()
        self.path = path
        self._text: str | None = None
        self._fully_parsed = False

    def _ensure_loaded(self, key: Any) -> None:
        if dict.__contains__(self, key) or self._fully_parsed:
            return
        if self._text is None:
            try:
                self._text = self.path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                self._fully_parsed = True
                return
        sym_name = str(key)
        raw_slice = _extract_symbol_slice(self._text, sym_name)
        if raw_slice is not None:
            try:
                ast = parse_sexp(raw_slice)
                if isinstance(ast, list) and len(ast) >= 2 and ast[0] == "symbol":
                    dict.__setitem__(self, str(ast[1]), ast)
                    return
            except ValueError:
                pass
        # Fallback: parse full file once for non-quoted/unusual formatting or missing entries
        self._fully_parsed = True
        try:
            root = parse_sexp(self._text)
        except ValueError:
            return
        if isinstance(root, list) and root and root[0] == "kicad_symbol_lib":
            for child in root[1:]:
                if isinstance(child, list) and len(child) >= 2 and child[0] == "symbol":
                    dict.__setitem__(self, str(child[1]), child)

    def get(self, key: Any, default: Any = None) -> Any:
        self._ensure_loaded(key)
        return dict.get(self, key, default)

    def __contains__(self, key: object) -> bool:
        self._ensure_loaded(key)
        return dict.__contains__(self, key)

    def __getitem__(self, key: Any) -> Any:
        self._ensure_loaded(key)
        return dict.__getitem__(self, key)


def _parse_sym_lib_file(
    sym_path: Path,
    file_cache: dict[Path, dict[str, list]] | None = None,
) -> dict[str, list]:
    resolved = sym_path.resolve()
    if file_cache is not None and resolved in file_cache:
        return file_cache[resolved]
    lazy_map = _LazySymLib(resolved)
    if file_cache is not None:
        file_cache[resolved] = lazy_map
    return lazy_map


def _flatten_extends(
    sym_name: str,
    lib_symbols: dict[str, list],
    visited: set[str] | None = None,
) -> tuple[list | None, str | None]:
    if visited is None:
        visited = set()
    if sym_name in visited:
        return None, f"cyclic (extends ...) detected for symbol '{sym_name}'"
    sym_ast = lib_symbols.get(sym_name)
    if sym_ast is None:
        return None, f"symbol '{sym_name}' not found"
    visited.add(sym_name)

    extends_sub = find_sub(sym_ast, "extends")
    if extends_sub is None or len(extends_sub) < 2:
        return copy.deepcopy(sym_ast), None

    parent_name = str(extends_sub[1])
    parent_ast, err = _flatten_extends(parent_name, lib_symbols, visited=visited)
    if parent_ast is None:
        return None, err

    # Merge child property overrides onto deep-copied parent AST and rename sub-symbols.
    merged = copy.deepcopy(parent_ast)
    merged[1] = QuotedStr(sym_name)
    parent_prefix = f"{parent_name}_"
    child_prefix = f"{sym_name}_"

    child_props: dict[tuple[str, str], list] = {}
    extra_children: list[list] = []
    for child in sym_ast[2:]:
        if not isinstance(child, list) or not child:
            continue
        if child[0] == "extends":
            continue
        if child[0] == "property" and len(child) >= 2:
            prop_key = (
                ("private", str(child[2]))
                if len(child) >= 3 and str(child[1]) == "private"
                else ("public", str(child[1]))
            )
            child_props[prop_key] = copy.deepcopy(child)
        elif child[0] not in ("in_pos_files", "duplicate_pin_numbers_are_jumpers", "embedded_fonts"):
            extra_children.append(copy.deepcopy(child))

    new_children: list[Any] = []
    replaced_props: set[tuple[str, str]] = set()
    for item in merged[2:]:
        if not isinstance(item, list) or not item:
            new_children.append(item)
            continue
        if item[0] == "property" and len(item) >= 2:
            prop_key = (
                ("private", str(item[2]))
                if len(item) >= 3 and str(item[1]) == "private"
                else ("public", str(item[1]))
            )
            if prop_key in child_props:
                new_children.append(child_props[prop_key])
                replaced_props.add(prop_key)
            else:
                new_children.append(item)
        elif item[0] == "symbol" and len(item) >= 2:
            sub = copy.deepcopy(item)
            sub_name = str(sub[1])
            if sub_name.startswith(parent_prefix):
                sub[1] = QuotedStr(child_prefix + sub_name[len(parent_prefix) :])
            new_children.append(sub)
        else:
            new_children.append(item)

    for pname, pnode in child_props.items():
        if pname not in replaced_props:
            new_children.append(pnode)
    new_children.extend(extra_children)

    return ["symbol", QuotedStr(sym_name), *new_children], None


def _sub_symbol_unit_index(sub_name: str, base_sym_name: str) -> int | None:
    prefix = f"{base_sym_name}_"
    if not sub_name.startswith(prefix):
        return None
    suffix = sub_name[len(prefix) :]
    parts = suffix.rsplit("_", 2)
    if len(parts) < 2:
        return None
    try:
        return int(parts[-2])
    except ValueError:
        return None


def _clean_symbol_ast_for_embed(sym_ast: list, lib_id: str) -> list:
    """Normalize symbol AST for embedding inside .kicad_sch (lib_symbols ...)."""
    out: list[Any] = ["symbol", QuotedStr(lib_id)]
    for child in sym_ast[2:]:
        if not isinstance(child, list) or not child:
            continue
        tag = child[0]
        if tag in _SYMBOL_STRIP_TAGS:
            continue
        if tag == "property":
            if len(child) >= 2 and str(child[1]) == "private":
                continue
            cleaned_prop = [
                sub
                for sub in child
                if not (isinstance(sub, list) and sub and sub[0] in _PROPERTY_STRIP_TAGS)
            ]
            if len(cleaned_prop) >= 2 and not isinstance(cleaned_prop[1], QuotedStr):
                cleaned_prop[1] = QuotedStr(str(cleaned_prop[1]))
            if len(cleaned_prop) >= 3 and not isinstance(cleaned_prop[2], QuotedStr):
                cleaned_prop[2] = QuotedStr(str(cleaned_prop[2]))
            out.append(cleaned_prop)
        elif tag == "symbol":
            out.append(copy.deepcopy(child))
        else:
            out.append(copy.deepcopy(child))
    return out


def _extract_subsymbol_elements(
    sub_ast: list,
    unit_idx: int,
) -> tuple[list[dict[str, Any]], list[float], list[float]]:
    pins: list[dict[str, Any]] = []
    xs: list[float] = []
    ys: list[float] = []
    for g in sub_ast[2:]:
        if not isinstance(g, list) or not g:
            continue
        gtag = g[0]
        if gtag == "pin":
            elec_type = str(g[1]) if len(g) >= 2 else "passive"
            at_sub = find_sub(g, "at")
            if not at_sub or len(at_sub) < 3:
                continue
            try:
                px = float(at_sub[1])
                py = float(at_sub[2])
                prot = int(round(float(at_sub[3]))) % 360 if len(at_sub) >= 4 else 0
            except (TypeError, ValueError):
                continue
            name_sub = find_sub(g, "name")
            num_sub = find_sub(g, "number")
            pname = str(name_sub[1]) if name_sub and len(name_sub) >= 2 else ""
            pnum = str(num_sub[1]) if num_sub and len(num_sub) >= 2 else ""
            if pnum:
                pins.append(
                    {
                        "number": pnum,
                        "name": pname,
                        "elec_type": elec_type,
                        "x": _rf(px),
                        "y": _rf(py),
                        "rot": prot,
                        "unit": unit_idx,
                    }
                )
                xs.append(px)
                ys.append(py)
        elif gtag == "rectangle":
            for pt_tag in ("start", "end"):
                pt = find_sub(g, pt_tag)
                if pt and len(pt) >= 3:
                    try:
                        xs.append(float(pt[1]))
                        ys.append(float(pt[2]))
                    except (TypeError, ValueError):
                        pass
        elif gtag == "polyline":
            pts_sub = find_sub(g, "pts")
            if pts_sub:
                for xy in pts_sub[1:]:
                    if isinstance(xy, list) and len(xy) >= 3 and xy[0] == "xy":
                        try:
                            xs.append(float(xy[1]))
                            ys.append(float(xy[2]))
                        except (TypeError, ValueError):
                            pass
        elif gtag == "circle":
            center = find_sub(g, "center")
            rad = find_sub(g, "radius")
            if center and len(center) >= 3 and rad and len(rad) >= 2:
                try:
                    cx, cy = float(center[1]), float(center[2])
                    r = float(rad[1])
                    xs.extend([cx - r, cx + r])
                    ys.extend([cy - r, cy + r])
                except (TypeError, ValueError):
                    pass
    return pins, xs, ys


def _extract_symbol_units_and_bounds(
    sym_ast: list,
    base_sym_name: str | None = None,
) -> tuple[
    dict[int, dict[str, Any]],
    dict[str, tuple[float, float, int, bool]],
    list[dict[str, Any]],
    float,
    float,
    float,
    float,
]:
    """Extract per-unit pins, Reference/Value poses, and bounding boxes (Y-UP symbol space)."""
    prop_poses: dict[str, tuple[float, float, int, bool]] = {}
    unit_buckets: dict[int, dict[str, Any]] = {}
    raw_name = str(sym_ast[1]) if len(sym_ast) >= 2 else ""
    fallback_base = raw_name.split(":", 1)[-1]
    base_candidates = [b for b in (base_sym_name, fallback_base, raw_name) if b]

    for child in sym_ast[2:]:
        if not isinstance(child, list) or not child:
            continue
        tag = child[0]
        if tag == "property" and len(child) >= 3:
            pname = str(child[1])
            at_sub = find_sub(child, "at")
            px, py, prot = 0.0, 0.0, 0
            if at_sub and len(at_sub) >= 3:
                try:
                    px = float(at_sub[1])
                    py = float(at_sub[2])
                    if len(at_sub) >= 4:
                        prot = int(round(float(at_sub[3])))
                except (TypeError, ValueError):
                    px, py, prot = 0.0, 0.0, 0
            hide_sub = find_sub(child, "hide")
            hidden = bool(hide_sub and (len(hide_sub) == 1 or str(hide_sub[1]).lower() == "yes"))
            prop_poses[pname] = (px, py, prot, hidden)
        elif tag == "symbol" and len(child) >= 2:
            sub_name = str(child[1])
            u_idx: int | None = None
            for bname in base_candidates:
                u_idx = _sub_symbol_unit_index(sub_name, bname)
                if u_idx is not None:
                    break
            if u_idx is None:
                u_idx = 1
            sub_pins, sub_xs, sub_ys = _extract_subsymbol_elements(child, u_idx)
            bucket = unit_buckets.setdefault(u_idx, {"pins": [], "xs": [], "ys": []})
            bucket["pins"].extend(sub_pins)
            bucket["xs"].extend(sub_xs)
            bucket["ys"].extend(sub_ys)

    shared = unit_buckets.get(0, {"pins": [], "xs": [], "ys": []})
    active_ids = sorted(u for u in unit_buckets if u >= 1)
    if not active_ids and 0 in unit_buckets:
        active_ids = [1]

    units_map: dict[int, dict[str, Any]] = {}
    all_pins: list[dict[str, Any]] = []
    all_xs: list[float] = []
    all_ys: list[float] = []
    for pos, u_idx in enumerate(active_ids):
        bkt = unit_buckets.get(u_idx, {"pins": [], "xs": [], "ys": []})
        if u_idx == 1 and 1 not in unit_buckets and 0 in unit_buckets:
            bkt = shared
            u_pins = [{**p, "unit": 1} for p in bkt["pins"]]
            u_xs = list(bkt["xs"])
            u_ys = list(bkt["ys"])
        else:
            u_pins = list(bkt["pins"])
            if pos == 0 and shared["pins"]:
                u_pins = [{**p, "unit": u_idx} for p in shared["pins"]] + u_pins
            u_xs = [*shared["xs"], *bkt["xs"]]
            u_ys = [*shared["ys"], *bkt["ys"]]
        r_top = _rf(max(u_ys)) if u_ys else 5.08
        r_bot = _rf(min(u_ys)) if u_ys else -5.08
        r_left = _rf(min(u_xs)) if u_xs else -5.08
        r_right = _rf(max(u_xs)) if u_xs else 5.08
        units_map[u_idx] = {
            "unit": u_idx,
            "pins": u_pins,
            "rect_top": r_top,
            "rect_bottom": r_bot,
            "rect_left": r_left,
            "rect_right": r_right,
        }
        all_pins.extend(u_pins)
        all_xs.extend(u_xs)
        all_ys.extend(u_ys)

    overall_top = _rf(max(all_ys)) if all_ys else 5.08
    overall_bot = _rf(min(all_ys)) if all_ys else -5.08
    overall_left = _rf(min(all_xs)) if all_xs else -5.08
    overall_right = _rf(max(all_xs)) if all_xs else 5.08
    return units_map, prop_poses, all_pins, overall_top, overall_bot, overall_left, overall_right


def _extract_symbol_pins_and_bounds(
    sym_ast: list,
    base_sym_name: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, tuple[float, float, int, bool]], float, float]:
    """Extract all pins, Reference/Value property poses, and vertical bounds (Y-UP symbol space)."""
    _, prop_poses, all_pins, rect_top, rect_bottom, _, _ = _extract_symbol_units_and_bounds(
        sym_ast, base_sym_name=base_sym_name
    )
    return all_pins, prop_poses, rect_top, rect_bottom


def load_library_symbol(
    lib_id: str,
    search_dirs: list[Path],
    file_cache: dict[Path, dict[str, list]] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Load a single-unit or multi-unit KiCad library symbol (resolving `(extends ...)`); return (info, fallback_reason)."""
    spec = lib_id.strip()
    if ":" not in spec:
        return None, f"lib_id '{lib_id}' has no library prefix"
    lib_name, sym_name = spec.split(":", 1)
    if not lib_name or not sym_name:
        return None, f"invalid lib_id '{lib_id}'"

    sym_file = resolve_symbol_file(lib_name, search_dirs)
    if sym_file is None:
        return None, f"symbol library '{lib_name}.kicad_sym' not found"

    lib_symbols = _parse_sym_lib_file(sym_file, file_cache=file_cache)
    raw_sym = lib_symbols.get(sym_name)
    if raw_sym is None:
        return None, f"symbol '{sym_name}' not found in '{sym_file.name}'"

    flattened, ext_err = _flatten_extends(sym_name, lib_symbols)
    if flattened is None:
        return None, ext_err

    embed_ast = _clean_symbol_ast_for_embed(flattened, spec)
    units_map, prop_poses, pins, rect_top, rect_bottom, rect_left, rect_right = _extract_symbol_units_and_bounds(
        embed_ast, base_sym_name=sym_name
    )
    if not pins:
        return None, f"symbol '{lib_id}' contains no pins"

    is_power = find_sub(embed_ast, "power") is not None
    return (
        {
            "lib_id": spec,
            "ast": embed_ast,
            "pins": pins,
            "units": units_map,
            "unit_count": len(units_map),
            "prop_poses": prop_poses,
            "rect_top": rect_top,
            "rect_bottom": rect_bottom,
            "rect_left": rect_left,
            "rect_right": rect_right,
            "is_power": is_power,
        },
        None,
    )


def _strip_invert_markup(name: str) -> str:
    return _INVERT_WRAPPER_RE.sub(r"\1", name.strip())


_SHIELD_PIN_ALIASES = frozenset({"SH", "S1", "SHIELD", "SHELL"})
_USBC_MERGED_PIN_ALIASES: dict[str, str] = {
    "A1": "A1B12",
    "A12": "A1B12",
    "B1": "B1A12",
    "B12": "B1A12",
    "A4": "A4B9",
    "A9": "A4B9",
    "B4": "B4A9",
    "B9": "B4A9",
}


def resolve_component_pins_with_symbol(
    comp_pins: dict[str, str],
    comp_nc: list[str],
    sym_info: dict[str, Any] | None,
) -> tuple[dict[str, str], list[str], list[str]]:
    """Map contract `pins` and `nc` keys (pin numbers OR unique symbol pin names) to canonical pin numbers.

    Returns (mapped_pins, mapped_nc, unknown_keys).
    """
    if sym_info is None:
        return dict(comp_pins), list(comp_nc), []

    sym_pins: list[dict[str, Any]] = sym_info["pins"]
    valid_numbers = {str(p["number"]) for p in sym_pins}

    # Build unique pin-name -> pin-number lookups (ignore placeholder '~' and empty names).
    exact_name_counts: dict[str, list[str]] = {}
    ci_name_counts: dict[str, list[str]] = {}
    for p in sym_pins:
        pnum = str(p["number"])
        pname = str(p.get("name", "")).strip()
        if not pname or pname == "~":
            continue
        exact_name_counts.setdefault(pname, []).append(pnum)
        norm = _strip_invert_markup(pname).upper()
        ci_name_counts.setdefault(norm, []).append(pnum)

    unique_exact = {k: v[0] for k, v in exact_name_counts.items() if len(v) == 1}
    unique_ci = {k: v[0] for k, v in ci_name_counts.items() if len(v) == 1}

    def _map_key(raw_key: str) -> str | None:
        k = raw_key.strip()
        if k in valid_numbers:
            return k
        if k in unique_exact:
            return unique_exact[k]
        k_norm = _strip_invert_markup(k).upper()
        if k_norm in unique_ci:
            return unique_ci[k_norm]
        if k_norm in _USBC_MERGED_PIN_ALIASES:
            merged_target = _USBC_MERGED_PIN_ALIASES[k_norm]
            if merged_target in valid_numbers:
                return merged_target
        if k_norm in _SHIELD_PIN_ALIASES:
            for alias in ("SHIELD", "SH", "SHELL", "S1"):
                if alias in unique_ci:
                    return unique_ci[alias]
            shield_nums = [num for num in ("SH", "S1") if num in valid_numbers]
            if len(shield_nums) == 1:
                return shield_nums[0]
        return None

    mapped_pins: dict[str, str] = {}
    unknown_keys: list[str] = []
    for raw_k, net_name in comp_pins.items():
        resolved_num = _map_key(raw_k)
        if resolved_num is None:
            unknown_keys.append(raw_k)
            mapped_pins[raw_k] = net_name
        else:
            if resolved_num in mapped_pins and mapped_pins[resolved_num] != net_name and net_name:
                # Preserve existing if identical, or overwrite when previous was blank.
                if not mapped_pins[resolved_num]:
                    mapped_pins[resolved_num] = net_name
            else:
                mapped_pins[resolved_num] = net_name

    mapped_nc: list[str] = []
    for raw_nc in comp_nc:
        resolved_num = _map_key(raw_nc)
        if resolved_num is None:
            unknown_keys.append(raw_nc)
            if raw_nc not in mapped_nc:
                mapped_nc.append(raw_nc)
        elif resolved_num not in mapped_nc:
            mapped_nc.append(resolved_num)

    return mapped_pins, mapped_nc, unknown_keys


def build_pwr_flag_symbol_ast(
    search_dirs: list[Path],
    file_cache: dict[Path, dict[str, list]] | None = None,
) -> list:
    """Load `power:PWR_FLAG` from local KiCad libraries, or return an equivalent built-in AST."""
    if search_dirs:
        info, _ = load_library_symbol("power:PWR_FLAG", search_dirs, file_cache=file_cache)
        if info is not None:
            return info["ast"]

    return [
        "symbol",
        QuotedStr("power:PWR_FLAG"),
        ["power"],
        ["pin_numbers", "hide"],
        ["pin_names", ["offset", 0], "hide"],
        ["exclude_from_sim", "no"],
        ["in_bom", "yes"],
        ["on_board", "yes"],
        [
            "property",
            QuotedStr("Reference"),
            QuotedStr("#FLG"),
            ["at", 0, 1.905, 0],
            ["effects", ["font", ["size", 1.27, 1.27]], ["hide", "yes"]],
        ],
        [
            "property",
            QuotedStr("Value"),
            QuotedStr("PWR_FLAG"),
            ["at", 0, 3.81, 0],
            ["effects", ["font", ["size", 1.27, 1.27]]],
        ],
        [
            "property",
            QuotedStr("Footprint"),
            QuotedStr(""),
            ["at", 0, 0, 0],
            ["effects", ["font", ["size", 1.27, 1.27]], ["hide", "yes"]],
        ],
        [
            "property",
            QuotedStr("Datasheet"),
            QuotedStr(""),
            ["at", 0, 0, 0],
            ["effects", ["font", ["size", 1.27, 1.27]], ["hide", "yes"]],
        ],
        [
            "symbol",
            QuotedStr("PWR_FLAG_0_0"),
            [
                "pin",
                "power_out",
                "line",
                ["at", 0, 0, 90],
                ["length", 0],
                ["name", QuotedStr(""), ["effects", ["font", ["size", 1.27, 1.27]]]],
                ["number", QuotedStr("1"), ["effects", ["font", ["size", 1.27, 1.27]]]],
            ],
        ],
        [
            "symbol",
            QuotedStr("PWR_FLAG_0_1"),
            [
                "polyline",
                [
                    "pts",
                    ["xy", 0, 0],
                    ["xy", 0, 1.27],
                    ["xy", -1.016, 1.905],
                    ["xy", 0, 2.54],
                    ["xy", 1.016, 1.905],
                    ["xy", 0, 1.27],
                ],
                ["stroke", ["width", 0], ["type", "default"]],
                ["fill", ["type", "none"]],
            ],
        ],
    ]


def make_pwr_flag_instance(
    ref_name: str,
    x_mm: float,
    y_mm: float,
    project: str,
    root_uuid: str,
    *,
    instance_path: str | None = None,
) -> list:
    """Create a schematic symbol instance for `power:PWR_FLAG` at `(x_mm, y_mm)`."""
    inst_uuid = str(new_uuid())
    return [
        "symbol",
        ["lib_id", QuotedStr("power:PWR_FLAG")],
        ["at", _rf(x_mm), _rf(y_mm), 0],
        ["unit", 1],
        ["exclude_from_sim", "no"],
        ["in_bom", "yes"],
        ["on_board", "yes"],
        ["dnp", "no"],
        ["uuid", QuotedStr(inst_uuid)],
        [
            "property",
            QuotedStr("Reference"),
            QuotedStr(ref_name),
            ["at", _rf(x_mm), _rf(y_mm - 1.905), 0],
            ["effects", ["font", ["size", 1.27, 1.27]], ["hide", "yes"]],
        ],
        [
            "property",
            QuotedStr("Value"),
            QuotedStr("PWR_FLAG"),
            ["at", _rf(x_mm), _rf(y_mm - 3.81), 0],
            ["effects", ["font", ["size", 1.27, 1.27]]],
        ],
        [
            "property",
            QuotedStr("Footprint"),
            QuotedStr(""),
            ["at", _rf(x_mm), _rf(y_mm), 0],
            ["effects", ["font", ["size", 1.27, 1.27]], ["hide", "yes"]],
        ],
        [
            "property",
            QuotedStr("Datasheet"),
            QuotedStr(""),
            ["at", _rf(x_mm), _rf(y_mm), 0],
            ["effects", ["font", ["size", 1.27, 1.27]], ["hide", "yes"]],
        ],
        ["pin", QuotedStr("1"), ["uuid", new_uuid()]],
        [
            "instances",
            [
                "project",
                QuotedStr(project),
                [
                    "path",
                    QuotedStr(instance_path or f"/{root_uuid}"),
                    ["reference", QuotedStr(ref_name)],
                    ["unit", 1],
                ],
            ],
        ],
    ]
