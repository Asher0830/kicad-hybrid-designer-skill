"""Compact, deterministic repair summaries for CLI and automation."""

from __future__ import annotations

from collections import Counter
from pathlib import Path

_MAX_LINES = 30
_RANK = {"error": 0, "warning": 1, "info": 2}
_ROOT_CAUSE_CODES = frozenset({
    "ZONE_UNFILLED_WARNING",
    "DRC_CLI_CRASH",
    "ERC_CLI_CRASH",
    "PLACEMENT_LOCKED_CONGESTION",
    "REOPTIMIZE_PLACEMENT",
})


def _one_line(value, limit=180):
    s = " ".join(str(value or "").split())
    return s if len(s) <= limit else s[:limit - 3] + "..."


def _issues(report):
    zone_refill = (report.get("stages") or {}).get("zone_refill") or (report.get("diagnostics") or {}).get("zone_refill") or {}
    if isinstance(zone_refill, dict) and zone_refill.get("unfilled_gerber_warning"):
        msg = zone_refill.get("gerber_warning_message") or (
            "Copper zones were verified in-memory via kicad-cli --refill-zones "
            "(filled_polygon NOT saved to .kicad_pcb); refill zones before exporting Gerbers."
        )
        yield (
            "warning",
            "ZONE_UNFILLED_WARNING",
            "zones",
            msg,
            "Refill copper zones in KiCad (press B) or re-run with pcbnew ZONE_FILLER before Gerber export.",
        )
    for item in report.get("repair_suggestions") or ():
        priority = item.get("priority", "medium")
        severity = item.get("severity") or {"high": "error", "low": "info"}.get(priority, "warning")
        target = item.get("target") or item.get("ref") or item.get("source") or "design.json"
        yield (severity, item.get("code"), target, item.get("message"), item.get("suggested_action"))
    for error in (report.get("stages", {}).get("export") or {}).get("errors", ()):
        yield ("error", "EXPORT", "--export-dir", error, "Inspect Gerbers and manufacturing reports.")


def format_actionable_fixes(report: dict) -> str:
    """One example per rule/target/action, with errors first and an explicit overflow count."""
    counts = Counter()
    examples = {}
    for severity, code, target, message, action in _issues(report):
        code_s = _one_line(code or "CHECK")
        key = (
            0 if code_s == "ZONE_UNFILLED_WARNING" else _RANK.get(severity, 1),
            0 if code_s in _ROOT_CAUSE_CODES else 1,
            code_s,
            _one_line(target, 75),
            _one_line(action, 240),
        )
        counts[key] += 1
        examples.setdefault(key, _one_line(message, 220))
    lines = []
    for key in sorted(counts):
        rank, _rc_pri, code, target, action = key
        label = "warning" if code == "ZONE_UNFILLED_WARNING" else ("error", "warning", "info")[rank]
        count = f" x{counts[key]}" if counts[key] > 1 else ""
        lines.append(f"[{code}] {label} {target}{count}: {examples[key]} -> {action or 'Inspect reports/'}")
    if len(lines) > _MAX_LINES:
        remaining = len(lines) - _MAX_LINES + 1
        lines = lines[:_MAX_LINES - 1] + [f"... {remaining} more groups. See full reports/ for details."]
    if not lines:
        status = (report.get("iron_laws") or {}).get("status", report.get("status", "unknown"))
        lines.append(f"Status: {_one_line(status)}. No repair suggestions. See reports/ for check coverage.")
    return "\n".join(lines) + "\n"


def write_actionable_fixes(report: dict, reports_dir: Path) -> Path:
    path = Path(reports_dir) / "actionable_fixes.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(format_actionable_fixes(report), encoding="utf-8")
    report.setdefault("files", {})["actionable_fixes"] = str(path)
    return path
