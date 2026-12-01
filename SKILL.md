---
name: kicad-hybrid-designer
description: >-
  Generate, place, audit, and verify KiCad 8/9/10 PCBs and schematics—covering stackup impedance
  calculation, custom DRC rules, pre-flight verification, and optional JLCPCB/DIY fabrication
  exports. Use whenever the user mentions KiCad, PCB layout, JLCPCB/LCSC, controlled impedance,
  DRC/ERC, FreeRouting, or DIY etched boards.
---

# Hybrid KiCad Designer (`kicad-hybrid-designer`)

Combine **Code-as-EDA (Python stdlib)** + **Optional KiCad MCP (`mixelpixx/KiCAD-MCP-Server`, MIT — downloaded on demand)** + **Custom `.kicad_dru` / FreeRouting** + **`kicad-cli` + Static SI/EMC Audit**.

> All `python ./scripts/...` commands below assume your working directory is the root of this `kicad-hybrid-designer` skill folder (or prefix with `<SKILL_DIR>/scripts/...`).

## When NOT to Use

- **Circuit simulation / SPICE analysis** (transient waveforms, Bode plots, analog bias design) — use a circuit simulator or analog design skill first.
- **Pure schematic-only capture** without PCB layout, stackup rules, or fabrication deliverables.
- **Full-wave 3D EM / > 6 GHz RF & microwave cavities** — `calc_impedance.py` uses closed-form microstrip/CBCPWG approximations, not a 3D field solver.
- **Rigid-flex / complex 3D mechanical bend envelopes** — placement and outline heuristics assume planar rigid PCBs.

## Scenario Router (Pick Mode Before Designing)

| Scenario | Recommended Stackup | `.kicad_dru` Template | Reference Guide | Gate Command Mode |
| :--- | :--- | :--- | :--- | :--- |
| **DIY Single-Sided Water-Wash** | 1-Layer `B.Cu` + top jumpers | [diy_water_wash.kicad_dru](./resources/diy_water_wash.kicad_dru) | [diy_water_wash_rules.md](./references/diy_water_wash_rules.md) | `--mode diy-water-wash` |
| **Standard 2-Layer JLCPCB SMT** | 2-Layer (`F.Cu` sig / `B.Cu` GND pour) | (use `calc_impedance.py --emit-dru`) | [jlcpcb_smt_rules.md](./references/jlcpcb_smt_rules.md) | `--mode jlcpcb-2l` |
| **High-Speed / USB / ETH / RF** | 4-Layer (`Sig / GND / PWR / Sig`) | [high_speed_4layer.kicad_dru](./resources/high_speed_4layer.kicad_dru) | [high_speed_rf_emc_rules.md](./references/high_speed_rf_emc_rules.md) | `--mode jlcpcb-4l-highspeed --si-audit` |
| **Motor Driver / SMPS Buck** | 2 or 4-Layer (Star Ground) | [power_motor_emc.kicad_dru](./resources/power_motor_emc.kicad_dru) | [high_speed_rf_emc_rules.md](./references/high_speed_rf_emc_rules.md) | `--mode power-motor-emc --si-audit` |

## Canonical NetClass Contract (Single Source of Truth)

All `.kicad_dru` templates, `calc_impedance.py --emit-dru`, `scaffold_kicad.py`, and reference guides MUST use **only** these 9 canonical NetClass identifiers:

| NetClass | Purpose | Typical Nets / Constraints |
| :--- | :--- | :--- |
| `DEFAULT` | Default low-speed signals | General GPIO, I2C, UART, status LEDs |
| `POWER` | Power rails and ground | `GND`, `+3V3`, `+5V`, `+12V`, `+24V`, `VM`, `VCC`, motor/SMPS trunks |
| `RF_50` | 50 Ω single-ended RF/antenna traces | `RF_ANT`, `ANT_FEED`; microstrip or `--mode cpwg` + `3W` clearance |
| `DIFF_PAIR` | Generic impedance-controlled differential pairs | LVDS / CAN-FD / MIPI; `skew <= 0.5 mm` |
| `USB_DIFF` | 90 Ω USB differential pairs | `USB_D_P`/`USB_D_N`, `D+`/`D-`; `skew <= 0.5 mm`, `3W` clearance |
| `ETH_DIFF` | 100 Ω Ethernet differential pairs | `ETH_TX_P`/`N`, `ETH_RX_P`/`N`; `skew <= 0.5 mm` |
| `HS_CLK` | High-speed clocks | `CLK`, `MCLK`, `XTAL`, `SDIO_CLK`; `3W` crosstalk clearance |
| `SPI` | Synchronous high-speed serial buses | `SPI_CLK`/`SCK`, `MOSI`, `MISO`, `QSPI_*`; `3W` clearance |
| `LOGIC` | Sensitive low-voltage digital logic | `3V3` MCU/sensor signals isolated from `POWER`/switching/motor nodes |

## Pre-flight — Optional KiCad MCP Detection & On-Demand Install

This skill intentionally ships **zero bundled MCP server source code** so it stays lightweight, zero-dependency, and portable.

- When first installing/activating this skill—or before **Stage 3** interactive layout, `refill_zones`, and JLCPCB/LCSC parts lookup—check whether the `kicad` MCP server is connected in the current environment.
- If **not connected**, **ask the user** before downloading anything externally:
  1. **Install pinned upstream KiCad MCP on demand**: Run `python ./scripts/setup_kicad_mcp.py --check` first, preview the exact commands with `--install --dry-run`, then upon user confirmation run `python ./scripts/setup_kicad_mcp.py --install --yes` to clone & build the reviewed [`mixelpixx/KiCAD-MCP-Server`](https://github.com/mixelpixx/KiCAD-MCP-Server) release (`v2.9.0`, MIT License; override with `--ref`) outside this skill folder and emit the `.mcp.json` entry (use `--update --yes` later when ready to update).
  2. **Continue in standalone offline mode**: Skip MCP completely and run Stages 1–4 using only the built-in Python stdlib scripts + `kicad-cli`.

## 4-Stage Engineering Workflow

### Stage 1 — Stackup Impedance & Rules Setup
For controlled impedance (`50Ω` `RF_50` microstrip or CBCPWG, `90Ω` `USB_DIFF`, `100Ω` `ETH_DIFF`, generic `DIFF_PAIR`) or high-current `POWER` traces, compute exact widths first (including solder-mask `Δεeff` loading) and optionally emit `.kicad_dru`:
```bash
python ./scripts/calc_impedance.py \
  --stackup jlc-4l-3313 --mode microstrip --coplanar-gap-mm 0.2 \
  --solder-mask-thickness-mm 0.025 --solder-mask-er 3.5 \
  --z0 50 --zdiff 90 --current-a 5.0 --temp-rise-c 20 --emit-dru path/to/board.kicad_dru
```
- `--mode {microstrip,cpwg}` (default `microstrip`; `cpwg` selects conductor-backed coplanar waveguide with `--coplanar-gap-mm`, default `0.2` mm).
- `--solder-mask-thickness-mm` (default `0.025` mm; set `0.0` for uncoated) & `--solder-mask-er` (default `3.5`).
- `--emit-dru <path>` writes custom DRC rules using the canonical `RF_50`, `DIFF_PAIR`, and `POWER` NetClasses.
Copy the matching `.kicad_dru` from `resources/` next to `<board>.kicad_pcb` (`<board>.kicad_dru`) so `kicad-cli pcb drc` enforces 3W crosstalk, diff-pair skew, RF keepouts, and power clearances automatically.

### Stage 2 — Baseline Generation & Multi-Algorithm Placement Optimization
Validate the JSON Hardware Contract against [contract.schema.json](./resources/contract.schema.json) first (`--validate`), then generate baseline `.kicad_sch` and `.kicad_pcb` using `scaffold_kicad.py` (guarantees 0 pinout errors, exact mechanical mounting holes, and clean Git diffs).
For compact layouts, shortest total wirelength, and minimal jumpers on single-sided boards, benchmark **Force-Directed**, **Simulated Annealing**, and **Genetic Algorithm** against the baseline (`--dry-run` previews deltas without modifying files; `--seed` ensures reproducibility; in-place `--out-pcb` automatically saves a `.bak` backup unless `--no-backup` is passed — see [compact_planar_routing.md](./references/compact_planar_routing.md)):
```bash
python ./scripts/scaffold_kicad.py --contract path/to/contract.json --validate
python ./scripts/scaffold_kicad.py \
  --contract path/to/contract.json --out-dir path/to/project
python ./scripts/optimize_placement.py \
  --pcb path/to/project/board.kicad_pcb --mode zero-jumper --seed 42 \
  --lock J_PWR,H1,H2,H3,H4 \
  --out-pcb path/to/project/board.placed.kicad_pcb
```
> **Placement Non-Goals**: `optimize_placement.py` optimizes HPWL, rat's-nest crossings, bounding-box area, and same-side Courtyard overlap. It does **not** enforce decoupling capacitor proximity, RF keepouts, thermal copper spreading, or high-voltage creepage — lock critical components (`U*`, RF modules, SMPS loops, bypass caps) with `--lock`.

### Stage 3 — Interactive Routing, FreeRouting & Parts Lookup
- **KiCad MCP (`kicad` server — optional)**: Use for surgical footprint nudges, copper pours (`refill_zones`), live IPC inspection (`Preferences -> Plugins -> Enable KiCad API` in KiCad 10), and JLCPCB/LCSC Basic-vs-Extended parts search. Compatible with [`mixelpixx/KiCAD-MCP-Server`](https://github.com/mixelpixx/KiCAD-MCP-Server) (MIT) and [`Konnect-EDA`](https://github.com/Orchis-ai-LLC/Konnect-EDA). Degrade gracefully to Python scripts if MCP is offline or declined.
- **Dense Boards (FreeRouting Hybrid)**: Lock critical SMPS hot-loops, crystals, RF feeds, and diff pairs first, then delegate remaining GPIO/bus nets via Specctra `.dsn`/`.ses` — see [freerouting_workflow.md](./references/freerouting_workflow.md).

### Stage 4 — Pre-Flight Verification & Static SI/EMC Audit
Run `kicad_gate.py` before finishing, and report all ERC/DRC results, active SI/EMC findings, and any documented `--waive` rationales to the user (`--export-dir` is optional—add it when ready to emit Gerber/Drill/BOM/CPL or DIY etch PDFs):
```bash
python ./scripts/kicad_gate.py \
  --sch path/to/board.kicad_sch \
  --pcb path/to/board.kicad_pcb \
  --mode diy-water-wash \
  --si-audit \
  --report-dir path/to/reports
```
- `audit_si_emc.py` tags every finding with `rule_id` (`SI-001`..`SI-005`), `severity`, and `basis` (IPC-2221, USB/IEEE skew, $\lambda/10$ return vias, PI decoupling, keepout), and supports `--waive <waivers.json>` or `--waive-rule RULE_ID[@TARGET]:REASON` (every waiver **must** include a non-empty `reason` and is recorded in `si_emc_audit.json`).
- **Important**: Passing ERC/DRC and static SI/EMC heuristics does **not** guarantee a bug-free or EMI-compliant board; always review generated schematics, waivers, and critical nets before fabrication.
