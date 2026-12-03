#!/usr/bin/env python3
"""Bidirectional ECO incremental sync between `design.json` and KiCad project files (stdlib only)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

if __package__ == "scripts":
    from ._eco import (  # noqa: F401
        backup_file,
        extract_footprint_info,
        extract_pcb_board_outline,
        extract_pcb_keepouts,
        extract_pcb_nets,
        extract_pcb_pours,
        run_forward_eco,
        run_reverse_eco,
        write_utf8_no_bom,
    )
    from ._sexp import dump_sexp, parse_sexp  # noqa: F401
else:
    from _eco import (  # noqa: F401
        backup_file,
        extract_footprint_info,
        extract_pcb_board_outline,
        extract_pcb_keepouts,
        extract_pcb_nets,
        extract_pcb_pours,
        run_forward_eco,
        run_reverse_eco,
        write_utf8_no_bom,
    )
    from _sexp import dump_sexp, parse_sexp  # noqa: F401


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Bidirectional ECO incremental sync between design.json and KiCad (.kicad_pcb / .kicad_sch / .kicad_pro).",
    )
    parser.add_argument(
        "--direction",
        required=True,
        choices=("forward", "reverse"),
        help="'forward' (design.json -> KiCad) or 'reverse' (.kicad_pcb -> design.json)",
    )
    parser.add_argument("--spec", "--contract", dest="spec", required=True, help="Path to design.json / hardware contract")
    parser.add_argument("--pcb", required=True, help="Path to .kicad_pcb")
    parser.add_argument("--sch", help="Optional .kicad_sch path for forward ECO (auto-detects companion .kicad_sch)")
    parser.add_argument("--pcb-only", action="store_true", help="Forward ECO: update PCB/PRO/DRU only without touching .kicad_sch")
    parser.add_argument("--preserve-sch", action="store_true", help="Forward ECO: keep user .kicad_sch read-only (SHA-256 verified)")
    parser.add_argument(
        "--sync-poses",
        action="store_true",
        help="Forward ECO: overwrite existing PCB component poses/layers/locks from design.json",
    )
    parser.add_argument(
        "--keep-orphan-copper",
        action="store_true",
        help="Forward ECO: reassign tracks/vias/pours of deleted nets to net 0 instead of pruning them",
    )
    parser.add_argument("--out-spec", help="Reverse ECO: optional output JSON path (default overwrites --spec in place)")
    parser.add_argument("--include-new", action="store_true", help="Reverse ECO: import PCB-only footprints into design.json")
    parser.add_argument("--prune-missing", action="store_true", help="Reverse ECO: remove components missing from PCB")
    parser.add_argument("--footprints-dir", action="append", dest="footprints_dirs", help="Optional KiCad footprint library dir")
    parser.add_argument("--symbols-dir", action="append", dest="symbols_dirs", help="Optional KiCad symbol library dir")
    parser.add_argument("--no-kicad-lib", action="store_true", help="Skip local KiCad .kicad_mod/.kicad_sym lookup")
    parser.add_argument("--diff-json", help="Optional path to write structured eco_diff.json report")
    parser.add_argument("--dry-run", action="store_true", help="Preview ECO diff without modifying KiCad or design.json files")
    parser.add_argument("--no-backup", action="store_true", help="Disable automatic .bak backups before in-place overwrites")
    parser.add_argument("--json", action="store_true", help="Print eco_diff JSON to stdout")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    spec_path = Path(args.spec).resolve()
    pcb_path = Path(args.pcb).resolve()
    if not spec_path.is_file():
        print(f"[FAIL] Spec file not found: {spec_path}")
        return 1
    if not pcb_path.is_file():
        print(f"[FAIL] PCB file not found: {pcb_path}")
        return 1

    try:
        if args.direction == "forward":
            fp_dirs = [Path(p) for p in args.footprints_dirs] if args.footprints_dirs else None
            sym_dirs = [Path(p) for p in args.symbols_dirs] if args.symbols_dirs else None
            diff = run_forward_eco(
                spec_path,
                pcb_path,
                sch_path=Path(args.sch).resolve() if args.sch else None,
                pcb_only=bool(args.pcb_only),
                preserve_sch=bool(args.preserve_sch),
                sync_poses=bool(args.sync_poses),
                keep_orphan_copper=bool(args.keep_orphan_copper),
                footprints_dirs=fp_dirs,
                symbols_dirs=sym_dirs,
                no_kicad_lib=bool(args.no_kicad_lib),
                dry_run=bool(args.dry_run),
                no_backup=bool(args.no_backup),
            )
        else:
            diff = run_reverse_eco(
                spec_path,
                pcb_path,
                out_spec_path=Path(args.out_spec).resolve() if args.out_spec else None,
                include_new=bool(args.include_new),
                prune_missing=bool(args.prune_missing),
                dry_run=bool(args.dry_run),
                no_backup=bool(args.no_backup),
            )
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"[FAIL] ECO sync failed: {exc}")
        return 1

    if args.diff_json:
        diff_path = Path(args.diff_json).resolve()
        write_utf8_no_bom(diff_path, json.dumps(diff, indent=2) + "\n")

    if args.json:
        print(json.dumps(diff, indent=2))
    else:
        comp_diff = diff["components"]
        tag = "[DRY-RUN]" if args.dry_run else "[PASS]"
        if args.direction == "forward":
            pres = diff["copper"]["preserved"]
            pruned = diff["copper"]["pruned"]
            print(
                f"{tag} Forward ECO complete: added={len(comp_diff['added'])}, removed={len(comp_diff['removed'])}, "
                f"updated={len(comp_diff['updated'])}, unchanged={len(comp_diff['unchanged'])}, "
                f"copper_preserved(seg={pres['segment']},via={pres['via']},pour={pres['pour_zone']}), "
                f"copper_pruned(seg={pruned['segment']},via={pruned['via']},pour={pruned['pour_zone']})"
            )
        else:
            print(
                f"{tag} Reverse ECO complete: updated={len(comp_diff['updated'])}, "
                f"unchanged={len(comp_diff['unchanged'])}, pcb_only={len(comp_diff['pcb_only_footprints'])}, "
                f"board_changes={len(diff['board_changes'])}, keepouts_changed={diff['keepouts_changed']}"
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
