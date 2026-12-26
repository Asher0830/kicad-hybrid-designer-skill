"""Run an end-to-end KiCad acceptance case in its own directory."""
import json
from pathlib import Path
import subprocess
import sys

DEMO3 = "demo/demo3_artix7_fpga_carrier/design.json"
CASES = {
    "demo1": ("demo/demo1_diy_pwm_driver/design.json", []),
    "demo2": ("demo/demo2_stm32_data_logger/design.json", []),
    "ref4l": ("tests/fixtures/reference_4l_highspeed_eth.json", []),
    "demo3": (DEMO3, []),
    "demo3-multipage": (DEMO3, ["--sch-multipage", "--skip-preview"]),
}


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
    if not d["iron_laws"]["all_passed"] or export.get("errors"):
        return 1
    if name != "demo1":
        gerbers = export.get("gerber_validation") or {}
        pack = export.get("fab_pack") or {}
        if gerbers.get("passed") is not True or not pack.get("cpl_orientation_svg"):
            return 1
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
