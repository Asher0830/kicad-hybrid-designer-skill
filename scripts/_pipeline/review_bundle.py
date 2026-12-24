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

    gerber_val = (exports_manifest or {}).get("gerber_validation")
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
            "incomplete_nets": list(conn.get("incomplete_nets") or ()),
            "same_layer_shorts": list(conn.get("same_layer_shorts") or ()),
        },
        "si_emc_summary": {
            "error_count": si_summary.get("error_count", 0),
            "warning_count": si_summary.get("warning_count", 0),
            "info_count": si_summary.get("info_count", 0),
            "waived_count": si_summary.get("waived_count", 0),
            "diff_pair_skews": si_data.get("diff_pair_skews"),
            "power_integrity": si_data.get("power_integrity"),
            "findings": list(si_data.get("findings") or ()),
        },
        "gerber_validation": gerber_val,
        "repair_suggestions": list(repair_suggestions),
        "stage_timings_s": dict(stage_timings_s),
        "elapsed_sec": elapsed_sec,
    }


__all__ = ["build_review_bundle"]
