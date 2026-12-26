"""Reverse ECO: non-destructively sync `.kicad_pcb` edits back into `design.json`."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from _sexp import find_all_sub, parse_sexp

from .common import (
    backup_file,
    extract_footprint_info,
    extract_pcb_board_outline,
    extract_pcb_keepouts,
    extract_pcb_nets,
    write_utf8_no_bom,
)
from .forward import _keepouts_canonical_signature


def _resolve_raw_hole_refs(raw_spec: dict[str, Any]) -> list[str]:
    used_refs: set[str] = set()
    for comp in raw_spec.get("components") or []:
        if isinstance(comp, dict):
            ref = str(comp.get("ref", "")).strip()
            if ref:
                used_refs.add(ref)

    hole_refs: list[str] = []
    auto_idx = 1
    for hole in raw_spec.get("mounting_holes") or []:
        href = ""
        if isinstance(hole, dict) and hole.get("ref") is not None:
            href = str(hole["ref"]).strip()
        if not href:
            while f"H{auto_idx}" in used_refs:
                auto_idx += 1
            href = f"H{auto_idx}"
            auto_idx += 1
        used_refs.add(href)
        hole_refs.append(href)
    return hole_refs


def _sync_component_poses(updated_spec, pcb_fps, prune_missing):
    hole_refs = _resolve_raw_hole_refs(updated_spec)
    spec_refs_seen: set[str] = set()
    updated_entries: list[dict[str, Any]] = []
    unchanged_refs: list[str] = []
    spec_only_components: list[str] = []
    removed_refs: list[str] = []

    raw_comps = updated_spec.get("components")
    if isinstance(raw_comps, list):
        kept_comps: list[Any] = []
        for comp in raw_comps:
            if not isinstance(comp, dict):
                kept_comps.append(comp)
                continue
            ref = str(comp.get("ref", "")).strip()
            if ref:
                spec_refs_seen.add(ref)
            if ref not in pcb_fps:
                if prune_missing:
                    removed_refs.append(ref)
                else:
                    spec_only_components.append(ref)
                    kept_comps.append(comp)
                continue

            pinfo = pcb_fps[ref]
            changes: list[str] = []
            old_x = float(comp.get("x_mm", 0.0))
            old_y = float(comp.get("y_mm", 0.0))
            old_rot = float(comp.get("rot_deg", 0.0)) % 360.0
            old_layer = str(comp.get("layer", "F.Cu"))
            old_locked = bool(comp.get("locked", False))

            if abs(old_x - pinfo["x_mm"]) > 1e-4 or abs(old_y - pinfo["y_mm"]) > 1e-4:
                changes.append("xy")
            if abs((old_rot - pinfo["rot_deg"]) % 360.0) > 1e-4:
                changes.append("rot_deg")
            if old_layer != pinfo["layer"]:
                changes.append("layer")
            if old_locked != pinfo["locked"]:
                changes.append("locked")

            comp["x_mm"] = pinfo["x_mm"]
            comp["y_mm"] = pinfo["y_mm"]
            comp["rot_deg"] = pinfo["rot_deg"]
            comp["layer"] = pinfo["layer"]
            comp["locked"] = pinfo["locked"]
            kept_comps.append(comp)
            if changes:
                updated_entries.append({"ref": ref, "changes": changes})
            else:
                unchanged_refs.append(ref)
        updated_spec["components"] = kept_comps
    return hole_refs, spec_refs_seen, updated_entries, unchanged_refs, spec_only_components, removed_refs, raw_comps


def _sync_mounting_hole_poses(
    updated_spec, hole_refs, spec_refs_seen, pcb_fps, prune_missing, removed_refs, spec_only_components,
    updated_entries, unchanged_refs,
):
    raw_holes = updated_spec.get("mounting_holes")
    if isinstance(raw_holes, list):
        kept_holes: list[Any] = []
        for idx, hole in enumerate(raw_holes):
            href = hole_refs[idx] if idx < len(hole_refs) else f"H{idx + 1}"
            spec_refs_seen.add(href)
            if href not in pcb_fps:
                if prune_missing:
                    removed_refs.append(href)
                else:
                    spec_only_components.append(href)
                    kept_holes.append(hole)
                continue

            pinfo = pcb_fps[href]
            changes = []
            if isinstance(hole, list) and len(hole) >= 2:
                old_x, old_y = float(hole[0]), float(hole[1])
                if abs(old_x - pinfo["x_mm"]) > 1e-4 or abs(old_y - pinfo["y_mm"]) > 1e-4:
                    changes.append("xy")
                if abs(pinfo["rot_deg"] % 360.0) > 1e-4:
                    changes.append("rot_deg")
                if pinfo["layer"] != "F.Cu":
                    changes.append("layer")
                if not pinfo["locked"]:
                    changes.append("locked")
                if any(k in changes for k in ("rot_deg", "layer", "locked")):
                    kept_holes.append(
                        {
                            "ref": href,
                            "x_mm": pinfo["x_mm"],
                            "y_mm": pinfo["y_mm"],
                            "rot_deg": pinfo["rot_deg"],
                            "layer": pinfo["layer"],
                            "locked": pinfo["locked"],
                        }
                    )
                else:
                    hole[0] = pinfo["x_mm"]
                    hole[1] = pinfo["y_mm"]
                    kept_holes.append(hole)
            elif isinstance(hole, dict):
                old_x = float(hole.get("x_mm", hole.get("x", 0.0)))
                old_y = float(hole.get("y_mm", hole.get("y", 0.0)))
                old_rot = float(hole.get("rot_deg", 0.0)) % 360.0
                old_layer = str(hole.get("layer", "F.Cu"))
                old_locked = bool(hole.get("locked", True))
                if abs(old_x - pinfo["x_mm"]) > 1e-4 or abs(old_y - pinfo["y_mm"]) > 1e-4:
                    changes.append("xy")
                if abs((old_rot - pinfo["rot_deg"]) % 360.0) > 1e-4:
                    changes.append("rot_deg")
                if old_layer != pinfo["layer"]:
                    changes.append("layer")
                if old_locked != pinfo["locked"]:
                    changes.append("locked")
                hole.pop("x", None)
                hole.pop("y", None)
                hole["x_mm"] = pinfo["x_mm"]
                hole["y_mm"] = pinfo["y_mm"]
                hole["rot_deg"] = pinfo["rot_deg"]
                hole["layer"] = pinfo["layer"]
                hole["locked"] = pinfo["locked"]
                kept_holes.append(hole)
            else:
                kept_holes.append(hole)

            if changes:
                updated_entries.append({"ref": href, "changes": changes})
            else:
                unchanged_refs.append(href)
        updated_spec["mounting_holes"] = kept_holes


def _sync_board_geometry(pcb_root, updated_spec):
    pcb_outline = extract_pcb_board_outline(pcb_root)
    board_changes: list[str] = []
    board_obj = updated_spec.get("board")
    if not isinstance(board_obj, dict):
        board_obj = {}
        updated_spec["board"] = board_obj

    if pcb_outline["has_outline"]:
        if board_obj.get("width_mm") != pcb_outline["width_mm"]:
            board_obj["width_mm"] = pcb_outline["width_mm"]
            board_changes.append("width_mm")
        if board_obj.get("height_mm") != pcb_outline["height_mm"]:
            board_obj["height_mm"] = pcb_outline["height_mm"]
            board_changes.append("height_mm")
        if board_obj.get("outline") != pcb_outline["outline"]:
            board_obj["outline"] = pcb_outline["outline"]
            board_changes.append("outline")
        if "origin_mm" in board_obj or pcb_outline["origin_mm"] != [0.0, 0.0]:
            if board_obj.get("origin_mm") != pcb_outline["origin_mm"]:
                board_obj["origin_mm"] = pcb_outline["origin_mm"]
                board_changes.append("origin_mm")
        if pcb_outline["outline"] == "poly":
            if board_obj.get("outline_points_mm") != pcb_outline["outline_points_mm"]:
                board_obj["outline_points_mm"] = pcb_outline["outline_points_mm"]
                board_changes.append("outline_points_mm")
        elif "outline_points_mm" in board_obj:
            board_obj.pop("outline_points_mm", None)
            board_changes.append("outline_points_mm")

    if pcb_outline["thickness_mm"] is not None and board_obj.get("thickness_mm") != pcb_outline["thickness_mm"]:
        board_obj["thickness_mm"] = pcb_outline["thickness_mm"]
        board_changes.append("thickness_mm")

    cu_count = len(pcb_outline["copper_layers"])
    if cu_count in (2, 4, 6):
        orig_layers = board_obj.get("layers", 2)
        if not (orig_layers == 1 and cu_count == 2) and orig_layers != cu_count:
            board_obj["layers"] = cu_count
            board_changes.append("layers")

    # Sync keepouts
    pcb_keepouts = extract_pcb_keepouts(pcb_root)
    keepouts_changed = False
    if pcb_keepouts or "keepouts" in updated_spec:
        existing_ko = updated_spec.get("keepouts") or []
        if _keepouts_canonical_signature(existing_ko) != _keepouts_canonical_signature(pcb_keepouts):
            updated_spec["keepouts"] = pcb_keepouts
            keepouts_changed = True
    return board_changes, keepouts_changed


def run_reverse_eco(
    spec_path: Path,
    pcb_path: Path,
    *,
    out_spec_path: Path | None = None,
    include_new: bool = False,
    prune_missing: bool = False,
    dry_run: bool = False,
    no_backup: bool = False,
) -> dict[str, Any]:
    """Sync footprint poses/locks, board outline, and keepouts from `.kicad_pcb` back into `design.json`."""
    raw_spec = json.loads(spec_path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw_spec, dict):
        raise ValueError(f"Hardware contract root must be a JSON object: {spec_path}")
    updated_spec = copy.deepcopy(raw_spec)

    pcb_root = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
    if not isinstance(pcb_root, list) or not pcb_root or pcb_root[0] != "kicad_pcb":
        raise ValueError(f"Invalid .kicad_pcb S-expression: {pcb_path}")

    pcb_nets = extract_pcb_nets(pcb_root)
    pcb_fps: dict[str, dict[str, Any]] = {}
    for fp_node in find_all_sub(pcb_root, "footprint"):
        info = extract_footprint_info(fp_node, pcb_nets)
        ref = info["ref"]
        if not ref or ref == "REF**":
            continue
        if ref not in pcb_fps:
            pcb_fps[ref] = info

    hole_refs, spec_refs_seen, updated_entries, unchanged_refs, spec_only_components, removed_refs, raw_comps = _sync_component_poses(
        updated_spec, pcb_fps, prune_missing,
    )

    _sync_mounting_hole_poses(
        updated_spec, hole_refs, spec_refs_seen, pcb_fps, prune_missing, removed_refs, spec_only_components,
        updated_entries, unchanged_refs,
    )

    pcb_only_footprints = [ref for ref in pcb_fps if ref not in spec_refs_seen]
    imported_refs: list[str] = []
    if include_new and pcb_only_footprints:
        comp_list = updated_spec.get("components")
        if not isinstance(comp_list, list):
            comp_list = []
            updated_spec["components"] = comp_list
        for ref in pcb_only_footprints:
            pinfo = pcb_fps[ref]
            entry: dict[str, Any] = {
                "ref": ref,
                "value": pinfo["value"],
                "footprint": pinfo["footprint"],
                "x_mm": pinfo["x_mm"],
                "y_mm": pinfo["y_mm"],
                "rot_deg": pinfo["rot_deg"],
                "layer": pinfo["layer"],
                "locked": pinfo["locked"],
                "dnp": pinfo["dnp"],
                "pins": {k: v for k, v in pinfo["pad_nets"].items() if v},
            }
            if pinfo["datasheet"]:
                entry["datasheet"] = pinfo["datasheet"]
            if pinfo["lcsc"]:
                entry["lcsc"] = pinfo["lcsc"]
            if pinfo["mpn"]:
                entry["mpn"] = pinfo["mpn"]
            comp_list.append(entry)
            imported_refs.append(ref)

    # Sync board outline, thickness, and layers (protecting 1-layer DIY contracts)
    board_changes, keepouts_changed = _sync_board_geometry(pcb_root, updated_spec)

    target_spec = out_spec_path if out_spec_path is not None else spec_path
    backups: list[str] = []
    if not dry_run:
        if not no_backup and target_spec.resolve() == spec_path.resolve():
            bak = backup_file(spec_path)
            if bak is not None:
                backups.append(str(bak))
        write_utf8_no_bom(target_spec, json.dumps(updated_spec, indent=2) + "\n")

    return {
        "direction": "reverse",
        "spec": str(spec_path),
        "out_spec": str(target_spec),
        "pcb": str(pcb_path),
        "dry_run": bool(dry_run),
        "include_new": bool(include_new),
        "prune_missing": bool(prune_missing),
        "backups": backups,
        "components": {
            "updated": updated_entries,
            "unchanged": unchanged_refs,
            "imported": imported_refs,
            "removed": removed_refs,
            "pcb_only_footprints": pcb_only_footprints,
            "spec_only_components": spec_only_components,
        },
        "board_changes": board_changes,
        "keepouts_changed": keepouts_changed,
    }
