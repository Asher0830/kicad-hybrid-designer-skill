---
name: kicad-hybrid-designer
description: >-
  Generate, place, route, audit, and verify KiCad 8/9/10 PCBs and schematics—covering stackup
  impedance calculation, custom DRC rules, one-command closed-loop verification, and lightweight
  JLCPCB/DIY fabrication packs. Use whenever the user mentions KiCad, PCB layout, JLCPCB/LCSC,
  controlled impedance, DRC/ERC, FreeRouting, or DIY etched boards.
---

# Hybrid KiCad Designer (`kicad-hybrid-designer`)

A single-spec (`design.json` / Contract v2) closed-loop PCB workflow combining **Pure Python stdlib deterministic engines** + **`kicad-cli` & headless `pcbnew` + Static SI/EMC Audit**.

> All `python ./scripts/...` commands below assume your working directory is the root of this `kicad-hybrid-designer` skill folder (or prefix with `<SKILL_DIR>/scripts/...`).

## When NOT to Use (Scope Guardrails)

- **Circuit simulation / SPICE analysis** (transient waveforms, Bode plots, analog bias design) — use a circuit simulator or analog design skill first.
- **Full-wave 3D EM / > 6 GHz RF & microwave cavities** — `calc_impedance.py` uses closed-form microstrip/CBCPWG approximations, not a 3D field solver.
- **BGA / large FPGA (> 256-ball, e.g. 400+ pin 0.8 mm BGA) & HDI/DDR4/PCIe auto-design** — audit existing `.kicad_pcb` files only; use KiCad GUI or commercial EDA for microvia/HDI fanout and tight matched-group DDR4/PCIe tuning. Best suited for 2–6 layer embedded/IoT boards with 1–3 fine-pitch QFNs/LQFPs and standard high-speed interfaces (USB 2.0, 100M/1G Ethernet, SPI, CAN, low-speed LVDS).
- **Panelization or rigid-flex 3D mechanical bend envelopes** — use KiKit/KiBot for panelization; placement heuristics assume planar rigid PCBs.

## Built-In Pure Python Capabilities Matrix

All core design, routing, zone refill, and verification stages run **zero-dependency Pure Python stdlib** + local KiCad (`kicad-cli` / headless `pcbnew`) without external MCP servers:

| Task Category | Primary Engine | Implementation Notes |
| :--- | :--- | :--- |
| **Stackup Impedance & DRU/PRO** | `scripts/calc_impedance.py` | Pure Python stdlib microstrip / CBCPWG closed-form + netclass rules |
| **AMD/Xilinx FPGA Multi-Unit Pinouts** | `scripts/import_pkg_pinout.py` | Converts `*pkg.txt` into multi-unit `.kicad_sym` with real electrical types |
| **Scaffold / Pin-to-Pad / Deep Check** | `scripts/scaffold_kicad.py --validate --deep` | Official single/multi-unit `.kicad_sym`/`.kicad_mod` or parametric fallback |
| **Constraint-Aware Placement** | `scripts/optimize_placement.py` | Deterministic FD/SA/GA + breathing gap + 0-overlap legalization |
| **Built-In A\* / Corridor / Polish Routing** | `scripts/route_astar.py` (`auto` default), `route_corridor.py`, `polish_routes.py` | Zero-Java A\* router (EP-safe fine-pitch fanout, alt-layer diff pairs, monotonic retry, 2-via escape) |
| **LCSC Basic vs Extended Lookup** | `design.json` (`lcsc`, `mpn`) | Fill `lcsc` in `design.json` or search catalog / ask user |
| **Copper Pour Refill (`filled_polygon`)** | Headless `pcbnew.ZONE_FILLER` / `kicad-cli` | Automatic in `run_pipeline.py`; manual fallback: press `B` in KiCad PCB Editor |
| **Closed-Loop Gate & Fab Packs** | `scripts/run_pipeline.py`, `scripts/kicad_gate.py`, `scripts/audit_si_emc.py` | Parallel `kicad-cli` ERC/DRC + AST connectivity + `SI-001`..`SI-006` audit |
| **Bidirectional ECO Sync** | `scripts/sync_eco.py --direction forward\|reverse` | Pure AST diff preserving unlocked poses & surviving copper |

### Conditional FreeRouting Opt-In (Hidden Unless High-Count Threshold Met)

Do **not** install, launch, or recommend FreeRouting / Java on standard boards—the built-in A\* router handles 2–6 layer boards directly. Only ask the user if they want to opt into `--routing-strategy hybrid` (external FreeRouting) when **either** condition is met:
- Low-speed (`DEFAULT` / `LOGIC`) net count `>= 80`, **or**
- Built-in A\* still leaves `>= 5` unconnected low-speed residual nets after retry (pipeline report emits `freerouting_advisory`).

## Scenario Router (Pick Mode Before Designing)

| Scenario | Recommended Stackup | `.kicad_dru` Template | Reference Guide | Gate / Pipeline Mode |
| :--- | :--- | :--- | :--- | :--- |
| **DIY Single-Sided Water-Wash** | 1-Layer `B.Cu` + top jumpers | [diy_water_wash.kicad_dru](./resources/diy_water_wash.kicad_dru) | [diy_water_wash_rules.md](./references/diy_water_wash_rules.md) | `--mode diy-water-wash` |
| **Standard 2-Layer JLCPCB SMT** | 2-Layer (`F.Cu` sig / `B.Cu` GND pour) | (generated via `calc_impedance.py --emit-dru`) | [jlcpcb_smt_rules.md](./references/jlcpcb_smt_rules.md) | `--mode jlcpcb-2l` |
| **4-Layer High-Speed / USB / ETH / RF** | 4-Layer (`Sig / GND / PWR / Sig`, `jlc-4l-3313`) | [high_speed_4layer.kicad_dru](./resources/high_speed_4layer.kicad_dru) | [high_speed_rf_emc_rules.md](./references/high_speed_rf_emc_rules.md) | `--mode jlcpcb-4l-highspeed` |
| **6-Layer High-Speed (`JLC06161H-3313`)** | 6-Layer (`jlc-6l-3313`, auto `SI-006`) | [high_speed_4layer.kicad_dru](./resources/high_speed_4layer.kicad_dru) | [high_speed_rf_emc_rules.md](./references/high_speed_rf_emc_rules.md) | `--mode jlcpcb-6l-highspeed` |
| **Motor Driver / SMPS Buck** | 2 or 4-Layer (Star Ground) | [power_motor_emc.kicad_dru](./resources/power_motor_emc.kicad_dru) | [high_speed_rf_emc_rules.md](./references/high_speed_rf_emc_rules.md) | `--mode power-motor-emc` |

## Canonical NetClass Contract (Single Source of Truth)

All `.kicad_dru` templates, `calc_impedance.py --emit-dru`, `scaffold_kicad.py`, and reference guides MUST use **only** these 9 canonical NetClass identifiers:

| NetClass | Purpose | Typical Nets / Constraints |
| :--- | :--- | :--- |
| `DEFAULT` | Default low-speed signals | General GPIO, I2C, UART, status LEDs |
| `POWER` | Power rails and ground | `GND`, `+3V3`, `+5V`, `+12V`, `+24V`, `VM`, `VCC`, motor/SMPS trunks |
| `RF_50` | 50 Ω single-ended RF/antenna traces | `RF_ANT`, `ANT_FEED`; microstrip or `--mode cpwg` + `3W` clearance |
| `DIFF_PAIR` | Generic impedance-controlled differential pairs | LVDS / CAN-FD / MIPI; `skew <= 0.5 mm` |
| `USB_DIFF` | 90 Ω USB differential pairs | `USB_D_P`/`USB_D_N`, `D+`/`D-`; `<= 0.5 mm` target (`1.0 mm` max ceiling), `3W` clearance |
| `ETH_DIFF` | 100 Ω Ethernet differential pairs | `ETH_TX_P`/`N`, `ETH_RX_P`/`N`; `<= 0.5 mm` target (`1.5 mm` ceiling), `>= 1.5–2.0 mm` MagJack isolation |
| `HS_CLK` | High-speed clocks | `CLK`, `MCLK`, `XTAL`, `SDIO_CLK`; `3W` crosstalk clearance |
| `SPI` | Synchronous high-speed serial buses | `SPI_CLK`/`SCK`, `MOSI`, `MISO`, `QSPI_*`; `3W` clearance |
| `LOGIC` | Sensitive low-voltage digital logic | `3V3` MCU/sensor signals isolated from `POWER`/switching/motor nodes |

## AI Spec-Builder & Topology Guidance

1. **Interview & Build `design.json` (Contract v2)** ([contract.schema.json](./resources/contract.schema.json)):
   - Confirm board dimensions, layer count (`1 | 2 | 4 | 6`), `fab.mode`, `power_current_a`, `components` (prefer real KiCad `Lib:Footprint` + `Lib:Symbol`, optional `lcsc`/`mpn`/`datasheet`/`jlcpcb_rot_offset`, explicit `nc` pins), `mounting_holes`, `keepouts`, `pours`, and `placement.groups` (decoupling caps within `4–6 mm` of ICs).
   - **High-Pin-Count Pinout Hard Rule (`v0.6.0`)**: For high-pin-count FPGA/BGA packages (`*pkg.txt`), ALWAYS run `python ./scripts/import_pkg_pinout.py --pkg <file> --emit-contract-stub <stub.json>` (with optional `--io-map` CSV and `--power-map` JSON) first; do NOT hand-write ad-hoc external scripts to enumerate 256-ball pinouts.
   - **RF Module Keepout Guardrail**: Do **not** declare an overlapping `RF_KEEPOUT` zone in `design.json` over official RF module footprints that already embed their own internal antenna keepout in KiCad's library (for example, `RF_Module:ESP32-S3-WROOM-1`, `ESP32-WROOM-32`, etc.)—duplicate keepouts cause false DRC overlaps and block nearby fanout. Only declare explicit `keepouts` for discrete PCB trace/chip antennas or custom mechanical exclusions.
   - If the user has not locked board-edge connectors, antennas, or mechanical parts, set `"locked": true` on those parts before placement.
   - Optional v0.3.0 contract conveniences: `board.center_on_sheet` (default `true`, auto-centers the PCB on the KiCad sheet without double-shifting across ECO round-trips), `board.paper` (`"auto"` or `"A4"`..`"A1"`), `routing.freerouting.jar`/`java` (auto-resolved relative to `design.json`), and `routing.hybrid.lock_classes` (default `["RF_50", "HS_CLK", "DIFF_PAIR", "USB_DIFF", "ETH_DIFF"]`).
2. **Pin-Swapping & DIY Free-Bridge Topology** ([compact_planar_routing.md](./references/compact_planar_routing.md)):
   - Order swappable MCU GPIOs to match target headers top-to-bottom / left-to-right to cut crossings before routing.
   - For single-sided DIY boards (`diy-water-wash`), keep all copper strictly on `B.Cu`, include a `JP_5V_CHECK` isolation header, route through `2.54 mm` / `10.16 mm` THT belly gaps, and use orthogonal axial `free_bridge_refs` (or `JMP*` wire jumpers) over `buses` instead of extra jumper wires.
3. **Standalone Impedance & Rules Preview** (optional before full pipeline):
   ```bash
   python ./scripts/calc_impedance.py \
     --stackup jlc-4l-3313 --mode microstrip --coplanar-gap-mm 0.2 \
     --solder-mask-thickness-mm 0.025 --solder-mask-er 3.5 \
     --z0 50 --zdiff 90 --current-a 5.0 --temp-rise-c 20 --emit-dru path/to/board.kicad_dru
   ```

## Closed-Loop Workflow (`run_pipeline.py`) & Post-Design ECO

### 1. Run One-Command Closed-Loop Pipeline

- **Preflight Hard Rule (`v0.6.0`)**: After **every** edit to `design.json`, ALWAYS run `python ./scripts/scaffold_kicad.py --contract design.json --validate --deep` (`< 1 s` sentinel checking `VAL-ROUTE-001`, `VAL-POUR-002`, `VAL-MECH-002`) before calling `run_pipeline.py`; do NOT write separate external collision-check scripts.

```bash
python ./scripts/run_pipeline.py \
  --spec path/to/design.json \
  --out-dir path/to/project_build \
  --export-dir path/to/fab_pack
```

- **First run**: Runs `--validate --deep` (Pin-to-Pad + subcircuit + `< 1 s` geometry sentinel checks) → computes impedance/DRU/PRO (including outer-layer `Fine-Pitch Power Pad Neckdown` for fine-pitch power pads) → scaffolds KiCad 8/9/10 native `.kicad_sch`/`.kicad_pcb` (official single-unit & multi-unit `.kicad_sym` + `PWR_FLAG`, via tenting, hidden PCB `Value` silkscreen) → runs signal-flow `optimize_placement.py` (with SHA-256 cache under `.cache/placement_<sha>.json` and SA/GA early stopping) → executes Stage 3 routing (`auto`/`astar` default built-in 3-tuple A\* with flat spatial grid, static obstacle rasterization, octilinear tightening, coupled diff-pairs, and 3-round rip-up & reroute; `corridor`; or opt-in lean `hybrid` locking only `routing.hybrid.lock_classes` before FreeRouting + Stage 4 A\* residual fallback) + 45° chamfer polish + headless zone refill → checks all **4 Automated Iron Laws** → exports lightweight JLCPCB (with CPL rotation compensation & 3D preview audit) or DIY fab pack only when all 4 pass → renders visual previews (`--preview-mode on-pass` default: all 3 previews on pass, diagnostic `preview_pcb_top.png` only on `REOPTIMIZE_PLACEMENT`/`PLACEMENT_LOCKED_CONGESTION`, otherwise deferred on repair loops; pass `always` or `never`/`--skip-preview` to override).
- **Speed & Resume Flags (`v0.6.0`)**: `pipeline_report.json` records `stage_timings_s` for every stage. Use `--resume-from {placement,routing,pour,verify}` to resume from cached `.cache/stage_<name>.kicad_pcb` snapshots (automatically falls back to a full run if upstream structure hashes changed, and syncs updated `pours` before `routing`/`pour`). Pass `--no-cache` to bypass the Placement SHA-256 cache.
- **Subsequent runs on the same `--out-dir`**: Automatically runs **Forward ECO** (`sync_eco.py`), preserving unlocked component coordinates and surviving copper tracks/vias/pours, while automatically syncing `locked: true` pose updates and pruning stale copper touching moved pads.

### 2. AI Automated Repair Loop (`pipeline_report.json`)

When `run_pipeline.py` exits `1`, inspect `<out-dir>/reports/pipeline_report.json`:
- **`iron_laws`**: Check `erc_zero_errors`, `routed_100_percent` (`drc_unconnected_count == 0` & `ast_incomplete_nets == 0`), `drc_zero_errors`, and `si_emc_zero_unwaived` (`SI-001`..`SI-006`).
- **`repair_suggestions`**: Read exact `[x, y]` coordinates and suggested actions:
  - Adjust `placement.groups`, `locked`, `routes`, `buses` (`corridor_offset_mm`, `free_bridge_refs`), or `JMP*` in `design.json`.
  - When `REOPTIMIZE_PLACEMENT` or `PLACEMENT_LOCKED_CONGESTION` appears (`>= 5` incomplete non-pour nets or failed differential pairs), inspect `reports/preview_pcb_top.png`, adjust component orientation/groups/spacing (or unlock/pin-swap locked parts), and re-run with `--reoptimize-placement`.
  - If `unfilled_pour_zones` blocks connectivity, ensure KiCad headless `pcbnew` refill succeeded (or ask user to press `B` in KiCad GUI).
  - Add justified waivers (`rule_id`, optional `target`, non-empty `reason`) in `design.json` `verification.waivers` when physically warranted.
- Re-run `run_pipeline.py` — Forward ECO updates only the changed items without wiping existing layout or routing.

### 3. Post-Design Bidirectional ECO

- After editing the board in KiCad GUI, pull component/outline/keepout changes back into `design.json`:
  ```bash
  python ./scripts/sync_eco.py --direction reverse --spec design.json --pcb path/to/board.kicad_pcb
  ```
- After editing `design.json`, run `run_pipeline.py` (or `sync_eco.py --direction forward`) to apply incremental updates cleanly.

## Acceptance Criteria & Limitations

- See [docs/acceptance.md](./docs/acceptance.md) for the **4 Automated Iron Laws**, generic fallback symbol ERC limitations, ESP32 reference board comparison benchmarks, and documented failure/`--lock` intervention cases.
- Passing ERC/DRC and static `SI-001`..`SI-006` heuristics does **not** replace human sign-off on critical power loops, high-voltage creepage, thermal copper spreading, or RF impedance before fabrication.

## Dual-Entry Workflow & Evidence Tier Protocol (`v0.2.4`)

Before creating or editing `design.json`, classify the user's starting point:

1. **Scenario A (From Scratch — no `.kicad_sch` yet)**:
   - Check `project_docs/` (if present) for project specs, official pinout tables, or datasheets.
   - **No-Guess Pin Rule**: Every component pin map MUST come from local `.kicad_sym`, validated `resources/blocks/*.json` blocks, verified official datasheets, or user-supplied files. Stop and ask the user for files whenever any red line triggers: (a) component > 48 pins, (b) obscure/paywalled/login-walled part or module, (c) > 1 Gbps / > 48 V / strict power-sequencing design, or (d) offline environment with missing local KiCad library.
   - Use `python ./scripts/scaffold_kicad.py --search-lib "<query>" --json` and modular `includes` (`resources/blocks/*.json`) to avoid footprint typos.
   - **Spec Review Gate**: Present BOM, key pin map, board dimensions/layers, and fabrication mode for user confirmation before running `run_pipeline.py`.
2. **Scenario B (Existing `.kicad_sch` — PCB layout only)**:
   - Run `python ./scripts/import_schematic.py --sch path/to/board.kicad_sch --out design.json` (sets `"source_of_truth": "schematic"` and preserves layout fields on re-import).
   - Ask 4 PCB-only questions: board size/layers, locked edge/mechanical/RF parts, `placement.groups`, and fabrication mode.
   - Run `python ./scripts/run_pipeline.py --spec design.json --out-dir path/to/build --preserve-sch` (read-only `.kicad_sch` verified by SHA-256).
3. **Repair-Loop Circuit Breaker & Hard Physical Ceilings**:
   - Cap automated `run_pipeline.py` repair retries at **3 rounds** (halt early if 2 consecutive rounds fail to reduce total error count, and escalate topology options to the user).
   - Never attempt Scenario A full-auto layout for **DDR3/DDR4/LPDDR buses (< 0.8 mm BGA)**, **> 6–10 GHz 3D EM / eye-diagram tuning**, **ultra-low-noise μV analog / optical TIA Guard-Ring frontends**, or **high-power thermal / high-voltage creepage / rigid-flex** — switch to Scenario B instead.
