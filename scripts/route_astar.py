#!/usr/bin/env python3
"""Built-in 3-tuple A* multi-layer PCB router CLI (stdlib only)."""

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
    from ._routing.astar import RoutingHyperParams, route_pcb_astar
    from ._routing.common import RoutingRules, backup_file, write_utf8_no_bom
    from ._scaffold.contract import validate_and_normalize_contract
    from ._sexp import dump_sexp, parse_sexp
else:
    from _routing.astar import RoutingHyperParams, route_pcb_astar
    from _routing.common import RoutingRules, backup_file, write_utf8_no_bom
    from _scaffold.contract import validate_and_normalize_contract
    from _sexp import dump_sexp, parse_sexp


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Route a .kicad_pcb using the built-in data-driven 3-tuple A* engine (zero Java/FreeRouting dependency).",
    )
    parser.add_argument("--pcb", required=True, help="Path to input .kicad_pcb")
    parser.add_argument("--spec", "--contract", dest="spec", help="Optional path to JSON Hardware Contract")
    parser.add_argument("--dru", help="Optional path to .kicad_dru (auto-discovered beside --pcb if omitted)")
    parser.add_argument("--pro", help="Optional path to .kicad_pro (auto-discovered beside --pcb if omitted)")
    parser.add_argument("--out-pcb", help="Optional output .kicad_pcb path (default overwrites --pcb in place)")
    parser.add_argument("--out-json", help="Optional path to write structured A* routing report JSON")
    parser.add_argument("--grid-mm", type=float, default=None, help="Override A* grid pitch in mm")
    parser.add_argument(
        "--lock-mode",
        choices=["none", "critical", "all"],
        default=None,
        help="Apply KiCad native (locked yes) flag to generated traces/vias",
    )
    parser.add_argument(
        "--forbid-diff-vias",
        action="store_true",
        help="Disallow layer transitions (vias) on differential pairs",
    )
    parser.add_argument(
        "--route-planes",
        action="store_true",
        help="Force routing copper trunks on inner power/GND planes instead of relying on zone fill",
    )
    parser.add_argument(
        "--critical-only",
        action="store_true",
        help="Route Stage 1-2 fanout, planes, clocks, diff pairs, and lock_classes nets only (defaults lock-mode to all)",
    )
    parser.add_argument(
        "--lock-classes",
        default=None,
        help="Comma-separated NetClasses to lock under --critical-only (default: RF_50,HS_CLK,DIFF_PAIR,USB_DIFF,ETH_DIFF)",
    )
    parser.add_argument(
        "--no-power-widening",
        action="store_true",
        help="Disable layer-aware power track widening and parallel power via stitching",
    )
    parser.add_argument("--dry-run", action="store_true", help="Run routing without writing .kicad_pcb")
    parser.add_argument("--no-backup", action="store_true", help="Disable automatic .bak backup on in-place overwrite")
    parser.add_argument("--json", action="store_true", help="Print structured JSON report to stdout")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    pcb_path = Path(args.pcb).resolve()
    if not pcb_path.is_file():
        msg = f"PCB file not found: {pcb_path}"
        print(json.dumps({"status": "failed", "errors": [msg]}, indent=2) if args.json else f"[FAIL] {msg}")
        return 1

    contract: dict[str, Any] = {}
    if args.spec:
        spec_path = Path(args.spec).resolve()
        if not spec_path.is_file():
            msg = f"Contract/spec file not found: {spec_path}"
            print(json.dumps({"status": "failed", "errors": [msg]}, indent=2) if args.json else f"[FAIL] {msg}")
            return 1
        try:
            raw_spec = json.loads(spec_path.read_text(encoding="utf-8-sig"))
            contract = validate_and_normalize_contract(raw_spec, default_project=spec_path.stem, base_dir=spec_path.parent)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            print(json.dumps({"status": "failed", "errors": [str(exc)]}, indent=2) if args.json else f"[FAIL] {exc}")
            return 1

    try:
        pcb_root = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
        if not isinstance(pcb_root, list) or not pcb_root or pcb_root[0] != "kicad_pcb":
            raise ValueError(f"Invalid KiCad PCB S-expression: {pcb_path}")
    except (OSError, ValueError) as exc:
        print(json.dumps({"status": "failed", "errors": [str(exc)]}, indent=2) if args.json else f"[FAIL] {exc}")
        return 1

    dru_path = Path(args.dru).resolve() if args.dru else None
    pro_path = Path(args.pro).resolve() if args.pro else None
    rules = RoutingRules.from_sources(pcb_path, dru_path=dru_path, pro_path=pro_path, contract=contract)

    routing_cfg = contract.get("routing") if isinstance(contract.get("routing"), dict) else {}
    astar_cfg = routing_cfg.get("astar") if isinstance(routing_cfg.get("astar"), dict) else {}
    hybrid_cfg = routing_cfg.get("hybrid") if isinstance(routing_cfg.get("hybrid"), dict) else {}

    eff_grid = args.grid_mm if args.grid_mm is not None else astar_cfg.get("grid_mm")
    eff_lock = args.lock_mode or (
        str(astar_cfg.get("lock_mode"))
        if astar_cfg.get("lock_mode") and astar_cfg.get("lock_mode") != "none"
        else ("all" if args.critical_only else "none")
    )
    eff_skip_planes = (not args.route_planes) and bool(astar_cfg.get("skip_plane_trunks", True))
    eff_max_exp = astar_cfg.get("max_expansions")
    eff_lock_classes: list[str] | None = None
    if args.lock_classes is not None:
        eff_lock_classes = [tok.strip().upper() for tok in str(args.lock_classes).split(",") if tok.strip()]
    elif isinstance(hybrid_cfg.get("lock_classes"), list):
        eff_lock_classes = [str(c).strip().upper() for c in hybrid_cfg["lock_classes"] if str(c).strip()]

    report = route_pcb_astar(
        pcb_root,
        rules,
        contract=contract,
        grid_mm=eff_grid,
        lock_mode=eff_lock,
        forbid_diff_vias=bool(args.forbid_diff_vias),
        skip_plane_trunks=eff_skip_planes,
        max_expansions=eff_max_exp,
        critical_only=bool(args.critical_only),
        lock_classes=eff_lock_classes,
        power_widening=not bool(args.no_power_widening),
    )

    out_pcb_path = Path(args.out_pcb).resolve() if args.out_pcb else pcb_path
    is_inplace = out_pcb_path == pcb_path
    if not args.dry_run:
        if is_inplace and not args.no_backup:
            backup_file(out_pcb_path)
        write_utf8_no_bom(out_pcb_path, dump_sexp(pcb_root) + "\n")

    if args.out_json:
        write_utf8_no_bom(Path(args.out_json).resolve(), json.dumps(report, indent=2) + "\n")

    rc = 0 if not report["failed_connections"] else 1
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        tag = "[PASS]" if rc == 0 else "[PARTIAL]"
        print(
            f"{tag} grid={report['grid_mm']}mm, segments_added={report['segments_added']}, "
            f"vias_added={report['vias_added']}, fanout_vias={report['fanout_vias_placed']}, "
            f"gnd_stitch={report['gnd_stitch_vias_placed']}, failed={len(report['failed_connections'])}"
        )
        top_slow = report.get("top_slow_nets") or []
        if top_slow:
            summary = ", ".join(f"{it['net']}({it['elapsed_s']}s,r={it['ripups']})" for it in top_slow[:5])
            print(f"[INFO] Top slow nets: {summary}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
