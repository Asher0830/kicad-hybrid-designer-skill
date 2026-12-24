"""Internal helpers for the Phase 5 closed-loop pipeline and manufacturing pack."""

from __future__ import annotations

from .cache import (
    VALID_RESUME_STAGES,
    apply_cached_poses_to_pcb,
    compute_pipeline_hashes,
    extract_pcb_poses,
    load_placement_cache,
    save_placement_cache,
    save_stage_snapshot,
    sync_contract_pours_to_pcb_file,
    try_restore_stage_snapshot,
)
from .connectivity import check_pcb_connectivity
from .diagnostics import (
    build_repair_suggestions,
    evaluate_iron_laws,
    parse_drc_report,
    parse_erc_report,
)
from .fab_pack import (
    build_fab_pack,
    generate_diy_jumper_checklist,
    generate_jlcpcb_bom,
    generate_jlcpcb_cpl,
    package_gerbers_and_drill_zip,
)
from .power_integrity import (
    analyze_polygon_min_neck_mm,
    check_power_copper_necking,
    dc_current_density_a_mm2,
    dc_resistance_mohm,
    ipc2221_max_current_a,
    ipc2221_required_width_mm,
    ipc2221_temp_rise_c,
    is_power_audit_net,
    load_pro_power_width_mm,
    resolve_layer_copper_oz,
    resolve_power_audit_params,
    via_barrel_area_mm2,
    via_max_current_a,
)
from .review_bundle import build_review_bundle

__all__ = [
    "VALID_RESUME_STAGES",
    "analyze_polygon_min_neck_mm",
    "apply_cached_poses_to_pcb",
    "build_fab_pack",
    "build_repair_suggestions",
    "build_review_bundle",
    "check_pcb_connectivity",
    "check_power_copper_necking",
    "compute_pipeline_hashes",
    "dc_current_density_a_mm2",
    "dc_resistance_mohm",
    "evaluate_iron_laws",
    "extract_pcb_poses",
    "generate_diy_jumper_checklist",
    "generate_jlcpcb_bom",
    "generate_jlcpcb_cpl",
    "ipc2221_max_current_a",
    "ipc2221_required_width_mm",
    "ipc2221_temp_rise_c",
    "is_power_audit_net",
    "load_placement_cache",
    "load_pro_power_width_mm",
    "package_gerbers_and_drill_zip",
    "parse_drc_report",
    "parse_erc_report",
    "resolve_layer_copper_oz",
    "resolve_power_audit_params",
    "save_placement_cache",
    "save_stage_snapshot",
    "sync_contract_pours_to_pcb_file",
    "try_restore_stage_snapshot",
    "via_barrel_area_mm2",
    "via_max_current_a",
]
