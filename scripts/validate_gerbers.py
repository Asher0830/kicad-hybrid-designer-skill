#!/usr/bin/env python3
"""Pure-Python stdlib RS-274X Gerber + Excellon drill 6-point verifier (v0.7.0 7D)."""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Any

_GERBER_EXTS = frozenset({
    ".gbr", ".gtl", ".gbl", ".gts", ".gbs", ".gto", ".gbo", ".gtp", ".gbp",
    ".gko", ".gm1", ".g1", ".g2", ".g3", ".g4", ".g5", ".g6",
})
_DRILL_EXTS = frozenset({".drl", ".xln", ".exc"})
_FORMAT_RE = re.compile(r"%FS([LT])([AI])X(\d)(\d)Y(\d)(\d)\*%")
_FILE_FUNC_RE = re.compile(r"%TF\.FileFunction,([^%*]+)\*%")
_COORD_RE = re.compile(r"([XYIJ])([+-]?\d+(?:\.\d+)?)")
_EXCELLON_TOOL_RE = re.compile(r"^T0*(\d+)(?:F[\d.]+)?(?:S[\d.]+)?C([+-]?\d*\.?\d+)", re.IGNORECASE)
_EXCELLON_SEL_RE = re.compile(r"^T0*(\d+)$", re.IGNORECASE)
_EXCELLON_XY_RE = re.compile(r"^(?:X([+-]?\d*\.?\d+))?(?:Y([+-]?\d*\.?\d+))?$", re.IGNORECASE)
_APERTURE_RE = re.compile(r"%ADD(\d+)([A-Za-z]+),?([^%*]*)\*%")


def _update_bbox(bbox: list[float] | None, x: float, y: float) -> list[float]:
    if bbox is None:
        return [x, y, x, y]
    return [min(bbox[0], x), min(bbox[1], y), max(bbox[2], x), max(bbox[3], y)]


def _parse_gerber_coord(raw: str, int_d: int, dec_d: int, zero_mode: str, unit_scale: float) -> float:
    if "." in raw:
        return float(raw) * unit_scale
    sign = -1.0 if raw.startswith("-") else 1.0
    digits = raw.lstrip("+-")
    total = int_d + dec_d
    if zero_mode == "T" and len(digits) < total:
        digits = digits.ljust(total, "0")
    val = int(digits) if digits else 0
    return sign * (val / (10 ** dec_d)) * unit_scale


def _classify_gerber_layer(name: str, file_function: str) -> str | None:
    ff = file_function.strip()
    if ff:
        parts = [p.strip() for p in ff.split(",")]
        kind = parts[0].lower()
        if kind == "copper" and len(parts) >= 3:
            side = parts[2].lower()
            if side == "top":
                return "F.Cu"
            if side == "bot":
                return "B.Cu"
            m = re.match(r"l(\d+)", parts[1].lower())
            if m:
                return f"In{int(m.group(1)) - 1}.Cu"
            return f"In.{parts[1]}"
        if kind == "soldermask" and len(parts) >= 2:
            return "F.Mask" if parts[1].lower() == "top" else "B.Mask"
        if kind == "profile":
            return "Edge.Cuts"
        if kind in ("legend", "silkscreen", "paste", "other"):
            return None

    low = Path(name).name.lower()
    ext = Path(low).suffix
    if ext == ".gtl" or "f_cu" in low or "f.cu" in low:
        return "F.Cu"
    if ext == ".gbl" or "b_cu" in low or "b.cu" in low:
        return "B.Cu"
    m_in = re.search(r"in(\d+)[_.]cu", low)
    if m_in:
        return f"In{int(m_in.group(1))}.Cu"
    if ext in (".g1", ".g2", ".g3", ".g4", ".g5", ".g6"):
        return f"In{ext[2:]}.Cu"
    if ext in (".gm1", ".gko") or "edge_cuts" in low or "edge.cuts" in low:
        return "Edge.Cuts"
    if ext == ".gts" or "f_mask" in low or "f.mask" in low:
        return "F.Mask"
    if ext == ".gbs" or "b_mask" in low or "b.mask" in low:
        return "B.Mask"
    return None


def _parse_arc_length_ok(x1: float, y1: float, x2: float, y2: float, cx: float, cy: float) -> bool:
    return math.hypot(x1 - cx, y1 - cy) > 1e-6 or math.hypot(x2 - cx, y2 - cy) > 1e-6


def _apply_gerber_cmd(
    cmd: str, state: dict[str, Any], segments: list[tuple[tuple[float, float], tuple[float, float]]], bbox: list[float] | None
) -> list[float] | None:
    if cmd == "G36":
        state["in_region"] = True
        return bbox
    if cmd == "G37":
        state["in_region"] = False
        state["region_count"] += 1
        return bbox
    if "G01" in cmd or cmd.startswith("G1X") or cmd.startswith("G1Y"):
        state["interp"] = 1
    elif "G02" in cmd:
        state["interp"] = 2
    elif "G03" in cmd:
        state["interp"] = 3

    d_match = re.search(r"D0?([123])$", cmd)
    d_code = int(d_match.group(1)) if d_match else None
    coords = {m.group(1): m.group(2) for m in _COORD_RE.finditer(cmd)}
    if not coords and d_code is None:
        return bbox
    nx = _parse_gerber_coord(coords["X"], state["ix"], state["dx"], state["zm"], state["scale"]) if "X" in coords else state["x"]
    ny = _parse_gerber_coord(coords["Y"], state["iy"], state["dy"], state["zm"], state["scale"]) if "Y" in coords else state["y"]
    ox, oy = state["x"], state["y"]
    if d_code == 1:
        state["draw_count"] += 1
        bbox = _update_bbox(_update_bbox(bbox, ox, oy), nx, ny)
        if not state["in_region"]:
            segments.append(((ox, oy), (nx, ny)))
    elif d_code == 3:
        state["flash_count"] += 1
        bbox = _update_bbox(bbox, nx, ny)
    if coords.get("I") or coords.get("J"):
        di = _parse_gerber_coord(coords.get("I", "0"), state["ix"], state["dx"], state["zm"], state["scale"])
        dj = _parse_gerber_coord(coords.get("J", "0"), state["iy"], state["dy"], state["zm"], state["scale"])
        if d_code == 1 and state["interp"] in (2, 3) and _parse_arc_length_ok(ox, oy, nx, ny, ox + di, oy + dj):
            bbox = _update_bbox(_update_bbox(bbox, ox, oy), nx, ny)
    state["x"], state["y"] = nx, ny
    return bbox


def parse_gerber_text(name: str, text: str) -> dict[str, Any]:
    """Parse an RS-274X Gerber file into counts, segments, bbox, and inferred KiCad layer."""
    state: dict[str, Any] = {
        "ix": 4, "dx": 6, "iy": 4, "dy": 6, "zm": "L", "scale": 1.0,
        "x": 0.0, "y": 0.0, "interp": 1, "in_region": False,
        "draw_count": 0, "flash_count": 0, "region_count": 0,
    }
    file_function = ""
    apertures: dict[str, str] = {}
    segments: list[tuple[tuple[float, float], tuple[float, float]]] = []
    bbox: list[float] | None = None

    m_ff = _FILE_FUNC_RE.search(text)
    if m_ff:
        file_function = m_ff.group(1)
    m_fs = _FORMAT_RE.search(text)
    if m_fs:
        state["zm"] = m_fs.group(1)
        state["ix"], state["dx"], state["iy"], state["dy"] = map(int, m_fs.groups()[2:])
    if "%MOIN*%" in text:
        state["scale"] = 25.4
    for m_ap in _APERTURE_RE.finditer(text):
        apertures[m_ap.group(1)] = f"{m_ap.group(2)}:{m_ap.group(3)}"

    in_ext = False
    for raw_line in text.replace("\r", "").split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        if in_ext:
            if "%" in line:
                in_ext = False
            continue
        if line.startswith("%"):
            if line.count("%") % 2 == 1:
                in_ext = True
            continue
        for part in line.split("*"):
            cmd = part.strip()
            if not cmd or cmd.startswith("G04") or cmd == "M02":
                continue
            bbox = _apply_gerber_cmd(cmd, state, segments, bbox)

    non_empty = (state["draw_count"] + state["flash_count"] + state["region_count"]) > 0
    return {
        "name": name,
        "layer": _classify_gerber_layer(name, file_function),
        "file_function": file_function,
        "unit_scale_mm": state["scale"],
        "aperture_count": len(apertures),
        "draw_count": state["draw_count"],
        "flash_count": state["flash_count"],
        "region_count": state["region_count"],
        "non_empty": non_empty,
        "segments": segments,
        "bbox": tuple(round(v, 4) for v in bbox) if bbox is not None else None,
    }


def _parse_excellon_coord(raw: str, unit_scale: float, dec_d: int, zero_mode: str) -> float:
    if "." in raw:
        return float(raw) * unit_scale
    sign = -1.0 if raw.startswith("-") else 1.0
    digits = raw.lstrip("+-")
    total = 6
    if zero_mode == "LZ" and len(digits) < total:
        digits = digits.ljust(total, "0")
    val = int(digits) if digits else 0
    return sign * (val / (10 ** dec_d)) * unit_scale


def parse_excellon_text(name: str, text: str) -> dict[str, Any]:
    """Parse an Excellon .drl/.xln file into tool diameters and hit coordinates (mm)."""
    unit_scale = 1.0
    dec_d = 3
    zero_mode = "TZ"
    tools: dict[int, float] = {}
    cur_tool: int | None = None
    cur_x, cur_y = 0.0, 0.0
    hits: list[dict[str, Any]] = []
    in_header = False

    for raw_line in text.replace("\r", "").split("\n"):
        line = raw_line.strip()
        if not line or line.startswith(";"):
            continue
        up = line.upper()
        if up == "M48":
            in_header = True
            continue
        if up in ("%", "M95"):
            in_header = False
            continue
        if up.startswith("METRIC"):
            unit_scale, dec_d = 1.0, 3
            zero_mode = "LZ" if "LZ" in up else "TZ"
            continue
        if up.startswith("INCH"):
            unit_scale, dec_d = 25.4, 4
            zero_mode = "LZ" if "LZ" in up else "TZ"
            continue
        m_tool = _EXCELLON_TOOL_RE.match(line)
        if m_tool:
            tools[int(m_tool.group(1))] = round(float(m_tool.group(2)) * unit_scale, 4)
            continue
        if in_header or up in ("G90", "G05", "M30", "M71", "M72"):
            continue
        m_sel = _EXCELLON_SEL_RE.match(line)
        if m_sel:
            tid = int(m_sel.group(1))
            cur_tool = None if tid == 0 else tid
            continue
        if "G85" in up:
            slot_parts = re.split(r"G85", line, maxsplit=1, flags=re.IGNORECASE)
            if len(slot_parts) == 2:
                m_s = _EXCELLON_XY_RE.match(slot_parts[0].strip())
                m_e = _EXCELLON_XY_RE.match(slot_parts[1].strip())
                if m_s and m_e:
                    if m_s.group(1) is not None:
                        cur_x = _parse_excellon_coord(m_s.group(1), unit_scale, dec_d, zero_mode)
                    if m_s.group(2) is not None:
                        cur_y = _parse_excellon_coord(m_s.group(2), unit_scale, dec_d, zero_mode)
                    sx, sy = cur_x, cur_y
                    if m_e.group(1) is not None:
                        cur_x = _parse_excellon_coord(m_e.group(1), unit_scale, dec_d, zero_mode)
                    if m_e.group(2) is not None:
                        cur_y = _parse_excellon_coord(m_e.group(2), unit_scale, dec_d, zero_mode)
                    diam = tools.get(cur_tool, 0.0) if cur_tool is not None else 0.0
                    hits.append({
                        "x_mm": round(0.5 * (sx + cur_x), 4),
                        "y_mm": round(0.5 * (sy + cur_y), 4),
                        "diam_mm": diam,
                        "tool": cur_tool,
                        "slot": True,
                    })
                    continue
        m_xy = _EXCELLON_XY_RE.match(line)
        if m_xy and (m_xy.group(1) is not None or m_xy.group(2) is not None):
            if m_xy.group(1) is not None:
                cur_x = _parse_excellon_coord(m_xy.group(1), unit_scale, dec_d, zero_mode)
            if m_xy.group(2) is not None:
                cur_y = _parse_excellon_coord(m_xy.group(2), unit_scale, dec_d, zero_mode)
            diam = tools.get(cur_tool, 0.0) if cur_tool is not None else 0.0
            hits.append({"x_mm": round(cur_x, 4), "y_mm": round(cur_y, 4), "diam_mm": diam, "tool": cur_tool})

    diams = [h["diam_mm"] for h in hits if h["diam_mm"] > 0]
    return {"name": name, "tools": tools, "hits": hits, "min_diam_mm": min(diams) if diams else None}


def _load_fab_files(target: Path) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    gerbers: list[tuple[str, str]] = []
    drills: list[tuple[str, str]] = []
    src = target
    if target.is_dir():
        gdir = target / "gerbers"
        gzip = target / "gerbers_and_drill.zip"
        if gdir.is_dir() and any(p.is_file() for p in gdir.iterdir()):
            src = gdir
        elif gzip.is_file():
            src = gzip

    def _route(fname: str, content: str) -> None:
        ext = Path(fname).suffix.lower()
        if ext in _DRILL_EXTS:
            drills.append((fname, content))
        elif ext in _GERBER_EXTS:
            gerbers.append((fname, content))

    if src.is_file() and src.suffix.lower() == ".zip":
        with zipfile.ZipFile(src, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                _route(info.filename, zf.read(info.filename).decode("utf-8", errors="ignore"))
    elif src.is_dir():
        for p in sorted(src.iterdir()):
            if p.is_file():
                _route(p.name, p.read_text(encoding="utf-8", errors="ignore"))
    else:
        raise FileNotFoundError(f"Gerber input path not found: {target}")
    return gerbers, drills


def _check_outline_closed(segments: list[tuple[tuple[float, float], tuple[float, float]]], tol: float = 0.05) -> tuple[bool, int]:
    if not segments:
        return False, 0
    endpoints: list[tuple[float, float]] = []
    buckets: dict[tuple[int, int], list[int]] = defaultdict(list)
    for (x1, y1), (x2, y2) in segments:
        for px, py in ((x1, y1), (x2, y2)):
            idx = len(endpoints)
            endpoints.append((px, py))
            buckets[(int(round(px / tol)), int(round(py / tol)))].append(idx)
    visited: set[int] = set()
    open_pts = 0
    for i, (px, py) in enumerate(endpoints):
        if i in visited:
            continue
        bx, by = int(round(px / tol)), int(round(py / tol))
        cluster: list[int] = []
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for j in buckets.get((bx + dx, by + dy), ()):
                    if j not in visited and math.hypot(endpoints[j][0] - px, endpoints[j][1] - py) <= tol:
                        visited.add(j)
                        cluster.append(j)
        if len(cluster) % 2 == 1:
            open_pts += 1
    return open_pts == 0, open_pts


def _check_copper_and_masks(
    parsed_g: list[dict[str, Any]],
    *,
    expected_layers: int | None,
    outline_bbox: tuple[float, float, float, float] | None,
    single_sided: bool,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    cu_by_layer = {g["layer"]: g for g in parsed_g if g["layer"] and (g["layer"] in ("F.Cu", "B.Cu") or g["layer"].startswith("In"))}
    mask_by_layer = {g["layer"]: g for g in parsed_g if g["layer"] in ("F.Mask", "B.Mask")}

    cnt_errs: list[str] = []
    found_cu = sorted(cu_by_layer.keys())
    if expected_layers is not None:
        exp_set = (
            {"B.Cu"} if expected_layers == 1 else
            ({"F.Cu", "B.Cu"} if expected_layers == 2 else
             {"F.Cu", "B.Cu", *(f"In{i}.Cu" for i in range(1, expected_layers - 1))})
        )
        missing = sorted(exp_set - set(cu_by_layer.keys()))
        if missing:
            cnt_errs.append(f"Missing expected copper layers: {missing} (found {found_cu})")
        elif len(cu_by_layer) != expected_layers:
            cnt_errs.append(f"Copper layer count {len(cu_by_layer)} != expected {expected_layers} ({found_cu})")
    elif len(cu_by_layer) < (1 if single_sided else 2):
        cnt_errs.append(f"Insufficient copper layers found: {found_cu}")

    empty_cu = sorted(ly for ly, g in cu_by_layer.items() if not g["non_empty"])
    empty_errs = [f"Empty copper Gerber layer(s): {empty_cu}"] if empty_cu else []

    mask_errs: list[str] = []
    req_masks = ("B.Mask",) if single_sided else ("F.Mask", "B.Mask")
    for mly in req_masks:
        mg = mask_by_layer.get(mly)
        if mg is None:
            mask_errs.append(f"Missing solder mask layer: {mly}")
        elif not mg["non_empty"]:
            mask_errs.append(f"Empty solder mask layer: {mly}")
        elif outline_bbox is not None and mg["bbox"] is not None:
            mx0, my0, mx1, my1 = mg["bbox"]
            ox0, oy0, ox1, oy1 = outline_bbox
            if mx0 < ox0 - 0.5 or my0 < oy0 - 0.5 or mx1 > ox1 + 0.5 or my1 > oy1 + 0.5:
                mask_errs.append(f"Solder mask {mly} bbox {mg['bbox']} extends outside Edge.Cuts {outline_bbox} (>0.5mm)")

    return (
        {"id": "copper_layer_count", "passed": not cnt_errs, "errors": cnt_errs, "details": {"found": found_cu, "expected": expected_layers}},
        {"id": "copper_non_empty", "passed": not empty_errs and bool(cu_by_layer), "errors": empty_errs or ([] if cu_by_layer else ["No copper layers found"]), "details": {"empty": empty_cu}},
        {"id": "solder_mask", "passed": not mask_errs, "errors": mask_errs, "details": {"found": sorted(mask_by_layer.keys()), "required": list(req_masks)}},
    )


def _check_drills(
    parsed_d: list[dict[str, Any]],
    *,
    outline_bbox: tuple[float, float, float, float] | None,
    min_drill_mm: float,
) -> dict[str, Any]:
    errs: list[str] = []
    all_hits = [h for d in parsed_d for h in d["hits"]]
    if not parsed_d:
        errs.append("Missing Excellon drill (.drl/.xln) file")
    elif not all_hits:
        errs.append("Excellon drill file contains zero drill hits")
    min_found: float | None = None
    oob = 0
    dups = 0
    buckets: dict[tuple[int, int], list[tuple[float, float]]] = defaultdict(list)
    for h in all_hits:
        x, y, diam = float(h["x_mm"]), float(h["y_mm"]), float(h["diam_mm"])
        if diam > 0:
            min_found = diam if min_found is None else min(min_found, diam)
        if outline_bbox is not None:
            ox0, oy0, ox1, oy1 = outline_bbox
            if x < ox0 - 0.05 or y < oy0 - 0.05 or x > ox1 + 0.05 or y > oy1 + 0.05:
                oob += 1
        bx, by = int(round(x / 0.05)), int(round(y / 0.05))
        is_dup = False
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for px, py in buckets.get((bx + dx, by + dy), ()):
                    if math.hypot(x - px, y - py) < 0.05:
                        is_dup = True
                        break
                if is_dup:
                    break
            if is_dup:
                break
        if is_dup:
            dups += 1
        buckets[(bx, by)].append((x, y))
    if oob:
        errs.append(f"{oob} drill hit(s) lie outside Edge.Cuts bounding box")
    if dups:
        errs.append(f"{dups} duplicate stacked drill hit(s) (<0.05mm apart)")
    if min_found is not None and min_found < min_drill_mm - 1e-4:
        errs.append(f"Minimum drill diameter {min_found:.3f}mm < limit {min_drill_mm:.3f}mm")
    return {
        "id": "excellon_drills",
        "passed": not errs,
        "errors": errs,
        "details": {"files": len(parsed_d), "hit_count": len(all_hits), "min_diam_mm": min_found, "oob": oob, "duplicates": dups},
    }


def validate_gerbers(
    target: Path,
    *,
    contract: dict[str, Any] | None = None,
    expected_layers: int | None = None,
    expected_width_mm: float | None = None,
    expected_height_mm: float | None = None,
    min_drill_mm: float | None = None,
) -> dict[str, Any]:
    """Run 6-point pure-Python RS-274X Gerber + Excellon drill validation."""
    board = (contract or {}).get("board") or {}
    eff_layers = expected_layers if expected_layers is not None else (int(board["layers"]) if board.get("layers") else None)
    eff_w = expected_width_mm if expected_width_mm is not None else (float(board["width_mm"]) if board.get("width_mm") else None)
    eff_h = expected_height_mm if expected_height_mm is not None else (float(board["height_mm"]) if board.get("height_mm") else None)
    eff_min_drill = float(min_drill_mm) if min_drill_mm is not None else (0.15 if (eff_layers or 2) >= 2 else 0.3)
    single_sided = eff_layers == 1

    raw_g, raw_d = _load_fab_files(target)
    parsed_g = [parse_gerber_text(name, txt) for name, txt in raw_g]
    parsed_d = [parse_excellon_text(name, txt) for name, txt in raw_d]

    edge = next((g for g in parsed_g if g["layer"] == "Edge.Cuts"), None)
    outline_bbox = edge["bbox"] if (edge and edge["bbox"]) else None
    edge_errs: list[str] = []
    open_pts = 0
    if edge is None or not edge["non_empty"]:
        edge_errs.append("Missing or empty Edge.Cuts outline Gerber")
    else:
        closed, open_pts = _check_outline_closed(edge["segments"])
        if not closed:
            edge_errs.append(f"Edge.Cuts outline is not closed ({open_pts} odd-degree endpoint(s))")
    edge_chk = {"id": "edge_cuts_closed", "passed": not edge_errs, "errors": edge_errs, "details": {"open_endpoints": open_pts, "bbox": outline_bbox}}

    dim_errs: list[str] = []
    measured_w = round(outline_bbox[2] - outline_bbox[0], 4) if outline_bbox else None
    measured_h = round(outline_bbox[3] - outline_bbox[1], 4) if outline_bbox else None
    if outline_bbox is not None:
        if eff_w is not None and abs(measured_w - eff_w) > 0.2:
            dim_errs.append(f"Edge.Cuts width {measured_w:.3f}mm != expected {eff_w:.3f}mm (±0.2mm)")
        if eff_h is not None and abs(measured_h - eff_h) > 0.2:
            dim_errs.append(f"Edge.Cuts height {measured_h:.3f}mm != expected {eff_h:.3f}mm (±0.2mm)")
    elif eff_w is not None or eff_h is not None:
        dim_errs.append("Cannot verify Edge.Cuts dimensions without outline bbox")
    dim_chk = {"id": "edge_cuts_dimensions", "passed": not dim_errs, "errors": dim_errs, "details": {"width_mm": measured_w, "height_mm": measured_h, "expected_w_mm": eff_w, "expected_h_mm": eff_h}}

    cnt_chk, empty_chk, mask_chk = _check_copper_and_masks(parsed_g, expected_layers=eff_layers, outline_bbox=outline_bbox, single_sided=single_sided)
    drill_chk = _check_drills(parsed_d, outline_bbox=outline_bbox, min_drill_mm=eff_min_drill)

    checks = [cnt_chk, empty_chk, edge_chk, dim_chk, drill_chk, mask_chk]
    errors = [e for ch in checks for e in ch["errors"]]
    return {
        "schema_version": "1.0",
        "target": str(target),
        "passed": not errors,
        "error_count": len(errors),
        "errors": errors,
        "checks": {ch["id"]: ch for ch in checks},
        "files": {"gerbers": [g["name"] for g in parsed_g], "drills": [d["name"] for d in parsed_d]},
    }


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Pure-Python RS-274X Gerber + Excellon drill 6-point verifier.")
    p.add_argument("target", help="Gerber directory, fab_pack directory, or gerbers_and_drill.zip")
    p.add_argument("--contract", default=None, help="Optional design.json to infer layers and board dimensions")
    p.add_argument("--layers", type=int, default=None, help="Override expected copper layer count")
    p.add_argument("--width-mm", type=float, default=None, help="Override expected board width (mm)")
    p.add_argument("--height-mm", type=float, default=None, help="Override expected board height (mm)")
    p.add_argument("--min-drill-mm", type=float, default=None, help="Minimum allowed drill diameter (mm)")
    p.add_argument("--json", action="store_true", help="Emit JSON report to stdout")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    contract = json.loads(Path(args.contract).read_text(encoding="utf-8-sig")) if args.contract else None
    try:
        res = validate_gerbers(
            Path(args.target), contract=contract, expected_layers=args.layers,
            expected_width_mm=args.width_mm, expected_height_mm=args.height_mm, min_drill_mm=args.min_drill_mm,
        )
    except (OSError, zipfile.BadZipFile, ValueError) as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        tag = "[PASS]" if res["passed"] else "[FAIL]"
        print(f"{tag} Gerber validation ({res['error_count']} error(s)) on {res['target']}")
        for err in res["errors"]:
            print(f"  [ERROR] {err}")
    return 0 if res["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
