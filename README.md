# kicad-hybrid-designer

[![CI](https://github.com/Asher0830/kicad-hybrid-designer-skill/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Asher0830/kicad-hybrid-designer-skill/actions/workflows/ci.yml)
[![Python 3.10+](https://badgen.net/badge/Python/3.10%2B%20%28stdlib%20only%29/3776AB)](https://www.python.org/)
[![KiCad 8 | 9 | 10](https://badgen.net/badge/KiCad/8%20%7C%209%20%7C%2010/314CB0)](https://www.kicad.org/)
[![Release](https://badgen.net/badge/version/v0.7.5/green)](./CHANGELOG.md)
[![License: MIT](https://badgen.net/badge/License/MIT/blue)](./LICENSE)

[繁體中文版](./README.zh-TW.md) · [Quickstart](#quickstart) · [Demos](#benchmarks) · [How It Works](#how-it-works) · [Advanced](#advanced) · [CLI & CI](#cli) · [Limits](#limits) · [Acceptance](./docs/acceptance.md) · [Changelog](./CHANGELOG.md) · [Roadmap](./ROADMAP.md)

> **Hard Tool Gates, Not Prayer-Based Prompts.**
>
> *Start with safe defaults, or lock down every KiCad parameter — backed by pure-Python checks.*

![KiCad Hybrid Designer v0.7.5 — Architecture & Closed-Loop Demo](./docs/images/architecture_demo.gif)

This tool generates, routes, and checks native **KiCad 8 / 9 / 10** boards (schematic, PCB, clean silkscreen, and ready-to-order JLCPCB or single-sided DIY files). Everything runs on **Python 3.10+ stdlib only** — no `pip install`, no Java required, and no MCP server.

<a id="quickstart"></a>

## Quickstart: Default Mode

If you just want a working first board without picking stackup codes, impedance rules, or routing settings, use the default flow.

### 1. Install the Skill

Works with Claude Code, Antigravity, Gemini CLI, Codex, Cursor, or any agent that reads `SKILL.md`:

```bash
# Cross-agent via skills.sh (Claude Code, Cursor, Codex, Antigravity, Gemini CLI, Windsurf, etc.)
npx skills add Asher0830/kicad-hybrid-designer-skill

# Claude Code Plugin Marketplace
/plugin marketplace add Asher0830/kicad-hybrid-designer-skill
/plugin install kicad-hybrid-designer@kicad-hybrid-designer-skill

# Gemini CLI
gemini skills install https://github.com/Asher0830/kicad-hybrid-designer-skill.git

# Or clone manually (~/.claude/skills, ~/.gemini/config/skills, or .agents/skills)
git clone https://github.com/Asher0830/kicad-hybrid-designer-skill.git ~/.claude/skills/kicad-hybrid-designer
```

### 2. Describe the Board in Plain Language

> *"Design a compact USB-C powered ESP32 sensor board with an I2C header for JLCPCB SMT, run all checks, and export the manufacturing files."*

### 3. What Default Mode Handles Automatically

- Picks safe board layers, trace widths, and via sizes, places parts, routes traces, and moves colliding silkscreen labels off pads.
- Runs live KiCad checks (ERC, DRC, connectivity, and signal, power, and assembly rules) before reporting the board as finished.
- Writes native KiCad project files, top/bottom PNG previews, and a fab folder ready to upload — or a short fix list if anything fails.

### No KiCad Installed Yet? Try It Offline in 10 Seconds

```bash
git clone https://github.com/Asher0830/kicad-hybrid-designer-skill.git
cd kicad-hybrid-designer-skill
python ./scripts/run_pipeline.py --spec ./tests/fixtures/quickstart_usb_spi.json --out-dir ./_usb_spi --skip-kicad-cli --no-kicad-lib
```

This creates a sample KiCad project and check reports under `./_usb_spi` without calling `kicad-cli`.

<a id="benchmarks"></a>

## Real Hardware Previews & Benchmarks (`v0.7.5`)

KiCad renders (`reports/preview_pcb_*.png`) produced directly from [demo/](./demo/) after passing all 4 Iron Laws:

| Demo 1 · 1L DIY PWM (`B.Cu`) | Demo 2 · 4L STM32 Logger (`F.Cu`) | Demo 3 · 6L Artix-7 FPGA (`F.Cu`) |
| :---: | :---: | :---: |
| ![Demo 1 DIY PWM B.Cu](./docs/images/demo1_diy_bottom.png) | ![Demo 2 4L STM32 Logger F.Cu](./docs/images/demo2_4l_logger_top.png) | ![Demo 3 6L Artix-7 FPGA F.Cu](./docs/images/demo3_6l_fpga_top.png) |
| `80×60 mm`, `21` parts, `0` vias ([spec](./demo/demo1_diy_pwm_driver/design.json)) | `95×70 mm`, `63` parts, USB-C/CAN/RS-485 ([spec](./demo/demo2_stm32_data_logger/design.json)) | `90×70 mm`, `102` parts, `0` handwritten routes ([spec](./demo/demo3_artix7_fpga_carrier/design.json)) |

| Demo 6 · 6L Spartan-7 + Full 16-bit DDR3L (`F.Cu`) | Demo 6 · 6L Spartan-7 + Full 16-bit DDR3L (`B.Cu`) |
| :---: | :---: |
| ![Demo 6 6L Spartan-7 DDR3L F.Cu](./docs/images/demo6_boss_6l_ddr3l_top.png) | ![Demo 6 6L Spartan-7 DDR3L B.Cu](./docs/images/demo6_boss_6l_ddr3l_bottom.png) |
| `115×85 mm`, `94` parts (`98` footprints), `124` nets, `0` handwritten routes ([spec](./demo/demo6_spartan7_ddr3l_devboard/design.json) · [README](./demo/demo6_spartan7_ddr3l_devboard/README.md)) | Dual 0.8 mm BGAs (`XC7S25` + `MT41K256M16LY`), both byte lanes matched `<= 0.25 mm` (`0.1238` / `0.0860 mm`) |

### Flagship Suite (Live KiCad 10, `--no-cache`, Zero Java / MCP)

| Demo | Stackup / Size | Parts / Nets | Cold Run | 4 Iron Laws (`ERC / Unconn / DRC / SI err, warn`) | Highlights |
| :--- | :--- | :---: | ---: | :---: | :--- |
| [Demo 1](./demo/demo1_diy_pwm_driver/design.json) | 1L `diy-water-wash` (`80×60 mm`) | `21 / 14` | `7.2–8.6 s` | **`0 / 0 / 0 / (0, 0)`** | `PI-001 = 0`, 1:1 mirrored DIY etch pack |
| [Demo 2](./demo/demo2_stm32_data_logger/design.json) | 4L `jlc-4l-3313` (`95×70 mm`) | `63 / 45` | `48.3 s` | **`0 / 0 / 0 / (0, 0)`** | `4` diff pairs (`skew = 0`), `PI-001 = 0`, `SI-007 = 0` |
| [Demo 3](./demo/demo3_artix7_fpga_carrier/design.json) | 6L `jlc-6l-3313` (`90×70 mm`) | `102 / 51` | **`50.7 s`** | **`0 / 0 / 0 / (0, 2*)`** | **`-64.3%`** vs `v0.7.1`, `PI-001 = 2` (down from `15`), native VIP + `auto_island` |
| [Demo 4](./demo/demo4_fpga_ddr3l_carrier/design.json) | 6L VIPPO (`100×75 mm`) | `39 / 54` | **`32.5 s`** | **`0 / 0 / 0 / (0, 0)`** | `DDR3L_BYTE0` `11/11` `0.0846 mm` skew (`<= 0.25 mm`), `PI-001 = 0`, BOM/CPL/Gerber passed |
| [Demo 6](./demo/demo6_spartan7_ddr3l_devboard/design.json) | 6L VIPPO (`115×85 mm`) | `94 / 124` | **`79.0 s`** | **`0 / 0 / 0 / (0, 0)`** | Dual 0.8 mm BGAs, 16-bit DDR3L (`BYTE0` `0.1238 mm`, `BYTE1` `0.0860 mm`), `0` waivers, `PI-001 = 0`, `SI-007 = 0` ([notes](./demo/demo6_spartan7_ddr3l_devboard/README.md)) |

*\*Demo 3's `2*` are 2 congested `+5V` `F.Cu<->B.Cu` single-via `PI-001` warnings (`0` errors; all 4 Iron Laws pass; latest KiCad 10.0.9 re-run reached `PI-001 = 1` in `35.0 s`; Demo 4 reached `25.8 s` / `0.0702 mm` skew). Demo 5 ([frontier fixture](./demo/demo5_fpga_sfp_frontier/design.json), `484`-ball + SFP+) exits `1` in preflight reporting out-of-scope limits. Full methodology and scaling data live in [docs/acceptance.md](./docs/acceptance.md).*

<a id="how-it-works"></a>

## How It Works & Checks Your Board

### Why It Is Built This Way

- **Real `kicad-cli` gates instead of prompt luck**: A build passes only when live ERC, connectivity, DRC, SI/EMC, PI, and BOM/CPL checks all clear.
- **Direct KiCad file AST, zero MCP / Java / `pip install`**: Reads and writes KiCad S-expression text files directly in pure Python — no brittle GUI clicking, deterministic output, and easy to diff in Git or run in CI.
- **Non-destructive on existing boards**: `--audit-only` never touches the source `.kicad_pcb`, `--route-only` works on a copy in `--out`, and `--preserve-sch` verifies hand-drawn `.kicad_sch` files with SHA-256.

### What a Run Outputs

```text
<out-dir>/
  <board>.kicad_{sch,pcb,pro,dru}       # native KiCad 8/9/10 project
  reports/
    actionable_fixes.txt                # <= 30-line summary, root causes first
    pipeline_report.json                # machine-readable gate & stage metrics
    review_bundle.json                  # added with --export-review-bundle
    preview_pcb_{top,bottom}.png        # rendered when kicad-cli is available
<export-dir>/
  gerbers_and_drill.zip                 # RS-274X + Excellon drill archive
  gerber_validation.json                # 6-point Gerber/drill check report
  jlcpcb_bom.csv / jlcpcb_cpl.csv       # SMT files (or etch_mirror_B_Cu.pdf for DIY)
  cpl_orientation_check.svg             # Pin-1 & rotation overlay for review
```

### The 4 Automated Iron Laws

A build returns `"all_passed": true` only when all four live `kicad-cli` gates pass. Otherwise, the pipeline runs targeted incremental rerouting on affected blocks and writes `reports/actionable_fixes.txt`. On new builds, post-route cleanup also moves colliding silkscreen Reference labels clear of pads, silk graphics, and board edges (`placement.optimize_silkscreen`, enabled by default).

1. **`erc_zero_errors`**: `kicad-cli sch erc` reports `0` errors (explicitly skipped in PCB-only modes).
2. **`routed_100_percent`**: `DRC unconnected == 0`, AST `incomplete_nets == 0`, and `same_layer_shorts == 0`.
3. **`drc_zero_errors`**: `kicad-cli pcb drc` reports `0` errors against the generated `.kicad_dru` (plus `0` DIY `B.Cu` violations).
4. **`si_emc_zero_unwaived`**: `0` unwaived errors across `SI-001`..`SI-008` and `PI-001` (with `BOM-001/002` and `CPL-001` audited alongside export / `--audit-only`).

### Sample `reports/actionable_fixes.txt`

Illustrative output when checks catch issues (format produced by [actionable_fixes.py](./scripts/_pipeline/actionable_fixes.py); capped at 30 lines with root-cause blockers first):

```text
[REOPTIMIZE_PLACEMENT] error U1: Routing stalled with 6 unrouted net(s); congested unlocked component(s): U1 (6 pins). -> Inspect reports/preview_pcb_top.png, adjust IC orientation / placement.groups / component spacing around U1, and re-run run_pipeline.py with --reoptimize-placement (or try a different --seed). On a dense <=4-layer board, also consider...
[SI-002] error USB_DP/USB_DM: Diff pair 'USB_DP/USB_DM' skew 1.84 mm (limit 1.0 mm), via difference 1. -> Match P/N via counts and lengths in design.json routes or via KiCad interactive length tuning.
[PI-001] warning +5V: Power net '+5V' transitions F.Cu<->B.Cu via 1 barrel(s) (capacity 1.12 A < 2.00 A, J=142.3 A/mm^2); recommend >= 2 vias. -> Add parallel power stitching vias on '+5V' (F.Cu<->B.Cu) up to >= 2 vias (or enlarge via drill).
[CPL-001] warning U1: Verify CPL orientation for 'U1' (LQFP-64, offset=+270 deg, source=table, confidence=medium) in cpl_orientation_check.svg & JLCPCB 3D preview. -> Inspect fab/cpl_orientation_check.svg and JLCPCB 3D preview, then set jlcpcb_rot_offset on 'U1' if needed.
```

<details>
<summary>Static SI / EMC / PI / Manufacturing rule breakdown & post-route helpers</summary>

| Rule ID | Check | What It Catches (`v0.7.5`) |
| :--- | :--- | :--- |
| `SI-001` | Acute / 90° bend | Corners `<= 90°` affecting RF or high-speed impedance |
| `SI-002` | Diff-pair skew & via | Unmatched `+`/`-` pairs (bridges AC caps, `0 Ω` jumpers, 4-pin CMCs `L*`/`T*`/`FL*`/`CMC*`; inherits strictest named limit, e.g., USB `1.0 mm`) |
| `SI-003` / `SI-008` | Return & stitching vias | Missing GND return or stitching vias near high-speed layer transitions |
| `SI-004` | Decoupling proximity | Decoupling caps `> 12 mm` from target IC power pins |
| `SI-005` | Keepout intrusion | Copper, vias, or footprints entering `RF_ANT` or mechanical keepouts |
| `SI-006` / `SI-007` | Plane & split crossing | Broken reference planes and split crossings (exempts own-PTH pad-launch antipads; still flags foreign cutouts and true splits) |
| `PI-001` | Power integrity | Copper necks, under-capacity vias, and DC current density (`branch_load_heuristic` downgrades leaf micro-loads `>= 1 kΩ` / LEDs to `info`; outer power neckdown to `0.20 mm`) |
| `BOM-001/002` & `CPL-001` | Assembly audit | Offline/online LCSC BOM checks + CPL rotations vs [jlcpcb_rot_table.json](./resources/jlcpcb_rot_table.json) |

`v0.7.5` post-route helpers: collision-free silkscreen Reference label placement ([silkscreen.py](./scripts/_placement/silkscreen.py)), partial sub-span widening of congested inner power trunks (`>= 0.60 mm`), parallel power via clustering matched to actual copper transitions, and courtyard neckdown fallback when a power pad escape is blocked.

</details>

<a id="advanced"></a>

## Advanced Mode: Control the Details

You can still start from scratch with an AI agent — or take over one part of an existing KiCad project — while locking down exact electrical, mechanical, and fabrication rules instead of relying on defaults.

### Default vs. Advanced Control

| Area | Default Mode | Advanced Control (Prompt or `design.json`) |
| :--- | :--- | :--- |
| **Stackup & mechanics** | Auto 2L/4L rectangular board | Pick `fab.mode` (`diy-water-wash`, `jlcpcb-4l-highspeed`, `jlcpcb-6l-highspeed`, `power-motor-emc`), stackup ID (e.g., `jlc-4l-3313`), custom outline, mounting holes, `RF_ANT` keepouts |
| **Electrical & power** | Standard trace widths | Set `fab.rail_currents_a` per rail (drives track width & parallel vias), 12 canonical `netclasses` (USB 90Ω, ETH 100Ω, RF 50Ω, CAN), inner `auto_island` split pours, DDR3L `length_groups` |
| **Placement & silkscreen** | Auto placement & label cleanup | Pin connectors/buttons with `x_mm`/`y_mm`/`rot_deg` + `locked: true`, group decoupling caps via `placement.groups`, or disable cleanup with `placement.optimize_silkscreen: false` |
| **Special packages & libs** | Single-page schematic, system libs | Enable 6L+ BGA VIPPO (`routing.astar.enable_vip`), explicit `buses`/`routes`, multi-page schematics (`--sch-multipage`), or custom `--symbols-dir` (searched ahead of system libs) |
| **Audit policy** | Block on unwaived errors | Record justified `verification.waivers`, turn on `--si-strict`, `--check-lcsc-online` (LCSC stock check), or `--strict-cpl` |

Example advanced prompt (still starting from zero, specifying exact constraints):

> *"Design a 4-layer STM32G474 data logger (`95×70 mm`, `jlc-4l-3313`) with USB-C locked on the left edge, CAN and RS-485, rail currents `+5V: 0.8 A` and `+3V3: 0.5 A`, pass all 4 Iron Laws, and export the JLCPCB fab pack."*

### Hand Off Only One Stage

The router ([SKILL.md](./SKILL.md)) splits workflows into three sub-skills so the agent loads only the instructions for your task: **`kicad-design`** ([skill](./skills/design/SKILL.md)), **`kicad-audit`** ([skill](./skills/audit/SKILL.md)), and **`kicad-route`** ([skill](./skills/route/SKILL.md)).

- **Pre-fab audit only (`kicad-audit`)**: Read-only review of an existing `.kicad_pcb` + BOM/CPL; separates real blockers from acceptable production trade-offs.
- **Autoroute a placed board (`kicad-route`)**: Keeps your component placement, routes into a separate output directory with zone refill and silkscreen cleanup.
- **Keep your hand-drawn schematic (`--preserve-sch`)**: Imports `.kicad_sch` into `design.json`, locks the schematic with SHA-256 while automating PCB work, and syncs edits back with reverse ECO.

Built-in AI guardrails: **No-Guess Pin Rule** (local `.kicad_sym`, verified blocks, or datasheets only) and a **3-round repair limit** so the agent stops and asks instead of looping endlessly.

<details>
<summary>Sample <code>design.json</code> override snippet & 11 verified circuit blocks</summary>

```json
{
  "fab": {
    "mode": "jlcpcb-4l-highspeed",
    "stackup": "jlc-4l-3313",
    "rail_currents_a": { "+5V": 0.8, "+3V3": 0.5 }
  },
  "components": [
    { "ref": "J1", "x_mm": 6.0, "y_mm": 35.0, "rot_deg": 90.0, "locked": true }
  ],
  "placement": {
    "optimize_silkscreen": true,
    "groups": [
      { "anchor": "U1", "members": ["C1", "C2"], "max_dist_mm": 5.0 }
    ]
  },
  "verification": {
    "waivers": [
      { "rule_id": "PI-001", "target": "+5V", "reason": "Peak pulse load only; verified bench margin" }
    ]
  }
}
```

**11 verified circuit blocks ([resources/blocks/](./resources/blocks/))**: `buck_1v0_tlv62569`, `buck_1v8_tlv62569`, `buck_3v3_2a`, `ldo_1v8_1v0`, `ldo_3v3_ams1117`, `usb_c_5v_cc`, `usb_c_power_esd`, `can_rs485_transceiver`, `esp32_min_sys`, `i2c_pullups`, `diy_5v_check_header`.

</details>

<a id="cli"></a>

## Standalone CLI & CI (No AI Required)

For shell scripts, CI checks, or engineers who prefer direct terminal commands without any AI agent. Requires **Python 3.10+** (stdlib only) and local **KiCad 8 / 9 / 10** for live ERC/DRC, zone refill, previews, and fab exports.

```bash
# 1. Read-only audit on an existing board (source .kicad_pcb is never modified)
python ./scripts/run_pipeline.py --audit-only ./my_board.kicad_pcb --out-dir ./review --bom ./bom.csv --cpl ./cpl.csv

# 2. Autoroute a placed board into a separate folder (zone refill + silkscreen cleanup)
python ./scripts/run_pipeline.py --route-only ./placed.kicad_pcb --out ./routed_build --enable-vip --skip-preview

# 3. Spec-first closed-loop build (4L STM32 demo -> JLCPCB fab pack)
python ./scripts/run_pipeline.py --spec ./demo/demo2_stm32_data_logger/design.json --out-dir ./_demo2 --export-dir ./_demo2/fab

# 4. Scenario B: keep hand-drawn .kicad_sch read-only (SHA-256 locked) + reverse ECO
python ./scripts/import_schematic.py --sch ./demo/scenario_b_sample/sample_ldo_board.kicad_sch --out ./_scb/design.json --mode jlcpcb-2l --width-mm 50 --height-mm 35 --layers 2
python ./scripts/run_pipeline.py --spec ./_scb/design.json --out-dir ./_scb/out --export-dir ./_scb/fab --preserve-sch
python ./scripts/sync_eco.py --direction reverse --spec ./_scb/design.json --pcb ./_scb/out/sample_ldo_board.kicad_pcb
```

<details>
<summary>More CLI options: preflight check, Demo 4 / 6, 5 stackup modes & 14 standalone scripts</summary>

```bash
# < 1 s preflight check (VAL-ROUTE-001/002 4L density, VAL-POUR-002, VAL-MECH-002)
python ./scripts/run_pipeline.py --spec ./demo/demo2_stm32_data_logger/design.json --validate-only

# Demo 4 & Demo 6 acceptance runs (6L VIPPO FPGA + DDR3L byte-lane tuning)
python ./demo/run_acceptance.py demo4
python ./demo/run_acceptance.py demo6
```

- **Supported stackup modes (`--mode`)**: `diy-water-wash` (single-sided `B.Cu` + 1:1 mirrored etch PDF), `jlcpcb-2l`, `jlcpcb-4l-highspeed`, `jlcpcb-6l-highspeed` (VIPPO + `auto_island`), `power-motor-emc`.
- **14 standalone scripts ([scripts/](./scripts/))**: `run_pipeline.py`, `import_schematic.py`, `import_pkg_pinout.py`, `scaffold_kicad.py`, `calc_impedance.py`, `optimize_placement.py`, `route_astar.py`, `route_corridor.py`, `polish_routes.py`, `route_freerouting.py`, `sync_eco.py`, `audit_si_emc.py`, `validate_gerbers.py`, `kicad_gate.py` (each supports `--help`).

</details>

<a id="limits"></a>

## Capabilities & Honest Boundaries

**Works well for**
- 1L DIY (`B.Cu` + 1:1 mirrored etch PDF) and 2L / 4L / 6L JLCPCB boards.
- Native BGA fan-out (`<= 256` balls, `>= 0.80 mm` pitch, 6L+ VIPPO), inner power islands (`auto_island`), and coupled differential pairs.
- Experimental single DDR3 `FBGA-96` byte-lane length tuning (`ddr_tuning.py`) with a `<= 256`-ball host.
- Read-only audits and separate-output autorouting on existing `.kicad_pcb` files.

**Out of scope**
- SPICE or `> 6 GHz` 3D EM simulation.
- `> 256`-ball or `< 0.80 mm` pitch BGAs, and HDI microvias.
- DDR4, fly-by/VTT, or PCIe byte-lane tuning.
- Panelization or rigid-flex boards (use KiKit / KiBot).
- From-scratch multi-unit `.kicad_sym` generation outside `import_pkg_pinout.py` (use `--preserve-sch`).

**Before ordering**
- With `--no-kicad-lib`, fallback pins default to `passive`, which limits ERC coverage.
- Always check `fab/cpl_orientation_check.svg` and JLCPCB's 3D assembly preview before placing an SMT order.
- Built-in A* handles 2–6L boards with zero Java. External FreeRouting (`--routing-strategy hybrid`, `freerouting-executable.jar >= 2.1` + Java 25+) is opt-in only when `freerouting_advisory` triggers.

## Testing, CI, Contributing & License

- **Test suite**: **`502` tests** via `python -m unittest discover -s tests -p "test_*.py" -v` (`1` skipped without `FREEROUTING_JAR`). `scripts/**/*.py` enforces `AST <= 120` lines per function.
- **CI matrix**: Ubuntu / macOS / Windows (`Python 3.10–3.13`), Bandit and CodeQL scans, and live **KiCad `8.0` / `9.0` / `10.0`** end-to-end and board acceptance runs.
- **Contributing & sign-off**: This is my first public open-source hardware release — bug reports, Issues, and PRs are welcome. Automated gates do not replace human engineering sign-off before mass production ([docs/acceptance.md](./docs/acceptance.md)).
- **License & credits**: Code ([MIT](./LICENSE)) · Rules & references ([CC-BY-SA-4.0](https://creativecommons.org/licenses/by-sa/4.0/)). Built with **Antigravity / Gemini**, inspired by **KiCad**, **FreeRouting**, and **JLCPCB**.
