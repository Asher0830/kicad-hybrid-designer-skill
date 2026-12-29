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

### E. `v0.7.1` Five-Board Closed-Loop Verification (Ubuntu 24.04 / Python 3.12 / KiCad 10.0.9)

All runs executed end-to-end with `run_pipeline.py --no-cache` under live KiCad **10.0.9** (`kicad-cli` + headless `pcbnew`), zero Java/FreeRouting:

| Target | Stackup / Mode | Runtime | Segs / Vias | 4 Iron Laws (`ERC/Unconn/DRC/SI`) | `BOM-001` / `CPL` / Gerber |
| :--- | :--- | ---: | :---: | :---: | :--- |
| `demo1_diy_pwm_driver` | 1L `diy-water-wash` (`80 × 60 mm`) | `8.611 s` | `96 / 0` | `0 / 0 / 0 / (0, 0)` | DIY etch pack + `review_bundle.json`, `PI-001=0` |
| `demo2_stm32_data_logger` | 4L `jlcpcb-4l-highspeed` (`95 × 70 mm`) | `50.026 s` | `506 / 132` | `0 / 0 / 0 / (0, 0)` | `40/63` LCSC (`8` active missing warn, `0` err), CPL SVG OK, Gerber `passed=True` |
| `reference_4l_highspeed_eth` | 4L `jlcpcb-4l-highspeed` (`85 × 55 mm`) | `98.203 s` | `436 / 121` | `0 / 0 / 0 / (0, 2)` | `42/43` LCSC (`0` err/`0` warn), CPL SVG OK, Gerber `passed=True`, `PI-001=0` |
| `demo3_artix7_fpga_carrier` | 6L `jlcpcb-6l-highspeed` (`90 × 70 mm`) | `154.156 s` | `1,100 / 331` | `0 / 0 / 0 / (0, 8*)` | `98/102` LCSC (`U1` missing warn), CPL SVG OK, Gerber `passed=True`, **`+5V` parallel vias `+5`** |
| `demo3` (`--sch-multipage --skip-preview`) | 6L `jlcpcb-6l-highspeed` (`90 × 70 mm`) | `126.567 s` | `1,096 / 332` | `0 / 0 / 0 / (0, 8*)` | `4` `.kicad_sch` sheets, `ERC=0`, **`+5V` parallel vias `+5`** |
| `demo3` (`--no-power-widening --skip-preview`) | 6L baseline regression control | `138.339 s` | `1,079 / 321` | `0 / 0 / 0 / (0, 11*)` | Baseline `PI-001=11` (`+5V:trace_neck=4`, `+5V:via_capacity=3`, `+1V0:trace_neck=2`, `+3V3:trace_neck=2`) |

> *Demo 3 `PI-001` progression: `15` (`v0.7.0`, KiCad 10.0.8) → `11` (`v0.7.1`, `--no-power-widening`) → **`8`** (`v0.7.1`, 7.1F enabled). With 7.1F enabled, **all 4 `+5V` `In2.Cu` narrow inner traces (including `23.41 mm`) were eliminated**, `+3V3` `In2.Cu` shrunk `14.20 mm -> 3.04 mm`, and `+5V` `via_capacity` dropped `3 -> 2` (5 parallel `+5V` vias added); remaining items are `+1V0:trace_neck=3`, `+1V0:pour_neck=1`, `+3V3:trace_neck=2`, `+5V:via_capacity=2` (congested transitions skipped safely).*
>
> *Full regression suite (Ubuntu 24.04 / Python 3.12 / KiCad 10.0.9): `Ran 424 tests in 406.869s` — **`423` passed, `1` skipped (`test_live_freerouting_v26_hybrid_4layer_qfn_all_4_iron_laws`: `FREEROUTING_JAR` not set), `0` failed, `0` errors**.*

---

## v0.7.1 repair checkpoint

The five board cases, nine OS and Python combinations, KiCad 8/9/10, Bandit and CodeQL completed successfully on the repair checkpoint. [GitHub Actions run](https://github.com/Asher0830/kicad-hybrid-designer-skill-dev/actions/runs/51893103879)

## v0.7.2 acceptance measurements

All runs below were executed on the same Windows host with local KiCad **10.0.8** (`kicad-cli` + headless `pcbnew`) and Python **3.14.6**, using `demo/run_acceptance.py` (`--no-cache --export-review-bundle`).

### Demo 3 Cold-Run Speed Comparison (same machine vs `v0.7.1` commit `083175b`)

| Build | Elapsed | Top 3 `stage_timings_s` | `ERC / Unconn / DRC / SI` | `PI-001` |
| :--- | ---: | :--- | :---: | :---: |
| `v0.7.1` baseline (`083175b`) | `142.156 s` | `zone_refill: 78.938 s`, `routing: 22.281 s`, `verification: 19.703 s` | `0 / 0 / 0 / (0, 7)` | `7` |
| `v0.7.2` current (latest solo cold run, `--no-cache`) | **`50.684 s`** (**`-64.3%`**) | `zone_refill: 18.839 s`, `routing: 17.241 s`, `verification: 7.332 s` | `0 / 0 / 0 / (0, 2)` | **`2`** |
| `v0.7.2` `demo3-multipage` (`--no-cache --skip-preview`) | `88.312 s` | `zone_refill: 35.047 s`, `routing: 25.828 s`, `verification: 15.782 s` | `0 / 0 / 0 / (0, 2)` | **`2`** |

The paired `demo/compare_acceptance.py` run against `v0.7.1` (`142.156 s`) measured `86.907 s` (`-38.9%`, exit `0`, exceeding the `>= 30%` target). On the latest solo cold run (`--no-cache`, full preview overlapped with export, no `--skip-preview`), Demo 3 measured `50.684 s` (`-64.3%`, `zone_refill: 18.839 s`, `preview: 0.0 s` wall-time overhead; Demo 3 retains `0.45 mm` vias). Concurrent preview + export execution eliminated preview wall-time overhead, and non-background zone outline protection plus high-current split-plane routing cut Demo 3 `zone_refill` from `78.938 s` down to `35.063 s` (paired run) / `18.839 s` (latest solo run). Remaining Demo 3 `PI-001` items are two congested `+5V` `F.Cu<->B.Cu` single-barrel transitions (`[174.25, 106.25]` and `[174.25, 120.75]`).

### Demo 2, Reference 4-Layer, Demo 4 & Demo 5

- **`demo2_stm32_data_logger`**: `PASS` (`48.313 s`, `ERC=0`, `Unconn(DRC=0, AST=0)`, `DRC=0`, `SI(err=0, warn=0)`, `SI-007=0`, direct `--audit-only` passed).
- **`reference_4l_highspeed_eth`**: `PASS` (`92.235 s`, `ERC=0`, `Unconn(DRC=0, AST=0)`, `DRC=0`, `SI(err=0, warn=2 [SI-003])`, `SI-007=0`, direct `--audit-only` passed).
- **`demo4_fpga_ddr3l_carrier`**: `PASS` (**`32.501 s`**, cold run `--no-cache`, `routing: 10.733 s`, `zone_refill: 9.649 s`, `verification: 5.110 s`, `export: 6.002 s`, `preview: 0.0 s` [overlapped with export, not `--skip-preview`]; `578` segs, `191` vias, `39` footprints, `54` nets). All 4 Iron Laws passed (`ERC=0`, `Unconn(DRC=0, AST=0)`, `DRC=0`, `SI(err=0, warn=0, info=0)`, **`SI-007=0`**, **`PI-001=0`**). `DDR3L_BYTE0` routed **11/11** and matched to **`skew=0.0846 mm`** (`48.7806`–`48.8652 mm`, `within_limit=true` vs `0.25 mm` target). Fabrication pack passed: `BOM-001` (`36/39` LCSC, `0` err/`0` warn), `CPL-001` (`0` err/`0` warn, `cpl_orientation_check.svg` generated), and `gerber_validation` (`passed=true`, `errors=[]`). Uses JLCPCB 6L VIPPO via (`0.35 mm` pad / `0.15 mm` drill / `0.10 mm` annular ring), `0.12 mm` inner escape stubs on `< 0.95 mm` BGAs, and elevated fine-pitch BFS pop budgets (`pref_pops=2000`, `fallback_pops=1200`).
- **`demo5_fpga_sfp_frontier`**: Preflight honestly reports the unsupported large-BGA (`> 256` balls) and multi-drop fly-by DDR/VTT topology without hanging or emitting a passing fabrication pack.
- **Built-in subcircuit blocks (`resources/blocks/`)**: All **11** blocks (including `usb_c_power_esd`, `ldo_1v8_1v0`, and `can_rs485_transceiver`) pass contract expansion, deep validation, and live KiCad 10 scaffold/ERC smoke checks (`tests/test_blocks_v072.py`).
- **Full regression suite (Windows / Python 3.14.6 / KiCad 10.0.8)**: `Ran 446 tests in 447.444s` — **`445` passed, `1` skipped (`FREEROUTING_JAR` not set), `0` failed, `0` errors** (including `test_power_routing_v071` with isolated `APPDATA`/`LOCALAPPDATA`/`KICAD_CONFIG_HOME`/`XDG_CONFIG_HOME`).

## v0.7.3 acceptance measurements

- **Full regression suite (Windows / Python 3.14.6 / KiCad 10.0.8)**: `python -m unittest discover -s tests` -> **`Ran 463 tests in 456.707s` — `462` passed, `1` skipped (`FREEROUTING_JAR` not set), `0` failed, `0` errors** (`compileall` exit `0`, `AST > 120: 0 []`).
- **Exam B (`1226 demo/2`, 4L `65 × 45 mm` STM32H7, 98 components)**:
  - `run_pipeline.py --spec design.json --validate-only`: immediately emits **`VAL-ROUTE-002`** warning (`98 components, 3 fine-pitch ICs, 401 pins in 29.2 cm^2; 3.35 comps/cm^2, 13.7 pins/cm^2`) with 3-option remediation (`allow_in2_short_routing=true`, enlarge outline, or upgrade to 6L).
  - `audit_si_emc.py --pcb stm32h7_comms_board.kicad_pcb --pro stm32h7_comms_board.kicad_pro`: `SI-007` **`split_plane_crossings` dropped `3` -> `0`** (`errors`: `4` -> `1`, only real `USB_D` skew remains).
- **New v0.7.3 test suites**:
  - `tests/test_v073_rules.py` (7.3A: own-PTH exemption vs foreign PTH/split-plane, `0.20mm` courtyard `POWER` neckdown DRU + outer widening).
  - `tests/test_si002_cmc_and_pi_branch.py` (7.3D: 4-pin CMC `DLW21SN900SQ2` bridging + USB `1.0 mm` limit inheritance, `PI-001` leaf micro-load downgrade & trunk preservation).
  - `tests/test_v073_density_and_speed.py` (7.3B: `VAL-ROUTE-002`, `allow_in2_short_routing` `<= 8 mm` non-GND escape, `ZONE_FILLER` timeout guard, targeted incremental reroute).
  - `tests/test_route_only_and_skills.py` (7.3C: `--route-only` non-destructive routing + `skills/{design,audit,route}/SKILL.md` line limits and `.claude-plugin/` v0.7.3 manifests).

## v0.7.5 acceptance measurements

- **Boss Demo 6 (`demo/demo6_spartan7_ddr3l_devboard/design.json`, Ubuntu 24.04 / Python 3.12 / KiCad 10.0.9, `--no-cache`)**:
  - **Single-page (`demo/run_acceptance.py demo6`)**: `PASS` in **`79.038 s`** (`routing: 57.972 s`, `verification: 8.997 s`, `zone_refill: 6.571 s`, `export: 4.836 s`, `preview: 0.0 s`, `0` PathFinder rip-up rounds; `1,872` segs, `377` vias, `94` components / `98` footprints, `124` nets, `0` handwritten routes). All 4 Iron Laws passed with zero waivers (`ERC=0/0`, `Unconn(DRC=0, AST=0)`, `DRC=0`, `SI(err=0, warn=0, info=0, waived=0)`, `SI-007=0`, `PI-001=0`).
  - **Dual DDR3L byte-lane tuning**: `DDR3L_BYTE0` **11/11** matched to **`0.1238 mm`** (`48.4586`–`48.5824 mm`, `within_limit=true`); `DDR3L_BYTE1` **11/11** matched to **`0.0860 mm`** (`48.9277`–`49.0137 mm`, `within_limit=true`), both `<= 0.25 mm`.
  - **Auto-island & fab pack**: `In3.Cu` generated `2` islands (`+1V0`, `+1V35`, max `30` vertices, `0` `VAL-POUR-002` errors). `BOM-001` passed (`87/94` valid LCSC, `0` err/`0` warn), `CPL-001` passed (`0` err/`0` warn, `cpl_orientation_check.svg` generated), and `gerber_validation` passed (`411` drill hits, `min_diam_mm=0.15`, `oob=0`, `duplicates=0`).
  - **Multi-page (`demo6-multipage`, `--sch-multipage --skip-preview`)**: `PASS` in **`74.448 s`** across `4` hierarchical `.kicad_sch` sheets (`routing: 54.436 s`, `verification: 9.060 s`, `zone_refill: 6.568 s`), `ERC=0/0`, `DRC=0`, `Unconn=0`, `SI=(0, 0, info=0, waived=0)`, `PI-001=0`, `SI-007=0`, `DDR3L_BYTE0` `0.1238 mm`, `DDR3L_BYTE1` `0.0860 mm`, Gerber `passed=true`.
  - **Non-regression (KiCad 10.0.9, `demo/run_acceptance.py`)**: `demo4` `PASS` in **`25.837 s`** (`routing: 10.526 s`, `zone_refill: 7.378 s`, `verification: 3.871 s`; `583` segs, `189` vias, `SI=(0, 0, info=0, waived=0)`, `PI-001=0`, `SI-007=0`, `DDR3L_BYTE0` **`0.0702 mm`**, `44.8924`–`44.9626 mm`, `219` drill hits); `demo3` `PASS` in **`35.015 s`** (`zone_refill: 14.370 s`, `routing: 9.142 s`, `verification: 6.339 s`; `847` segs, `297` vias, **`PI-001=1`** down from `2`, `SI-007=0`, `317` drill hits).
  - **Full regression suite (Ubuntu 24.04 / Python 3.12 / KiCad 10.0.9)**: `python3 -m unittest discover -s tests -p "test_*.py"` -> **`Ran 502 tests in 184.249s` — `501` passed, `1` skipped (`FREEROUTING_JAR` not set), `0` failed, `0` errors** (`compileall` exit `0`, `OVER_120: 0 []`).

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
