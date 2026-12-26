"""Lightweight design review bundle builder (reports/review_bundle.json, stdlib only)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


def build_review_bundle(
    *,
    contract: dict[str, Any],
    eff_contract: dict[str, Any],
    fab_mode: str,
    files: dict[str, Any],
    previews: dict[str, Any],
    stages: dict[str, Any],
    iron_laws: dict[str, Any],
    connectivity: dict[str, Any] | None,
    si_report: dict[str, Any] | None,
    exports_manifest: dict[str, Any] | None,
    repair_suggestions: list[dict[str, Any]],
    stage_timings_s: dict[str, float],
    elapsed_sec: float,
    bom_audit: dict[str, Any] | None = None,
    cpl_audit: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble a concise, self-contained JSON design review bundle."""
    board = eff_contract.get("board") or {}
    fab_stage = stages.get("fab_rules") or {}
    routing_stage = stages.get("routing") or {}
    astar_res = routing_stage.get("astar") if isinstance(routing_stage.get("astar"), dict) else {}
    sync_stage = stages.get("project_sync") or {}
    si_data = si_report or {}
    si_summary = si_data.get("summary") if isinstance(si_data.get("summary"), dict) else {}
    conn = connectivity or {}

    net_ids = [n for n in (eff_contract.get("net_to_id") or {}) if n]
    bundle_files = dict(files)
    if sync_stage.get("sub_sheets"):
        bundle_files["sub_sheets"] = list(sync_stage["sub_sheets"])

    exp_meta = exports_manifest or {}
    gerber_val = exp_meta.get("gerber_validation")
    fab_pack = exp_meta.get("fab_pack") if isinstance(exp_meta.get("fab_pack"), dict) else {}
    eff_bom = bom_audit if bom_audit is not None else fab_pack.get("bom_audit")
    eff_cpl = cpl_audit if cpl_audit is not None else fab_pack.get("cpl_audit")
    bom_sum = (eff_bom or {}).get("summary") if isinstance(eff_bom, dict) else None
    return {
        "schema_version": "1.0",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "project": contract.get("project"),
        "project_stem": contract.get("project_stem"),
        "mode": fab_mode,
        "board_summary": {
            "width_mm": board.get("width_mm"),
            "height_mm": board.get("height_mm"),
            "layers": board.get("layers"),
            "stackup": fab_stage.get("stackup"),
            "component_count": len(eff_contract.get("components") or ()),
            "net_count": len(net_ids),
            "pour_count": len(eff_contract.get("pours") or ()),
        },
        "files": bundle_files,
        "previews": dict(previews),
        "iron_laws": dict(iron_laws),
        "routing_summary": {
            "strategy": routing_stage.get("strategy"),
            "status": routing_stage.get("status"),
            "bga_fanout": astar_res.get("bga_fanout"),
            "diff_bundles": astar_res.get("diff_bundles"),
            "auto_island": routing_stage.get("auto_island"),
            "ddr_tuning": routing_stage.get("ddr_tuning"),
            "incomplete_nets": list(conn.get("incomplete_nets") or ()),
            "same_layer_shorts": list(conn.get("same_layer_shorts") or ()),
        },
        "si_emc_summary": {
            "error_count": si_summary.get("error_count", 0),
            "warning_count": si_summary.get("warning_count", 0),
            "info_count": si_summary.get("info_count", 0),
            "waived_count": si_summary.get("waived_count", 0),
            "diff_pair_skews": si_data.get("diff_pair_skews"),
            "length_groups": si_data.get("length_groups"),
            "power_integrity": si_data.get("power_integrity"),
            "return_path_coverage": si_data.get("return_path_coverage"),
            "split_plane_crossings": si_summary.get("split_plane_crossings", 0),
            "missing_return_stitches": si_summary.get("missing_return_stitches", 0),
            "return_path_findings": {
                key: (si_data.get("findings") or {}).get(key, [])
                for key in ("split_plane_crossings", "missing_return_stitches")
            } if isinstance(si_data.get("findings"), dict) else {},
            "findings": list(si_data.get("findings") or ()),
        },
        "bom_audit": (
            {
                "online_checked": bool(eff_bom.get("online_checked")),
                "online_check_skipped": bool(eff_bom.get("online_check_skipped")),
                "summary": dict(bom_sum or {}),
            }
            if isinstance(eff_bom, dict)
            else None
        ),
        "cpl_orientation": (
            {
                "override_count": eff_cpl.get("override_count", 0),
                "rot_table_count": eff_cpl.get("rot_table_count", 0),
                "default_count": eff_cpl.get("default_count", 0),
                "manual_review_count": eff_cpl.get("manual_review_count", 0),
                "svg_path": fab_pack.get("cpl_orientation_svg"),
            }
            if isinstance(eff_cpl, dict)
            else None
        ),
        "gerber_validation": gerber_val,
        "repair_suggestions": list(repair_suggestions),
        "stage_timings_s": dict(stage_timings_s),
        "elapsed_sec": elapsed_sec,
    }


__all__ = ["build_review_bundle"]
