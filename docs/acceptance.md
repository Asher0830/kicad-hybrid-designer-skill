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
- A symbol is multi-unit (`unit > 1`, e.g., dual op-amps or arbitrary segmented MCUs outside AMD/Xilinx `*pkg.txt` pinout imports handled by `import_pkg_pinout.py`; use Scenario B `import_schematic.py` + `run_pipeline.py --preserve-sch` for other existing multi-unit schematics),

`scaffold_kicad.py` gracefully falls back to generic rectangular box symbols whose pins are typed `passive`.
- Any fallback is recorded in `pipeline_report.json` under `iron_laws.erc_zero_errors.symbol_fallbacks`.
- **ERC Limitation in Fallback Mode**: Because all fallback pins are marked `passive`, `kicad-cli sch erc` **cannot** catch `power_pin_not_driven` or output-to-output driver conflicts on those parts. Always inspect fallback components manually or provide single-unit official `Lib:Symbol` IDs.

---

## 3. Reference Board Verification (`demo/` & `tests/fixtures/`)

### A. One-Command Closed-Loop Pass (`tests/fixtures/reference_esp32_closed_loop.json`)

```bash
python ./scripts/run_pipeline.py \
  --spec ./tests/fixtures/reference_esp32_closed_loop.json \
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

Measured with `python ./demo/run_comparison.py --seeds 10` on `tests/fixtures/reference_esp32_diy.json` (`27` components, `10` locked mechanical/ESP32/header parts, `120 mm × 85 mm`, single-sided `B.Cu`, `diy_water_wash.kicad_dru`, live KiCad 10 `kicad-cli pcb drc`):

| Method | HPWL (mm) | Crossings | Overlaps | Jumpers Needed | KiCad DRC Unconnected | DRC Errors | Time (s) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Random Placement (median of 10 seeds) | 1258.8 | 33 | 0 | 21 | 21 | 12 | 0.10 |
| Manual Baseline | 692.6 | 2 | 0 | 10 | 10 | 0 | 0.00 |
| `optimize_placement.py --mode zero-jumper --seed 42` | 686.5 | 1 | 0 | 11 | 11 | 0 | 1.02 |

**Observations**:
- Compared to the 10-seed random median, `optimize_placement.py` reduced wirelength by **45.5%** (`1258.8 → 686.5 mm`), cut rat's-nest crossings from **33 → 1** (`-97.0%`), halved single-sided unroutable jumpers (`21 → 11`), and eliminated all `12` placement-induced DRC errors in **1.02 s**.
- Compared to a careful human baseline (`692.6 mm`, `2` crossings), the optimizer slightly improved both HPWL and crossings while keeping `0` overlaps and `0` DRC errors. Note that the remaining `10–11` unrouted edges in the naive planar grid router reflect physical single-layer `+5V`/`GND` star congestion (where `1.85 mm` power traces + `0.65 mm` DIY clearance require explicit `free_bridge_refs`, `JMP*` jumpers, or a 2-layer board).

### C. 4-Layer High-Speed Reference Board (`tests/fixtures/reference_4l_highspeed_eth.json`, `v0.7.0`)

```bash
python ./scripts/run_pipeline.py \
  --spec ./tests/fixtures/reference_4l_highspeed_eth.json \
  --out-dir ./_4l_build \
  --export-dir ./_4l_build/fab \
  --export-review-bundle
```

Verified on an **ESP32-S3 + W5500 + USB-C + 100M Ethernet** 4-layer reference design (`43` components, `0.50 mm` fine-pitch QFN/LQFP packages, `3` impedance-controlled differential pairs) running **built-in Pure-Python A\* (`--routing-strategy astar`)** with zero external Java/FreeRouting or MCP dependencies on **Windows 11 / Python 3.14 / KiCad 10.0.8 `kicad-cli`**:
- **Total End-to-End Pipeline Runtime**: **`66.389 s`** (routing `55.4 s`, preview `3.3 s`, `--no-cache`)
- **Iron Law #1 (ERC)**: `0` errors
- **Iron Law #2 (Routed)**: `drc_unconnected_count = 0`, `ast_incomplete_nets = 0`, `same_layer_shorts = 0`
- **Iron Law #3 (DRC)**: `0` errors against `high_speed_4layer.kicad_dru` (with per-pair skew rules)
- **Iron Law #4 (SI/EMC/PI)**: `0` errors, `2` warnings (`2` `SI-003` missing return-via warnings, **`0` `PI-001` warnings** — down from `4` warn / `32` info via `fab.rail_currents_a` + physics-based noise reduction)
- **Differential Pairs, Recovery & Gerber Gate**: `0` `SI-001`/`SI-002` errors (`436` segments, `121` vias); Gerber export unchanged (previously verified `passed=True`, `159` drill hits, `0` duplicates via `--export-fab-pack`)

### D. Flagship Multi-Tier Showcase Suite (`v0.7.0`, KiCad 10.0.8)

| Demo | Stackup / Dimensions | Complexity | Runtime / Geometry | Verified Verification Gate |
| :--- | :--- | :--- | :---: | :--- |
| `demo/demo1_diy_pwm_driver/design.json` | 1-Layer `diy-water-wash` (`80 × 60 mm`) | `21` components, `14` nets, `1` locked route | `7.234 s` (`96` segs, `0` vias) | All 4 Iron Laws passed (`ERC=0`, `Unconn(DRC=0, AST=0)`, `DRC=0`, `SI=(0, 0)`, `PI-001=0`, `validate_deep=(0, 0)`) |
| `demo/demo2_stm32_data_logger/design.json` | 4-Layer `jlcpcb-4l-highspeed` (`jlc-4l-3313`, `95 × 70 mm`) | `63` components, `45` nets, `3` pours | `30.709 s` (`506` segs, `132` vias) | All 4 Iron Laws passed (`ERC=0`, `Unconn(DRC=0, AST=0)`, `DRC=0`, `SI=(0, 0)`, **`PI-001=0`**, down from `8`) |
| `demo/demo3_artix7_fpga_carrier/design.json` | 6-Layer `jlcpcb-6l-highspeed` (`jlc-6l-3313`, `90 × 70 mm`) | `102` components, `51` nets, **0 handwritten routes**, `auto_island: true` | `85.529 s` (`1,078` segs, `327` vias) | All 4 Iron Laws passed (`ERC=0`, `Unconn(DRC=0, AST=0)`, `DRC=0`, `SI=(0, 15 PI-001)`, down from `74`, `0` `SI-001`/`SI-002`/`SI-003`) |
| `demo3` (`--sch-multipage --skip-preview`) | 6-Layer `jlcpcb-6l-highspeed` (`jlc-6l-3313`, `90 × 70 mm`) | `102` components, `51` nets, `4` hierarchical `.kicad_sch` sheets | `81.798 s` (`1,071` segs, `321` vias) | All 4 Iron Laws passed (`ERC=0`, `Unconn(DRC=0, AST=0)`, `DRC=0`, `SI=(0, 11 PI-001)`, down from `77`) |

> *Demo 3 (`v0.7.0`): `0` handwritten routes — `enable_vip: true` BGA fan-out, 2-pass TMDS differential-pair river-routing, and `In3.Cu` split power islands (`+1V0` `30` verts / `19` ties, `+1V8` `30` verts / `17` ties over `+3V3` `background: true`, `0` `VAL-POUR-002` errors) are all generated automatically. Pass `--symbols-dir ./demo/demo3_artix7_fpga_carrier/symbols` alongside `<KICAD_SYMBOLS_DIR>` when running standalone.*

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

## 5. Scope Guardrails (`v0.7.0`)

Out of scope for `v0.7.0`: SPICE circuit simulation, full-wave 3D EM field solving (`> 6 GHz`), very large / ultra-fine-pitch BGA (`> 256`-ball or `< 0.80 mm` pitch) / HDI / DDR4 / PCIe fanout (native BGA fan-out supports ≤ 256-ball `>= 0.80 mm` pitch with 6L+ VIP; DDR3 byte-lane length-matching is deferred to `v0.7.1`; larger BGAs/HDI are audit-only), panelization or rigid-flex 3D bend envelopes (use KiKit / KiBot), and arbitrary from-scratch multi-unit `.kicad_sym` generation outside supported importers (AMD/Xilinx `*pkg.txt` pinouts are supported via `import_pkg_pinout.py`; for other multi-unit schematics, use Scenario B `import_schematic.py` + `run_pipeline.py --preserve-sch`).

---

## 6. JLCPCB SMT CPL Orientation Notice (`v0.2.4`)

Offline `pcb_ast` CPL fallback inverts KiCad Y-down coordinates (`-y_mm`) to match `kicad-cli pcb export pos`. Because KiCad and JLCPCB footprint zero-degree conventions differ for some ICs/diodes/connectors, always inspect component orientation in the JLCPCB 3D assembly preview before ordering.
