---
name: kicad-design
description: >-
  From-scratch closed-loop PCB design in KiCad 8/9/10 from design.json (Contract v2) through
  preflight validation, placement, A*/BGA routing, zone refill, 4 Iron Laws verification, and
  JLCPCB/DIY fabrication pack export.
---

# KiCad Closed-Loop Design (`kicad-design`)

Use this skill when starting a PCB project **from scratch** (`design.json` -> KiCad project -> fabrication pack) or iterating on a `design.json` specification.

## 1. Three-Stage Fast Filter Before Full Run

1. **Select reusable blocks** (`blocks` in `design.json`, stored under `resources/blocks/`):
   `buck_1v0_tlv62569`, `buck_1v8_tlv62569`, `buck_3v3_2a`, `can_rs485_transceiver`, `diy_5v_check_header`, `esp32_min_sys`, `i2c_pullups`, `ldo_1v8_1v0`, `ldo_3v3_ams1117`, `usb_c_5v_cc`, `usb_c_power_esd`.
2. **Import high-pin-count pinouts**: For `*pkg.txt` (<= 256-ball FPGA/BGA), run:
   ```bash
   python scripts/import_pkg_pinout.py --pkg <file> --emit-contract-stub stub.json
   ```
3. **Run `< 1 s` preflight validation** after every `design.json` edit:
   ```bash
   python scripts/run_pipeline.py --spec design.json --validate-only
   ```
   Fix all errors and review `VAL-ROUTE-002` (4L high-density warning suggesting `allow_in2_short_routing: true`, larger board, or 6L) before launching routing.

## 2. Closed-Loop Pipeline

```bash
# Iteration pass (fast, no preview render)
python scripts/run_pipeline.py --spec design.json --out-dir build --skip-preview

# Final sign-off pass (previews + fab pack + review bundle)
python scripts/run_pipeline.py --spec design.json --out-dir build --export-dir fab --export-review-bundle
```

- **Caching & Incremental Reroute**: Placement SHA-256 caching and targeted incremental reroute (for small component moves or single-net fixes) are enabled by default; pass `--no-cache` for a clean rebuild.
- **4L High-Density Escape**: Opt into `routing.astar.allow_in2_short_routing: true` only for `<= 8 mm` non-HS/non-diff/non-power escapes on a non-GND `In2.Cu` plane; verify `PI-001` afterwards.
- **6L+ VIPPO BGA**: Set `routing.astar.enable_vip: true` for `>= 0.80 mm` pitch BGAs (<= 256 balls).
- **ZONE_FILLER Timeout Guard**: Override via `routing.zone_refill_timeout_sec` (clamped 10–300 s) or `KICAD_ZONE_REFILL_TIMEOUT_SEC` if dense split pours run slow.

## 3. Repair Loop (4 Automated Iron Laws)

Inspect `build/reports/actionable_fixes.txt` and `build/reports/pipeline_report.json`:
1. `erc_zero_errors` — fix schematic connectivity / power flags.
2. `routed_100_percent` — DRC unconnected `== 0` and AST incomplete `== 0`.
3. `drc_zero_errors` — clearance, track width (`POWER` courtyard neckdown down to `0.20 mm`), keepout.
4. `si_emc_zero_unwaived` — `SI-001..SI-008` and `PI-001` (add justified `verification.waivers` only when physically sound).

Cap automated repair retries at **3 rounds**. If two consecutive rounds do not reduce error count, pause and escalate topology trade-offs (enlarge board, 4L -> 6L, pin swap, or unlock parts) to the user.
