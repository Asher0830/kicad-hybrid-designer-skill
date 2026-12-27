---
name: kicad-audit
description: >-
  Read-only Design Review audit of an existing KiCad 8/9/10 .kicad_pcb using --audit-only
  (DRC, connectivity, SI-001..SI-008 incl. 4-pin CMC SI-002, PI-001 branch heuristics, BOM/CPL).
---

# KiCad Existing-Board Audit (`kicad-audit`)

Use this skill when reviewing an **already designed or production `.kicad_pcb`** without modifying the input project.

## 1. Quick Start

```bash
python scripts/run_pipeline.py --audit-only path/to/board.kicad_pcb \
  --out-dir audit_out \
  --bom path/to/bom.csv \
  --cpl path/to/cpl.csv \
  --rail-currents path/to/rails.json
```

All optional flags (`--bom`, `--cpl`, `--rail-currents`, `--check-lcsc-online`, `--strict-cpl`, `--forbid-diff-vias`, `--skip-kicad-cli`) run read-only in a scratch copy.

## 2. Outputs to Read

- `audit_out/reports/actionable_fixes.txt` — concise prioritized issue summary.
- `audit_out/reports/review_bundle.json` — full context, inferred stackup/copper weights, skipped checks, and metrics.
- `audit_out/reports/si_emc_audit.json` — `SI-001..SI-008` and `PI-001` findings.
- `audit_out/reports/cpl_orientation_check.svg` — visual CPL rotation check (when CPL/footprints exist).

## 3. Design Review Triage Guidance (Do NOT Force All-Zero)

For existing/production boards, treat SI/PI findings as a **Design Review checklist**, NOT a rigid pass/fail gate that forces every counter to `0`:

- **Real risks (escalate / fix)**:
  - `SI-005` keepout intrusions, `SI-007` true split-plane crossings (especially without another adjacent GND plane).
  - `PI-001` `warning` on **main power trunks** or under-stitched power vias with high current density.
  - `SI-002` large skew on genuinely high-speed interfaces (`TMDS <= 0.15 mm`, `LVDS <= 0.25 mm`, `USB 2.0 HS <= 1.0 mm`, `ETH <= 1.5 mm`; 4-pin CMC segments are automatically bridged and inherit the named interface limit).
- **Acceptable engineering trade-offs (document, do not over-fix)**:
  - Low-speed USB FS (12 Mbps) minor skew slightly above `1.0 mm`.
  - 6-layer reference-plane transitions where another continuous GND plane backs the via return path.
  - `PI-001` `info` findings marked `branch_load_heuristic` (leaf pull-up resistors `>= 1 kΩ`, indicator LEDs, single-pin monitors).
  - `SI-007` exemptions around a net's own thru-hole connector pad antipad.

Clearly separate **must-fix blockers** from **acceptable production compromises** in your summary to the user.
