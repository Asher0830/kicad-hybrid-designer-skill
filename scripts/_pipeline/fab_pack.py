"""Lightweight JLCPCB & DIY water-wash manufacturing pack generators (stdlib only)."""

from __future__ import annotations

import csv
import math
import re
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Any

if __package__ == "scripts._pipeline":
    from .._routing.common import extract_routing_context, write_utf8_no_bom
    from .._scaffold.contract import _rf, _sort_pin_key
    from .._sexp import find_all_sub, find_sub, parse_sexp, parse_xy
else:
    from _routing.common import extract_routing_context, write_utf8_no_bom
    from _scaffold.contract import _rf, _sort_pin_key
    from _sexp import find_all_sub, find_sub, parse_sexp, parse_xy

_GERBER_DRILL_EXTS = frozenset(
    {
        ".gbr",
        ".gtl",
        ".gbl",
        ".gts",
        ".gbs",
        ".gto",
        ".gbo",
        ".gtp",
        ".gbp",
        ".gm1",
        ".gko",
        ".g1",
        ".g2",
        ".g3",
        ".g4",
        ".drl",
        ".xln",
        ".gbrjob",
    }
)


def _natural_ref_key(ref: str) -> tuple[str, int, str]:
    m = re.match(r"^([A-Za-z_#]+)(\d+)(.*)$", ref.strip())
    if m:
        return (m.group(1).upper(), int(m.group(2)), m.group(3))
    return (ref.strip().upper(), 0, "")


def _short_footprint(fp: str) -> str:
    text = str(fp or "").strip()
    if ":" in text:
        return text.split(":", 1)[1]
    return text


def _is_mechanical_or_virtual(ref: str, fp: str, pads: list[dict[str, Any]] | None = None) -> bool:
    r = ref.strip()
    if not r or r.startswith("#"):
        return True
    if "mountinghole" in str(fp or "").lower():
        return True
    if pads and all(p.get("is_npth") for p in pads):
        return True
    return False


def _is_wire_jumper_without_part(ref: str, value: str, lcsc: str) -> bool:
    if lcsc.strip():
        return False
    ru = ref.strip().upper()
    vu = value.strip().upper()
    return ru.startswith("JMP") or "WIRE_BRIDGE" in vu


def _extract_sch_components(sch_path: Path | None) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if sch_path is None or not sch_path.is_file():
        return out
    try:
        ast = parse_sexp(sch_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return out
    if not isinstance(ast, list) or not ast or ast[0] != "kicad_sch":
        return out

    for node in ast[1:]:
        if not isinstance(node, list) or not node or node[0] != "symbol":
            continue
        props: dict[str, str] = {}
        for prop in find_all_sub(node, "property"):
            if len(prop) >= 3:
                props[str(prop[1])] = str(prop[2])
        ref = props.get("Reference", "").strip()
        if not ref or ref.startswith("#"):
            continue
        dnp_sub = find_sub(node, "dnp")
        is_dnp = bool(dnp_sub and len(dnp_sub) >= 2 and str(dnp_sub[1]).lower() in ("yes", "true", "1"))
        lcsc = (
            props.get("LCSC")
            or props.get("LCSC Part #")
            or props.get("LCSC_Part")
            or ""
        ).strip()
        out[ref] = {
            "ref": ref,
            "value": props.get("Value", "").strip(),
            "footprint": props.get("Footprint", "").strip(),
            "lcsc": lcsc,
            "dnp": is_dnp,
        }
    return out


def _extract_pcb_components(pcb_path: Path | None) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if pcb_path is None or not pcb_path.is_file():
        return out
    try:
        ast = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return out
    if not isinstance(ast, list) or not ast or ast[0] != "kicad_pcb":
        return out

    ctx = extract_routing_context(ast)
    fp_nodes: dict[str, list] = {}
    for item in ast[1:]:
        if not isinstance(item, list) or not item or item[0] != "footprint":
            continue
        ref = ""
        for prop in find_all_sub(item, "property"):
            if len(prop) >= 3 and str(prop[1]) == "Reference":
                ref = str(prop[2]).strip()
                break
        if not ref:
            for fpt in find_all_sub(item, "fp_text"):
                if len(fpt) >= 3 and str(fpt[1]) == "reference":
                    ref = str(fpt[2]).strip()
                    break
        if ref:
            fp_nodes[ref] = item

    for fp in ctx["footprints"]:
        ref = str(fp.get("ref") or "").strip()
        if not ref:
            continue
        node = fp_nodes.get(ref, [])
        lcsc = ""
        for prop in find_all_sub(node, "property"):
            if len(prop) >= 3 and str(prop[1]) in ("LCSC", "LCSC Part #", "LCSC_Part"):
                lcsc = str(prop[2]).strip()
                break
        attr_sub = find_sub(node, "attr")
        is_dnp = bool(attr_sub and any(str(tok).lower() == "dnp" for tok in attr_sub[1:]))
        if not is_dnp:
            dnp_sub = find_sub(node, "dnp")
            is_dnp = bool(dnp_sub and (len(dnp_sub) == 1 or str(dnp_sub[1]).lower() in ("yes", "true", "1")))
        out[ref] = {
            "ref": ref,
            "value": str(fp.get("value") or "").strip(),
            "footprint": str(fp.get("footprint") or "").strip(),
            "x_mm": float(fp.get("x_mm", 0.0)),
            "y_mm": float(fp.get("y_mm", 0.0)),
            "rot_deg": float(fp.get("rot_deg", 0.0)),
            "layer": str(fp.get("layer") or "F.Cu"),
            "lcsc": lcsc,
            "dnp": is_dnp,
            "pads": fp.get("pads") or [],
        }
    return out


def _merged_bom_components(
    *,
    pcb_path: Path | None,
    sch_path: Path | None,
    contract: dict[str, Any] | None,
) -> dict[str, dict[str, Any]]:
    sch_map = _extract_sch_components(sch_path)
    pcb_map = _extract_pcb_components(pcb_path)
    contract_map: dict[str, dict[str, Any]] = {}
    for comp in (contract or {}).get("components") or []:
        if isinstance(comp, dict) and comp.get("ref"):
            contract_map[str(comp["ref"]).strip()] = comp

    all_refs = sorted(
        set(sch_map) | set(pcb_map) | set(contract_map),
        key=_natural_ref_key,
    )
    merged: dict[str, dict[str, Any]] = {}
    for ref in all_refs:
        s = sch_map.get(ref, {})
        p = pcb_map.get(ref, {})
        c = contract_map.get(ref, {})
        value = str(c.get("value") or s.get("value") or p.get("value") or "").strip()
        footprint = str(p.get("footprint") or s.get("footprint") or c.get("footprint") or "").strip()
        lcsc = str(c.get("lcsc") or s.get("lcsc") or p.get("lcsc") or "").strip()
        dnp = bool(c.get("dnp") or s.get("dnp") or p.get("dnp"))
        pads = p.get("pads")
        if _is_mechanical_or_virtual(ref, footprint, pads):
            continue
        raw_rot_off = c.get("jlcpcb_rot_offset")
        rot_off: float | None = None
        if raw_rot_off is not None and not isinstance(raw_rot_off, bool):
            try:
                rot_off = float(raw_rot_off)
            except (TypeError, ValueError):
                rot_off = None
        merged[ref] = {
            "ref": ref,
            "value": value,
            "footprint": footprint,
            "lcsc": lcsc,
            "dnp": dnp,
            "x_mm": p.get("x_mm", float(c.get("x_mm", 0.0) or 0.0)),
            "y_mm": p.get("y_mm", float(c.get("y_mm", 0.0) or 0.0)),
            "rot_deg": p.get("rot_deg", float(c.get("rot_deg", 0.0) or 0.0)),
            "layer": str(p.get("layer") or c.get("layer") or "F.Cu"),
            "jlcpcb_rot_offset": rot_off,
        }
    return merged


def package_gerbers_and_drill_zip(gerber_dir: Path, out_zip: Path) -> Path | None:
    """Bundle Gerber and Excellon drill files from `gerber_dir` into `out_zip`."""
    if not gerber_dir.is_dir():
        return None
    files = sorted(
        f for f in gerber_dir.iterdir()
        if f.is_file() and f.suffix.lower() in _GERBER_DRILL_EXTS
    )
    if not files:
        return None
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for fpath in files:
            zf.write(fpath, arcname=fpath.name)
    return out_zip


def generate_jlcpcb_bom(
    out_csv: Path,
    *,
    pcb_path: Path | None = None,
    sch_path: Path | None = None,
    contract: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate JLCPCB SMT compatible BOM CSV (`Comment,Designator,Footprint,LCSC Part #`)."""
    merged = _merged_bom_components(pcb_path=pcb_path, sch_path=sch_path, contract=contract)

    grouped: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    missing_lcsc_refs: list[str] = []
    parts_count = 0

    for ref, info in merged.items():
        if info["dnp"]:
            continue
        if _is_wire_jumper_without_part(ref, info["value"], info["lcsc"]):
            continue
        comment = info["value"] or _short_footprint(info["footprint"]) or ref
        fp_short = _short_footprint(info["footprint"])
        lcsc = info["lcsc"]
        if not lcsc:
            missing_lcsc_refs.append(ref)
        grouped[(comment, fp_short, lcsc)].append(ref)
        parts_count += 1

    rows: list[list[str]] = []
    for (comment, fp_short, lcsc), refs in sorted(
        grouped.items(),
        key=lambda kv: (_natural_ref_key(kv[1][0]), kv[0][0], kv[0][1]),
    ):
        sorted_refs = sorted(refs, key=_natural_ref_key)
        rows.append([comment, ",".join(sorted_refs), fp_short, lcsc])

    out_csv.parent.mkdir(parents=True, exist_ok=True)
    with out_csv.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        writer.writerow(["Comment", "Designator", "Footprint", "LCSC Part #"])
        writer.writerows(rows)

    return {
        "path": str(out_csv),
        "rows": len(rows),
        "parts_count": parts_count,
        "missing_lcsc_refs": missing_lcsc_refs,
    }


def _normalize_cpl_side(raw_side: str) -> str:
    s = raw_side.strip().lower()
    if s in ("bottom", "back", "b.cu", "b"):
        return "Bottom"
    return "Top"


def _fmt_rot_deg(rot: float) -> str:
    norm = round(float(rot) % 360.0, 2)
    if norm >= 360.0:
        norm = 0.0
    if abs(norm - round(norm)) < 1e-9:
        return str(int(round(norm)))
    return f"{norm:g}"


# KiCad -> JLCPCB SMT CPL rotation offset table: (regex, offset_deg, rule_name, needs_3d_review)
# Guardrail: all built-in LQFP/QFN/DFN rules keep needs_3d_review=True due to LCSC tape-and-reel orientation variation.
JLCPCB_ROTATION_OFFSETS: tuple[tuple[re.Pattern[str], float, str, bool], ...] = (
    (
        re.compile(r"(?:^|[:_\-])(?:R|C|L|FB)_(?:0201|0402|0603|0805|1206|1210)(?:[_A-Za-z0-9]|$)", re.I),
        0.0,
        "smd_passive_2pin",
        False,
    ),
    (re.compile(r"(?:LQFP|TQFP|PQFP|HQFP|VQFP|QFP)", re.I), 270.0, "qfp_270", True),
    (re.compile(r"(?:WQFN|VQFN|UQFN|HVQFN|MLF|QFN|WDFN|TDFN|DFN)", re.I), 270.0, "qfn_dfn_270", True),
    (re.compile(r"(?:SOIC|TSOP|TSSOP|SSOP|MSOP|VSOP|QSOP|SOP)(?:[^A-Za-z]|$)", re.I), 270.0, "soic_sop_270", False),
    (re.compile(r"(?:T?SOT[-_]?23[-_]?[56]|SC[-_]?70[-_]?[56])", re.I), 180.0, "sot23_5_6_180", True),
    (re.compile(r"(?:T?SOT[-_]?23|SC[-_]?59)(?!\s*[-_]?\s*[56])", re.I), 180.0, "sot23_3_180", False),
    (re.compile(r"SOT[-_]?223", re.I), 180.0, "sot223_180", False),
    (re.compile(r"(?:TO[-_]?252|DPAK)", re.I), 270.0, "to252_270", True),
    (
        re.compile(r"(?:SOD[-_]?(?:123|323|523)|DO[-_]?214|SMA|SMB|SMC|(?:^|[:_\-])(?:D|LED)_(?:0402|0603|0805|1206))", re.I),
        180.0,
        "diode_led_180",
        True,
    ),
    (
        re.compile(r"(?:ESP32|WROOM|WROVER|USB[-_]?C|USB[-_]?Micro|RJ45|PinHeader|JST|TerminalBlock|SW_)", re.I),
        0.0,
        "module_or_connector",
        True,
    ),
)


def _resolve_jlcpcb_rot_offset(
    footprint: str,
    explicit_offset: float | None = None,
) -> tuple[float, str, bool, bool]:
    """Return `(offset_deg, rule_name, needs_3d_review, matched)` for a footprint."""
    if explicit_offset is not None:
        return (float(explicit_offset) % 360.0, "contract_override", False, True)
    fp_text = str(footprint or "").strip()
    for pat, off_deg, rule_name, needs_review in JLCPCB_ROTATION_OFFSETS:
        if pat.search(fp_text):
            return (off_deg, rule_name, needs_review, True)
    return (0.0, "unmatched", True, False)


def generate_jlcpcb_cpl(
    out_csv: Path,
    *,
    pos_csv_path: Path | None = None,
    pcb_path: Path | None = None,
    contract: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate JLCPCB SMT compatible CPL CSV (`Designator,Mid X,Mid Y,Layer,Rotation`)."""
    merged = _merged_bom_components(pcb_path=pcb_path, sch_path=None, contract=contract)
    pcb_raw = _extract_pcb_components(pcb_path)
    excluded_refs: set[str] = set()
    for ref, info in pcb_raw.items():
        if _is_mechanical_or_virtual(ref, info["footprint"], info.get("pads")) or info["dnp"]:
            excluded_refs.add(ref)
    for ref, info in merged.items():
        if info["dnp"] or _is_wire_jumper_without_part(ref, info["value"], info["lcsc"]):
            excluded_refs.add(ref)

    rows: list[list[str]] = []
    rotation_compensated: list[dict[str, Any]] = []
    rotation_review_recommended_refs: list[str] = []
    rotation_unverified_refs: list[str] = []
    source = "pcb_ast"

    def _apply_rot(ref: str, fp_text: str, raw_rot: float) -> float:
        comp_info = merged.get(ref) or {}
        eff_fp = fp_text or str(comp_info.get("footprint") or "")
        explicit_off = comp_info.get("jlcpcb_rot_offset")
        off_deg, rule_name, needs_review, matched = _resolve_jlcpcb_rot_offset(eff_fp, explicit_off)
        final_rot = (float(raw_rot) + off_deg) % 360.0
        if abs(off_deg) > 1e-9 or rule_name == "contract_override":
            rotation_compensated.append(
                {
                    "ref": ref,
                    "footprint": _short_footprint(eff_fp) or eff_fp,
                    "raw_rot_deg": _rf(float(raw_rot) % 360.0),
                    "offset_deg": _rf(off_deg),
                    "final_rot_deg": _rf(final_rot),
                    "rule": rule_name,
                    "needs_3d_review": bool(needs_review),
                }
            )
        if needs_review:
            rotation_review_recommended_refs.append(ref)
        if not matched:
            rotation_unverified_refs.append(ref)
        return final_rot

    if pos_csv_path is not None and pos_csv_path.is_file():
        try:
            with pos_csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
                reader = csv.DictReader(fh)
                parsed_rows = list(reader)
        except OSError:
            parsed_rows = []
        if parsed_rows:
            source = "kicad_pos_csv"
            for r in parsed_rows:
                ref = str(r.get("Ref") or r.get("Designator") or "").strip()
                if not ref or ref in excluded_refs:
                    continue
                fp_val = str(r.get("Package") or r.get("Footprint") or "").strip()
                if _is_mechanical_or_virtual(ref, fp_val):
                    continue
                try:
                    px = float(str(r.get("PosX") or r.get("Mid X") or "0").replace("mm", "").strip())
                    py = float(str(r.get("PosY") or r.get("Mid Y") or "0").replace("mm", "").strip())
                    rot = float(str(r.get("Rot") or r.get("Rotation") or "0").strip())
                except ValueError:
                    continue
                side = _normalize_cpl_side(str(r.get("Side") or r.get("Layer") or "top"))
                final_rot = _apply_rot(ref, fp_val, rot)
                rows.append([ref, f"{px:.4f}mm", f"{py:.4f}mm", side, _fmt_rot_deg(final_rot)])

    if not rows:
        source = "pcb_ast"
        rotation_compensated.clear()
        rotation_review_recommended_refs.clear()
        rotation_unverified_refs.clear()
        for ref, info in sorted(merged.items(), key=lambda kv: _natural_ref_key(kv[0])):
            if ref in excluded_refs or info["dnp"]:
                continue
            y_up = -float(info["y_mm"])
            if abs(y_up) < 1e-9:
                y_up = 0.0
            final_rot = _apply_rot(ref, str(info.get("footprint") or ""), float(info["rot_deg"]))
            rows.append(
                [
                    ref,
                    f"{float(info['x_mm']):.4f}mm",
                    f"{y_up:.4f}mm",
                    _normalize_cpl_side(info["layer"]),
                    _fmt_rot_deg(final_rot),
                ]
            )
    else:
        rows.sort(key=lambda row: _natural_ref_key(row[0]))

    rotation_compensated.sort(key=lambda ent: _natural_ref_key(ent["ref"]))
    rotation_review_recommended_refs = sorted(set(rotation_review_recommended_refs), key=_natural_ref_key)
    rotation_unverified_refs = sorted(set(rotation_unverified_refs), key=_natural_ref_key)

    out_csv.parent.mkdir(parents=True, exist_ok=True)
    with out_csv.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        writer.writerow(["Designator", "Mid X", "Mid Y", "Layer", "Rotation"])
        writer.writerows(rows)

    cpl_meta: dict[str, Any] = {
        "path": str(out_csv),
        "rows": len(rows),
        "source": source,
        "rotation_compensated": rotation_compensated,
        "rotation_review_recommended_refs": rotation_review_recommended_refs,
        "rotation_unverified_refs": rotation_unverified_refs,
        "orientation_note": "Verify SMT component rotations (especially LQFP/QFN/DFN and polarized/connector parts) in JLCPCB 3D assembly preview before ordering.",
    }
    if source == "pcb_ast":
        cpl_meta["y_axis_inverted"] = True
    return cpl_meta


def generate_diy_jumper_checklist(
    out_md: Path,
    out_csv: Path,
    *,
    pcb_path: Path,
    contract: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate DIY single-sided top-side wire jumper, check-header, and Free-Bridge checklist."""
    ast = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
    ctx = extract_routing_context(ast)
    fp_by_ref = {str(fp.get("ref") or "").strip(): fp for fp in ctx["footprints"] if fp.get("ref")}

    free_bridge_buses: dict[str, list[str]] = defaultdict(list)
    for bus in (contract or {}).get("buses") or []:
        if not isinstance(bus, dict):
            continue
        bname = str(bus.get("name") or "BUS")
        for bref in bus.get("free_bridge_refs") or []:
            bref_s = str(bref).strip()
            if bref_s:
                free_bridge_buses[bref_s].append(bname)

    entries: list[dict[str, Any]] = []
    recorded_coords: list[tuple[tuple[float, float], tuple[float, float]]] = []

    for ref in sorted(fp_by_ref, key=_natural_ref_key):
        fp = fp_by_ref[ref]
        pads = fp.get("pads") or []
        fp_spec = str(fp.get("footprint") or "")
        if _is_mechanical_or_virtual(ref, fp_spec, pads) or len(pads) < 2:
            continue

        ru = ref.upper()
        p1, p2 = pads[0], pads[-1]
        fx, fy = _rf(p1["x_mm"]), _rf(p1["y_mm"])
        tx, ty = _rf(p2["x_mm"]), _rf(p2["y_mm"])
        span = _rf(math.hypot(tx - fx, ty - fy))
        n1 = str(p1.get("net") or "")
        n2 = str(p2.get("net") or "")
        same_net_2pin = (
            len(pads) == 2
            and not p1.get("is_npth")
            and not p2.get("is_npth")
            and bool(n1)
            and n1 == n2
        )

        kind = ""
        notes = ""
        net_label = n1 if n1 == n2 else f"{n1} -> {n2}".strip(" ->")
        if ref in free_bridge_buses:
            kind = "Free-Bridge"
            notes = f"Component body bridges B.Cu bus ({', '.join(free_bridge_buses[ref])}); zero extra wire needed."
        elif ru.startswith("JMP") or same_net_2pin:
            kind = "Wire Jumper"
            notes = "Install insulated top-side wire bridge between pads."
        elif ru.startswith("JP"):
            kind = "Test/Isolation Jumper"
            notes = "Measure downstream voltage before closing/soldering header."

        if kind:
            entries.append(
                {
                    "ref": ref,
                    "kind": kind,
                    "net": net_label,
                    "from_x_mm": fx,
                    "from_y_mm": fy,
                    "to_x_mm": tx,
                    "to_y_mm": ty,
                    "span_mm": span,
                    "value": str(fp.get("value") or ""),
                    "notes": notes,
                }
            )
            recorded_coords.append(((fx, fy), (tx, ty)))

    silk_idx = 1
    for item in ast[1:]:
        if not isinstance(item, list) or not item or item[0] != "gr_line":
            continue
        layer_sub = find_sub(item, "layer")
        if not layer_sub or len(layer_sub) < 2 or str(layer_sub[1]) not in ("F.SilkS", "F.Silkscreen"):
            continue
        stroke_sub = find_sub(item, "stroke")
        type_sub = find_sub(stroke_sub, "type") if stroke_sub is not None else None
        if not type_sub or len(type_sub) < 2 or str(type_sub[1]).lower() != "dash":
            continue
        s = parse_xy(find_sub(item, "start"))
        e = parse_xy(find_sub(item, "end"))
        if s is None or e is None:
            continue
        already = any(
            (math.hypot(s[0] - a[0], s[1] - a[1]) <= 0.15 and math.hypot(e[0] - b[0], e[1] - b[1]) <= 0.15)
            or (math.hypot(s[0] - b[0], s[1] - b[1]) <= 0.15 and math.hypot(e[0] - a[0], e[1] - a[1]) <= 0.15)
            for a, b in recorded_coords
        )
        if not already:
            fx, fy = _rf(s[0]), _rf(s[1])
            tx, ty = _rf(e[0]), _rf(e[1])
            entries.append(
                {
                    "ref": f"SILK_JMP_{silk_idx}",
                    "kind": "Silkscreen Jumper",
                    "net": "",
                    "from_x_mm": fx,
                    "from_y_mm": fy,
                    "to_x_mm": tx,
                    "to_y_mm": ty,
                    "span_mm": _rf(math.hypot(tx - fx, ty - fy)),
                    "value": "Wire Bridge",
                    "notes": "Dashed F.SilkS jumper annotation.",
                }
            )
            silk_idx += 1

    out_csv.parent.mkdir(parents=True, exist_ok=True)
    with out_csv.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        writer.writerow(
            ["Ref", "Kind", "Net", "From_X_mm", "From_Y_mm", "To_X_mm", "To_Y_mm", "Span_mm", "Value", "Notes"]
        )
        for ent in entries:
            writer.writerow(
                [
                    ent["ref"],
                    ent["kind"],
                    ent["net"],
                    ent["from_x_mm"],
                    ent["from_y_mm"],
                    ent["to_x_mm"],
                    ent["to_y_mm"],
                    ent["span_mm"],
                    ent["value"],
                    ent["notes"],
                ]
            )

    md_lines = [
        f"# DIY Single-Sided Top Jumper & Bridge Checklist ({pcb_path.stem})",
        "",
        "1. Verify `etch_mirror_B_Cu.pdf` is 1:1 mirrored before UV/toner transfer.",
        "2. Drill THT pads and inspect `B.Cu` copper continuity before soldering.",
        "3. Install top-side wire jumpers and axial Free-Bridge components per the table below.",
        "4. If `JP_5V_CHECK` is present, verify `5.0 V` regulated output before bridging power.",
        "",
    ]
    if entries:
        md_lines.extend(
            [
                "| Ref | Kind | Net | From (mm) | To (mm) | Span (mm) | Value | Notes |",
                "| :--- | :--- | :--- | :--- | :--- | ---: | :--- | :--- |",
            ]
        )
        for ent in entries:
            md_lines.append(
                f"| `{ent['ref']}` | {ent['kind']} | `{ent['net']}` | "
                f"({ent['from_x_mm']}, {ent['from_y_mm']}) | ({ent['to_x_mm']}, {ent['to_y_mm']}) | "
                f"{ent['span_mm']} | {ent['value']} | {ent['notes']} |"
            )
    else:
        md_lines.append("_No top-side wire jumpers, check headers, or Free-Bridge components detected._")
    md_lines.append("")
    write_utf8_no_bom(out_md, "\n".join(md_lines))

    return {
        "md_path": str(out_md),
        "csv_path": str(out_csv),
        "count": len(entries),
        "entries": entries,
    }


def build_fab_pack(
    mode: str,
    export_dir: Path,
    *,
    pcb_path: Path,
    sch_path: Path | None = None,
    contract: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build lightweight DIY or JLCPCB manufacturing pack artifacts in `export_dir`."""
    export_dir.mkdir(parents=True, exist_ok=True)
    stem = pcb_path.stem

    if mode == "diy-water-wash":
        jumper_info = generate_diy_jumper_checklist(
            export_dir / "diy_jumper_list.md",
            export_dir / "diy_jumper_list.csv",
            pcb_path=pcb_path,
            contract=contract,
        )
        return {
            "mode": mode,
            "diy_jumper_list_md": jumper_info["md_path"],
            "diy_jumper_list_csv": jumper_info["csv_path"],
            "jumper_count": jumper_info["count"],
        }

    gerber_dir = export_dir / "gerbers"
    zip_path = package_gerbers_and_drill_zip(gerber_dir, export_dir / "gerbers_and_drill.zip")
    bom_info = generate_jlcpcb_bom(
        export_dir / "jlcpcb_bom.csv",
        pcb_path=pcb_path,
        sch_path=sch_path,
        contract=contract,
    )
    cpl_info = generate_jlcpcb_cpl(
        export_dir / "jlcpcb_cpl.csv",
        pos_csv_path=export_dir / f"{stem}_cpl.csv",
        pcb_path=pcb_path,
        contract=contract,
    )
    return {
        "mode": mode,
        "gerbers_and_drill_zip": str(zip_path) if zip_path else None,
        "jlcpcb_bom_csv": bom_info["path"],
        "jlcpcb_bom_rows": bom_info["rows"],
        "jlcpcb_cpl_csv": cpl_info["path"],
        "jlcpcb_cpl_rows": cpl_info["rows"],
        "jlcpcb_cpl_source": cpl_info["source"],
        "missing_lcsc_refs": bom_info["missing_lcsc_refs"],
        "rotation_compensated": cpl_info["rotation_compensated"],
        "rotation_review_recommended_refs": cpl_info["rotation_review_recommended_refs"],
        "rotation_unverified_refs": cpl_info["rotation_unverified_refs"],
    }


__all__ = [
    "JLCPCB_ROTATION_OFFSETS",
    "build_fab_pack",
    "generate_diy_jumper_checklist",
    "generate_jlcpcb_bom",
    "generate_jlcpcb_cpl",
    "package_gerbers_and_drill_zip",
]
