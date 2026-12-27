# kicad-hybrid-designer

[![CI](https://img.shields.io/github/actions/workflow/status/Asher0830/kicad-hybrid-designer-skill/ci.yml?branch=main&label=CI)](./.github/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B%20(stdlib%20only)-3776AB.svg)](https://www.python.org/)
[![KiCad 8 | 9 | 10](https://img.shields.io/badge/KiCad-8%20%7C%209%20%7C%2010-314CB0.svg)](https://www.kicad.org/)
[![Release](https://img.shields.io/badge/version-v0.7.3-green.svg)](./CHANGELOG.md)
[![Tests](https://img.shields.io/badge/tests-462%20passed%20%7C%201%20skipped-10B981.svg)](./docs/acceptance.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)

[繁體中文版](./README.zh-TW.md) · [AI Skill](#track-1) · [Maker CLI](#track-2) · [Benchmarks](#benchmarks) · [Limits](#limits) · [Acceptance](./docs/acceptance.md) · [Changelog](./CHANGELOG.md) · [Roadmap](./ROADMAP.md)

> **Hard Tool Gates, Not Prayer-Based Prompts.**
>
> *One sentence for AI prototyping · Deterministic pure-Python CLI gates for serious KiCad makers.*

![KiCad Hybrid Designer v0.7.3 — Architecture & Closed-Loop Demo](./docs/images/architecture_demo.gif)

Zero external dependencies (**Python 3.10+ stdlib only**) for **KiCad 8 / 9 / 10**. First public open-source hardware release—Issues and PRs are very welcome 🙏. Automated gates do not replace human engineering sign-off before mass production ([docs/acceptance.md](./docs/acceptance.md)).

<a id="track-1"></a>

## Track 1: One-Sentence AI (Agent Skill)

```bash
# Claude Code Plugin Marketplace (recommended)
/plugin marketplace add Asher0830/kicad-hybrid-designer-skill

# Or clone into your agent's skills directory (~/.claude/skills, ~/.gemini/config/skills, or .agents/skills)
git clone https://github.com/Asher0830/kicad-hybrid-designer-skill.git ~/.claude/skills/kicad-hybrid-designer
```

`v0.7.3` splits workflows into three focused sub-skills so your agent loads only what fits your starting point (router: [SKILL.md](./SKILL.md)):

| Sub-Skill | Starting Point | Copy-Paste One-Sentence Prompt |
| :--- | :--- | :--- |
| **`kicad-design`** ([skill](./skills/design/SKILL.md)) | From scratch (`design.json` → Fab Pack) | *"Design a 4-layer STM32F405 data logger (95×70 mm) with USB-C, CAN, and RS-485 for JLCPCB SMT, verify all 4 Iron Laws, and export the fab pack."* |
| **`kicad-audit`** ([skill](./skills/audit/SKILL.md)) | Read-only Design Review of `.kicad_pcb` | *"Audit `./my_board.kicad_pcb` with `--audit-only` (SI-001..008, PI-001, BOM/CPL) and separate must-fix blockers from acceptable production trade-offs."* |
| **`kicad-route`** ([skill](./skills/route/SKILL.md)) | Route an already-placed `.kicad_pcb` | *"Route `./placed.kicad_pcb` with `--route-only` (6L VIPPO), refill zones, and report DRC/SI results without modifying the source board."* |

Built-in AI guardrails: **No-Guess Pin Rule** (local `.kicad_sym`, verified blocks, or datasheets only), **3-round repair circuit breaker**, and **Design Review triage** in `kicad-audit`.

<a id="track-2"></a>

## Track 2: Serious KiCad Maker CLI (Zero AI Required)

Requires **Python 3.10+** (zero `pip install`, zero Java/MCP) and local **KiCad 8 / 9 / 10** for live ERC/DRC, zone refill, and fabrication exports.

```bash
git clone https://github.com/Asher0830/kicad-hybrid-designer-skill.git
cd kicad-hybrid-designer-skill

# 1. Read-only audit on an existing board (source .kicad_pcb is never modified)
python ./scripts/run_pipeline.py --audit-only ./my_board.kicad_pcb --out-dir ./review --bom ./bom.csv --cpl ./cpl.csv

# 2. Autoroute an already-placed board into a separate folder (v0.7.3)
python ./scripts/run_pipeline.py --route-only ./placed.kicad_pcb --out ./routed_build --enable-vip --skip-preview

# 3. Spec-first closed-loop build (4L STM32 demo → Fab Pack)
python ./scripts/run_pipeline.py --spec ./demo/demo2_stm32_data_logger/design.json --out-dir ./_demo2 --export-dir ./_demo2/fab
```

<details>
<summary>More CLI workflows: Scenario B (<code>--preserve-sch</code>), offline quickstart, 14 scripts & 11 reusable blocks</summary>

```bash
# 10-second offline quickstart (no KiCad required)
python ./scripts/run_pipeline.py --spec ./tests/fixtures/quickstart_usb_spi.json --out-dir ./_usb_spi --skip-kicad-cli --no-kicad-lib

# < 1 s preflight sentinel (VAL-ROUTE-001/002 4L density, VAL-POUR-002, VAL-MECH-002)
python ./scripts/run_pipeline.py --spec ./demo/demo2_stm32_data_logger/design.json --validate-only

# Scenario B: keep KiCad .kicad_sch as SHA-256 read-only SSOT + reverse ECO
python ./scripts/import_schematic.py --sch ./demo/scenario_b_sample/sample_ldo_board.kicad_sch --out ./_scb/design.json --mode jlcpcb-2l --width-mm 50 --height-mm 35 --layers 2
python ./scripts/run_pipeline.py --spec ./_scb/design.json --out-dir ./_scb/out --export-dir ./_scb/fab --preserve-sch
python ./scripts/sync_eco.py --direction reverse --spec ./_scb/design.json --pcb ./_scb/out/sample_ldo_board.kicad_pcb

# Demo 4 (6L VIPPO FPGA + DDR3L byte-lane tuning)
python ./demo/run_acceptance.py demo4
```

- **Supported Tiers (`--mode`)**: `diy-water-wash` (1L `B.Cu` + mirror etch PDF) · `jlcpcb-2l` · `jlcpcb-4l-highspeed` · `jlcpcb-6l-highspeed` (VIPPO + `auto_island`) · `power-motor-emc`.
- **11 Verified Blocks ([resources/blocks/](./resources/blocks/))**: `buck_1v0_tlv62569`, `buck_1v8_tlv62569`, `buck_3v3_2a`, `ldo_1v8_1v0`, `ldo_3v3_ams1117`, `usb_c_5v_cc`, `usb_c_power_esd`, `can_rs485_transceiver`, `esp32_min_sys`, `i2c_pullups`, `diy_5v_check_header`.
- **14 Standalone Scripts ([scripts/](./scripts/))**: `run_pipeline.py`, `import_schematic.py`, `import_pkg_pinout.py`, `scaffold_kicad.py`, `calc_impedance.py`, `optimize_placement.py`, `route_astar.py`, `route_corridor.py`, `polish_routes.py`, `route_freerouting.py`, `sync_eco.py`, `audit_si_emc.py`, `validate_gerbers.py`, `kicad_gate.py` (run any script with `--help`).

</details>

## The 4 Automated Iron Laws

A build passes (`"all_passed": true`) only when all four live `kicad-cli` gates succeed simultaneously—otherwise it writes `actionable_fixes.txt` (`<= 30` lines) and runs targeted **incremental rerouting** on affected blocks only:

1. **`erc_zero_errors`**: `kicad-cli sch erc` reports `0` errors (explicitly skipped in PCB-only modes).
2. **`routed_100_percent`**: `DRC unconnected == 0`, AST `incomplete_nets == 0`, and `same_layer_shorts == 0`.
3. **`drc_zero_errors`**: `kicad-cli pcb drc` reports `0` errors against generated `.kicad_dru` (plus `0` DIY `B.Cu` violations).
4. **`si_emc_zero_unwaived`**: `0` unwaived errors across **`SI-001`..`SI-008`**, **`PI-001`**, **`BOM-001/002`**, and **`CPL-001`**.

<details>
<summary>Static SI / EMC / PI / Manufacturing rule breakdown (v0.7.3)</summary>

| Rule ID | Check | What It Catches (`v0.7.3`) |
| :--- | :--- | :--- |
| `SI-001` | Acute / 90° Bend | Corners `<= 90°` degrading RF / high-speed impedance |
| `SI-002` | Diff-Pair Skew & Via | Unmatched `+`/`-` pairs (bridges AC caps, `0 Ω` jumpers, **4-pin CMCs** `L*`/`T*`/`FL*`/`CMC*`; inherits strictest named limit e.g. USB `1.0 mm`) |
| `SI-003` / `SI-008` | Return & Stitching Vias | Missing GND return / stitching vias near high-speed layer transitions |
| `SI-004` | Decoupling Proximity | Decoupling caps `> 12 mm` from target IC power pins |
| `SI-005` | Keepout Intrusion | Copper, vias, or footprints entering `RF_ANT` / mechanical keepouts |
| `SI-006` / `SI-007` | Plane & Split Crossing | Broken reference planes & split crossings (**`v0.7.3` exempts own-PTH pad-launch antipads** while flagging foreign cutouts & true splits) |
| `PI-001` | Power Integrity | Copper necks, under-capacity vias & DC current density (**`v0.7.3` `branch_load_heuristic`** downgrades leaf micro-loads `>= 1 kΩ` / LEDs to `info`; outer power courtyard neckdown to `0.20 mm`) |
| `BOM-001/002` & `CPL-001` | Assembly Audit | Offline/online LCSC BOM checks + CPL rotations vs [jlcpcb_rot_table.json](./resources/jlcpcb_rot_table.json) (`cpl_orientation_check.svg`) |

</details>

<a id="benchmarks"></a>

## Real Hardware Previews & Benchmarks (`v0.7.3`)

Real KiCad renders (`reports/preview_pcb_*.png`) produced directly from [demo/](./demo/) after passing all 4 Iron Laws—zero mockups:

| Demo 1 · 1L DIY PWM (`B.Cu`) | Demo 2 · 4L STM32 Logger (`F.Cu`) | Demo 3 · 6L Artix-7 FPGA (`F.Cu`) |
| :---: | :---: | :---: |
| ![Demo 1 DIY PWM B.Cu](./docs/images/demo1_diy_bottom.png) | ![Demo 2 4L STM32 Logger F.Cu](./docs/images/demo2_4l_logger_top.png) | ![Demo 3 6L Artix-7 FPGA F.Cu](./docs/images/demo3_6l_fpga_top.png) |
| `80×60 mm`, `21` parts, `0` vias ([spec](./demo/demo1_diy_pwm_driver/design.json)) | `95×70 mm`, `63` parts, USB-C/CAN/RS-485 ([spec](./demo/demo2_stm32_data_logger/design.json)) | `90×70 mm`, `102` parts, `0` handwritten routes ([spec](./demo/demo3_artix7_fpga_carrier/design.json)) |

### Flagship Suite (Live KiCad 10, `--no-cache`, Zero Java / MCP)

| Demo | Stackup / Size | Parts / Nets | Cold Run | 4 Iron Laws (`ERC/Unconn/DRC/SI`) | Highlights |
| :--- | :--- | :---: | ---: | :---: | :--- |
| [Demo 1](./demo/demo1_diy_pwm_driver/design.json) | 1L `diy-water-wash` (`80×60 mm`) | `21 / 14` | `7.2–8.6 s` | **`0/0/0/(0, 0)`** | `PI-001 = 0`, 1:1 mirrored DIY etch pack |
| [Demo 2](./demo/demo2_stm32_data_logger/design.json) | 4L `jlc-4l-3313` (`95×70 mm`) | `63 / 45` | `48.3 s` | **`0/0/0/(0, 0)`** | `4` diff pairs (`skew = 0`), `PI-001 = 0`, `SI-007 = 0` |
| [Demo 3](./demo/demo3_artix7_fpga_carrier/design.json) | 6L `jlc-6l-3313` (`90×70 mm`) | `102 / 51` | **`50.7 s`** | **`0/0/0/(0, 2*)`** | **`-64.3%`** vs `v0.7.1`, **`PI-001 = 2`** (from `15`), native VIP + `auto_island` |
| [Demo 4](./demo/demo4_fpga_ddr3l_carrier/design.json) | 6L VIPPO (`100×75 mm`) | `39 / 54` | **`32.5 s`** | **`0/0/0/(0, 0)`** | **`DDR3L_BYTE0` `11/11` `0.0846 mm` skew** (`<= 0.25 mm`), `PI-001 = 0`, BOM/CPL/Gerber passed |

*Demo 5 ([frontier fixture](./demo/demo5_fpga_sfp_frontier/design.json), `484`-ball + SFP+) cleanly exits `1` in preflight reporting out-of-scope limits. Full methodology, `v0.7.3` Exam B (`SI-007: 3 → 0`, `VAL-ROUTE-002`), and placement scaling live in [docs/acceptance.md](./docs/acceptance.md).*

<a id="limits"></a>

## Honest Boundaries

- **Out of Scope**: SPICE / `> 6 GHz` 3D EM simulation, `> 256`-ball or `< 0.80 mm` BGA, HDI microvias, DDR4, fly-by/VTT, PCIe byte-lane tuning (native BGA fan-out covers `<= 256`-ball `>= 0.80 mm` with 6L+ VIPPO; experimental `ddr_tuning.py` covers only single DDR3 `FBGA-96` + `<= 256`-ball host), panelization / rigid-flex (use KiKit / KiBot), and arbitrary from-scratch multi-unit `.kicad_sym` outside `import_pkg_pinout.py` (use `--preserve-sch`).
- **Verification Caveats**: Without local `.kicad_sym` (`--no-kicad-lib`), fallback pins default to `passive` (limiting ERC); always verify `fab/cpl_orientation_check.svg` and JLCPCB's 3D assembly preview before ordering.
- **Optional FreeRouting**: Built-in A\* handles 2–6L boards with zero Java; only opt into `--routing-strategy hybrid` (external `freerouting-executable.jar >= 2.1` + Java 25+) if `freerouting_advisory` triggers.

## Testing, CI & License

- **`463` tests** (`462` passed, `1` skipped without `FREEROUTING_JAR`, `0` failed) via `python -m unittest discover -s tests -p "test_*.py" -v`, enforcing **`AST <= 120` lines/function** across `scripts/**/*.py`.
- **CI Matrix**: Ubuntu / macOS / Windows (`Python 3.10–3.13`), Bandit & CodeQL security scans, and live **KiCad `8.0` / `9.0` / `10.0`** end-to-end runs.
- **License**: Code ([MIT](./LICENSE)) · Rules & references ([CC-BY-SA-4.0](https://creativecommons.org/licenses/by-sa/4.0/)). Built with **Antigravity / Gemini**, inspired by **KiCad**, **FreeRouting**, and **JLCPCB**.
