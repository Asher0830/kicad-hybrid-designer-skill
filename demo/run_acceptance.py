"""Run an end-to-end KiCad acceptance case in its own directory."""
import json
import math
from pathlib import Path
import subprocess
import sys

DEMO3 = "demo/demo3_artix7_fpga_carrier/design.json"
DEMO6 = "demo/demo6_spartan7_ddr3l_devboard/design.json"
DEMO4_BYTE_NETS = {"DDR_DQS0_P", "DDR_DQS0_N", "DDR_DM0"} | {f"DDR_DQ{i}" for i in range(8)}
DEMO6_BYTE1_NETS = {"DDR_DQS1_P", "DDR_DQS1_N", "DDR_DM1"} | {f"DDR_DQ{i}" for i in range(8, 16)}
CASES = {
    "demo1": ("demo/demo1_diy_pwm_driver/design.json", []),
    "demo2": ("demo/demo2_stm32_data_logger/design.json", []),
    "ref4l": ("tests/fixtures/reference_4l_highspeed_eth.json", []),
    "demo3": (DEMO3, []),
    "demo3-multipage": (DEMO3, ["--sch-multipage", "--skip-preview"]),
    "demo4": ("demo/demo4_fpga_ddr3l_carrier/design.json", []),
    "demo6": (DEMO6, []),
    "demo6-multipage": (DEMO6, ["--sch-multipage", "--skip-preview"]),
}


def demo4_acceptance_issues(si_report: dict, pack: dict) -> list[str]:
    """Check the additional Demo 4 limits that the standard build gate does not enforce."""
    issues: list[str] = []
    summary = si_report.get("summary") or {}
    if summary.get("split_plane_crossings") != 0:
        issues.append(f"Expected zero SI-007 crossings, got {summary.get('split_plane_crossings')}")
    power_necks = summary.get("power_copper_necking")
    if not isinstance(power_necks, int) or not 0 <= power_necks <= 3:
        issues.append(f"Expected at most three PI-001 findings, got {power_necks}")
    groups = (si_report.get("length_groups") or {}).get("groups") or []
    byte_lane = next((g for g in groups if g.get("name") == "DDR3L_BYTE0"), {})
    lengths = byte_lane.get("lengths_mm") or {}
    if not DEMO4_BYTE_NETS <= lengths.keys() or any(
        not isinstance(length, (int, float)) or not math.isfinite(length) or length <= 0
        for length in lengths.values()
    ):
        issues.append("DDR3L byte-lane measurements are missing or incomplete")
    for group in groups:
        skew = group.get("skew_mm")
        if not group.get("within_limit") or not isinstance(skew, (int, float)) or not 0 <= skew <= 0.25:
            issues.append(f"{group.get('name', 'DDR3L')} skew is {skew} mm (maximum 0.25 mm)")
    bom = (pack.get("bom_audit") or {}).get("summary") or {}
    if bom.get("error_count") != 0 or bom.get("warning_count") != 0:
        issues.append("BOM audit is missing or reports an error or warning")
    cpl = pack.get("cpl_audit") or {}
    findings = cpl.get("findings")
    orientation = pack.get("cpl_orientation_svg")
    if (not orientation or not Path(orientation).is_file() or not isinstance(findings, list)
            or any(f.get("severity") in ("warning", "error") for f in findings)):
        issues.append("CPL audit or SVG is missing, or orientation checks flagged an error or warning")
    return issues


def demo6_acceptance_issues(si_report: dict, pack: dict) -> list[str]:
    """Check the stricter zero-warning dual-byte-lane limits for Demo 6."""
    issues: list[str] = []
    summary = si_report.get("summary") or {}
    for key, label in (
        ("split_plane_crossings", "SI-007 crossings"),
        ("power_copper_necking", "PI-001 findings"),
        ("error_count", "SI/EMC errors"),
        ("warning_count", "SI/EMC warnings"),
        ("waived_count", "SI/EMC waivers"),
    ):
        if summary.get(key) != 0:
            issues.append(f"Expected zero {label}, got {summary.get(key)}")
    groups = (si_report.get("length_groups") or {}).get("groups") or []
    by_name = {g.get("name"): g for g in groups if isinstance(g, dict)}
    for gname, expected_nets in (("DDR3L_BYTE0", DEMO4_BYTE_NETS), ("DDR3L_BYTE1", DEMO6_BYTE1_NETS)):
        group = by_name.get(gname) or {}
        lengths = group.get("lengths_mm") or {}
        if not expected_nets <= lengths.keys() or any(
            not isinstance(length, (int, float)) or not math.isfinite(length) or length <= 0
            for length in lengths.values()
        ):
            issues.append(f"{gname} measurements are missing or incomplete")
            continue
        skew = group.get("skew_mm")
        if group.get("within_limit") is not True or not isinstance(skew, (int, float)) or not 0 <= skew <= 0.25:
            issues.append(f"{gname} skew is {skew} mm (maximum 0.25 mm)")
    bom = (pack.get("bom_audit") or {}).get("summary") or {}
    if bom.get("error_count") != 0 or bom.get("warning_count") != 0:
        issues.append("BOM audit is missing or reports an error or warning")
    cpl = pack.get("cpl_audit") or {}
    findings = cpl.get("findings")
    orientation = pack.get("cpl_orientation_svg")
    if (not orientation or not Path(orientation).is_file() or not isinstance(findings, list)
            or any(f.get("severity") in ("warning", "error") for f in findings)):
        issues.append("CPL audit or SVG is missing, or orientation checks flagged an error or warning")
    return issues


def check_direct_audit(name, report, out):
    if name not in {"demo2", "ref4l", "demo3"}:
        return True
    pcb = Path(report["files"]["pcb"])
    before = pcb.read_bytes()
    rc = subprocess.run([
        sys.executable, "scripts/run_pipeline.py", "--audit-only", str(pcb),
        "--out-dir", str(out / "direct-audit"),
    ], timeout=240).returncode
    reports = out / "direct-audit" / "reports"
    return (rc == 0 and pcb.read_bytes() == before and (reports / "review_bundle.json").is_file()
            and (reports / "actionable_fixes.txt").is_file())


def check_demo3_power(report):
    si = report.get("diagnostics", {}).get("si_emc") or {}
    count = (si.get("summary") or {}).get("power_copper_necking")
    print("Demo 3 PI-001", count)
    return isinstance(count, int) and 0 <= count <= 2


def main(name):
    spec, flags = CASES[name]
    out = Path("_acceptance") / name
    cmd = [
        sys.executable, "scripts/run_pipeline.py", "--spec", spec, "--out-dir", str(out),
        "--export-dir", str(out / "fab"), "--export-review-bundle", "--no-cache", *flags,
    ]
    symbols = Path(spec).with_name("symbols")
    if symbols.is_dir():
        cmd += ["--symbols-dir", str(symbols)]
    rc = subprocess.run(cmd, timeout=1800).returncode
    path = out / "reports" / "pipeline_report.json"
    if not path.is_file():
        return 1
    d = json.loads(path.read_text(encoding="utf8"))
    export = d.get("exports") or {}
    print("Slowest stages", sorted(d["stage_timings_s"].items(), key=lambda row: -row[1])[:3])
    direct_ok = check_direct_audit(name, d, out)
    if name in {"demo4", "demo6", "demo6-multipage"}:
        pack = export.get("fab_pack") or {}
        checker = demo4_acceptance_issues if name == "demo4" else demo6_acceptance_issues
        issues = checker(d.get("diagnostics", {}).get("si_emc") or {}, pack)
        if issues:
            for issue in issues:
                print(f"[FAIL] {issue}")
            return 1
    if not d["iron_laws"]["all_passed"] or export.get("errors"):
        return 1
    if name != "demo1":
        gerbers = export.get("gerber_validation") or {}
        pack = export.get("fab_pack") or {}
        if gerbers.get("passed") is not True or not pack.get("cpl_orientation_svg"):
            return 1
    if name in {"demo3", "demo3-multipage"} and not check_demo3_power(d):
        return 1
    if not direct_ok:
        return 1
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
