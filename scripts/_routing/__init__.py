"""Modular hybrid routing and geometry post-processing internals."""

from .astar import BoardRouter, deduplicate_close_pads, detect_exposed_pad, route_pcb_astar
from .common import (
    RoutingRules,
    backup_file,
    detect_pad_fanout_clearance,
    extract_pcb_pours,
    extract_routing_context,
    is_item_locked,
    load_pro_rules,
    make_segment_node,
    make_via_node,
    parse_dru_rules,
    point_hits_keepout,
    point_to_segment_dist,
    segment_hits_foreign_pad,
    segment_hits_keepout,
    segment_to_segment_dist,
    write_utf8_no_bom,
)
from .corridor import route_corridors_on_ast
from .polish import chamfer_bends_45deg, polish_pcb_ast, split_collinear_junctions
from .specctra import (
    dump_specctra_sexp,
    export_pcb_to_dsn,
    import_ses_into_pcb,
    parse_specctra_sexp,
    parse_specctra_sexp_all,
    specctra_to_mm,
)

__all__ = [
    "BoardRouter",
    "RoutingRules",
    "backup_file",
    "chamfer_bends_45deg",
    "deduplicate_close_pads",
    "detect_exposed_pad",
    "detect_pad_fanout_clearance",
    "dump_specctra_sexp",
    "export_pcb_to_dsn",
    "extract_pcb_pours",
    "extract_routing_context",
    "import_ses_into_pcb",
    "is_item_locked",
    "load_pro_rules",
    "make_segment_node",
    "make_via_node",
    "parse_dru_rules",
    "parse_specctra_sexp",
    "parse_specctra_sexp_all",
    "polish_pcb_ast",
    "point_hits_keepout",
    "point_to_segment_dist",
    "route_corridors_on_ast",
    "route_pcb_astar",
    "segment_hits_foreign_pad",
    "segment_hits_keepout",
    "segment_to_segment_dist",
    "specctra_to_mm",
    "split_collinear_junctions",
    "write_utf8_no_bom",
]
