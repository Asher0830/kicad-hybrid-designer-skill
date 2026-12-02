#!/usr/bin/env python3
"""Deterministic corridor bus router & declarative route CLI (stdlib only)."""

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
    from ._routing.common import RoutingRules, backup_file, write_utf8_no_bom
    from ._routing.corridor import route_corridors_on_ast
    from ._scaffold.contract import validate_and_normalize_contract
    from ._sexp import dump_sexp, parse_sexp
else:
    from _routing.common import RoutingRules, backup_file, write_utf8_no_bom
    from _routing.corridor import route_corridors_on_ast
    from _scaffold.contract import validate_and_normalize_contract
    from _sexp import dump_sexp, parse_sexp


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Route declarative traces and parallel non-crossing bus corridors on a .kicad_pcb.",
    )
    parser.add_argument("--spec", "--contract", dest="spec", required=True, help="Path to JSON Hardware Contract")
    parser.add_argument("--pcb", required=True, help="Path to input .kicad_pcb")
    parser.add_argument("--dru", help="Optional path to .kicad_dru (auto-discovered beside --pcb if omitted)")
    parser.add_argument("--pro", help="Optional path to .kicad_pro (auto-discovered beside --pcb if omitted)")
    parser.add_argument("--out-pcb", help="Optional output .kicad_pcb path (default overwrites --pcb in place)")
    parser.add_argument("--out-json", help="Optional path to write structured corridor routing report JSON")
    parser.add_argument(
        "--replace-existing",
        action="store_true",
        help="Remove prior unlocked tracks (and route vias) on targeted nets before routing",
    )
    parser.add_argument(
        "--polish",
        dest="polish",
        action="store_true",
        default=None,
        help="Run 45-degree chamfer post-processing after corridor routing",
    )
    parser.add_argument(
        "--no-polish",
        dest="polish",
        action="store_false",
        help="Disable 45-degree chamfer post-processing even if routing.polish_45deg is true",
    )
    parser.add_argument("--chamfer-mm", type=float, default=None, help="Chamfer size in mm for --polish (default: 0.5)")
    parser.add_argument("--dry-run", action="store_true", help="Run routing & checks without writing .kicad_pcb")
    parser.add_argument(
        "--no-backup",
        action="store_true",
        help="Disable automatic .bak backup when overwriting --pcb in place",
    )
    parser.add_argument("--json", action="store_true", help="Print structured JSON report to stdout")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    spec_path = Path(args.spec).resolve()
    pcb_path = Path(args.pcb).resolve()

    if not spec_path.is_file():
        msg = f"Contract/spec file not found: {spec_path}"
        if args.json:
            print(json.dumps({"errors": [msg]}, indent=2))
        else:
            print(f"[FAIL] {msg}")
        return 1

    if not pcb_path.is_file():
        msg = f"PCB file not found: {pcb_path}"
        if args.json:
            print(json.dumps({"errors": [msg]}, indent=2))
        else:
            print(f"[FAIL] {msg}")
        return 1

    try:
        raw_spec = json.loads(spec_path.read_text(encoding="utf-8-sig"))
        contract = validate_and_normalize_contract(raw_spec, default_project=spec_path.stem)
        pcb_root = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
        if not isinstance(pcb_root, list) or not pcb_root or pcb_root[0] != "kicad_pcb":
            raise ValueError(f"Invalid KiCad PCB S-expression: {pcb_path}")
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        if args.json:
            print(json.dumps({"errors": [str(exc)]}, indent=2))
        else:
            print(f"[FAIL] {exc}")
        return 1

    dru_path = Path(args.dru).resolve() if args.dru else None
    pro_path = Path(args.pro).resolve() if args.pro else None
    rules = RoutingRules.from_sources(pcb_path, dru_path=dru_path, pro_path=pro_path, contract=contract)

    report = route_corridors_on_ast(
        pcb_root,
        contract,
        rules,
        replace_existing=bool(args.replace_existing),
    )

    routing_cfg = contract.get("routing") if isinstance(contract.get("routing"), dict) else {}
    do_polish = bool(routing_cfg.get("polish_45deg", False)) if args.polish is None else bool(args.polish)
    if do_polish and not report["errors"]:
        chamfer_mm = (
            float(args.chamfer_mm)
            if args.chamfer_mm is not None
            else float(routing_cfg.get("chamfer_mm", 0.5))
        )
        if __package__ == "scripts":
            from ._routing.polish import polish_pcb_ast
        else:
            from _routing.polish import polish_pcb_ast
        report["polish"] = polish_pcb_ast(pcb_root, chamfer_mm=chamfer_mm)

    out_pcb_path = Path(args.out_pcb).resolve() if args.out_pcb else pcb_path
    is_inplace = out_pcb_path == pcb_path

    if not args.dry_run and not report["errors"]:
        if is_inplace and not args.no_backup:
            backup_file(out_pcb_path)
        write_utf8_no_bom(out_pcb_path, dump_sexp(pcb_root) + "\n")

    if args.out_json:
        write_utf8_no_bom(Path(args.out_json).resolve(), json.dumps(report, indent=2) + "\n")

    rc = 1 if report["errors"] else 0
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        tag = "[PASS]" if rc == 0 else "[FAIL]"
        print(
            f"{tag} routes={report['routes_applied']}, buses={report['buses_applied']}, "
            f"segments_added={report['segments_added']}, vias_added={report['vias_added']}, "
            f"crossings={len(report['crossings_detected'])}, warnings={len(report['warnings'])}, "
            f"errors={len(report['errors'])}"
        )
        for err in report["errors"]:
            print(f"  [ERROR] {err}")
        for warn in report["warnings"]:
            print(f"  [WARN]  {warn}")

    return rc


if __name__ == "__main__":
    sys.exit(main())
