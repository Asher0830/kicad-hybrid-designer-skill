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
from .review_bundle import build_review_bundle

__all__ = [
    "VALID_RESUME_STAGES",
    "apply_cached_poses_to_pcb",
    "build_fab_pack",
    "build_repair_suggestions",
    "build_review_bundle",
    "check_pcb_connectivity",
    "compute_pipeline_hashes",
    "evaluate_iron_laws",
    "extract_pcb_poses",
    "generate_diy_jumper_checklist",
    "generate_jlcpcb_bom",
    "generate_jlcpcb_cpl",
    "load_placement_cache",
    "package_gerbers_and_drill_zip",
    "parse_drc_report",
    "parse_erc_report",
    "save_placement_cache",
    "save_stage_snapshot",
    "sync_contract_pours_to_pcb_file",
    "try_restore_stage_snapshot",
]
