"""Modular hybrid routing and geometry post-processing internals."""

from .astar import BoardRouter, RoutingHyperParams, deduplicate_close_pads, detect_exposed_pad, route_pcb_astar
from .auto_island import generate_auto_islands
from .bga_fanout import detect_bga_packages, fanout_bga_packages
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
from .fine_pitch import (
    detect_diff_pair_bundles,
    fanout_fine_pitch_connectors,
    fanout_interleaved_connector_gnd_inward,
    route_diff_pair_bundles,
)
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
    "RoutingHyperParams",
    "RoutingRules",
    "backup_file",
    "chamfer_bends_45deg",
    "deduplicate_close_pads",
    "detect_bga_packages",
    "detect_diff_pair_bundles",
    "detect_exposed_pad",
    "detect_pad_fanout_clearance",
    "dump_specctra_sexp",
    "export_pcb_to_dsn",
    "extract_pcb_pours",
    "extract_routing_context",
    "fanout_bga_packages",
    "fanout_fine_pitch_connectors",
    "fanout_interleaved_connector_gnd_inward",
    "generate_auto_islands",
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
    "route_diff_pair_bundles",
    "route_pcb_astar",
    "segment_hits_foreign_pad",
    "segment_hits_keepout",
    "segment_to_segment_dist",
    "specctra_to_mm",
    "split_collinear_junctions",
    "write_utf8_no_bom",
]
