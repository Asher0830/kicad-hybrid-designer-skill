"""Internal helpers for the Phase 5 closed-loop pipeline and manufacturing pack."""

from __future__ import annotations

from .bom_audit import audit_bom, check_lcsc_online, validate_bom_offline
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
from .cpl_orientation import (
    apply_cpl_rotations,
    load_rotation_table,
    render_cpl_orientation_svg,
    resolve_rotation_offset,
)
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
    "apply_cpl_rotations",
    "audit_bom",
    "build_fab_pack",
    "build_repair_suggestions",
    "build_review_bundle",
    "check_lcsc_online",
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
    "load_rotation_table",
    "package_gerbers_and_drill_zip",
    "parse_drc_report",
    "parse_erc_report",
    "render_cpl_orientation_svg",
    "resolve_layer_copper_oz",
    "resolve_power_audit_params",
    "resolve_rotation_offset",
    "save_placement_cache",
    "save_stage_snapshot",
    "sync_contract_pours_to_pcb_file",
    "try_restore_stage_snapshot",
    "validate_bom_offline",
    "via_barrel_area_mm2",
    "via_max_current_a",
]
