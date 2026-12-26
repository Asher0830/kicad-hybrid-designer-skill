#!/usr/bin/env python3
"""Universal KiCad CLI ERC/DRC verification, SI/EMC audit & export gate (stdlib only)."""

from __future__ import annotations

import argparse
import glob  # noqa: F401 - re-exported for test mocking compatibility
import json
import shutil  # noqa: F401 - re-exported for test mocking compatibility
import subprocess
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

if __package__ == "scripts":
    from . import audit_si_emc
    from ._kicad_env import find_kicad_cli
    from ._pipeline.bom_audit import audit_bom
    from ._pipeline.fab_pack import build_fab_pack
    from ._sexp import find_sub, parse_sexp
else:
    import audit_si_emc
    from _kicad_env import find_kicad_cli
    from _pipeline.bom_audit import audit_bom
    from _pipeline.fab_pack import build_fab_pack
    from _sexp import find_sub, parse_sexp


DEFAULT_CMD_TIMEOUT_SEC = 120.0


def run_cmd(
    cmd: list[str],
    *,
    timeout: float | None = DEFAULT_CMD_TIMEOUT_SEC,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=timeout)  # nosec B603
    except subprocess.TimeoutExpired as exc:
        return subprocess.CompletedProcess(
            cmd,
            returncode=124,
            stdout=exc.stdout.decode("utf-8", errors="ignore") if isinstance(exc.stdout, bytes) else (exc.stdout or ""),
            stderr=f"Command timed out after {timeout}s: {' '.join(cmd)}",
        )


def check_drc_unconnected(drc_report_path: Path) -> tuple[int, list[str]]:
    """Inspect KiCad DRC JSON report for unconnected_items; return (count, sample_descriptions)."""
    if not drc_report_path.is_file():
        raise ValueError(f"DRC report JSON not found: {drc_report_path}")
    data = json.loads(drc_report_path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"Invalid DRC JSON report structure in {drc_report_path}")
    raw_items = data.get("unconnected_items", [])
    if not isinstance(raw_items, list):
        raise ValueError(f"Invalid 'unconnected_items' field in {drc_report_path}")
    samples: list[str] = []
    for item in raw_items[:5]:
        if isinstance(item, dict):
            desc = str(item.get("description") or item.get("type") or "unconnected item")
            samples.append(desc)
        else:
            samples.append(str(item))
    return len(raw_items), samples


def check_diy_water_wash(pcb_path: Path, min_trace_mm: float) -> list[str]:
    errors: list[str] = []
    pcb_text = pcb_path.read_text(encoding="utf-8", errors="ignore")
    try:
        root = parse_sexp(pcb_text)
    except ValueError as exc:
        return [f"Failed to parse PCB S-expression: {exc}"]
    if not root:
        return ["Failed to parse PCB S-expression: empty or invalid board file"]

    bad_segments = 0
    bad_seg_layers: set[str] = set()
    bad_arcs = 0
    bad_arc_layers: set[str] = set()
    bad_zones = 0
    bad_zone_layers: set[str] = set()
    vias_count = 0
    widths: list[float] = []

    for item in root:
        if not isinstance(item, list) or not item:
            continue
        tag = item[0]
        if tag in ("segment", "arc"):
            layer_sub = find_sub(item, "layer")
            if layer_sub and len(layer_sub) >= 2:
                lname = str(layer_sub[1])
                if lname != "B.Cu":
                    if tag == "segment":
                        bad_segments += 1
                        bad_seg_layers.add(lname)
                    else:
                        bad_arcs += 1
                        bad_arc_layers.add(lname)
            width_sub = find_sub(item, "width")
            if width_sub is None:
                stroke_sub = find_sub(item, "stroke")
                if stroke_sub is not None:
                    width_sub = find_sub(stroke_sub, "width")
            if width_sub and len(width_sub) >= 2:
                try:
                    widths.append(float(width_sub[1]))
                except (TypeError, ValueError):
                    pass
        elif tag == "zone":
            if find_sub(item, "keepout") is not None:
                continue
            zlayers: list[str] = []
            layer_sub = find_sub(item, "layer")
            if layer_sub and len(layer_sub) >= 2:
                zlayers.append(str(layer_sub[1]))
            layers_sub = find_sub(item, "layers")
            if layers_sub:
                zlayers.extend(str(val) for val in layers_sub[1:])
            non_bcu = [ly for ly in zlayers if ly != "B.Cu"]
            if non_bcu:
                bad_zones += 1
                bad_zone_layers.update(non_bcu)
        elif tag == "via":
            vias_count += 1

    if bad_segments:
        errors.append(
            f"Single-sided DIY violation: {bad_segments} copper segment(s) detected on "
            f"{', '.join(sorted(bad_seg_layers))} (only B.Cu allowed)"
        )
    if bad_arcs:
        errors.append(
            f"Single-sided DIY violation: {bad_arcs} copper arc(s) detected on "
            f"{', '.join(sorted(bad_arc_layers))} (only B.Cu allowed)"
        )
    if bad_zones:
        errors.append(
            f"Single-sided DIY violation: {bad_zones} copper zone(s) detected on "
            f"{', '.join(sorted(bad_zone_layers))} (only B.Cu allowed; F.Cu/In*.Cu forbidden)"
        )
    if vias_count:
        errors.append(
            f"Single-sided DIY violation: {vias_count} via(s) detected (only B.Cu without vias allowed)"
        )
    if widths and min(widths) + 1e-6 < min_trace_mm:
        errors.append(f"Trace width {min(widths):.3f} mm below DIY water-wash minimum {min_trace_mm:.3f} mm")
    return errors


def _export_native_files(kicad_cli, sch_path, pcb_path, mode, export_dir):
    errors = []
    stem = pcb_path.stem
    step_out = export_dir / f"{stem}.step"
    step_res = run_cmd([kicad_cli, "pcb", "export", "step", "--subst-models", "-o", str(step_out), str(pcb_path)])
    if step_res.returncode != 0:
        errors.append(f"STEP export failed: {step_res.stderr.strip()}")

    if mode == "diy-water-wash":
        etch_pdf = export_dir / "etch_mirror_B_Cu.pdf"
        pdf_res = run_cmd([
            kicad_cli, "pcb", "export", "pdf",
            "--layers", "B.Cu,Edge.Cuts",
            "--mirror", "--black-and-white", "--mode-single",
            "-o", str(etch_pdf), str(pcb_path),
        ])
        if pdf_res.returncode != 0:
            # KiCad 8.0 defaults to single-file PDF export and rejects --mode-single
            combined_msg = f"{pdf_res.stdout}\n{pdf_res.stderr}".lower()
            if "mode-single" in combined_msg or "unknown argument" in combined_msg:
                pdf_res = run_cmd([
                    kicad_cli, "pcb", "export", "pdf",
                    "--layers", "B.Cu,Edge.Cuts",
                    "--mirror", "--black-and-white",
                    "-o", str(etch_pdf), str(pcb_path),
                ])
        if pdf_res.returncode != 0:
            err_detail = (pdf_res.stderr or pdf_res.stdout).strip()
            errors.append(f"Mirrored B.Cu PDF export failed: {err_detail}")

        drl_res = run_cmd([
            kicad_cli, "pcb", "export", "drill",
            "--generate-map", "--map-format", "pdf",
            "-o", str(export_dir), str(pcb_path),
        ])
        if drl_res.returncode != 0:
            combined_drl = f"{drl_res.stdout}\n{drl_res.stderr}".lower()
            if "generate-map" in combined_drl or "map-format" in combined_drl or "unknown argument" in combined_drl:
                drl_res = run_cmd([kicad_cli, "pcb", "export", "drill", "-o", str(export_dir), str(pcb_path)])
        if drl_res.returncode != 0:
            errors.append(f"Drill export failed: {drl_res.stderr.strip()}")
    else:
        gerber_dir = export_dir / "gerbers"
        gerber_dir.mkdir(parents=True, exist_ok=True)
        grb_res = run_cmd([kicad_cli, "pcb", "export", "gerbers", "-o", str(gerber_dir), str(pcb_path)])
        if grb_res.returncode != 0:
            errors.append(f"Gerber export failed: {grb_res.stderr.strip()}")
        drl_res = run_cmd([kicad_cli, "pcb", "export", "drill", "-o", str(gerber_dir), str(pcb_path)])
        if drl_res.returncode != 0:
            errors.append(f"Drill export failed: {drl_res.stderr.strip()}")

        cpl_out = export_dir / f"{stem}_cpl.csv"
        pos_res = run_cmd([
            kicad_cli, "pcb", "export", "pos",
            "--format", "csv", "--units", "mm", "--side", "both",
            "-o", str(cpl_out), str(pcb_path),
        ])
        if pos_res.returncode != 0:
            errors.append(f"CPL (pos) export failed: {pos_res.stderr.strip()}")

        if sch_path is not None:
            bom_out = export_dir / f"{stem}_bom.csv"
            bom_res = run_cmd([
                kicad_cli, "sch", "export", "bom",
                "-o", str(bom_out), str(sch_path),
            ])
            if bom_res.returncode != 0:
                errors.append(f"BOM export failed: {bom_res.stderr.strip()}")

    if sch_path is not None:
        sch_pdf = export_dir / f"{sch_path.stem}_schematic.pdf"
        sch_res = run_cmd([kicad_cli, "sch", "export", "pdf", "-o", str(sch_pdf), str(sch_path)])
        if sch_res.returncode != 0:
            errors.append(f"Schematic PDF export failed: {sch_res.stderr.strip()}")

    return errors


def export_artifacts(
    kicad_cli: str,
    sch_path: Path | None,
    pcb_path: Path,
    mode: str,
    export_dir: Path,
    *,
    spec_path: Path | None = None,
    out_pack_info: dict | None = None,
    check_lcsc_online: bool = False,
    lcsc_cache: Path | None = None,
    strict_cpl: bool = False,
    report_dir: Path | None = None,
    strict_warnings: bool = False,
) -> list[str]:
    errors: list[str] = []
    export_dir.mkdir(parents=True, exist_ok=True)

    errors.extend(_export_native_files(kicad_cli, sch_path, pcb_path, mode, export_dir))

    contract_data: dict | None = None
    if spec_path is not None and spec_path.is_file():
        try:
            loaded = json.loads(spec_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                contract_data = loaded
        except (OSError, json.JSONDecodeError, ValueError):
            contract_data = None

    try:
        pack_res = build_fab_pack(
            mode,
            export_dir,
            pcb_path=pcb_path,
            sch_path=sch_path,
            contract=contract_data,
            strict_cpl=strict_cpl,
        )
        if mode != "diy-water-wash":
            bom_csv = Path(pack_res["jlcpcb_bom_csv"]) if pack_res.get("jlcpcb_bom_csv") else None
            bom_res_data = audit_bom(
                contract_data,
                bom_csv,
                check_online=check_lcsc_online,
                cache_path=lcsc_cache,
            )
            audit_target_dir = report_dir if report_dir is not None else export_dir
            audit_target_dir.mkdir(parents=True, exist_ok=True)
            (audit_target_dir / "bom_audit.json").write_text(json.dumps(bom_res_data, indent=2) + "\n", encoding="utf-8")
            pack_res["bom_audit"] = bom_res_data
            bsum = bom_res_data["summary"]
            if bsum["error_count"] > 0:
                errors.append(f"BOM audit failed with {bsum['error_count']} error(s) (see bom_audit.json)")
            elif strict_warnings and bsum["warning_count"] > 0:
                errors.append(f"BOM audit failed with {bsum['warning_count']} warning(s) (--strict-warnings)")
            cpl_findings = (pack_res.get("cpl_audit") or {}).get("findings") or []
            cpl_warns = sum(1 for f in cpl_findings if str(f.get("severity") or "").lower() == "warning")
            if strict_warnings and cpl_warns > 0:
                errors.append(f"CPL-001 orientation audit reported {cpl_warns} warning(s) (--strict-cpl --strict-warnings)")
        if out_pack_info is not None and isinstance(pack_res, dict):
            out_pack_info.update(pack_res)
    except (OSError, ValueError) as exc:
        errors.append(f"Manufacturing pack generation failed: {exc}")

    return errors


def _gate_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Deterministic KiCad CLI ERC/DRC, SI/EMC audit, and export gate.")
    parser.add_argument("--sch", required=False, default=None, help="Optional path to .kicad_sch file (omit for PCB-only verification/export)")
    parser.add_argument("--pcb", required=True, help="Path to .kicad_pcb file")
    parser.add_argument(
        "--mode",
        choices=[
            "diy-water-wash",
            "jlcpcb",
            "jlcpcb-2l",
            "jlcpcb-4l-highspeed",
            "jlcpcb-6l-highspeed",
            "power-motor-emc",
        ],
        default="diy-water-wash",
    )
    parser.add_argument("--report-dir", required=True, help="Directory for erc_report.json, drc_report.json, and si_emc_audit.json")
    parser.add_argument("--export-dir", help="Optional directory for STEP, PDF, drill, or Gerber exports")
    parser.add_argument("--spec", "--contract", dest="spec", default=None, help="Optional design.json contract for LCSC / Free-Bridge metadata in fab packs")
    parser.add_argument("--min-trace-mm", type=float, default=0.8, help="Min signal trace width for diy-water-wash")
    parser.add_argument("--require-routed", action="store_true", help="Fail if DRC JSON reports unconnected_items > 0")
    parser.add_argument("--si-audit", action="store_true", help="Run static SI/EMC/PI audit after ERC & DRC pass")
    parser.add_argument("--si-strict", action="store_true", help="Fail if SI/EMC audit finds any unwaived error")
    parser.add_argument(
        "--strict-warnings",
        action="store_true",
        help="Fail if SI/EMC, BOM, or CPL audits find any unwaived error or warning",
    )
    parser.add_argument("--check-lcsc-online", action="store_true", help="Enable optional stdlib LCSC stock/status check (BOM-002)")
    parser.add_argument("--lcsc-cache", default=None, help="Optional JSON cache path for --check-lcsc-online (24h TTL)")
    parser.add_argument("--strict-cpl", action="store_true", help="Promote CPL-001 manual review advisories to warnings")
    parser.add_argument("--forbid-diff-vias", action="store_true", help="Enable SI-006 (forbid vias on differential pairs)")
    parser.add_argument("--keepout", action="append", default=[], help="Keepout box 'x1,y1,x2,y2' forwarded to audit_si_emc.py")
    parser.add_argument("--waive", help="Optional JSON waiver file forwarded to audit_si_emc.py")
    parser.add_argument(
        "--waive-rule",
        action="append",
        default=[],
        help="Inline waiver 'RULE_ID@TARGET:REASON' forwarded to audit_si_emc.py",
    )
    return parser


def _append_signal_audit_errors(args, pcb_path, report_dir, errors):
    enable_si_audit = (
        args.si_audit
        or args.si_strict
        or args.strict_warnings
        or args.forbid_diff_vias
        or args.mode in ("jlcpcb-4l-highspeed", "jlcpcb-6l-highspeed", "power-motor-emc")
    )
    if enable_si_audit:
        audit_cmd = [
            sys.executable,
            str(SCRIPT_DIR / "audit_si_emc.py"),
            "--pcb", str(pcb_path),
            "--out-json", str(report_dir / "si_emc_audit.json"),
        ]
        if args.strict_warnings:
            audit_cmd.append("--strict-warnings")
        elif args.si_strict:
            audit_cmd.append("--strict")
        if args.forbid_diff_vias or args.mode == "jlcpcb-6l-highspeed":
            audit_cmd.append("--forbid-diff-vias")
        if args.spec:
            audit_cmd.extend(["--spec", str(Path(args.spec).resolve())])
        for ko in args.keepout:
            audit_cmd.extend(["--keepout", ko])
        if args.waive:
            audit_cmd.extend(["--waive", str(Path(args.waive).resolve())])
        for wr in args.waive_rule:
            audit_cmd.extend(["--waive-rule", wr])
        audit_res = run_cmd(audit_cmd)
        if audit_res.stdout.strip():
            print(audit_res.stdout.strip())
        if audit_res.returncode != 0:
            errors.append(f"SI/EMC audit failed:\n{audit_res.stderr.strip()}")

def main() -> int:
    args = _gate_parser().parse_args()

    if args.waive or args.waive_rule:
        try:
            audit_si_emc._load_waivers(args.waive, args.waive_rule)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            print(f"[FAIL] Invalid waiver specification: {exc}", file=sys.stderr)
            return 1

    kicad_cli = find_kicad_cli()
    if not kicad_cli:
        print("[FAIL] kicad-cli not found in PATH or standard KiCad install directories.")
        return 1

    sch_path = Path(args.sch).resolve() if args.sch else None
    pcb_path = Path(args.pcb).resolve()
    report_dir = Path(args.report_dir).resolve()
    report_dir.mkdir(parents=True, exist_ok=True)

    if (sch_path is not None and not sch_path.exists()) or not pcb_path.exists():
        sch_exists = sch_path.exists() if sch_path is not None else "skipped"
        print(f"[FAIL] Missing schematic or PCB file: sch={sch_exists}, pcb={pcb_path.exists()}")
        return 1

    erc_out = report_dir / "erc_report.json"
    drc_out = report_dir / "drc_report.json"

    if sch_path is not None:
        erc_res = run_cmd([
            kicad_cli, "sch", "erc", "--format", "json",
            "--severity-error", "--exit-code-violations",
            "-o", str(erc_out), str(sch_path),
        ])
        if erc_res.returncode != 0:
            print(f"[FAIL] KiCad ERC failed (exit {erc_res.returncode}):\n{erc_res.stdout}\n{erc_res.stderr}")
            return 1

    drc_res = run_cmd([
        kicad_cli, "pcb", "drc", "--format", "json",
        "--severity-error", "--exit-code-violations",
        "-o", str(drc_out), str(pcb_path),
    ])
    if drc_res.returncode != 0:
        print(f"[FAIL] KiCad DRC failed (exit {drc_res.returncode}):\n{drc_res.stdout}\n{drc_res.stderr}")
        return 1

    errors: list[str] = []
    if args.require_routed:
        try:
            unconn_count, unconn_samples = check_drc_unconnected(drc_out)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            errors.append(f"Failed to verify routed completeness from DRC report: {exc}")
        else:
            if unconn_count > 0:
                detail = "; ".join(unconn_samples)
                errors.append(
                    f"Routing incomplete: {unconn_count} unconnected item(s) reported by KiCad DRC (--require-routed)"
                    + (f" [{detail}]" if detail else "")
                )

    if args.mode == "diy-water-wash":
        errors.extend(check_diy_water_wash(pcb_path, args.min_trace_mm))

    _append_signal_audit_errors(args, pcb_path, report_dir, errors)

    if args.export_dir:
        spec_arg = Path(args.spec).resolve() if args.spec else None
        cache_arg = Path(args.lcsc_cache).resolve() if args.lcsc_cache else None
        errors.extend(
            export_artifacts(
                kicad_cli,
                sch_path,
                pcb_path,
                args.mode,
                Path(args.export_dir).resolve(),
                spec_path=spec_arg,
                check_lcsc_online=bool(args.check_lcsc_online),
                lcsc_cache=cache_arg,
                strict_cpl=bool(args.strict_cpl),
                report_dir=report_dir,
                strict_warnings=bool(args.strict_warnings),
            )
        )

    if errors:
        print("[FAIL] KiCad gate violations:")
        for e in errors:
            print(f"  - {e}")
        return 1

    erc_note = "0 ERC/DRC errors" if sch_path is not None else "PCB-only, 0 DRC errors"
    print(f"[PASS] KiCad gate passed (mode={args.mode}, {erc_note}, cli={kicad_cli}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
