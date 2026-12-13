# kicad-hybrid-designer

[![CI](https://img.shields.io/github/actions/workflow/status/Asher0830/kicad-hybrid-designer-skill/ci.yml?branch=main&label=CI)](./.github/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B%20(stdlib%20only)-3776AB.svg)](https://www.python.org/)
[![KiCad 8 | 9 | 10](https://img.shields.io/badge/KiCad-8%20%7C%209%20%7C%2010-314CB0.svg)](https://www.kicad.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Release](https://img.shields.io/badge/version-v0.4.3-green.svg)](./CHANGELOG.md)

[繁體中文版 README](./README.zh-TW.md) · [Roadmap](./ROADMAP.md) · [Changelog](./CHANGELOG.md) · [Acceptance](./docs/acceptance.md) · [Agent Skill (`SKILL.md`)](./SKILL.md) · [Design Rules (`references/`)](./references/)

> This is my first public GitHub release—built just for fun while learning! If you spot any bugs or have suggestions, feel free to open an Issue (please go easy on me 🙏).

A **zero-dependency Pure Python (3.10+ stdlib only) closed-loop PCB engineering engine and Agent Skill for KiCad 8 / 9 / 10** that turns declarative hardware specs or existing schematics into verified, fabrication-ready boards.

## Project Features

1. **Single-Source Contract & Dual-Entry ECO**: Start from a declarative `design.json` (Contract v2) composed with reusable subcircuit blocks (**Scenario A**) or import an existing `.kicad_sch` and enforce SHA-256 read-only schematic protection (`run_pipeline.py --preserve-sch`, **Scenario B**). Re-runs sync edits bidirectionally with KiCad GUI via pure-AST ECO without wiping unlocked layout or surviving copper.
2. **Physics-Based Stackup, Impedance & Constraint-Aware Placement**: Computes microstrip/CBCPWG impedance and IPC-2152 trace widths to emit tailored `.kicad_dru` and `.kicad_pro` rules, paired with a deterministic placement optimizer featuring locked connectors/mounting holes, RF keepout avoidance, IC decoupling proximity, breathing gap control, and 0-overlap legalization.
3. **Multi-Strategy Native Routing & Geometry Polish**: Combines a built-in Pure-Python A\* router for 2–6 layer boards (fine-pitch QFN/LQFP fanout and impedance-matched coupled differential pairs with return stitching vias and length matching), an ordered bus-corridor router with THT belly-bridging for single-sided DIY boards, automatic 45° chamfer polishing, and an optional FreeRouting handoff for very high-net-count legacy designs.
4. **4 Automated Iron Laws & Static SI/EMC Guardrails**: Enforces live `kicad-cli` `ERC = 0`, `100%` physical copper connectivity (`DRC unconnected = 0` + AST `incomplete_nets = 0`), `DRC = 0`, and `SI-001`..`SI-006` static SI/EMC checks (with headless `pcbnew` copper zone refill) before releasing outputs, generating coordinate-bearing `repair_suggestions` whenever a gate fails.
5. **From Single-Sided DIY Etching to 6-Layer JLCPCB SMT (+ Visual Previews)**: One unified pipeline covering 1-layer DIY water-wash packs (`etch_mirror_B_Cu.pdf`, drill map, jumper list) through 2/4/6-layer JLCPCB SMT & power/motor EMC packs (`gerbers_and_drill.zip`, LCSC BOM, Y-compensated CPL, 3D STEP), plus automatic top/bottom PNG and schematic SVG previews.

> Passing these scripts does not mean a board is bug-free or ready for mass production—see [docs/acceptance.md](./docs/acceptance.md) for verified criteria, benchmark boundaries, and failure cases.

---

## Visual Output Previews

Real boards rendered automatically (`reports/preview_pcb_*.png`) from the runnable specs in [`demo/`](./demo/) and regression suites after passing all **4 Automated Iron Laws**:

| Demo | Top (`F.Cu`) | Bottom (`B.Cu`) | Specs |
| :--- | :---: | :---: | :--- |
| **Demo 1**<br>Single-Sided DIY PWM Driver | *— (1-Layer `B.Cu` only)* | ![Demo 1 DIY Bottom](./docs/images/demo1_diy_bottom.png) | 1-Layer `diy-water-wash` (`80 × 60 mm`, `21` parts), zero vias, 45° chamfered bus ([spec](./demo/demo1_diy_pwm_driver/design.json)) |
| **Demo 2**<br>4-Layer STM32 Data Logger | ![Demo 2 4L Logger Top](./docs/images/demo2_4l_logger_top.png) | ![Demo 2 4L Logger Bottom](./docs/images/demo2_4l_logger_bottom.png) | 4-Layer `jlc-4l-3313` (`95 × 70 mm`, `63` parts), STM32F405 LQFP-64 + USB-C + CAN + RS-485 ([spec](./demo/demo2_stm32_data_logger/design.json)) |
| **Demo 3**<br>6-Layer Artix-7 FPGA Carrier | ![Demo 3 6L FPGA Top](./docs/images/demo3_6l_fpga_top.png) | ![Demo 3 6L FPGA Bottom](./docs/images/demo3_6l_fpga_bottom.png) | 6-Layer `jlc-6l-3313` (`90 × 70 mm`, `102` parts), XC7A35T-FTG256 BGA + multi-rail pours ([spec](./demo/demo3_artix7_fpga_carrier/design.json)) |

<details>
<summary>Previous Visual Previews (v0.4.1 Reference Suite in tests/fixtures/)</summary>

| 4-Layer High-Speed Top (`F.Cu`) | 4-Layer High-Speed Bottom (`B.Cu`) | Single-Sided DIY Etch (`B.Cu`) |
| :---: | :---: | :---: |
| ![4-Layer High-Speed Top](./docs/images/4l_highspeed_top.png) | ![4-Layer High-Speed Bottom](./docs/images/4l_highspeed_bottom.png) | ![Single-Sided DIY Bottom](./docs/images/diy_esp32_bottom.png) |
| ESP32-S3 + W5500 `0.50 mm` LQFP-48 + USB-C + 100M Ethernet ([spec](./tests/fixtures/reference_4l_highspeed_eth.json)) | Alt-layer coupled `USB_D` diff pair + GND pour & return stitching vias | Zero vias, `0` `F.Cu` copper, 45° chamfered bus ([spec](./tests/fixtures/reference_esp32_closed_loop.json)) |

</details>

---

## Closed-Loop Architecture

```mermaid
flowchart LR
    A["design.json (Contract v2) or .kicad_sch"] --> B["Pre-Flight Check & Impedance/DRU/PRO"]
    B --> C["Scaffold or Incremental ECO (sync_eco.py)"]
    C --> D["Placement Optimizer (0-Overlap + Breathing Gap)"]
    D --> E["Native Router + 45-Deg Chamfer + Zone Refill"]
    E --> F["4 Iron Laws Gate (ERC / AST+DRC / SI-EMC)"]
    F -->|All 4 Passed| G["JLCPCB or DIY Fab Pack + PNG/SVG Previews"]
    F -->|Failed| R["pipeline_report.json (repair_suggestions)"]
    R -->|Coordinate-Guided Patch| A
```

---

## Installation & Quick Start

**Requirements**: Python `3.10+` (stdlib only, no `pip install`). Local **KiCad 8 / 9 / 10** (`kicad-cli` + headless `pcbnew`) is required for live ERC/DRC, copper zone refill, and fabrication exports.

### As an Agent Skill (Recommended)

Clone into your agent's skills directory so it automatically discovers `SKILL.md` (with built-in **No-Guess Pin Rule**, **Spec Review Gate**, and visual preview inspection):

```bash
# Claude Code (user-level)
git clone https://github.com/Asher0830/kicad-hybrid-designer-skill.git ~/.claude/skills/kicad-hybrid-designer

# Antigravity / Gemini (user-level)
git clone https://github.com/Asher0830/kicad-hybrid-designer-skill.git ~/.gemini/config/skills/kicad-hybrid-designer

# Project-level (generic)
git clone https://github.com/Asher0830/kicad-hybrid-designer-skill.git .agents/skills/kicad-hybrid-designer
```

### As Standalone CLI Scripts

```bash
git clone https://github.com/Asher0830/kicad-hybrid-designer-skill.git
cd kicad-hybrid-designer-skill
```

#### Demo Catalog ([`demo/`](./demo/) & Regression Fixtures in [`tests/fixtures/`](./tests/fixtures/))

| Demo / Fixture File | Workflow / Stackup | Highlights |
| :--- | :--- | :--- |
| [`demo/demo1_diy_pwm_driver/design.json`](./demo/demo1_diy_pwm_driver/design.json) | 1-Layer `diy-water-wash` (`80 × 60 mm`) | `21`-part PWM fan/LED driver with `0` vias, `B.Cu` corridor routing & locked trace |
| [`demo/demo2_stm32_data_logger/design.json`](./demo/demo2_stm32_data_logger/design.json) | 4-Layer `jlcpcb-4l-highspeed` (`95 × 70 mm`) | `63`-part industrial STM32F405 LQFP-64 logger (`45` nets, `3` pours, built-in A\*) |
| [`demo/demo3_artix7_fpga_carrier/design.json`](./demo/demo3_artix7_fpga_carrier/design.json) | 6-Layer `jlcpcb-6l-highspeed` (`90 × 70 mm`) | `102`-part XC7A35T-FTG256 FPGA carrier (`51` nets, `5` pours, `36` declarative routes (`6` locked), bank-split `.kicad_sym` via `import_pkg_pinout.py`) |
| [`demo/scenario_b_sample/sample_ldo_board.kicad_sch`](./demo/scenario_b_sample/sample_ldo_board.kicad_sch) | 2-Layer Existing `.kicad_sch` (`50 × 35 mm`) | End-to-end Scenario B netlist import & `--preserve-sch` read-only build |
| [`tests/fixtures/reference_4l_highspeed_eth.json`](./tests/fixtures/reference_4l_highspeed_eth.json) | 4-Layer `jlcpcb-4l-highspeed` (`85 × 55 mm`) | Archived `v0.4.1` regression fixture: ESP32-S3 + W5500 + USB-C + Ethernet (`43` parts, `3` diff pairs) |
| [`tests/fixtures/reference_2l_blocks_demo.json`](./tests/fixtures/reference_2l_blocks_demo.json) | 2-Layer `jlcpcb-2l` (`60 × 40 mm`) | Archived `v0.4.1` regression fixture: Modular `includes` (`ldo_3v3_ams1117` + `i2c_pullups`) |
| [`tests/fixtures/reference_esp32_closed_loop.json`](./tests/fixtures/reference_esp32_closed_loop.json) | 1-Layer `diy-water-wash` (`100 × 65 mm`) | Archived `v0.4.1` regression fixture: Single-sided `B.Cu` corridor routing + mirrored etch PDF |
| [`tests/fixtures/reference_esp32_diy.json`](./tests/fixtures/reference_esp32_diy.json) + [`run_comparison.py`](./demo/run_comparison.py) | 1-Layer Placement Benchmark (`120 × 85 mm`) | Reproducible 3-way placement comparison (Random vs Manual vs Optimizer) |

> *Demo 3 scope note: BGA inner-ring escape traces (`36` declarative `routes`, `6` `"locked": true`) and multi-rail split power islands (`5` `pours`) are explicitly declared in `design.json`; native `<= 256`-ball BGA fanout and `auto_island` split pours are planned in [`ROADMAP.md`](./ROADMAP.md) (`v0.7.0`).*

#### Scenario A: Spec-First Closed-Loop Builds (`design.json` → Fab Pack)

```bash
# Demo 1: Single-sided DIY PWM fan/LED driver
python ./scripts/run_pipeline.py \
  --spec ./demo/demo1_diy_pwm_driver/design.json \
  --out-dir ./_demo1_build \
  --export-dir ./_demo1_build/fab

# Demo 2: 4-layer industrial STM32F405 data logger (Pure-Python A*)
python ./scripts/run_pipeline.py \
  --spec ./demo/demo2_stm32_data_logger/design.json \
  --out-dir ./_demo2_build \
  --export-dir ./_demo2_build/fab

# Demo 3: 6-layer Artix-7 XC7A35T FPGA carrier (include both custom & system symbol dirs)
python ./scripts/run_pipeline.py \
  --spec ./demo/demo3_artix7_fpga_carrier/design.json \
  --symbols-dir ./demo/demo3_artix7_fpga_carrier/symbols \
  --symbols-dir <KICAD_SYMBOLS_DIR> \
  --out-dir ./_demo3_build \
  --export-dir ./_demo3_build/fab
```

- First run validates (`--validate --deep`), computes DRU/PRO rules, scaffolds native `.kicad_sch` / `.kicad_pcb`, places without overlaps, routes & chamfers, refills zones, enforces all 4 Iron Laws, and exports fab packs + `reports/preview_*.png|.svg` (pass `--skip-preview` to skip image rendering).
- Subsequent edits to `design.json` run Forward ECO automatically on the same `--out-dir`, preserving unlocked placement and valid copper.
- If a check fails, inspect `<out-dir>/reports/pipeline_report.json` (`repair_suggestions` with exact board & local coordinates) before patching.

#### Scenario B: Existing Schematic Import (`--preserve-sch`, Read-Only Schematic Mode)

Already designed your `.kicad_sch` in KiCad? Try the bundled sample schematic directly—`import_schematic.py` extracts the netlist into Contract v2, and `run_pipeline.py --preserve-sch` enforces SHA-256 read-only schematic protection so your `.kicad_sch` is never modified:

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
```

*(Supports live `kicad-cli sch export netlist --format kicadsexpr` or headless CI via `--net ./path/to/board.net`.)*

---

## Supported Board Tiers & Subcircuit Blocks

| `--mode` | Target Stackup | Key Guardrails & Outputs |
| :--- | :--- | :--- |
| `diy-water-wash` | 1-Layer `B.Cu` + top wire bridges | Enforces `0` `F.Cu` tracks/pads & `0` vias; emits 1:1 mirrored `etch_mirror_B_Cu.pdf`, drill map PDF, `diy_jumper_list.md/.csv` |
| `jlcpcb-2l` | 2-Layer (`F.Cu` / `B.Cu`) | Generates `calc_impedance.py` DRU + JLCPCB `gerbers_and_drill.zip`, `jlcpcb_bom.csv`, `jlcpcb_cpl.csv`, STEP 3D model |
| `jlcpcb-4l-highspeed` | 4-Layer (`jlc-4l-3313`: Sig / GND / PWR / Sig) | Built-in A\* routing for fine-pitch QFN/LQFP + diff pairs; controlled 50 Ω / 90 Ω / 100 Ω impedance & `SI-001`..`SI-005` |
| `jlcpcb-6l-highspeed` | 6-Layer (`jlc-6l-3313`) | Multi-plane reference integrity checks (`SI-006` plane-layer verification + via return stitching) |
| `power-motor-emc` | 2- or 4-Layer (Star Ground) | `1.5–1.85 mm` high-current trunk enforcement & `1.0 mm` switching-node clearance (`jlcpcb` generic also supported) |

**Reusable Subcircuit Blocks (`resources/blocks/`, composable via `includes` in `design.json`)**:
- `usb_c_5v_cc.json` — USB-C 16-pin 5V power receptacle with dual `5.1 kΩ` CC1/CC2 pull-down resistors
- `ldo_3v3_ams1117.json` — AMS1117-3.3 LDO regulator with input/output bulk + decoupling caps
- `esp32_min_sys.json` — ESP32-WROOM-32E minimum system with `EN` RC reset delay, decoupling caps, and `RF_ANT_KEEPOUT`
- `i2c_pullups.json` — 3.3 V `4.7 kΩ` SDA/SCL pull-up network
- `diy_5v_check_header.json` — `JP_5V_CHECK` isolation header for single-sided DIY current/rail bring-up

---

## Standalone CLI Toolbox (13 Scripts)

Every script in `scripts/` runs standalone in Pure Python stdlib (`python ./scripts/<script>.py --help`):

| Script | Role | Key Capabilities |
| :--- | :--- | :--- |
| `run_pipeline.py` | End-to-End Closed-Loop Orchestrator | Pre-flight deep check, scaffold/ECO, placement, routing, zone refill, 4 Iron Laws, `--preserve-sch`, fab pack & previews |
| `import_schematic.py` | Scenario B Schematic Importer | Parses `.kicad_sch` (via `kicad-cli` or `--net`) into Contract v2 (`source_of_truth: "schematic"`) |
| `import_pkg_pinout.py` | FPGA Package Pinout Importer | Converts AMD/Xilinx `*pkg.txt` pinout tables into bank-split multi-unit `.kicad_sym` libraries |
| `scaffold_kicad.py` | Contract Validator & KiCad Generator | `--validate --deep` pin-to-pad & beginner checks, `--search-lib` fuzzy KiCad lib lookup, `.kicad_sch`/`.kicad_pcb` synthesis |
| `calc_impedance.py` | Closed-Form Impedance & Rule Emitter | Microstrip / CBCPWG Z0/Zdiff (`jlc-2l`, `jlc-4l-3313`, `jlc-6l-3313`), IPC-2152 trace width, emits `.kicad_dru` & `.kicad_pro` |
| `optimize_placement.py` | Constraint-Aware Placement Engine | Force-directed + simulated annealing / GA with keepout guardrails, breathing gap & 0-overlap legalization |
| `route_astar.py` | **Built-In Multi-Layer & Fine-Pitch A\* Router** | Fine-pitch QFN/LQFP fanout, coupled differential pairs with length matching & return vias, PathFinder rip-up & reroute |
| `route_corridor.py` | Ordered Bus Corridor Router | Multi-rail parallel bus solver with `free_bridge_refs` THT belly bridging & planar jumper planning |
| `polish_routes.py` | Copper Geometry Polisher | Converts orthogonal 90°/acute corners to 45° chamfers, merges collinear segments, checks pad clearance |
| `route_freerouting.py` | Optional Specctra / FreeRouting Wrapper | Converts `.kicad_pcb` ↔ Specctra `.dsn`/`.ses` with locked-copper protection (requires opt-in JAR + Java 25+) |
| `sync_eco.py` | Bidirectional AST ECO Engine | Pure S-expression diff for `forward` (`design.json → .kicad_pcb`) & `reverse` (KiCad GUI → `design.json`) sync |
| `audit_si_emc.py` | Static SI / EMC & Geometry Auditor | Runs `SI-001`..`SI-006` checks with JSON/Markdown reports and documented rule/net `--waive` support |
| `kicad_gate.py` | Live KiCad ERC/DRC & Fab Gate | Executes `kicad-cli` ERC, DRC, STEP, SVG/PDF, BOM/CPL, drill map (`--generate-map`) and enforces DIY guardrails |

### Selected CLI Snippets

<details>
<summary>Routing, Pre-Flight Impedance, Placement, ECO & SI/EMC Audit Commands</summary>

```bash
# 1. Built-in A* router (primary native router for 2–6L & fine-pitch boards)
python ./scripts/route_astar.py --pcb ./board.kicad_pcb --pro ./board.kicad_pro --out-pcb ./board.routed.kicad_pcb

# 2. Polish 90°/acute bends into 45° chamfers
python ./scripts/polish_routes.py --pcb ./board.routed.kicad_pcb --out-pcb ./board.polished.kicad_pcb

# 3. Validate Contract v2 & inspect local KiCad symbols/footprints before scaffolding
python ./scripts/scaffold_kicad.py --contract ./design.json --validate --deep
python ./scripts/scaffold_kicad.py --search-lib "ESP32"

# 4. Calculate 50 Ω / 90 Ω impedance & emit custom .kicad_dru
python ./scripts/calc_impedance.py --stackup jlc-4l-3313 --mode microstrip --z0 50 --zdiff 90 --current-a 3.0 --emit-dru ./board.kicad_dru

# 5. Optimize placement with locked board-edge connectors & sync KiCad GUI edits back
python ./scripts/optimize_placement.py --pcb ./board.kicad_pcb --mode zero-jumper --lock J_PWR,J_USB --seed 42 --out-pcb ./board.placed.kicad_pcb
python ./scripts/sync_eco.py --direction reverse --spec ./design.json --pcb ./board.kicad_pcb

# 6. Standalone SI/EMC audit & live KiCad gate with JLCPCB/DIY fab pack export
python ./scripts/audit_si_emc.py --pcb ./board.kicad_pcb --pro ./board.kicad_pro --waive ./waivers.json --json-out ./si_report.json
python ./scripts/kicad_gate.py --sch ./board.kicad_sch --pcb ./board.kicad_pcb --mode jlcpcb-4l-highspeed --fab-pack ./fab_out

# 7. Convert AMD/Xilinx *pkg.txt pinout table into a bank-split multi-unit .kicad_sym
python ./scripts/import_pkg_pinout.py --pkg ./demo/demo3_artix7_fpga_carrier/xc7a35tftg256pkg.txt --out ./FPGA_Artix7.kicad_sym --symbol-name XC7A35T-FTG256 --footprint Package_BGA:Xilinx_FTG256
```

</details>

### Static SI/EMC Audit Rules (`audit_si_emc.py`)

| Rule ID | Check | What It Catches |
| :--- | :--- | :--- |
| `SI-001` | Acute / 90° Bend | Trace corners sharper than ~`120°` (`<= 90°` corners that degrade RF / high-speed impedance) |
| `SI-002` | Diff-Pair Length / Skew / Via | Unmatched `+`/`-` pair length, via count mismatch, or missing companion pair routing |
| `SI-003` | High-Speed Via Return Path | `RF_50` / `HS_CLK` / `DIFF_PAIR` layer transitions lacking a nearby ground return via |
| `SI-004` | Decoupling Capacitor Proximity | Decoupling caps routed too far from target IC power pins (`> 12 mm` warning) |
| `SI-005` | Keepout Zone Intrusion | Copper segments/vias or components intruding into `RF_ANT` / mechanical keepout polygons |
| `SI-006` | Reference Plane Continuity | High-speed signals routed over broken or mismatched reference planes (including 6-layer `JLC06161H-3313` checks) |

---

## Reference Benchmarks

### 1. 3-Tier Flagship Demo Suite (`v0.4.3`, Native Corridor / Pure A\*)

Measured end-to-end with `run_pipeline.py --skip-preview` on **Windows 11 / Python 3.14 / KiCad 10.0 `kicad-cli`** (zero external Java/FreeRouting or MCP dependencies):

| Demo | Stackup / Dimensions | Parts / Nets | Runtime | Segs / Vias | 4 Iron Laws (`ERC/Unconn/DRC/SI`) & Notes |
| :--- | :--- | :---: | ---: | :---: | :--- |
| [`demo1_diy_pwm_driver`](./demo/demo1_diy_pwm_driver/design.json) | 1L `diy-water-wash` (`80 × 60 mm`) | `21 / 14` | **`14.5 s`** | `109 / 0` | **`0/0/0/0`**, `validate_deep (0, 0)`, `net 0` copper `(0, 0)` |
| [`demo2_stm32_data_logger`](./demo/demo2_stm32_data_logger/design.json) | 4L `jlcpcb-4l-highspeed` (`95 × 70 mm`) | `63 / 45` | **`153.6 s`** | `560 / 140` | **`0/0/0/0`**, `4` diff pairs (`CAN1 0.001 mm`, `CAN2/RS485/USB_D 0.000 mm`), `validate_deep (0, 0)`, `net 0` `(0, 0)` |
| [`demo3_artix7_fpga_carrier`](./demo/demo3_artix7_fpga_carrier/design.json) | 6L `jlcpcb-6l-highspeed` (`90 × 70 mm`) | `102 / 51` | **`630.5 s`** | `1,680 / 414` | **`0/0/0/0`**, `5` diff pairs (`4× TMDS + USB_D`, all `0.000 mm`), `validate_deep (0, 0)`, `net 0` `(0, 0)` |

> *Notes: `Unconn` verifies both `drc_unconnected == 0` and `ast_incomplete == 0`; `validate_deep (0, 0)` denotes zero errors and zero warnings; `net 0` `(0, 0)` confirms zero orphan track segments or vias on net 0. Demo 3 declares `36` `routes` (`6` locked) for inner-ring BGA escape and `5` multi-rail `pours` in `design.json`.*

### 2. 4-Layer High-Speed Embedded Board ([`tests/fixtures/reference_4l_highspeed_eth.json`](./tests/fixtures/reference_4l_highspeed_eth.json), Pure A\*)

Verified on an **ESP32-S3 + W5500 + USB-C + 100M Ethernet** 4-layer design (`43` components, `0.50 mm` fine-pitch QFN/LQFP, `3` impedance-controlled diff pairs) using **built-in Pure-Python A\*** (`--routing-strategy astar`, zero Java, zero MCP) on **Windows 11 / Python 3.14 / KiCad 10.0 `kicad-cli`**:

| Metric | Measured Result (Built-In A\*) | Pass Target |
| :--- | :--- | :--- |
| **Total End-to-End Pipeline Time** | **`61.6 s`** | Automated 4-Iron-Law Gate |
| **Iron Law #1 (`ERC`)** | **`0` errors** | `0` |
| **Iron Law #2 (`Routed`)** | **`0` DRC unconnected / `0` AST incomplete / `0` shorts** | `0 / 0 / 0` |
| **Iron Law #3 (`DRC`)** | **`0` errors** (`high_speed_4layer.kicad_dru`) | `0` |
| **Iron Law #4 (`SI/EMC`)** | **`0` errors, `0` warnings** | `0` unwaived |
| **Diff-Pair Skew & Alt-Layer Routing** | `ETH_RX` `0.258 mm`, `ETH_TX` `0.165 mm`, `USB_D` `0.000 mm` (`B.Cu` + `9` GND stitching vias) | `<= 1.5 mm` / `<= 1.0 mm` |
| **Route Geometry** | `399` segments, `109` vias | 100% DRC clean |

### 3. Single-Sided DIY Placement Comparison (`demo/run_comparison.py`)

Measured with `python ./demo/run_comparison.py --seeds 10` on `tests/fixtures/reference_esp32_diy.json` (`27` components, `10` locked parts, `120 × 85 mm`, single-sided `B.Cu`, live KiCad 10 `kicad-cli pcb drc`):

| Method | HPWL (mm) | Crossings | Overlaps | Jumpers Needed | KiCad DRC Unconnected | DRC Errors | Time (s) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Random Placement (median of 10 seeds) | 1258.8 | 33 | 0 | 21 | 21 | 12 | 0.10 |
| Manual Baseline | 692.6 | 2 | 0 | 10 | 10 | 0 | 0.00 |
| `optimize_placement.py --mode zero-jumper --seed 42` | 686.5 | 1 | 0 | 11 | 11 | 0 | 1.02 |

### 4. Synthetic 2-Pin SMD Placement Scaling (`optimize_placement.py --mode balanced`)

| Components | Time (s) | Wirelength Δ | Crossings (Init → Opt) | Overlaps (Init → Opt) |
| :---: | :---: | :---: | :---: | :---: |
| 50 | 2.44 | -78.9% | 264 → 5 | 17 → 0 |
| 100 | 5.63 | -84.6% | 1014 → 13 | 27 → 0 |
| 200 | 13.77 | -87.9% | 3689 → 43 | 59 → 0 |

---

## Boundaries, Guardrails & Optional Add-Ons

- **Out of Scope**: SPICE circuit simulation, full-wave 3D EM solving (`> 6 GHz`), automated BGA / large-FPGA (`> 256`-ball) / HDI / DDR4 / PCIe fanout (existing `.kicad_pcb` audit only), panelization or rigid-flex 3D bend envelopes (use KiKit / KiBot), and arbitrary from-scratch multi-unit `.kicad_sym` generation outside supported importers (AMD/Xilinx `*pkg.txt` pinout tables can be converted into bank-split multi-unit `.kicad_sym` files via `import_pkg_pinout.py`; for other multi-unit schematics, use Scenario B `import_schematic.py` + `run_pipeline.py --preserve-sch`).
- **Generic Fallback Symbol ERC Boundary**: When local KiCad `.kicad_sym` libraries are unavailable (`--no-kicad-lib` or headless CI), fallback box pins default to `passive`, so ERC cannot detect undriven power pins or output-to-output conflicts on fallback parts.
- **JLCPCB SMT Orientation Preview**: Always inspect component rotation in JLCPCB's 3D assembly preview before ordering (`jlcpcb_rot_offset` overrides are supported in `design.json`).
- **Optional External FreeRouting Add-On**: Built-in A\* handles 2–6 layer boards natively with zero Java dependencies. Only for legacy dense low-speed boards where `run_pipeline.py` emits `freerouting_advisory` (`>= 80` low-speed nets or `>= 5` residual unrouted low-speed nets), you may opt into `--routing-strategy hybrid` by providing **Java 25+** and a standalone `freerouting-executable.jar` (`>= 2.1`; not bundled due to FreeRouting GPLv3 vs this repo's MIT license).

---

## Testing & CI

```bash
python -m unittest discover -s tests -p "test_*.py" -v
```

- **Automated unit & integration test suites** running across **Ubuntu, macOS, and Windows** (`Python 3.10`, `3.11`, `3.13`), plus **Bandit** & **CodeQL** static security scans.
- **Live KiCad Docker Matrix**: End-to-end ERC, DRC, zone-refill, and fab-pack verification runs in CI against official `kicad/kicad:8.0`, `9.0`, and `10.0` images.

## License & Acknowledgements

- **Code (`scripts/`, `tests/`, `demo/`)**: [MIT License](./LICENSE)
- **Templates & Reference Rules (`resources/*.kicad_dru`, `references/`)**: [CC-BY-SA-4.0](https://creativecommons.org/licenses/by-sa/4.0/)
- Built with assistance from **Antigravity / Gemini**, inspired by the open-source hardware workflows of **KiCad**, **FreeRouting**, and **JLCPCB**.
