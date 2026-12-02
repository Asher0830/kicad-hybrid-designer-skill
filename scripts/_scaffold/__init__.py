"""Modular KiCad scaffolding internals for scripts/scaffold_kicad.py."""

from .contract import (
    CANONICAL_NETCLASSES,
    CANONICAL_NETCLASS_SET,
    UUID4_RE,
    _KEEPOUT_KEYS,
    _REF_LIB_DEFAULTS,
    _SMD_2PIN_PRESETS,
    _copper_layer_names,
    _infer_lib_id,
    _normalize_pins,
    _parse_xy_entry,
    _require_finite_float,
    _require_positive_float,
    _rf,
    _sanitize_stem,
    _sort_pin_key,
    new_uuid,
    validate_and_normalize_contract,
)
from .deep_validate import run_deep_validation
from .footprints import (
    _ensure_justify_mirror,
    _ensure_uuid_child,
    _flip_layer_name,
    _flip_node_layers_recursive,
    _make_property_node,
    _negate_y_in_geom_recursive,
    _transform_child_at,
    adapt_footprint_ast,
    build_parametric_footprint_ast,
    find_footprint_dirs,
    resolve_footprint_file,
)
from .generators import (
    _build_layers_node,
    _compute_symbol_pin_layout,
    _write_utf8_no_bom,
    build_kicad_pcb,
    build_kicad_pro,
    build_kicad_sch,
    scaffold_from_contract,
)
from .symbols import (
    build_pwr_flag_symbol_ast,
    find_symbol_dirs,
    load_library_symbol,
    resolve_component_pins_with_symbol,
    resolve_symbol_file,
)

__all__ = [
    "CANONICAL_NETCLASSES",
    "CANONICAL_NETCLASS_SET",
    "UUID4_RE",
    "adapt_footprint_ast",
    "build_kicad_pcb",
    "build_kicad_pro",
    "build_kicad_sch",
    "build_parametric_footprint_ast",
    "build_pwr_flag_symbol_ast",
    "find_footprint_dirs",
    "find_symbol_dirs",
    "load_library_symbol",
    "new_uuid",
    "resolve_component_pins_with_symbol",
    "resolve_footprint_file",
    "resolve_symbol_file",
    "run_deep_validation",
    "scaffold_from_contract",
    "validate_and_normalize_contract",
]
