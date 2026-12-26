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
    from .cpl_orientation import (
        apply_cpl_rotations,
        load_rotation_table,
        render_cpl_orientation_svg,
        resolve_rotation_detail,
    )
else:
    from _routing.common import extract_routing_context, write_utf8_no_bom
    from _scaffold.contract import _rf, _sort_pin_key
    from _sexp import find_all_sub, find_sub, parse_sexp, parse_xy
    from _pipeline.cpl_orientation import (
        apply_cpl_rotations,
        load_rotation_table,
        render_cpl_orientation_svg,
        resolve_rotation_detail,
    )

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


def _load_rotation_offsets_compat() -> tuple[tuple[re.Pattern[str], float, str, bool], ...]:
    table = load_rotation_table()
    entries: list[tuple[re.Pattern[str], float, str, bool]] = []
    for rule in table.get("rules") or ():
        if not isinstance(rule, dict) or not rule.get("pattern"):
            continue
        conf = str(rule.get("confidence") or "medium").lower()
        needs_rev = bool(rule["needs_3d_review"]) if "needs_3d_review" in rule else (conf != "high")
        entries.append(
            (
                re.compile(str(rule["pattern"]), re.I),
                float(rule.get("offset_deg", 0.0)) % 360.0,
                str(rule.get("rule_name") or rule["pattern"]),
                needs_rev,
            )
        )
    return tuple(entries)


# KiCad -> JLCPCB SMT CPL rotation offset table derived from resources/jlcpcb_rot_table.json (SSOT).
JLCPCB_ROTATION_OFFSETS: tuple[tuple[re.Pattern[str], float, str, bool], ...] = _load_rotation_offsets_compat()


def _resolve_jlcpcb_rot_offset(
    footprint: str,
    explicit_offset: float | None = None,
) -> tuple[float, str, bool, bool]:
    """Return `(offset_deg, rule_name, needs_3d_review, matched)` for a footprint."""
    comp_spec = {"jlcpcb_rot_offset": explicit_offset} if explicit_offset is not None else None
    off_deg, _src, _conf, rule_name, needs_review, matched = resolve_rotation_detail(comp_spec, footprint)
    return (off_deg, rule_name, needs_review, matched)


def _collect_raw_cpl_rows(
    pos_csv_path: Path | None,
    merged: dict[str, dict[str, Any]],
    excluded_refs: set[str],
) -> tuple[str, list[dict[str, Any]]]:
    raw_rows: list[dict[str, Any]] = []
    source = "pcb_ast"
    if pos_csv_path is not None and pos_csv_path.is_file():
        try:
            with pos_csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
                parsed_rows = list(csv.DictReader(fh))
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
                comp_info = merged.get(ref) or {}
                spec_fp = str(comp_info.get("footprint") or "").strip()
                eff_fp = spec_fp if (spec_fp and (not fp_val or ":" not in fp_val)) else (fp_val or spec_fp)
                raw_rows.append(
                    {
                        "ref": ref,
                        "x_mm": px,
                        "y_mm": py,
                        "side": _normalize_cpl_side(str(r.get("Side") or r.get("Layer") or "top")),
                        "raw_rot_deg": rot,
                        "footprint": eff_fp,
                        "value": str(comp_info.get("value") or r.get("Val") or ""),
                    }
                )
    if not raw_rows:
        source = "pcb_ast"
        for ref, info in sorted(merged.items(), key=lambda kv: _natural_ref_key(kv[0])):
            if ref in excluded_refs or info["dnp"]:
                continue
            y_up = -float(info["y_mm"])
            if abs(y_up) < 1e-9:
                y_up = 0.0
            raw_rows.append(
                {
                    "ref": ref,
                    "x_mm": float(info["x_mm"]),
                    "y_mm": y_up,
                    "side": _normalize_cpl_side(info["layer"]),
                    "raw_rot_deg": float(info["rot_deg"]),
                    "footprint": str(info.get("footprint") or ""),
                    "value": str(info.get("value") or ""),
                }
            )
    else:
        raw_rows.sort(key=lambda ent: _natural_ref_key(ent["ref"]))
    return source, raw_rows


def generate_jlcpcb_cpl(
    out_csv: Path,
    *,
    pos_csv_path: Path | None = None,
    pcb_path: Path | None = None,
    contract: dict[str, Any] | None = None,
    strict_cpl: bool = False,
    svg_out: Path | None = None,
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

    source, raw_rows = _collect_raw_cpl_rows(pos_csv_path, merged, excluded_refs)
    rot_table = load_rotation_table()
    eff_contract = contract if contract is not None else {
        "components": [
            {"ref": r, "value": inf["value"], "footprint": inf["footprint"], "jlcpcb_rot_offset": inf["jlcpcb_rot_offset"]}
            for r, inf in merged.items()
        ]
    }
    rotated_rows, cpl_findings = apply_cpl_rotations(raw_rows, eff_contract, rot_table, strict_cpl=strict_cpl)

    rows: list[list[str]] = []
    rotation_compensated: list[dict[str, Any]] = []
    rotation_review_recommended_refs: list[str] = []
    rotation_unverified_refs: list[str] = []
    override_cnt = 0
    table_cnt = 0
    default_cnt = 0

    for ent in rotated_rows:
        ref = ent["ref"]
        eff_fp = ent["footprint"]
        off_deg = float(ent["offset_deg"])
        final_rot = float(ent["final_rot_deg"])
        src = str(ent["source"])
        if src == "override":
            override_cnt += 1
        elif src == "rot_table":
            table_cnt += 1
        else:
            default_cnt += 1
        if abs(off_deg) > 1e-9 or ent["rule"] == "contract_override":
            rotation_compensated.append(
                {
                    "ref": ref,
                    "footprint": _short_footprint(eff_fp) or eff_fp,
                    "raw_rot_deg": _rf(float(ent["raw_rot_deg"])),
                    "offset_deg": _rf(off_deg),
                    "final_rot_deg": _rf(final_rot),
                    "rule": ent["rule"],
                    "source": src,
                    "confidence": ent["confidence"],
                    "needs_3d_review": bool(ent["needs_3d_review"]),
                }
            )
        if ent["needs_3d_review"]:
            rotation_review_recommended_refs.append(ref)
        if not ent["matched"]:
            rotation_unverified_refs.append(ref)
        rows.append([ref, f"{ent['x_mm']:.4f}mm", f"{ent['y_mm']:.4f}mm", ent["side"], _fmt_rot_deg(final_rot)])

    rotation_compensated.sort(key=lambda ent: _natural_ref_key(ent["ref"]))
    rotation_review_recommended_refs = sorted(set(rotation_review_recommended_refs), key=_natural_ref_key)
    rotation_unverified_refs = sorted(set(rotation_unverified_refs), key=_natural_ref_key)

    out_csv.parent.mkdir(parents=True, exist_ok=True)
    with out_csv.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        writer.writerow(["Designator", "Mid X", "Mid Y", "Layer", "Rotation"])
        writer.writerows(rows)

    svg_path_str: str | None = None
    if svg_out is not None and pcb_path is not None and pcb_path.is_file():
        svg_path_str = str(render_cpl_orientation_svg(pcb_path, rotated_rows, cpl_findings, svg_out))

    cpl_meta: dict[str, Any] = {
        "path": str(out_csv),
        "rows": len(rows),
        "source": source,
        "rotation_compensated": rotation_compensated,
        "rotation_review_recommended_refs": rotation_review_recommended_refs,
        "rotation_unverified_refs": rotation_unverified_refs,
        "cpl_orientation_svg": svg_path_str,
        "cpl_audit": {
            "override_count": override_cnt,
            "rot_table_count": table_cnt,
            "default_count": default_cnt,
            "manual_review_count": len(cpl_findings),
            "findings": cpl_findings,
        },
        "orientation_note": "Verify SMT component rotations (especially LQFP/QFN/DFN and polarized/connector parts) in cpl_orientation_check.svg and JLCPCB 3D assembly preview before ordering.",
    }
    if source == "pcb_ast":
        cpl_meta["y_axis_inverted"] = True
    return cpl_meta


def _write_diy_checklist(out_md, out_csv, pcb_path, entries):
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


def _index_free_bridge_buses(contract):
    free_bridge_buses: dict[str, list[str]] = defaultdict(list)
    for bus in (contract or {}).get("buses") or []:
        if not isinstance(bus, dict):
            continue
        bname = str(bus.get("name") or "BUS")
        for bref in bus.get("free_bridge_refs") or []:
            bref_s = str(bref).strip()
            if bref_s:
                free_bridge_buses[bref_s].append(bname)
    return free_bridge_buses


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

    free_bridge_buses = _index_free_bridge_buses(contract)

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

    _write_diy_checklist(out_md, out_csv, pcb_path, entries)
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
    strict_cpl: bool = False,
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
        strict_cpl=strict_cpl,
        svg_out=export_dir / "cpl_orientation_check.svg",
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
        "cpl_orientation_svg": cpl_info.get("cpl_orientation_svg"),
        "cpl_audit": cpl_info.get("cpl_audit"),
    }


__all__ = [
    "JLCPCB_ROTATION_OFFSETS",
    "build_fab_pack",
    "generate_diy_jumper_checklist",
    "generate_jlcpcb_bom",
    "generate_jlcpcb_cpl",
    "package_gerbers_and_drill_zip",
]
