---
name: kicad-hybrid-designer
description: >-
  Generate, place, route, audit, and verify KiCad 8/9/10 PCBs and schematics—covering stackup
  impedance calculation, custom DRC rules, one-command closed-loop verification, and lightweight
  JLCPCB/DIY fabrication packs. Use whenever the user mentions KiCad, PCB layout, JLCPCB/LCSC,
  controlled impedance, DRC/ERC, FreeRouting, or DIY etched boards.
license: MIT
compatibility: Python 3.10+ (stdlib only); local KiCad 8/9/10 for live ERC/DRC and fab export
metadata:
  author: Asher0830
  version: "0.7.6"
---

# Hybrid KiCad Designer (`kicad-hybrid-designer`)

A single-spec (`design.json` / Contract v2) closed-loop PCB workflow combining **Pure Python stdlib deterministic engines** + **`kicad-cli` & headless `pcbnew` + Static SI/EMC Audit**.

> All `python ./scripts/...` commands below assume your working directory is the root of this `kicad-hybrid-designer` skill folder (or prefix with `<SKILL_DIR>/scripts/...`).

## Modular Sub-Skills (v0.7.3 — Load Only What Matches Your Starting Point)

| Starting Point | Sub-Skill | CLI Entry |
| :--- | :--- | :--- |
| **From scratch (`design.json` -> fab pack)** | [`skills/design/SKILL.md`](./skills/design/SKILL.md) | `python scripts/run_pipeline.py --spec design.json --out-dir build` |
| **Review an existing / production `.kicad_pcb`** | [`skills/audit/SKILL.md`](./skills/audit/SKILL.md) | `python scripts/run_pipeline.py --audit-only board.kicad_pcb` |
| **Route an existing already-placed `.kicad_pcb`** | [`skills/route/SKILL.md`](./skills/route/SKILL.md) | `python scripts/run_pipeline.py --route-only board.kicad_pcb --out build` |

## When NOT to Use (Scope Guardrails)

- **Circuit simulation / SPICE analysis** (transient waveforms, Bode plots, analog bias design) — use a circuit simulator or analog design skill first.
- **Full-wave 3D EM / > 6 GHz RF & microwave cavities** — `calc_impedance.py` uses closed-form microstrip/CBCPWG approximations, not a 3D field solver.
- **Very large BGA (> 256-ball) & HDI/DDR4/PCIe auto-design** — audit existing `.kicad_pcb` files only; native BGA fan-out (`dog-bone` + 6L+ VIP via `routing.astar.enable_vip`) supports packages up to **256 balls (`>= 0.80 mm` pitch)**. Experimental `length_groups` byte-lane tuning (`scripts/_routing/ddr_tuning.py`) is scoped strictly to a **single DDR3 (`FBGA-96`, `0.8 mm` pitch) + `<= 256`-ball host** (no DDR4, fly-by topology, or VTT termination). Use KiCad GUI or commercial EDA for > 256-ball / `< 0.80 mm` pitch BGAs, microvia/HDI fan-out, and DDR4/PCIe designs. Best suited for 2–6 layer embedded/IoT/FPGA carrier boards with fine-pitch QFNs/LQFPs, ≤ 256-ball BGAs, and high-speed interfaces (USB 2.0, 100M/1G Ethernet, HDMI/TMDS, CAN-FD, LVDS, SPI, RF 50 Ω).
- **Panelization or rigid-flex 3D mechanical bend envelopes** — use KiKit/KiBot for panelization; placement heuristics assume planar rigid PCBs.

## Built-In Pure Python Capabilities Matrix

All core design, routing, zone refill, and verification stages run **zero-dependency Pure Python stdlib** + local KiCad (`kicad-cli` / headless `pcbnew`) without external MCP servers:

| Task Category | Primary Engine | Implementation Notes |
| :--- | :--- | :--- |
| **Stackup Impedance & DRU/PRO** | `scripts/calc_impedance.py` | Pure Python stdlib microstrip / CBCPWG, `jlc-4l-{3313,2116}` / `jlc-6l-{3313,2116,7628}` + custom `resources/stackups/*.json`, 12-class SSOT, per-rail outer/inner power widths (`power_rail_widths`) |
| **AMD/Xilinx FPGA Multi-Unit Pinouts** | `scripts/import_pkg_pinout.py` | Converts `*pkg.txt` into multi-unit `.kicad_sym` + `--emit-contract-stub` with real electrical types |
| **Scaffold / Multipage SCH / Deep Check** | `scripts/scaffold_kicad.py --validate --deep` | Official single/multi-unit `.kicad_sym`/`.kicad_mod` (with cross-version aliases), optional `--sch-multipage` (`schematic.multipage`) |
| **Constraint-Aware Placement** | `scripts/optimize_placement.py` | Deterministic FD/SA/GA + breathing gap + 0-overlap legalization + SHA-256 cache |
| **Built-In A\* / BGA / River-Route Engine** | `scripts/route_astar.py` (`auto` default), `route_corridor.py`, `polish_routes.py` | Zero-Java A\* router (native ≤ 256-ball BGA dog-bone + 6L+ VIP, fine-pitch courtyard & 2-pass diff-pair river-routing, 45° U-trombone, layer-aware power routing + parallel power vias, auto `SI-003` sweep, `--no-power-widening`) |
| **Experimental DDR3 Byte-Lane Tuning** | `scripts/_routing/ddr_tuning.py` | `length_groups` trombone/meander tuning with `>= 3W` clearance & `package_delay_mm` (single DDR3 FBGA-96 `0.8 mm` + `<= 256`-ball host only; no DDR4/fly-by/VTT) |
| **Auto Power Split Islands** | `scripts/_routing/auto_island.py` | Post-routing Voronoi + flood-fill + bridge inner-layer split islands (`auto_island: true` over `background: true`, `<= 30` verts) |
| **BOM/LCSC & CPL Orientation Audits** | `scripts/_pipeline/bom_audit.py`, `cpl_orientation.py`, `resources/jlcpcb_rot_table.json` | Offline `BOM-001` (format/missing/footprint conflict), opt-in `--check-lcsc-online` (`BOM-002`, 24h cache), SSOT rotation table + `jlcpcb_rot_offset` (`CPL-001`) + `fab/cpl_orientation_check.svg` |
| **Copper Pour Refill (`filled_polygon`)** | Headless `pcbnew.ZONE_FILLER` / `kicad-cli` | Automatic in `run_pipeline.py`; manual fallback: press `B` in KiCad PCB Editor |
| **Closed-Loop Gate, Gerber & Review Bundle** | `scripts/run_pipeline.py`, `scripts/kicad_gate.py`, `scripts/audit_si_emc.py`, `scripts/validate_gerbers.py` | Parallel `kicad-cli` ERC/DRC + AST connectivity + `SI-001`..`SI-008` (incl. cross-series AC-coupling `SI-002`) + `PI-001` + 6-point RS-274X/Excellon verifier + `--export-review-bundle` (`reports/review_bundle.json`) |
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
| **4-Layer High-Speed / USB / ETH / RF** | 4-Layer (`jlc-4l-3313` or `jlc-4l-2116`) | [high_speed_4layer.kicad_dru](./resources/high_speed_4layer.kicad_dru) | [high_speed_rf_emc_rules.md](./references/high_speed_rf_emc_rules.md) | `--mode jlcpcb-4l-highspeed` |
| **6-Layer High-Speed / FPGA / BGA** | 6-Layer (`jlc-6l-3313` / `jlc-6l-2116` / `jlc-6l-7628`, auto `SI-006`) | [high_speed_4layer.kicad_dru](./resources/high_speed_4layer.kicad_dru) | [high_speed_rf_emc_rules.md](./references/high_speed_rf_emc_rules.md) | `--mode jlcpcb-6l-highspeed` |
| **50 Ω RF / Antenna Feed (CBCPWG)** | 4/6-Layer (`jlc-4l-3313` / `jlc-6l-3313` / custom JSON) | [rf_50ohm.kicad_dru](./resources/rf_50ohm.kicad_dru) | [high_speed_rf_emc_rules.md](./references/high_speed_rf_emc_rules.md) | `--mode jlcpcb-4l-highspeed` |
| **High-Voltage Creepage / Isolation** | 2/4-Layer (custom `resources/stackups/*.json`) | [high_voltage_creepage.kicad_dru](./resources/high_voltage_creepage.kicad_dru) | [high_speed_rf_emc_rules.md](./references/high_speed_rf_emc_rules.md) | `--mode power-motor-emc` |
| **Motor Driver / SMPS Buck** | 2 or 4-Layer (Star Ground) | [power_motor_emc.kicad_dru](./resources/power_motor_emc.kicad_dru) | [high_speed_rf_emc_rules.md](./references/high_speed_rf_emc_rules.md) | `--mode power-motor-emc` |

## Canonical NetClass Contract (Single Source of Truth)

All `.kicad_dru` templates, `calc_impedance.py --emit-dru`, `scaffold_kicad.py`, and reference guides MUST use **only** these 12 canonical NetClass identifiers (single source of truth: `scripts/_scaffold/netclasses.py`):

| NetClass | Purpose | Typical Nets / Constraints |
| :--- | :--- | :--- |
| `DEFAULT` | Default low-speed signals | General GPIO, I2C, UART, status LEDs |
| `POWER` | Power rails and ground | `GND`, `+3V3`, `+5V`, `+12V`, `+24V`, `VM`, `VCC`, motor/SMPS trunks |
| `RF_50` | 50 Ω single-ended RF/antenna traces | `RF_ANT`, `ANT_FEED`; microstrip or `--mode cpwg` + `3W` clearance |
| `DIFF_PAIR` | Generic impedance-controlled differential pairs | Generic differential pairs; `skew <= 0.5 mm` |
| `USB_DIFF` | 90 Ω USB differential pairs | `USB_D_P`/`USB_D_N`, `D+`/`D-`; `<= 0.5 mm` target (`1.0 mm` max ceiling), `3W` clearance |
| `ETH_DIFF` | 100 Ω Ethernet differential pairs | `ETH_TX_P`/`N`, `ETH_RX_P`/`N`; `<= 0.5 mm` target (`1.5 mm` ceiling), `>= 1.5–2.0 mm` MagJack isolation |
| `TMDS_DIFF` | 100 Ω HDMI/DVI TMDS differential pairs | `TMDS_CLK_P`/`N`, `TMDS_D0..D2_P`/`N`; `skew <= 0.15 mm`, `3W` clearance |
| `CAN_DIFF` | 120 Ω CAN / CAN-FD differential pairs | `CAN_H`/`CAN_L`, `CANH`/`CANL`; `skew <= 1.0 mm`, common-mode symmetric routing |
| `LVDS` | 100 Ω low-voltage differential signaling pairs | `LVDS_*_P`/`N`; `skew <= 0.25 mm`, `3W` clearance |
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
- **v0.7.0 Flags & Verifiers**: Pass `--sch-multipage` (or set `schematic.multipage: true | "auto"` in `design.json`) to emit multi-page hierarchical schematics (`banks` / `power` / `peripherals`). Pass `--export-review-bundle` to write `<out-dir>/reports/review_bundle.json` (`schema_version="1.0"`). Standalone Gerber/drill verification: `python ./scripts/validate_gerbers.py <gerber_dir_or_zip> --json` (6-point pure-stdlib RS-274X + Excellon check, also invoked automatically during `_stage_export`).
- **v0.7.1 Flags & Contract Fields**: Use `--check-lcsc-online` (with optional `--lcsc-cache <path>`, 24h TTL) to enable opt-in stdlib LCSC status/stock checks (`BOM-002`); use `--strict-cpl` to promote `CPL-001` rotation-review advisories to warnings; inspect `fab/cpl_orientation_check.svg` and override any part with `jlcpcb_rot_offset` in `design.json` (SSOT: `resources/jlcpcb_rot_table.json`). Layer-aware power routing & parallel power via stitching are enabled by default; pass `--no-power-widening` for baseline regression comparison. Experimental `length_groups` (`name`, `reference_net`, `members`, `tolerance_mm`, `min_amplitude_mm`, `package_delay_mm`) enables single DDR3 `FBGA-96` byte-lane trombone tuning with `>= 3W` foreign clearance.
- **Subsequent runs on the same `--out-dir`**: Automatically runs **Forward ECO** (`sync_eco.py`), preserving unlocked component coordinates and surviving copper tracks/vias/pours, while automatically syncing `locked: true` pose updates and pruning stale copper touching moved pads.

### 2. AI Automated Repair Loop (`pipeline_report.json`)

When `run_pipeline.py` exits `1`, inspect `<out-dir>/reports/pipeline_report.json`:
- **`iron_laws`**: Check `erc_zero_errors`, `routed_100_percent` (`drc_unconnected_count == 0` & `ast_incomplete_nets == 0`), `drc_zero_errors`, and `si_emc_zero_unwaived` (`SI-001`..`SI-008`, `PI-001`).
- **`repair_suggestions`**: Read exact `[x, y]` coordinates and suggested actions:
  - Adjust `placement.groups`, `locked`, `routes`, `buses` (`corridor_offset_mm`, `free_bridge_refs`), or `JMP*` in `design.json`.
  - When `BOM-001`/`BOM-002` flags missing/malformed/conflicting LCSC IDs or `CPL-001` flags unverified rotation, fix `lcsc` or set `jlcpcb_rot_offset` in `design.json` and review `fab/cpl_orientation_check.svg`.
  - When `PI-001` reports power copper necking or insufficient via capacity, widen the trace/pour bridge, add parallel stitching vias, or refine optional `fab.inner_copper_oz`, `fab.rail_currents_a`, and `fab.max_current_density_a_mm2` budgets (or record a targeted waiver).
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
- Passing ERC/DRC and static `SI-001`..`SI-008` heuristics does **not** replace human sign-off on critical power loops, high-voltage creepage, thermal copper spreading, or RF impedance before fabrication.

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


## Existing board review and design iteration

- To review an existing project, run `python scripts/run_pipeline.py --audit-only board.kicad_pcb`. Optional `--bom`, `--cpl` and `--rail-currents` inputs provide assembly and power data. Review inferred settings and skipped checks in `reports/review_bundle.json`.
- For a design contract, start with `python scripts/run_pipeline.py --spec design.json --validate-only`. Resolve preflight errors before placing or routing.
- Built-in reusable blocks (`blocks` field in `design.json`, stored under `resources/blocks/`): `buck_1v0_tlv62569`, `buck_1v8_tlv62569`, `buck_3v3_2a`, `can_rs485_transceiver`, `diy_5v_check_header`, `esp32_min_sys`, `i2c_pullups`, `ldo_1v8_1v0`, `ldo_3v3_ams1117`, `usb_c_5v_cc`, `usb_c_power_esd`.
- Iterate with `--skip-preview` and read `reports/actionable_fixes.txt`. Check the full reports for electrical and manufacturing decisions. Leave caching enabled for an unchanged generated project or pass `--no-cache` to reproduce the full run.
- Run the final pass with previews and `--export-dir`. Confirm the iron laws, return-path checks, and manufacturing outputs before handing the files to fabrication.
