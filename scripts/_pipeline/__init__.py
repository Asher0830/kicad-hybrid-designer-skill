"""Internal helpers for the Phase 5 closed-loop pipeline and manufacturing pack."""

from __future__ import annotations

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

__all__ = [
    "build_fab_pack",
    "build_repair_suggestions",
    "check_pcb_connectivity",
    "evaluate_iron_laws",
    "generate_diy_jumper_checklist",
    "generate_jlcpcb_bom",
    "generate_jlcpcb_cpl",
    "package_gerbers_and_drill_zip",
    "parse_drc_report",
    "parse_erc_report",
]
