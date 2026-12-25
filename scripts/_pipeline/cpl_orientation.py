"""JLCPCB CPL rotation offset resolver, CPL-001 auditor & pure-Python Pin 1 SVG generator."""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

if __package__ == "scripts._pipeline":
    from .._routing.common import extract_routing_context, write_utf8_no_bom
    from .._sexp import parse_sexp
else:
    from _routing.common import extract_routing_context, write_utf8_no_bom
    from _sexp import parse_sexp

DEFAULT_ROT_TABLE_PATH = Path(__file__).resolve().parent.parent.parent / "resources" / "jlcpcb_rot_table.json"
_POLARIZED_REF_RE = re.compile(r"^(?:U|IC|MOD|Q|D|LED|TVS|CR)(?:\d+|_|$)", re.IGNORECASE)
_POLARIZED_FP_RE = re.compile(
    r"(?:qfn|dfn|lqfp|tqfp|qfp|bga|ftg|fbga|soic|tssop|ssop|msop|sop|sot|to-252|dpak|usb[-_]?c|diode|led|cp_|c_elec|tantalum)",
    re.IGNORECASE,
)


def load_rotation_table(table_path: Path | None = None) -> dict[str, Any]:
    """Load the JLCPCB rotation offset SSOT JSON table."""
    target = table_path if table_path is not None else DEFAULT_ROT_TABLE_PATH
    data = json.loads(target.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or not isinstance(data.get("rules"), list):
        raise ValueError(f"Invalid JLCPCB rotation table: {target}")
    return data


def _extract_explicit_offset(comp_spec: dict[str, Any] | None) -> float | None:
    if not isinstance(comp_spec, dict):
        return None
    raw = comp_spec.get("jlcpcb_rot_offset")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val % 360.0 if math.isfinite(val) else None


def resolve_rotation_detail(
    comp_spec: dict[str, Any] | None,
    footprint: str,
    rot_table: dict[str, Any] | None = None,
) -> tuple[float, str, str, str, bool, bool]:
    """Return `(offset_deg, source, confidence, rule_name, needs_3d_review, matched)`."""
    explicit = _extract_explicit_offset(comp_spec)
    if explicit is not None:
        return (explicit, "override", "high", "contract_override", False, True)
    table = rot_table if rot_table is not None else load_rotation_table()
    fp_text = str(footprint or "").strip()
    for rule in table.get("rules") or ():
        if not isinstance(rule, dict):
            continue
        pat = str(rule.get("pattern") or "")
        if not pat or not re.search(pat, fp_text, re.IGNORECASE):
            continue
        off = float(rule.get("offset_deg", 0.0)) % 360.0
        conf = str(rule.get("confidence") or "medium").lower()
        rname = str(rule.get("rule_name") or pat)
        needs_rev = bool(rule["needs_3d_review"]) if "needs_3d_review" in rule else (conf != "high")
        return (off, "rot_table", conf, rname, needs_rev, True)
    return (0.0, "default", "low", "unmatched", True, False)


def resolve_rotation_offset(
    comp_spec: dict[str, Any] | None,
    footprint: str,
    rot_table: dict[str, Any] | None = None,
) -> tuple[float, str, str]:
    """Return `(offset_deg, source, confidence)` with precedence override > rot_table > default."""
    off, src, conf, _, _, _ = resolve_rotation_detail(comp_spec, footprint, rot_table)
    return (off, src, conf)


def is_polarized_or_multipin(ref: str, footprint: str, value: str = "") -> bool:
    """Return True for parts whose pick-and-place orientation requires checking."""
    ru = str(ref or "").strip().upper()
    if _POLARIZED_REF_RE.match(ru):
        return True
    fp_val = f"{footprint} {value}"
    return bool(_POLARIZED_FP_RE.search(fp_val))


def apply_cpl_rotations(
    cpl_rows: list[dict[str, Any]],
    contract: dict[str, Any] | None,
    rot_table: dict[str, Any] | None = None,
    *,
    strict_cpl: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Apply JLCPCB rotation offsets to CPL rows and emit CPL-001 review findings."""
    table = rot_table if rot_table is not None else load_rotation_table()
    comp_by_ref: dict[str, dict[str, Any]] = {}
    for comp in (contract or {}).get("components") or ():
        if isinstance(comp, dict) and comp.get("ref"):
            comp_by_ref[str(comp["ref"]).strip()] = comp

    out_rows: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []
    sev = "warning" if strict_cpl else "info"

    for row in cpl_rows:
        ref = str(row.get("ref") or row.get("Designator") or "").strip()
        comp_spec = comp_by_ref.get(ref)
        raw_fp = str(row.get("footprint") or row.get("Footprint") or row.get("Package") or "").strip()
        spec_fp = str((comp_spec or {}).get("footprint") or "").strip()
        eff_fp = spec_fp if (spec_fp and (not raw_fp or ":" not in raw_fp)) else (raw_fp or spec_fp)
        raw_rot = float(row.get("raw_rot_deg", row.get("rot_deg", row.get("Rotation", 0.0))) or 0.0) % 360.0
        off_deg, source, conf, rname, needs_rev, matched = resolve_rotation_detail(comp_spec, eff_fp, table)
        final_rot = (raw_rot + off_deg) % 360.0

        updated = dict(row)
        updated.update(
            {
                "ref": ref,
                "footprint": eff_fp,
                "raw_rot_deg": round(raw_rot, 3),
                "offset_deg": round(off_deg, 3),
                "final_rot_deg": round(final_rot, 3),
                "source": source,
                "confidence": conf,
                "rule": rname,
                "needs_3d_review": bool(needs_rev),
                "matched": bool(matched),
            }
        )
        out_rows.append(updated)

        val = str(row.get("value") or (comp_spec or {}).get("value") or "")
        if is_polarized_or_multipin(ref, eff_fp, val) and source != "override" and (conf != "high" or needs_rev):
            findings.append(
                {
                    "rule_id": "CPL-001",
                    "severity": sev,
                    "ref": ref,
                    "footprint": eff_fp,
                    "offset_deg": round(off_deg, 3),
                    "source": source,
                    "confidence": conf,
                    "message": (
                        f"Verify CPL orientation for '{ref}' ({eff_fp}, offset=+{off_deg:g} deg, "
                        f"source={source}, confidence={conf}) in cpl_orientation_check.svg & JLCPCB 3D preview."
                    ),
                }
            )
    return out_rows, findings


def _pick_pin1_pad(pads: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not pads:
        return None
    for target in ("1", "A1", "K", "C", "+"):
        for p in pads:
            if str(p.get("num") or "").strip().upper() == target:
                return p
    return pads[0]


def _svg_board_transform(ctx: dict[str, Any], width_px: int, height_px: int) -> tuple[float, float, float, float, float, float, float]:
    outline = ctx.get("board_outline") or {}
    ox = float((outline.get("origin_mm") or [0.0, 0.0])[0])
    oy = float((outline.get("origin_mm") or [0.0, 0.0])[1])
    bw = max(10.0, float(outline.get("width_mm") or 80.0))
    bh = max(10.0, float(outline.get("height_mm") or 60.0))
    pad = 40.0
    scale = min((width_px - 2.0 * pad) / bw, (height_px - 2.0 * pad - 36.0) / bh)
    tx = (width_px - bw * scale) * 0.5 - ox * scale
    ty = 28.0 + (height_px - 36.0 - bh * scale) * 0.5 - oy * scale
    return ox, oy, bw, bh, scale, tx, ty


def render_cpl_orientation_svg(
    pcb_ast: list,
    cpl_rows: list[dict[str, Any]],
    findings: list[dict[str, Any]],
    out_svg_path: Path,
) -> Path:
    """Render a zero-dependency SVG showing Pin 1 dots, 0-deg arrows, and orange review boxes."""
    if isinstance(pcb_ast, (str, Path)):
        pcb_ast = parse_sexp(Path(pcb_ast).read_text(encoding="utf-8-sig"))
    ctx = extract_routing_context(pcb_ast)
    fp_by_ref = {str(fp.get("ref") or "").strip(): fp for fp in ctx["footprints"] if fp.get("ref")}
    flagged_refs = {str(f.get("ref") or "") for f in findings if f.get("ref")}

    w_px, h_px = 980, 720
    ox, oy, bw, bh, sc, tx, ty = _svg_board_transform(ctx, w_px, h_px)

    def _sx(x_mm: float) -> float:
        return tx + x_mm * sc

    def _sy(y_mm: float) -> float:
        return ty + y_mm * sc

    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w_px}" height="{h_px}" viewBox="0 0 {w_px} {h_px}">',
        '<defs><marker id="arr" markerWidth="6" markerHeight="6" refX="5" refY="3" orient="auto">'
        '<path d="M0,0 L6,3 L0,6 Z" fill="#1d4ed8"/></marker></defs>',
        '<rect width="100%" height="100%" fill="#f8fafc"/>',
        '<text x="18" y="20" font-family="sans-serif" font-size="13" font-weight="bold" fill="#0f172a">'
        'JLCPCB CPL Orientation Check (Red dot = Pin 1, Blue arrow = Post-offset 0 deg, Orange box = Manual review)'
        '</text>',
        f'<rect x="{_sx(ox):.1f}" y="{_sy(oy):.1f}" width="{bw * sc:.1f}" height="{bh * sc:.1f}" '
        'fill="#ecfdf5" stroke="#065f46" stroke-width="2" rx="3"/>',
    ]

    for row in cpl_rows:
        ref = str(row.get("ref") or "").strip()
        fp = fp_by_ref.get(ref)
        if not fp:
            continue
        bbox = fp.get("courtyard_bbox")
        cx, cy = float(fp["x_mm"]), float(fp["y_mm"])
        if bbox and len(bbox) == 4:
            x0, y0, x1, y1 = (float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3]))
        else:
            x0, y0, x1, y1 = cx - 1.0, cy - 1.0, cx + 1.0, cy + 1.0
        layer = str(fp.get("layer") or "F.Cu")
        needs_orange = (ref in flagged_refs) or (row.get("confidence") != "high") or (row.get("source") == "default")
        is_bottom = layer == "B.Cu"
        stroke = "#ea580c" if needs_orange else ("#0284c7" if is_bottom else "#334155")
        fill = "#ffedd5" if needs_orange else ("#e0f2fe" if is_bottom else "#ffffff")
        sw = "2.2" if needs_orange else "1.1"
        dash = ' stroke-dasharray="4,2"' if is_bottom else ""

        lines.append(
            f'<rect x="{_sx(x0):.1f}" y="{_sy(y0):.1f}" width="{max(4.0, (x1 - x0) * sc):.1f}" '
            f'height="{max(4.0, (y1 - y0) * sc):.1f}" fill="{fill}" fill-opacity="0.82" '
            f'stroke="{stroke}" stroke-width="{sw}"{dash}/>'
        )
        p1 = _pick_pin1_pad(fp.get("pads") or [])
        if p1 is not None:
            lines.append(
                f'<circle cx="{_sx(float(p1["x_mm"])):.1f}" cy="{_sy(float(p1["y_mm"])):.1f}" r="3.4" fill="#dc2626"/>'
            )
        final_rot = float(row.get("final_rot_deg", fp.get("rot_deg", 0.0)))
        ang = -math.radians(final_rot)
        arrow_len = max(10.0, min(22.0, 0.42 * max(x1 - x0, y1 - y0) * sc))
        ax0, ay0 = _sx(cx), _sy(cy)
        ax1, ay1 = ax0 + arrow_len * math.cos(ang), ay0 + arrow_len * math.sin(ang)
        lines.append(
            f'<line x1="{ax0:.1f}" y1="{ay0:.1f}" x2="{ax1:.1f}" y2="{ay1:.1f}" '
            'stroke="#1d4ed8" stroke-width="1.6" marker-end="url(#arr)"/>'
        )
        off_deg = float(row.get("offset_deg", 0.0))
        label = escape(f"{ref} (+{off_deg:g}\u00b0)")
        lines.append(
            f'<text x="{ax0:.1f}" y="{ay0 - 4:.1f}" text-anchor="middle" font-family="monospace" '
            f'font-size="9" fill="#0f172a">{label}</text>'
        )

    lines.append("</svg>\n")
    out_svg_path.parent.mkdir(parents=True, exist_ok=True)
    write_utf8_no_bom(out_svg_path, "\n".join(lines))
    return out_svg_path


__all__ = [
    "DEFAULT_ROT_TABLE_PATH",
    "apply_cpl_rotations",
    "is_polarized_or_multipin",
    "load_rotation_table",
    "render_cpl_orientation_svg",
    "resolve_rotation_detail",
    "resolve_rotation_offset",
]
