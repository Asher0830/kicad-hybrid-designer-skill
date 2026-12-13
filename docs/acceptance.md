# Acceptance Criteria, Reference Benchmarks & Honest Boundaries

This document defines when a board generated or audited by `kicad-hybrid-designer` is considered **ready for fabrication review**, along with the exact limits of automated checks and real measured benchmarks.

---

## 1. The 4 Automated Iron Laws (`scripts/run_pipeline.py`)

A board reaches `"status": "passed"` (`"all_passed": true`) in `reports/pipeline_report.json` **only when all 4 automated Iron Laws pass simultaneously** under live `kicad-cli`:

| # | Iron Law | Report Field (`iron_laws.*`) | Pass Condition |
| :---: | :--- | :--- | :--- |
| **1** | **ERC Zero Errors** | `erc_zero_errors` | `kicad-cli sch erc` reports `error_count == 0` (or PCB-only mode explicitly skips schematic) |
| **2** | **100% Routed** | `routed_100_percent` | `kicad-cli pcb drc` reports `unconnected_items == 0`, AST `connectivity.py` reports `incomplete_nets == 0`, and `same_layer_shorts == 0` |
| **3** | **DRC Zero Errors** | `drc_zero_errors` | `kicad-cli pcb drc` reports `error_count == 0` against the target `.kicad_dru`, and `diy-water-wash` single-sided `B.Cu` guardrails report `0` errors |
| **4** | **SI / EMC Zero Unwaived Errors** | `si_emc_zero_unwaived` | `audit_si_emc.py` reports `0` unwaived errors (`0` unwaived warnings too when `--si-strict` / `verification.si_strict` is enabled); every waiver in `verification.waivers` must carry a non-empty engineering `reason` |

> **Offline CI Mode (`--skip-kicad-cli`)**: When `kicad-cli` is absent or `--skip-kicad-cli` is passed, `run_pipeline.py` runs deep validation, AST connectivity, DIY guardrails, and `audit_si_emc.py`, and records `"status": "partial_no_kicad"` (`"all_passed": false`) so offline runs never falsely claim live ERC/DRC clearance.

---

## 2. Generic Fallback Symbol ERC Boundary

`scaffold_kicad.py` automatically scans local KiCad `.kicad_sym` libraries to embed real single-unit symbols and insert `power:PWR_FLAG` on undriven `power_in` rails. However, when:
- Local KiCad symbol libraries are absent (`--no-kicad-lib` or headless CI without KiCad installed), or
- A symbol is multi-unit (`unit > 1`, e.g., dual op-amps or segmented MCUs; use Scenario B `import_schematic.py` + `run_pipeline.py --preserve-sch` for existing multi-unit schematics, or dedicated bank-splitting symbol importers planned for `v0.4.1`),

`scaffold_kicad.py` gracefully falls back to generic rectangular box symbols whose pins are typed `passive`.
- Any fallback is recorded in `pipeline_report.json` under `iron_laws.erc_zero_errors.symbol_fallbacks`.
- **ERC Limitation in Fallback Mode**: Because all fallback pins are marked `passive`, `kicad-cli sch erc` **cannot** catch `power_pin_not_driven` or output-to-output driver conflicts on those parts. Always inspect fallback components manually or provide single-unit official `Lib:Symbol` IDs.

---

## 3. ESP32 Single-Sided DIY Reference Board Verification

### A. One-Command Closed-Loop Pass (`demo/reference_esp32_closed_loop.json`)

```bash
python ./scripts/run_pipeline.py \
  --spec ./demo/reference_esp32_closed_loop.json \
  --out-dir ./_esp32_build \
  --export-dir ./_esp32_build/fab
```

Verified on **Windows 11 / Python 3.14 / KiCad 10.0 `kicad-cli`** (using official KiCad footprint and symbol libraries):
- **Iron Law #1 (ERC)**: `0` errors, `0` warnings, `0` symbol fallbacks
- **Iron Law #2 (Routed)**: `drc_unconnected_count = 0`, `ast_incomplete_nets = 0`, `same_layer_shorts = 0`
- **Iron Law #3 (DRC)**: `0` errors against `diy_water_wash.kicad_dru`, `0` single-sided `B.Cu` guardrail errors
- **Iron Law #4 (SI/EMC)**: `0` errors, `0` warnings (`45°` chamfer polish eliminated bends; `RF_ANT_KEEPOUT` preserved)
- **Delivered DIY Pack**: `etch_mirror_B_Cu.pdf` (1:1 mirrored), `esp32_diy_closed_loop.drl`, `esp32_diy_closed_loop-drl_map.pdf`, `diy_jumper_list.md`, `diy_jumper_list.csv`, `esp32_diy_closed_loop.step`, `esp32_diy_closed_loop_schematic.pdf`

### B. 3-Way Placement Comparison (`demo/run_comparison.py`)

Measured with `python ./demo/run_comparison.py --seeds 10` on `demo/reference_esp32_diy.json` (`27` components, `10` locked mechanical/ESP32/header parts, `120 mm × 85 mm`, single-sided `B.Cu`, `diy_water_wash.kicad_dru`, live KiCad 10 `kicad-cli pcb drc`):

| Method | HPWL (mm) | Crossings | Overlaps | Jumpers Needed | KiCad DRC Unconnected | DRC Errors | Time (s) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Random Placement (median of 10 seeds) | 1258.8 | 33 | 0 | 21 | 21 | 12 | 0.10 |
| Manual Baseline | 692.6 | 2 | 0 | 10 | 10 | 0 | 0.00 |
| `optimize_placement.py --mode zero-jumper --seed 42` | 686.5 | 1 | 0 | 11 | 11 | 0 | 1.02 |

**Observations**:
- Compared to the 10-seed random median, `optimize_placement.py` reduced wirelength by **45.5%** (`1258.8 → 686.5 mm`), cut rat's-nest crossings from **33 → 1** (`-97.0%`), halved single-sided unroutable jumpers (`21 → 11`), and eliminated all `12` placement-induced DRC errors in **1.02 s**.
- Compared to a careful human baseline (`692.6 mm`, `2` crossings), the optimizer slightly improved both HPWL and crossings while keeping `0` overlaps and `0` DRC errors. Note that the remaining `10–11` unrouted edges in the naive planar grid router reflect physical single-layer `+5V`/`GND` star congestion (where `1.85 mm` power traces + `0.65 mm` DIY clearance require explicit `free_bridge_refs`, `JMP*` jumpers, or a 2-layer board).

### C. 4-Layer High-Speed Reference Board (`demo/reference_4l_highspeed_eth.json`, `v0.4.0`)

```bash
python ./scripts/run_pipeline.py \
  --spec ./demo/reference_4l_highspeed_eth.json \
  --out-dir ./_4l_build \
  --export-dir ./_4l_build/fab
```

Verified on an **ESP32-S3 + W5500 + USB-C + 100M Ethernet** 4-layer reference design (`43` components, `0.50 mm` fine-pitch QFN/LQFP packages, `3` impedance-controlled differential pairs) running **built-in Pure-Python A\* (`--routing-strategy astar`)** with zero external Java/FreeRouting or MCP dependencies on **Windows 11 / Python 3.14 / KiCad 10.0 `kicad-cli`**:
- **Total End-to-End Pipeline Runtime**: **`61.6 s`**
- **Iron Law #1 (ERC)**: `0` errors
- **Iron Law #2 (Routed)**: `drc_unconnected_count = 0`, `ast_incomplete_nets = 0`, `same_layer_shorts = 0`
- **Iron Law #3 (DRC)**: `0` errors against `high_speed_4layer.kicad_dru`
- **Iron Law #4 (SI/EMC)**: `0` errors, `0` warnings
- **Differential Pairs & Topology**: `ETH_RX` skew `0.258 mm` (`<= 1.5 mm`), `ETH_TX` skew `0.165 mm` (`<= 1.5 mm`), `USB_D` skew `0.000 mm` (`<= 1.0 mm`) via alternate-layer `B.Cu` coupled routing with `9` GND return stitching vias (`399` segments, `109` vias)

---

## 4. Honest Failure Modes & `--lock` / Manual Intervention Cases

Automated scripts cannot solve every physical layout constraint silently. Below are **3 real failure modes** where `--lock` or manual intervention is required:

1. **Unconstrained Connectors / RF Modules Pulled Inward (`--lock` required)**
   - *Failure*: Running `optimize_placement.py` without `"locked": true` or `--lock J_PWR,J_ESP_L,J_ESP_R` pulls board-edge headers and ESP32 antenna modules toward the board centroid to minimize HPWL, breaking mechanical alignment and violating RF keepout placement.
   - *Intervention*: Lock all mechanical headers, mounting holes, and antenna modules via `"locked": true` in `design.json` or `--lock ...` before running placement.
2. **Dense Single-Sided Planar Non-Planarity (Topology / Jumper Intervention)**
   - *Failure*: On 1-layer `B.Cu` DIY boards with intersecting power trunks (`+5V`, `GND`) and wide `0.8 mm` / `1.8 mm` etch rules, no placement can achieve 0 jumpers if GPIO pin ordering forces crossovers (as seen in the `11` remaining edges in `reference_esp32_diy.json` under a pure 0-via grid router).
   - *Intervention*: Swap MCU GPIO pin assignments in `design.json` to match header order, route signals under `10.16 mm` axial resistors (`free_bridge_refs`), add explicit `JMP*` wire bridges, or switch `board.layers` to `2`.
3. **Unfilled Declarative Copper Pours (`pours` vs `filled_polygon`)**
   - *Failure*: `scaffold_kicad.py` and `sync_eco.py` emit declarative `(zone ...)` pour boundaries without precomputing KiCad's thermal-spoke `filled_polygon` geometry. If a net (`GND`) relies solely on a copper pour for connectivity, `kicad-cli pcb drc` and `connectivity.py` will report `unconnected_items` until zones are filled.
   - *Intervention*: Run `run_pipeline.py` (which executes headless `pcbnew.ZONE_FILLER` / `kicad-cli pcb drc --refill-all-zones` automatically) or open the board in KiCad PCB Editor and press **`B`** to refill copper zones before running `kicad_gate.py`.

---

## 5. Scope Guardrails (`v0.4.0`)

Out of scope for `v0.4.0`: SPICE circuit simulation, full-wave 3D EM field solving (`> 6 GHz`), automated BGA / large-FPGA (`> 256`-ball) / HDI / DDR4 / PCIe fanout (audit existing `.kicad_pcb` files only), panelization or rigid-flex 3D bend envelopes (use KiKit / KiBot), and from-scratch multi-unit `.kicad_sym` generation (use Scenario B `import_schematic.py` + `run_pipeline.py --preserve-sch` for existing schematics; dedicated multi-unit symbol bank splitting is planned for `v0.4.1`).

---

## 6. JLCPCB SMT CPL Orientation Notice (`v0.2.4`)

Offline `pcb_ast` CPL fallback inverts KiCad Y-down coordinates (`-y_mm`) to match `kicad-cli pcb export pos`. Because KiCad and JLCPCB footprint zero-degree conventions differ for some ICs/diodes/connectors, always inspect component orientation in the JLCPCB 3D assembly preview before ordering.
