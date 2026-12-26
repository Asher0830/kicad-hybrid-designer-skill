"""Compare successful Demo 3 cold runs from the same CI runner."""
import argparse
import json
from pathlib import Path
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("current", type=Path)
    args = parser.parse_args()
    reports = []
    for label, path in (("Baseline", args.baseline), ("Current", args.current)):
        if not path.is_file():
            print(f"{label} report missing: {path}")
            return 1
        report = json.loads(path.read_text(encoding="utf8"))
        reports.append(report)
        print(f"{label}: {report['elapsed_sec']} s")
        print("Slowest stages", sorted(report["stage_timings_s"].items(), key=lambda row: -row[1])[:3])
    if not all(r["iron_laws"]["all_passed"] and (r.get("exports") or {}).get("gerber_validation", {}).get("passed")
               for r in reports):
        print("Timing target can only be evaluated on two successful full builds.")
        return 1
    fraction = reports[1]["elapsed_sec"] / reports[0]["elapsed_sec"]
    print(f"Elapsed time change: {(fraction - 1) * 100:+.1f}%")
    return int(fraction > 0.7)


if __name__ == "__main__":
    sys.exit(main())
