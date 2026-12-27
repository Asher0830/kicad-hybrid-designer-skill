# kicad-hybrid-designer

[![CI](https://img.shields.io/github/actions/workflow/status/Asher0830/kicad-hybrid-designer-skill/ci.yml?branch=main&label=CI)](./.github/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B%20(stdlib%20only)-3776AB.svg)](https://www.python.org/)
[![KiCad 8 | 9 | 10](https://img.shields.io/badge/KiCad-8%20%7C%209%20%7C%2010-314CB0.svg)](https://www.kicad.org/)
[![Release](https://img.shields.io/badge/version-v0.7.3-green.svg)](./CHANGELOG.md)
[![Tests](https://img.shields.io/badge/tests-462%20passed%20%7C%201%20skipped-10B981.svg)](./docs/acceptance.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)

[繁體中文版 README](./README.zh-TW.md) · [Track 1: 1-Sentence AI](#track-1) · [Track 2: Maker CLI](#track-2) · [Architecture](#architecture) · [Benchmarks](#benchmarks) · [Acceptance](./docs/acceptance.md) · [Changelog](./CHANGELOG.md) · [Roadmap](./ROADMAP.md)

> **Hard Tool Gates, Not Prayer-Based Prompts.**
>
> *One sentence for AI prototyping · Deterministic pure-Python CLI gates for serious KiCad makers.*

![KiCad Hybrid Designer v0.7.3 — Architecture & Closed-Loop Demo](./docs/images/architecture_demo.gif)

> *Zero external dependencies (Python 3.10+ stdlib only) for KiCad 8 / 9 / 10. This is my first public open-source hardware release—Issues and PRs are very welcome 🙏. Passing automated scripts does not replace human engineering sign-off before mass production; see [docs/acceptance.md](./docs/acceptance.md).*

---

## Choose Your Track

| | Track 1: One-Sentence AI Experience | Track 2: Serious KiCad Maker CLI |
| :--- | :--- | :--- |
| **Best For** | Rapid prototyping, AI-assisted reviews, spec-to-board iteration | Production engineers & makers who want full deterministic control |
| **Starting Point** | A plain-English request to Claude Code, Gemini/Antigravity, or Codex | Existing `.kicad_pcb`, existing `.kicad_sch`, or `design.json` |
| **Install** | 1-command Plugin Marketplace or clone into skills folder | `git clone` (zero `pip install`, zero Java/MCP required) |
| **How You Drive It** | Load `kicad-design`, `kicad-audit`, or `kicad-route` on demand | Standalone `python ./scripts/...` commands, scriptable in CI |
| **Safety Guarantees** | No-Guess Pin Rule, 3-round repair breaker, Design Review triage | SHA-256 read-only `.kicad_sch`, non-destructive `--audit-only` / `--route-only`, 4 Iron Laws |

---

<a id="track-1"></a>

## Track 1: One-Sentence AI Experience (Agent Skill)

### Step 1 — Install the 3-in-1 Modular Skill

```bash
# Claude Code Plugin Marketplace (recommended one-command install)
/plugin marketplace add Asher0830/kicad-hybrid-designer-skill

# Claude Code (user-level manual clone)
git clone https://github.com/Asher0830/kicad-hybrid-designer-skill.git ~/.claude/skills/kicad-hybrid-designer

# Antigravity / Gemini (user-level)
git clone https://github.com/Asher0830/kicad-hybrid-designer-skill.git ~/.gemini/config/skills/kicad-hybrid-designer

# Project-level (generic)
git clone https://github.com/Asher0830/kicad-hybrid-designer-skill.git .agents/skills/kicad-hybrid-designer
```

### Step 2 — Pick Your Starting Point & Say One Sentence

In `v0.7.3`, guidance is split into three focused sub-skills so your agent loads only the workflow matching your starting point (full router: [`SKILL.md`](./SKILL.md)):

| Sub-Skill | Starting Point | Copy-Paste One-Sentence Prompt |
| :--- | :--- | :--- |
| **`kicad-design`** ([`skills/design/SKILL.md`](./skills/design/SKILL.md)) | From scratch (`design.json` → Fab Pack) | *"Design a 4-layer STM32F405 data logger (95×70 mm) with USB-C, CAN, and RS-485 for JLCPCB SMT, verify all 4 Iron Laws, and export the fab pack."* |
| **`kicad-audit`** ([`skills/audit/SKILL.md`](./skills/audit/SKILL.md)) | Read-only Design Review of an existing `.kicad_pcb` | *"Audit `./my_board.kicad_pcb` with `--audit-only`: run SI-001..SI-008, PI-001, and BOM/CPL rotation checks, and separate must-fix blockers from acceptable production trade-offs."* |
| **`kicad-route`** ([`skills/route/SKILL.md`](./skills/route/SKILL.md)) | Route an already-placed `.kicad_pcb` without touching the source | *"I finished placing components in `./placed.kicad_pcb`. Route it with `--route-only` (enable 6L VIPPO), refill zones, and report any DRC/SI issues."* |

**Built-in AI Guardrails**:
- **No-Guess Pin Rule**: Every pin map must come from local `.kicad_sym` libraries, validated `resources/blocks/*.json` blocks, official datasheets, or user-provided pinout files (e.g., `import_pkg_pinout.py` for `*pkg.txt`).
- **3-Round Repair Circuit Breaker**: Automated `run_pipeline.py` retries stop after 3 rounds (or earlier if 2 consecutive rounds fail to reduce errors) and escalate physical trade-offs (board size, 4L→6L, pin swap) to you.
- **Design Review Triage (`kicad-audit`)**: Treats existing/production boards like an experienced peer reviewer—clearly separating real blockers (`SI-005`, true `SI-007`, trunk `PI-001`) from acceptable trade-offs (`branch_load_heuristic` info, own-PTH antipads) instead of forcing every counter to zero.

---

<a id="track-2"></a>

## Track 2: Serious KiCad Maker CLI (Zero AI Required)

**Requirements**: Python `3.10+` (**stdlib only**, zero `pip install`). Local **KiCad 8 / 9 / 10** (`kicad-cli` + headless `pcbnew`) is required for live ERC/DRC, copper zone refill, and fabrication exports.

```bash
git clone https://github.com/Asher0830/kicad-hybrid-designer-skill.git
cd kicad-hybrid-designer-skill
```

### A. Audit Your Existing `.kicad_pcb` (Read-Only, Zero Risk)

Run DRC, connectivity, `SI-001`..`SI-008`, `PI-001`, and assembly checks on a scratch copy—your source board is never modified:

```bash
python ./scripts/run_pipeline.py --audit-only ./my_board.kicad_pcb \
  --out-dir ./my_board_review \
  --bom ./bom.csv \
  --cpl ./cpl.csv \
  --rail-currents ./rails.json
```

Key outputs under `./my_board_review/reports/`: `actionable_fixes.txt` (`<= 30` lines prioritized summary), `review_bundle.json` (inferred settings & skipped checks), `si_emc_audit.json`, and `cpl_orientation_check.svg`. Add `--check-lcsc-online` (24h TTL cache) or `--strict-cpl` as needed.

### B. Autoroute Your Placed `.kicad_pcb` (`--route-only`, `v0.7.3`)

Route an already-placed board into a separate output directory without overwriting the source file:

```bash
# Basic placed-board routing (A*/PathFinder + 45° chamfer polish + ZONE_FILLER + DRC/SI gate)
python ./scripts/run_pipeline.py --route-only ./placed.kicad_pcb \
  --out ./routed_build \
  --skip-preview

# With Contract v2 rules (netclasses, DDR3L length_groups, rail currents, waivers) & 6L+ VIPPO
python ./scripts/run_pipeline.py --route-only ./placed.kicad_pcb \
  --contract ./design.json \
  --out ./routed_build \
  --enable-vip
```

### C. Keep KiCad Schematic as SSOT (`Scenario B: --preserve-sch`)

Already drew your `.kicad_sch` in KiCad? Import the netlist into Contract v2 and enforce SHA-256 read-only schematic protection so your `.kicad_sch` is never altered:

```bash
python ./scripts/import_schematic.py \
  --sch ./demo/scenario_b_sample/sample_ldo_board.kicad_sch \
  --out ./_scenario_b_build/design.json \
  --mode jlcpcb-2l --width-mm 50 --height-mm 35 --layers 2

python ./scripts/run_pipeline.py \
  --spec ./_scenario_b_build/design.json \
  --out-dir ./_scenario_b_build/out \
  --export-dir ./_scenario_b_build/fab \
  --preserve-sch

# Pull KiCad GUI placement/outline/keepout edits back into design.json
python ./scripts/sync_eco.py --direction reverse --spec ./_scenario_b_build/design.json --pcb ./_scenario_b_build/out/sample_ldo_board.kicad_pcb
```

*(Supports live `kicad-cli sch export netlist --format kicadsexpr` or offline CI via `--net ./path/to/board.net`.)*

### D. Spec-First Closed-Loop Build (`Scenario A: design.json` → Fab Pack)

```bash
# 1. 10-second offline quickstart (no KiCad required)
python ./scripts/run_pipeline.py \
  --spec ./tests/fixtures/quickstart_usb_spi.json \
  --out-dir ./_usb_spi_build \
  --skip-kicad-cli --no-kicad-lib

# 2. < 1 s preflight sentinel (VAL-ROUTE-001, VAL-ROUTE-002 4L density, VAL-POUR-002, VAL-MECH-002)
python ./scripts/run_pipeline.py --spec ./demo/demo2_stm32_data_logger/design.json --validate-only

# 3. Full closed-loop demos (with live KiCad 8/9/10)
python ./scripts/run_pipeline.py --spec ./demo/demo1_diy_pwm_driver/design.json --out-dir ./_demo1 --export-dir ./_demo1/fab
python ./scripts/run_pipeline.py --spec ./demo/demo2_stm32_data_logger/design.json --out-dir ./_demo2 --export-dir ./_demo2/fab
python ./scripts/run_pipeline.py \
  --spec ./demo/demo3_artix7_fpga_carrier/design.json \
  --symbols-dir ./demo/demo3_artix7_fpga_carrier/symbols \
  --symbols-dir <KICAD_SYMBOLS_DIR> \
  --out-dir ./_demo3 --export-dir ./_demo3/fab

# 4. Demo 4 (6L Artix-7/Spartan-7 + DDR3L byte-lane tuning benchmark)
python ./demo/run_acceptance.py demo4
```

- **Fast Iteration**: Pass `--skip-preview` while iterating and omit it on the final sign-off pass (`--export-review-bundle`). SHA-256 placement caching (`.cache/placement_<sha>.json`) and **targeted incremental rerouting** preserve unaffected routed nets on ECO updates; pass `--no-cache` for a clean cold rebuild.

---

<a id="architecture"></a>

## Closed-Loop Architecture & 4 Automated Iron Laws

```mermaid
flowchart LR
    T1["Track 1: 1-Sentence AI Prompt"] --> P
    T2["Track 2: design.json / .kicad_sch / .kicad_pcb"] --> P
    P["1. Preflight<br/>deep_validate · VAL-ROUTE-002 · 11 Blocks"] --> R["2. Rules & Stackup<br/>calc_impedance · 12 NetClasses → .kicad_pro/.dru"]
    R --> S["3. Scaffold & Place<br/>FD/SA/GA · SHA-256 Cache · Bidirectional ECO"]
    S --> RT["4. Hybrid Routing<br/>6L VIPPO → A*/PathFinder → DDR3L → auto_island → ZONE_FILLER"]
    RT --> G["5. 4 Iron Laws Gate<br/>ERC · 100% Routed · DRC · SI-001..008 · PI-001 · BOM/CPL"]
    G -->|All Passed| O["JLCPCB / DIY Fab Pack + Gerber Check + PNG/SVG Previews"]
    G -->|Failed| F["actionable_fixes.txt (<= 30 lines)"]
    F -->|Incremental Reroute (affected blocks only)| RT
```

A build reaches `"status": "passed"` (`"all_passed": true`) **only when all 4 Iron Laws pass simultaneously** under live `kicad-cli`:

1. **`erc_zero_errors`**: `kicad-cli sch erc` reports `0` errors (explicitly skipped in PCB-only modes).
2. **`routed_100_percent`**: `DRC unconnected == 0`, AST `incomplete_nets == 0`, and `same_layer_shorts == 0`.
3. **`drc_zero_errors`**: `kicad-cli pcb drc` reports `0` errors against the generated `.kicad_dru` (plus `0` DIY single-sided `B.Cu` violations).
4. **`si_emc_zero_unwaived`**: `0` unwaived errors across `SI-001`..`SI-008` and `PI-001` (every waiver in `verification.waivers` requires an engineering `reason`).

### Static SI / EMC / PI / Manufacturing Rules

| Rule ID | Check | What It Catches (`v0.7.3`) |
| :--- | :--- | :--- |
| `SI-001` | Acute / 90° Bend | Trace corners sharper than ~`120°` (`<= 90°`) that degrade RF / high-speed impedance |
| `SI-002` | Diff-Pair Skew & Via | Unmatched `+`/`-` pairs (bridges 2-pin AC-coupling caps, `0 Ω` jumpers, **and 4-pin common-mode chokes** `L*`/`T*`/`FL*`/`CMC*`; inherits strictest named limit such as USB `1.0 mm`) |
| `SI-003` | Return-Path Via | `RF_50` / `HS_CLK` / `DIFF_PAIR` layer transitions missing a nearby GND return via |
| `SI-004` | Decoupling Proximity | Decoupling capacitors routed too far from target IC power pins (`> 12 mm` warning) |
| `SI-005` | Keepout Intrusion | Copper segments, vias, or footprints intruding into `RF_ANT` / mechanical keepout polygons |
| `SI-006` | Reference Plane Check | High-speed signals over broken/mismatched reference planes (incl. 6-layer `JLC06161H-3313`) |
| `SI-007` | Split-Plane Crossing | Traces crossing reference-plane splits; **`v0.7.3` exempts pad-launch gaps inside a net's own `thru_hole` pad antipad** while flagging foreign PTH cutouts & true splits |
| `SI-008` | Return Stitching Vias | Audits ground return stitching near high-speed transitions on multi-layer boards |
| `PI-001` | Power Integrity | Trace/pour necks, under-capacity vias & DC current density; **`v0.7.3` `branch_load_heuristic`** downgrades leaf micro-loads (pull-ups `>= 1 kΩ`, LEDs, single-pin monitors) to `info` while keeping trunk warnings conservative (outer power courtyard neckdown down to `0.20 mm`) |
| `BOM-001` / `BOM-002` | LCSC BOM Audit | Offline format/missing/conflict checks (`BOM-001`) + opt-in `--check-lcsc-online` 24h cache (`BOM-002`) |
| `CPL-001` | CPL Rotation Check | Checks rotations against [`resources/jlcpcb_rot_table.json`](./resources/jlcpcb_rot_table.json) SSOT (`--strict-cpl` + `fab/cpl_orientation_check.svg`) |

---

<a id="benchmarks"></a>

## Real Hardware Previews & Verified Benchmarks (`v0.7.3`)

Real KiCad renders (`reports/preview_pcb_*.png`) produced automatically from [`demo/`](./demo/) after passing all **4 Automated Iron Laws**—zero mockups:

| Demo | Top (`F.Cu`) | Bottom (`B.Cu`) | Key Specs |
| :--- | :---: | :---: | :--- |
| **Demo 1**<br>Single-Sided DIY PWM Driver | *— (1L `B.Cu` only)* | ![Demo 1 DIY Bottom](./docs/images/demo1_diy_bottom.png) | 1L `diy-water-wash` (`80 × 60 mm`, `21` parts), `0` vias, 45° chamfered bus ([spec](./demo/demo1_diy_pwm_driver/design.json)) |
| **Demo 2**<br>4-Layer STM32 Data Logger | ![Demo 2 4L Logger Top](./docs/images/demo2_4l_logger_top.png) | ![Demo 2 4L Logger Bottom](./docs/images/demo2_4l_logger_bottom.png) | 4L `jlc-4l-3313` (`95 × 70 mm`, `63` parts), STM32F405 LQFP-64 + USB-C + CAN + RS-485 ([spec](./demo/demo2_stm32_data_logger/design.json)) |
| **Demo 3**<br>6-Layer Artix-7 FPGA Carrier | ![Demo 3 6L FPGA Top](./docs/images/demo3_6l_fpga_top.png) | ![Demo 3 6L FPGA Bottom](./docs/images/demo3_6l_fpga_bottom.png) | 6L `jlc-6l-3313` (`90 × 70 mm`, `102` parts), XC7A35T-FTG256 (`0` handwritten routes, VIP + `auto_island`, [spec](./demo/demo3_artix7_fpga_carrier/design.json)) |

<details>
<summary>Archived v0.4.1 Reference Previews (tests/fixtures/)</summary>

| 4-Layer High-Speed Top (`F.Cu`) | 4-Layer High-Speed Bottom (`B.Cu`) | Single-Sided DIY Etch (`B.Cu`) |
| :---: | :---: | :---: |
| ![4-Layer High-Speed Top](./docs/images/4l_highspeed_top.png) | ![4-Layer High-Speed Bottom](./docs/images/4l_highspeed_bottom.png) | ![Single-Sided DIY Bottom](./docs/images/diy_esp32_bottom.png) |
| ESP32-S3 + W5500 `0.50 mm` LQFP-48 + USB-C + 100M Ethernet ([spec](./tests/fixtures/reference_4l_highspeed_eth.json)) | Coupled `USB_D` diff pair + GND pour & return stitching vias | Zero vias, `0` `F.Cu` copper, 45° chamfered bus ([spec](./tests/fixtures/reference_esp32_closed_loop.json)) |

</details>

### Flagship Suite Results (Live KiCad 10, `--no-cache`, Zero Java/MCP)

| Demo | Stackup / Dimensions | Parts / Nets | Cold Run | 4 Iron Laws (`ERC/Unconn/DRC/SI`) | Highlights |
| :--- | :--- | :---: | ---: | :---: | :--- |
| [**Demo 1**](./demo/demo1_diy_pwm_driver/design.json) | 1L `diy-water-wash` (`80 × 60 mm`) | `21 / 14` | `7.2–8.6 s` | **`0/0/0/(0, 0)`** | `PI-001 = 0`, 1:1 mirrored DIY etch pack + `review_bundle.json` |
| [**Demo 2**](./demo/demo2_stm32_data_logger/design.json) | 4L `jlc-4l-3313` (`95 × 70 mm`) | `63 / 45` | `48.3 s` | **`0/0/0/(0, 0)`** | `4` diff pairs (`skew = 0`), `PI-001 = 0`, `SI-007 = 0`, `--audit-only` passed |
| [**Demo 3**](./demo/demo3_artix7_fpga_carrier/design.json) | 6L `jlc-6l-3313` (`90 × 70 mm`) | `102 / 51` | **`50.7 s`** | **`0/0/0/(0, 2*)`** | **`0` handwritten routes**, **`-64.3%`** vs `v0.7.1` (`142.2 s`), **`PI-001 = 2`** (down from `15` in `v0.7.0`), native VIP + `auto_island` |
| [**Demo 4**](./demo/demo4_fpga_ddr3l_carrier/design.json) | 6L VIPPO (`100 × 75 mm`) | `39 / 54` | **`32.5 s`** | **`0/0/0/(0, 0)`** | XC7S25 + DDR3L `MT41K256M16LY`, **`DDR3L_BYTE0` `11/11` matched to `0.0846 mm` skew** (`<= 0.25 mm`), `SI-007 = 0`, `PI-001 = 0`, BOM/CPL/Gerber passed |
| [**Demo 5**](./demo/demo5_fpga_sfp_frontier/design.json) | Frontier fixture (`120 × 85 mm`) | 484-ball + SFP+ | *preflight* | *clean exit `1`* | Honest preflight gate reports unsupported `> 256`-ball BGA & fly-by DDR3/VTT in `reports/frontier_preflight.json` |

> *Notes: Measurements from `docs/acceptance.md` (`v0.7.2` same-host Windows / Python 3.14.6 / KiCad 10.0.8 paired with `v0.7.1` commit `083175b`, and `v0.7.1` Ubuntu 24.04 / KiCad 10.0.9 for Demo 1). Demo 3 paired `compare_acceptance.py` measured `86.9 s` (`-38.9%`); latest solo cold run measured `50.684 s` with previews overlapped with export. Remaining Demo 3 `PI-001` items (`2*`) are two congested `+5V` `F.Cu<->B.Cu` single-barrel transitions. In `v0.7.3`, **Exam B** (4L `65 × 45 mm` STM32H7, 98 parts) immediately emitted `VAL-ROUTE-002` and dropped `SI-007` `split_plane_crossings` from **`3 → 0`**.*

<details>
<summary>Additional Benchmarks & Full Demo / Fixture Catalog</summary>

#### 4-Layer High-Speed Embedded Reference ([`tests/fixtures/reference_4l_highspeed_eth.json`](./tests/fixtures/reference_4l_highspeed_eth.json), Pure A\*)
- `43` components (`0.50 mm` QFN/LQFP, `3` diff pairs), `92.2 s` cold run (`v0.7.2`, `--no-cache`): `ERC=0`, `Unconn(DRC=0, AST=0)`, `DRC=0`, `SI=(0, 2 [SI-003])`, `SI-007=0`, `PI-001=0`, `--audit-only` passed.

#### Single-Sided DIY 3-Way Placement Comparison ([`demo/run_comparison.py`](./demo/run_comparison.py))
`python ./demo/run_comparison.py --seeds 10` on [`reference_esp32_diy.json`](./tests/fixtures/reference_esp32_diy.json) (`27` parts, `10` locked, `120 × 85 mm`, live KiCad 10 DRC):

| Method | HPWL (mm) | Crossings | Overlaps | Jumpers | DRC Unconn | DRC Errors | Time (s) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Random Placement (median of 10 seeds) | 1258.8 | 33 | 0 | 21 | 21 | 12 | 0.10 |
| Manual Baseline | 692.6 | 2 | 0 | 10 | 10 | 0 | 0.00 |
| `optimize_placement.py --mode zero-jumper --seed 42` | 686.5 | 1 | 0 | 11 | 11 | 0 | 1.02 |

#### Synthetic 2-Pin SMD Placement Scaling (`optimize_placement.py --mode balanced`)

| Components | Time (s) | Wirelength Δ | Crossings (Init → Opt) | Overlaps (Init → Opt) |
| :---: | :---: | :---: | :---: | :---: |
| 50 | 2.44 | -78.9% | 264 → 5 | 17 → 0 |
| 100 | 5.63 | -84.6% | 1014 → 13 | 27 → 0 |
| 200 | 13.77 | -87.9% | 3689 → 43 | 59 → 0 |

#### Complete Demo & Regression Fixture Catalog
- [`demo/demo1_diy_pwm_driver/design.json`](./demo/demo1_diy_pwm_driver/design.json) — 1L DIY PWM fan/LED driver
- [`demo/demo2_stm32_data_logger/design.json`](./demo/demo2_stm32_data_logger/design.json) — 4L STM32F405 + USB-C + CAN + RS-485
- [`demo/demo3_artix7_fpga_carrier/design.json`](./demo/demo3_artix7_fpga_carrier/design.json) — 6L XC7A35T-FTG256 (`0` handwritten routes, optional `--sch-multipage`)
- [`demo/demo4_fpga_ddr3l_carrier/design.json`](./demo/demo4_fpga_ddr3l_carrier/design.json) — 6L VIPPO XC7S25 + DDR3L byte-lane tuning
- [`demo/demo5_fpga_sfp_frontier/design.json`](./demo/demo5_fpga_sfp_frontier/design.json) — Frontier preflight fixture (`484`-ball + SFP+ + fly-by DDR3)
- [`demo/scenario_b_sample/sample_ldo_board.kicad_sch`](./demo/scenario_b_sample/sample_ldo_board.kicad_sch) — Scenario B read-only schematic import sample
- [`tests/fixtures/quickstart_usb_spi.json`](./tests/fixtures/quickstart_usb_spi.json) — Portable 2L offline quickstart
- [`tests/fixtures/reference_4l_highspeed_eth.json`](./tests/fixtures/reference_4l_highspeed_eth.json) — 4L ESP32-S3 + W5500 + USB-C + Ethernet
- [`tests/fixtures/reference_2l_blocks_demo.json`](./tests/fixtures/reference_2l_blocks_demo.json) — 2L modular `includes` fixture
- [`tests/fixtures/reference_esp32_closed_loop.json`](./tests/fixtures/reference_esp32_closed_loop.json) — 1L DIY closed-loop fixture

</details>

---

## Board Tiers, 11 Reusable Blocks & 14 CLI Scripts

### Supported Board Tiers (`--mode`)

| `--mode` | Target Stackup | Key Guardrails & Outputs |
| :--- | :--- | :--- |
| `diy-water-wash` | 1-Layer `B.Cu` + top wire bridges | Enforces `0` `F.Cu` tracks/pads & `0` vias; emits 1:1 mirrored `etch_mirror_B_Cu.pdf`, drill map PDF, `diy_jumper_list.md/.csv` |
| `jlcpcb-2l` | 2-Layer (`F.Cu` / `B.Cu`) | Generates `calc_impedance.py` DRU + `gerbers_and_drill.zip`, `jlcpcb_bom.csv`, `jlcpcb_cpl.csv`, STEP 3D model |
| `jlcpcb-4l-highspeed` | 4-Layer (`jlc-4l-3313` / `2116`) | Built-in A\* for fine-pitch QFN/LQFP + diff pairs; 50 Ω / 90 Ω / 100 Ω impedance; `VAL-ROUTE-002` density warning & opt-in `allow_in2_short_routing` |
| `jlcpcb-6l-highspeed` | 6-Layer (`jlc-6l-3313` / `2116` / `7628`) | Multi-plane reference checks (`SI-006`..`SI-008`), 6L VIPPO (`0.35 mm` pad / `0.15 mm` drill), `auto_island` split pours |
| `power-motor-emc` | 2- or 4-Layer (Star Ground) | `1.5–1.85 mm` high-current trunk enforcement & `1.0 mm` switching-node clearance |

### 11 Validated Reusable Subcircuit Blocks ([`resources/blocks/`](./resources/blocks/))

- **Power**: `buck_1v0_tlv62569` · `buck_1v8_tlv62569` · `buck_3v3_2a` · `ldo_1v8_1v0` · `ldo_3v3_ams1117`
- **USB / Comms / MCU**: `usb_c_5v_cc` · `usb_c_power_esd` · `can_rs485_transceiver` · `esp32_min_sys` · `i2c_pullups`
- **DIY Bring-Up**: `diy_5v_check_header`

### 14 Standalone CLI Scripts ([`scripts/`](./scripts/))

Every script runs standalone in Pure Python stdlib (`python ./scripts/<script>.py --help`):

| Script | Role | Key Capabilities |
| :--- | :--- | :--- |
| `run_pipeline.py` | End-to-End Orchestrator | `--validate-only`, `--audit-only`, `--route-only`, `--preserve-sch`, `--sch-multipage`, `--export-review-bundle`, `--check-lcsc-online`, `--strict-cpl`, `--no-power-widening`, SHA-256 cache & incremental ECO |
| `import_schematic.py` | Scenario B Importer | Parses `.kicad_sch` (live `kicad-cli` or `--net`) into Contract v2 (`source_of_truth: "schematic"`) |
| `import_pkg_pinout.py` | FPGA Pinout Importer | Converts AMD/Xilinx `*pkg.txt` into bank-split multi-unit `.kicad_sym` + `--emit-contract-stub` |
| `scaffold_kicad.py` | Validator & Generator | `--validate --deep` (`VAL-ROUTE-001/002`, `VAL-POUR-002`, `VAL-MECH-002`), `--search-lib`, single/multi-page `.kicad_sch` & `.kicad_pcb` |
| `calc_impedance.py` | Impedance & Rule Emitter | Microstrip / CBCPWG (`jlc-2l`, `jlc-4l-*`, `jlc-6l-*`, custom JSON), 12-class SSOT, layer-aware IPC-2221 widths, `0.20 mm` courtyard power neckdown, emits `.kicad_dru` & `.kicad_pro` |
| `optimize_placement.py` | Placement Optimizer | FD + SA/GA with early stopping, keepout avoidance, breathing gap & 0-overlap legalization |
| `route_astar.py` | Built-In Multi-Layer A\* | ≤ 256-ball (`>= 0.80 mm`) BGA dog-bone + 6L+ VIPPO, courtyard-aware QFN/LQFP escape, 2-pass diff river-routing, layer-aware power widening + parallel vias, `allow_in2_short_routing`, PathFinder R&R |
| `route_corridor.py` | DIY Bus Corridor Router | Ordered parallel bus solver with `free_bridge_refs` THT belly bridging & planar jumper planning |
| `polish_routes.py` | Geometry Polisher | Converts 90°/acute corners to 45° chamfers, merges collinear segments, checks pad clearances |
| `route_freerouting.py` | Optional FreeRouting Wrapper | `.kicad_pcb` ↔ Specctra `.dsn`/`.ses` with locked-copper protection (requires opt-in JAR + Java 25+) |
| `sync_eco.py` | Bidirectional AST ECO | Pure S-expression diff for `forward` (`design.json → .kicad_pcb`) & `reverse` (KiCad GUI → `design.json`) |
| `audit_si_emc.py` | Static SI/EMC/PI Auditor | `SI-001`..`SI-008` (incl. 4-pin CMC & AC-coupling `SI-002`, own-PTH `SI-007`) + `PI-001` branch heuristic, JSON/MD reports & `--waive` |
| `validate_gerbers.py` | Gerber/Excellon Verifier | 6-point RS-274X + Excellon `.drl` check (`%AM`, `G36`/`G37`, `G85` slots, dir/`.zip`, `--json`) |
| `kicad_gate.py` | Live KiCad Gate & Export | Parallel `kicad-cli` ERC, DRC, STEP, SVG/PDF, BOM/CPL (`BOM-001/002`, `CPL-001` + orientation SVG), drill map & DIY guardrails |

*(Internal modules under `scripts/_pipeline/` & `scripts/_routing/`: `bom_audit.py`, `cpl_orientation.py`, `return_path.py`, `power_integrity.py`, `route_only.py`, `auto_island.py`, and experimental `ddr_tuning.py`.)*

<details>
<summary>Selected Power-User CLI Snippets</summary>

```bash
# 1. Built-in A* router & 45° chamfer polish
python ./scripts/route_astar.py --pcb ./board.kicad_pcb --pro ./board.kicad_pro --out-pcb ./board.routed.kicad_pcb
python ./scripts/polish_routes.py --pcb ./board.routed.kicad_pcb --out-pcb ./board.polished.kicad_pcb

# 2. Deep contract validation & local KiCad library search
python ./scripts/scaffold_kicad.py --contract ./design.json --validate --deep
python ./scripts/scaffold_kicad.py --search-lib "ESP32"

# 3. 50 Ω / 90 Ω impedance calculation & custom .kicad_dru generation
python ./scripts/calc_impedance.py --stackup jlc-4l-3313 --mode microstrip --z0 50 --zdiff 90 --current-a 3.0 --emit-dru ./board.kicad_dru

# 4. Constraint-aware placement with locked edge connectors
python ./scripts/optimize_placement.py --pcb ./board.kicad_pcb --mode zero-jumper --lock J_PWR,J_USB --seed 42 --out-pcb ./board.placed.kicad_pcb

# 5. Standalone SI/EMC/PI audit, Gerber verifier & live KiCad fab export
python ./scripts/audit_si_emc.py --pcb ./board.kicad_pcb --pro ./board.kicad_pro --waive ./waivers.json --out-json ./si_report.json
python ./scripts/validate_gerbers.py ./fab_out/gerbers_and_drill.zip --expected-layers 4 --expected-size 95x70 --json
python ./scripts/kicad_gate.py --sch ./board.kicad_sch --pcb ./board.kicad_pcb --mode jlcpcb-4l-highspeed --fab-pack ./fab_out

# 6. Convert AMD/Xilinx *pkg.txt pinout table into a bank-split multi-unit .kicad_sym
python ./scripts/import_pkg_pinout.py --pkg ./demo/demo3_artix7_fpga_carrier/xc7a35tftg256pkg.txt --out ./FPGA_Artix7.kicad_sym --symbol-name XC7A35T-FTG256 --footprint Package_BGA:Xilinx_FTG256
```

</details>

---

## Honest Boundaries, Guardrails & Optional Add-Ons

- **Out of Scope**: SPICE circuit simulation, full-wave 3D EM solving (`> 6 GHz`), ultra-large / ultra-fine-pitch BGAs (`> 256`-ball or `< 0.80 mm` pitch), HDI microvias, DDR4, fly-by/VTT, and PCIe byte-lane tuning (native BGA fan-out supports ≤ 256-ball `>= 0.80 mm` pitch with 6L+ VIPPO; experimental `ddr_tuning.py` supports **only a single DDR3 `FBGA-96` `0.8 mm` pitch + `<= 256`-ball host**; larger designs are audit-only), panelization / rigid-flex 3D bend envelopes (use KiKit / KiBot), and arbitrary from-scratch multi-unit `.kicad_sym` generation outside `import_pkg_pinout.py` (use Scenario B `--preserve-sch` for other multi-unit schematics).
- **Generic Fallback Symbol ERC Boundary**: Without local KiCad `.kicad_sym` libraries (`--no-kicad-lib` or headless CI), fallback box pins default to `passive`, so ERC cannot catch undriven power pins or output-to-output conflicts on fallback parts.
- **JLCPCB SMT Orientation Preview**: Always inspect `fab/cpl_orientation_check.svg` and verify component rotations in JLCPCB's 3D assembly preview before ordering (`jlcpcb_rot_offset` overrides supported; SSOT: [`resources/jlcpcb_rot_table.json`](./resources/jlcpcb_rot_table.json)).
- **Optional External FreeRouting Add-On**: Built-in A\* handles 2–6 layer boards natively with zero Java dependencies. Only when `run_pipeline.py` emits `freerouting_advisory` (`>= 80` low-speed nets or `>= 5` residual unrouted low-speed nets) may you opt into `--routing-strategy hybrid` with **Java 25+** and a standalone `freerouting-executable.jar` (`>= 2.1`, not bundled due to GPLv3 vs MIT license).

---

## Testing & CI

```bash
python -m unittest discover -s tests -p "test_*.py" -v
```

- **`463` automated unit & integration tests** (`462` passed, `1` skipped without `FREEROUTING_JAR`, `0` failed, `0` errors) verified on `v0.7.3` with **`AST <= 120` lines/function** across all `scripts/**/*.py`.
- **Cross-Platform CI Matrix**: Ubuntu, macOS, and Windows (`Python 3.10`, `3.11`, `3.13`), **Bandit** & **CodeQL** security scans, plus live **KiCad `8.0`, `9.0`, and `10.0`** end-to-end verification.

## License & Acknowledgements

- **Code (`scripts/`, `tests/`, `demo/`)**: [MIT License](./LICENSE)
- **Templates & Reference Rules (`resources/*.kicad_dru`, [`references/`](./references/))**: [CC-BY-SA-4.0](https://creativecommons.org/licenses/by-sa/4.0/)
- Built with assistance from **Antigravity / Gemini**, inspired by the open-source hardware workflows of **KiCad**, **FreeRouting**, and **JLCPCB**.
