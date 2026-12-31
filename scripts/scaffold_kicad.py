#!/usr/bin/env python3
"""JSON Hardware Contract -> KiCad 8/9/10 (.kicad_sch, .kicad_pcb, .kicad_pro) scaffolder (stdlib only)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

if __package__ == "scripts":
    from ._sexp import (  # noqa: F401
        QuotedStr,
        dump_sexp,
        find_all_sub,
        find_sub,
        parse_sexp,
        parse_xy,
    )
    from ._scaffold import (  # noqa: F401
        CANONICAL_NETCLASSES,
        CANONICAL_NETCLASS_SET,
        DEFAULT_HYBRID_LOCK_CLASSES,
        DIFF_PAIR_NETCLASSES,
        DIFF_SKEW_DEFAULT_BY_NETCLASS,
        NETCLASS_REGISTRY,
        UUID4_RE,
        _KEEPOUT_KEYS,
        _REF_LIB_DEFAULTS,
        _SMD_2PIN_PRESETS,
        _build_layers_node,
        _compute_symbol_pin_layout,
        _copper_layer_names,
        _ensure_justify_mirror,
        _ensure_uuid_child,
        _flip_layer_name,
        _flip_node_layers_recursive,
        _infer_lib_id,
        _make_property_node,
        _negate_y_in_geom_recursive,
        _normalize_pins,
        _parse_xy_entry,
        _require_finite_float,
        _require_positive_float,
        _rf,
        _sanitize_stem,
        _sort_pin_key,
        _transform_child_at,
        _write_utf8_no_bom,
        adapt_footprint_ast,
        build_kicad_pcb,
        build_kicad_pro,
        build_kicad_sch,
        build_parametric_footprint_ast,
        build_pwr_flag_symbol_ast,
        find_footprint_dirs,
        find_symbol_dirs,
        load_library_symbol,
        new_uuid,
        resolve_component_pins_with_symbol,
        resolve_footprint_file,
        resolve_symbol_file,
        run_deep_validation,
        scaffold_from_contract,
        validate_and_normalize_contract,
    )
else:
    from _sexp import (  # noqa: F401
        QuotedStr,
        dump_sexp,
        find_all_sub,
        find_sub,
        parse_sexp,
        parse_xy,
    )
    from _scaffold import (  # noqa: F401
        CANONICAL_NETCLASSES,
        CANONICAL_NETCLASS_SET,
        DEFAULT_HYBRID_LOCK_CLASSES,
        DIFF_PAIR_NETCLASSES,
        DIFF_SKEW_DEFAULT_BY_NETCLASS,
        NETCLASS_REGISTRY,
        UUID4_RE,
        _KEEPOUT_KEYS,
        _REF_LIB_DEFAULTS,
        _SMD_2PIN_PRESETS,
        _build_layers_node,
        _compute_symbol_pin_layout,
        _copper_layer_names,
        _ensure_justify_mirror,
        _ensure_uuid_child,
        _flip_layer_name,
        _flip_node_layers_recursive,
        _infer_lib_id,
        _make_property_node,
        _negate_y_in_geom_recursive,
        _normalize_pins,
        _parse_xy_entry,
        _require_finite_float,
        _require_positive_float,
        _rf,
        _sanitize_stem,
        _sort_pin_key,
        _transform_child_at,
        _write_utf8_no_bom,
        adapt_footprint_ast,
        build_kicad_pcb,
        build_kicad_pro,
        build_kicad_sch,
        build_parametric_footprint_ast,
        build_pwr_flag_symbol_ast,
        find_footprint_dirs,
        find_symbol_dirs,
        load_library_symbol,
        new_uuid,
        resolve_component_pins_with_symbol,
        resolve_footprint_file,
        resolve_symbol_file,
        run_deep_validation,
        scaffold_from_contract,
        validate_and_normalize_contract,
    )


def search_local_libraries(
    query: str,
    *,
    kind: str = "both",
    limit: int = 10,
    footprints_dirs: list[Path] | None = None,
    symbols_dirs: list[Path] | None = None,
) -> dict[str, Any]:
    """Fuzzy-search local KiCad `.pretty` footprints and `.kicad_sym` symbols by space-separated tokens."""
    tokens = [tok.lower() for tok in query.strip().split() if tok.strip()]
    if not tokens:
        raise ValueError("--search-lib query must not be empty")

    results: dict[str, Any] = {"query": query, "kind": kind, "footprints": [], "symbols": []}

    if kind in ("footprint", "both"):
        fp_dirs = find_footprint_dirs(footprints_dirs)
        fp_hits: list[tuple[int, str, str]] = []
        seen_fp: set[str] = set()
        for d in fp_dirs:
            pretty_dirs = [d] if d.name.endswith(".pretty") else sorted(d.glob("*.pretty"))
            for pdir in pretty_dirs:
                lib_name = pdir.stem
                for mod in sorted(pdir.glob("*.kicad_mod")):
                    full_id = f"{lib_name}:{mod.stem}"
                    if full_id in seen_fp:
                        continue
                    low = full_id.lower()
                    if all(tok in low for tok in tokens):
                        seen_fp.add(full_id)
                        score = len(full_id) - sum(len(t) for t in tokens)
                        fp_hits.append((score, full_id, str(mod)))
        fp_hits.sort(key=lambda item: (item[0], item[1]))
        results["footprints"] = [
            {"id": fid, "path": fpath} for _, fid, fpath in fp_hits[: max(1, int(limit))]
        ]

    if kind in ("symbol", "both"):
        sym_dirs = find_symbol_dirs(symbols_dirs)
        sym_hits: list[tuple[int, str, str]] = []
        seen_sym: set[str] = set()
        for d in sym_dirs:
            sym_files = [d] if d.suffix == ".kicad_sym" else sorted(d.glob("*.kicad_sym"))
            for sfile in sym_files:
                lib_name = sfile.stem
                try:
                    text = sfile.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                for line in text.splitlines():
                    stripped = line.lstrip()
                    if stripped.startswith('(symbol "') and len(line) - len(stripped) <= 4:
                        end_q = stripped.find('"', 9)
                        if end_q > 9:
                            sym_name = stripped[9:end_q]
                            if ":" in sym_name:
                                continue
                            full_id = f"{lib_name}:{sym_name}"
                            if full_id in seen_sym:
                                continue
                            low = full_id.lower()
                            if all(tok in low for tok in tokens):
                                seen_sym.add(full_id)
                                score = len(full_id) - sum(len(t) for t in tokens)
                                sym_hits.append((score, full_id, str(sfile)))
        sym_hits.sort(key=lambda item: (item[0], item[1]))
        results["symbols"] = [
            {"id": sid, "path": spath} for _, sid, spath in sym_hits[: max(1, int(limit))]
        ]

    return results


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Scaffold KiCad 8/9/10 (.kicad_sch, .kicad_pcb, .kicad_pro) skeletons from a JSON Hardware Contract.",
    )
    parser.add_argument("--contract", help="Path to JSON Hardware Contract file")
    parser.add_argument("--extract-mcu-sym", dest="extract_mcu_sym", help="Extract full MCU pinout (resolving extends) + VCAP split & decoupling stub from local .kicad_sym")
    parser.add_argument("--ref", default="U1", help="With --extract-mcu-sym, reference designator for the MCU (default U1)")
    parser.add_argument("--out", default=None, help="With --extract-mcu-sym, optional output JSON path")
    parser.add_argument("--search-lib", dest="search_lib", help="Fuzzy-search local KiCad footprint/symbol libraries")
    parser.add_argument("--kind", choices=("footprint", "symbol", "both"), default="both", help="With --search-lib, filter library kind")
    parser.add_argument("--limit", type=int, default=10, help="With --search-lib, max matches per kind")
    parser.add_argument("--validate", action="store_true", help="Validate contract JSON only without writing files")
    parser.add_argument(
        "--deep",
        action="store_true",
        help="With --validate, run Pin-to-Pad consistency & beginner subcircuit sanity checks",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="With --validate --deep, exit 1 if any unwaived warnings are found",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON summary (useful with --validate)")
    parser.add_argument("--out-dir", help="Output directory (mutually exclusive with --out-sch / --out-pcb)")
    parser.add_argument("--out-sch", help="Output .kicad_sch file path (must be paired with --out-pcb)")
    parser.add_argument("--out-pcb", help="Output .kicad_pcb file path (must be paired with --out-sch)")
    parser.add_argument(
        "--footprints-dir",
        action="append",
        dest="footprints_dirs",
        help="Optional KiCad footprint root or .pretty directory (may be specified multiple times)",
    )
    parser.add_argument(
        "--symbols-dir",
        action="append",
        dest="symbols_dirs",
        help="Optional KiCad symbol library directory containing .kicad_sym files (may be specified multiple times)",
    )
    parser.add_argument(
        "--no-kicad-lib",
        action="store_true",
        help="Skip local KiCad .kicad_mod/.kicad_sym lookup and generate parametric fallback footprints/symbols",
    )
    parser.add_argument(
        "--sch-multipage",
        action="store_true",
        default=None,
        help="Generate multi-page hierarchical schematics (root + power/banks/peripherals sub-sheets)",
    )
    return parser


def _search_cli(args, fp_dirs, sym_dirs):
    try:
        res = search_local_libraries(
            args.search_lib,
            kind=args.kind,
            limit=args.limit,
            footprints_dirs=fp_dirs,
            symbols_dirs=sym_dirs,
        )
    except ValueError as exc:
        print(f"[FAIL] {exc}")
        return 1
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        if res["footprints"]:
            print("Footprints:")
            for hit in res["footprints"]:
                print(f"  - {hit['id']}")
        if res["symbols"]:
            print("Symbols:")
            for hit in res["symbols"]:
                print(f"  - {hit['id']}")
        if not res["footprints"] and not res["symbols"]:
            print(f"[INFO] No local KiCad library matches for {args.search_lib!r}.")
    return 0


def _extract_mcu_sym_cli(args, sym_dirs):
    if __package__ == "scripts":
        from ._scaffold.mcu_extract import extract_mcu_symbol_contract_stub
    else:
        from _scaffold.mcu_extract import extract_mcu_symbol_contract_stub
    try:
        stub = extract_mcu_symbol_contract_stub(
            args.extract_mcu_sym, ref=str(args.ref or "U1"), symbols_dirs=sym_dirs
        )
    except ValueError as exc:
        print(f"[FAIL] {exc}")
        return 1
    if args.out:
        out_p = Path(args.out).resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(stub, indent=2) + "\n", encoding="utf-8")
    if args.json or not args.out:
        print(json.dumps(stub, indent=2))
    else:
        print(
            f"[PASS] Extracted {stub['symbol']} ({stub['pin_count']} pins, "
            f"vcap={stub['vcap_nets']}, components={len(stub['components'])}) -> {args.out}"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    fp_dirs = [Path(p) for p in args.footprints_dirs] if args.footprints_dirs else None
    sym_dirs = [Path(p) for p in args.symbols_dirs] if args.symbols_dirs else None

    if args.extract_mcu_sym:
        return _extract_mcu_sym_cli(args, sym_dirs)

    if args.search_lib:
        return _search_cli(args, fp_dirs, sym_dirs)

    if not args.contract:
        print("[FAIL] --contract <path.json> is required.")
        return 1

    contract_path = Path(args.contract)
    if not contract_path.is_file():
        print(f"[FAIL] Contract file not found: {contract_path}")
        return 1

    if args.validate:
        try:
            raw_data = json.loads(contract_path.read_text(encoding="utf-8-sig"))
            normalized = validate_and_normalize_contract(raw_data, default_project=contract_path.stem, base_dir=contract_path.parent)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            if args.json:
                print(json.dumps({"valid": False, "error": str(exc)}, indent=2))
            else:
                print(f"[FAIL] Invalid contract: {exc}")
            return 1

        summary: dict[str, Any] = {
            "valid": True,
            "project": normalized["project"],
            "layers": normalized["board"]["layers"],
            "outline": normalized["board"]["outline"],
            "components": len(normalized["components"]),
            "mounting_holes": len(normalized["mounting_holes"]),
            "keepouts": len(normalized["keepouts"]),
            "pours": len(normalized["pours"]),
            "nets": len([n for n in normalized["net_to_id"] if n]),
            "netclasses": sorted(normalized["netclasses"].keys()),
        }

        rc = 0
        if args.deep:
            deep_res = run_deep_validation(
                normalized,
                footprints_dirs=fp_dirs,
                symbols_dirs=sym_dirs,
                no_kicad_lib=bool(args.no_kicad_lib),
            )
            summary["deep"] = deep_res
            if deep_res["error_count"] > 0 or (args.strict and deep_res["warning_count"] > 0):
                summary["valid"] = False
                rc = 1

        if args.json:
            print(json.dumps(summary, indent=2))
        else:
            tag = "[PASS]" if rc == 0 else "[FAIL]"
            print(
                f"{tag} Contract valid={summary['valid']}: project={summary['project']}, layers={summary['layers']}, "
                f"components={summary['components']}, holes={summary['mounting_holes']}, "
                f"keepouts={summary['keepouts']}, pours={summary['pours']}, nets={summary['nets']}"
            )
            if args.deep:
                deep_res = summary["deep"]
                for err in deep_res["errors"]:
                    print(f"  [ERROR] {err['rule_id']}: {err['message']}")
                for warn in deep_res["warnings"]:
                    print(f"  [WARN]  {warn['rule_id']}: {warn['message']}")
                for info in deep_res.get("infos") or ():
                    print(f"  [INFO]  {info['rule_id']}: {info['message']}")
                if deep_res["waived_count"]:
                    print(f"  [INFO]  {deep_res['waived_count']} warning(s) waived via verification.waivers")
        return rc

    has_out_dir = args.out_dir is not None
    has_out_sch = args.out_sch is not None
    has_out_pcb = args.out_pcb is not None

    if has_out_dir and (has_out_sch or has_out_pcb):
        print("[FAIL] --out-dir cannot be combined with --out-sch or --out-pcb.")
        return 1
    if not has_out_dir and not (has_out_sch and has_out_pcb):
        print("[FAIL] Provide either --out-dir <dir> or both --out-sch <path> and --out-pcb <path>.")
        return 1

    try:
        outputs = scaffold_from_contract(
            contract_path,
            out_dir=Path(args.out_dir) if has_out_dir else None,
            out_sch=Path(args.out_sch) if has_out_sch else None,
            out_pcb=Path(args.out_pcb) if has_out_pcb else None,
            footprints_dirs=fp_dirs,
            symbols_dirs=sym_dirs,
            no_kicad_lib=bool(args.no_kicad_lib),
            sch_multipage=True if args.sch_multipage else None,
        )
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"[FAIL] {exc}")
        return 1

    if args.json:
        serialized = {k: ([str(p) for p in v] if isinstance(v, list) else str(v)) for k, v in outputs.items()}
        print(json.dumps(serialized, indent=2))
    else:
        extras = "".join(f", {k}={outputs[k]}" for k in ("pro", "dru") if k in outputs)
        if "sub_sheets" in outputs:
            extras += f", sub_sheets={len(outputs['sub_sheets'])}"
        print(f"[PASS] Scaffolded KiCad project: sch={outputs['sch']}, pcb={outputs['pcb']}{extras}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
