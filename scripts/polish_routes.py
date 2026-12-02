#!/usr/bin/env python3
"""Post-process KiCad PCB routes: split collinear T-junctions and chamfer sharp bends (stdlib only)."""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

if __package__ == "scripts":
    from ._routing.common import backup_file, write_utf8_no_bom
    from ._routing.polish import polish_pcb_ast
    from ._sexp import dump_sexp, parse_sexp
else:
    from _routing.common import backup_file, write_utf8_no_bom
    from _routing.polish import polish_pcb_ast
    from _sexp import dump_sexp, parse_sexp


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Split collinear T-junctions and chamfer <= 92 deg bends to 45 deg in a .kicad_pcb file.",
    )
    parser.add_argument("--pcb", required=True, help="Path to input .kicad_pcb")
    parser.add_argument("--out-pcb", help="Optional output .kicad_pcb path (defaults to overwriting --pcb)")
    parser.add_argument(
        "--chamfer-mm",
        type=float,
        default=0.5,
        help="Target 45-deg chamfer retreat distance along each arm in mm (default 0.5)",
    )
    parser.add_argument(
        "--max-angle-deg",
        type=float,
        default=92.0,
        help="Maximum turn angle in degrees treated as sharp bend (default 92.0)",
    )
    parser.add_argument(
        "--include-locked",
        action="store_true",
        help="Also split/chamfer segments marked as locked (default respects locked segments)",
    )
    parser.add_argument(
        "--no-split-junctions",
        action="store_true",
        help="Skip collinear T-junction splitting before chamfering",
    )
    parser.add_argument("--out-json", help="Optional path to save structured polish summary JSON")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Analyze and report polish summary without writing any PCB file",
    )
    parser.add_argument(
        "--no-backup",
        action="store_true",
        help="Disable automatic .bak backup when overwriting --pcb in place",
    )
    parser.add_argument("--json", action="store_true", help="Print JSON summary to stdout")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    if not math.isfinite(args.chamfer_mm) or args.chamfer_mm <= 0.0:
        print(f"[FAIL] --chamfer-mm must be a finite number > 0, got {args.chamfer_mm!r}", file=sys.stderr)
        return 1
    if not math.isfinite(args.max_angle_deg) or not (0.0 < args.max_angle_deg < 180.0):
        print(f"[FAIL] --max-angle-deg must be in (0, 180), got {args.max_angle_deg!r}", file=sys.stderr)
        return 1

    pcb_path = Path(args.pcb).resolve()
    if not pcb_path.is_file():
        print(f"[FAIL] PCB file not found: {pcb_path}", file=sys.stderr)
        return 1

    try:
        root = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        print(f"[FAIL] Failed to parse PCB S-expression: {exc}", file=sys.stderr)
        return 1

    if not isinstance(root, list) or not root or root[0] != "kicad_pcb":
        print(f"[FAIL] Invalid or empty KiCad PCB S-expression: {pcb_path}", file=sys.stderr)
        return 1

    respect_locked = not bool(args.include_locked)
    split_junctions = not bool(args.no_split_junctions)

    summary = polish_pcb_ast(
        root,
        chamfer_mm=float(args.chamfer_mm),
        max_bend_angle_deg=float(args.max_angle_deg),
        respect_locked=respect_locked,
        split_junctions=split_junctions,
    )

    out_pcb_path = Path(args.out_pcb).resolve() if args.out_pcb else pcb_path
    backup_path: str | None = None
    wrote_pcb: str | None = None

    if not args.dry_run:
        if out_pcb_path == pcb_path and not args.no_backup:
            bak = backup_file(pcb_path)
            if bak is not None:
                backup_path = str(bak)
        write_utf8_no_bom(out_pcb_path, dump_sexp(root) + "\n")
        wrote_pcb = str(out_pcb_path)

    payload: dict[str, Any] = {
        "pcb": str(pcb_path),
        "out_pcb": str(out_pcb_path),
        "dry_run": bool(args.dry_run),
        "wrote_pcb": wrote_pcb,
        "backup_pcb": backup_path,
        "chamfer_mm": float(args.chamfer_mm),
        "max_angle_deg": float(args.max_angle_deg),
        "respect_locked": respect_locked,
        "split_junctions": split_junctions,
        **summary,
    }

    if args.out_json:
        out_json_path = Path(args.out_json).resolve()
        write_utf8_no_bom(out_json_path, json.dumps(payload, indent=2) + "\n")

    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        if backup_path:
            print(f"[INFO] Backed up original PCB -> {backup_path}")
        if args.dry_run:
            print(f"[DRY-RUN] Skipped writing PCB -> {out_pcb_path}")
        else:
            print(f"[OK] Wrote polished PCB -> {out_pcb_path}")
        print(
            f"[POLISH] splits={summary['splits_performed']} chamfered={summary['bends_chamfered']} "
            f"bends={summary['bends_before']}->{summary['bends_after']} "
            f"segs={summary['segments_before']}->{summary['segments_after']} "
            f"skipped(pad={summary['skipped_pad_anchored']}, locked={summary['skipped_locked']}, "
            f"keepout={summary['skipped_keepout']}, obstacle={summary['skipped_obstacle']}) "
            f"rem_junctions={len(summary['remaining_junctions'])}"
        )

    return 0


if __name__ == "__main__":
    sys.exit(main())
