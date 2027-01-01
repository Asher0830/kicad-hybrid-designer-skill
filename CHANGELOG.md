# Changelog

All notable changes to `kicad-hybrid-designer` are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.7.6] - 2026-12-31

### Added & Changed
- **7.6A — Preflight Gaps & SI-002 Dual-Metric Parity (`_validate_geometry.py`, `_validate_circuits.py`, `_validate_schema.py`, `deep_validate.py`, `audit_si_emc.py`, `usb_c_power_esd.json`, `symbols.py`)**:
  - `VAL-MECH-002`: included `mounting_holes[]` as locked exact 16-gon courtyards on `F.Cu`/`B.Cu` to catch mounting-hole overlaps with locked connectors/headers during preflight.
  - `VAL-CKT-008`: added duplicate `power_out` detection using flattened KiCad `.kicad_sym` electrical types (including `(extends ...)` parent symbols), catching dual `VCAP` and dual-regulator conflicts in `< 1 s`; relaxed `VAL-CKT-003/005/007` reference regexes for underscore designators (`U_FLASH`, `R_CC1`, `C_HSE1`, `Y_HSE`).
  - `SI-002`: added `--skew-metric {main,kicad_total,both}` (default `both`), always emitting both `skew_main_mm` and `skew_total_kicad_mm` and enforcing the stricter bound in `both` mode to eliminate disagreements with KiCad DRC.
  - Updated `resources/blocks/usb_c_power_esd.json` to KiCad 10 separate pin names (`A1, A4, A9, A12, B1, B4, B9, B12, SH`), `nc: ["A8", "B8"]`, and symmetric `USBLC6-2SC6` pin ordering (`1/6=USB_D_N`, `3/4=USB_D_P`), with backwards-compatible merged-pin aliases in `symbols.py` for KiCad 8/9.
- **7.6B — Incremental Repair, Routing Guardrails, NPTH DRU & Windows Zone Refill (`cache.py`, `repair_only.py`, `run_pipeline.py`, `astar.py`, `polish.py`, `calc_impedance.py`, `high_speed_4layer.kicad_dru`, `actionable_fixes.py`)**:
  - Fixed incremental `--resume-from routing` zeroing bug where empty `stage_placement.kicad_pcb` overwrote existing copper; added `--repair-only <pcb>` (with `--pcb-only` fast loop) preserving clean copper and auto-triggered when `1..5` residual unconnected nets remain after Stage 3.5.
  - Added high-pin-count A* `max_expansions` floor guardrail (`20,000` with explicit warning) and `top_slow_nets` (Top-5 elapsed time & rip-up counts) diagnostics.
  - Added general large PTH/NPTH antipad void avoidance (`>= 0.80 mm` holes expanded `0.45 mm`, e.g., USB-C `SH` oval lugs) and forward parallel diff-pad pre-bridging to prevent `SI-007` crossings, plus `_clean_short_power_via_stubs` in `polish.py` to remove `< 0.15 mm` narrow `POWER` stubs inside same-net via pads.
  - Added `Same-Footprint NPTH Locating Hole Clearance` (`min 0.15mm`, `A.Parent == B.Parent`) DRU rule eliminating false `0.1944 mm` `hole_clearance` violations on standard USB-C 16P footprints.
  - Tightened default Windows `ZONE_FILLER` timeout to `30s` with workspace-local writable temp config dir and top-priority `[ZONE_UNFILLED_WARNING]` in `actionable_fixes.txt` when falling back to in-memory `kicad-cli --refill-zones`.
- **7.6C — High-Pin-Count MCU Extraction & STM32H5 Block (`mcu_extract.py`, `scaffold_kicad.py`, `stm32h5_lqfp144_min_sys.json`)**:
  - Added `scaffold_kicad.py --extract-mcu-sym <Lib:Symbol>` resolving `(extends ...)` parent symbols, auto-splitting `VCAP1/VCAP2`, classifying power rails, and emitting default decoupling caps.
  - Added verified `resources/blocks/stm32h5_lqfp144_min_sys.json` reference block.
- **7.6D — KiCad 10 String-Net Forward ECO, Zone Refill Invalidation & A\* Guardrail (`forward.py`, `cache.py`, `run_pipeline.py`, `astar.py`, `test_v077_eco_kicad10_fixes.py`)**:
  - Fixed Forward ECO for KiCad 10 string `(net "NAME")` format (`_collect_pcb_nets_compat`, `_parse_net_ref`), restoring missing `(net_name ...)` on kept copper pour zones (preventing `<no net>` zones and mass `0.0000 mm` DRC clearance violations) and eliminating false `"pins"` diffs across unchanged footprints.
  - Updated `_extract_fp_pad_boxes_and_nets` in `cache.py` to read KiCad 10 2-tuple string pad nets.
  - Cleared stale `filled_polygon` entries after copper-modifying routing so `zone_refill` always refills planes cleanly; added unlocked-copper stripping before full reroutes, preserved clean copper when no geometry changed and all nets are connected, and added a 45% copper-churn guardrail falling back from incremental reroute to clean full reroute when global plane nets are affected.
  - Added high A\* budget guardrail warning (`budget_warnings`) when combining `grid_mm <= 0.16` with `max_expansions >= 200000` (or `>= 300000`).

## [0.7.5] - 2026-12-29

### Added & Changed
- **Boss Demo 6 (`demo/demo6_spartan7_ddr3l_devboard/`)**:
  - Added a 6-layer `115 × 85 mm` (`jlcpcb-6l-highspeed` / `jlc-6l-3313`) Spartan-7 `XC7S25-1CSGA225C` + `MT41K256M16LY-107:N` dual 0.8 mm BGA devboard (`94` components / `98` footprints with 4 M3 mounting holes, `124` nets, `0` handwritten routes, `0` waivers).
  - Full 16-bit DDR3L interface (49 signals plus `DDR_ZQ`, `DDR_VREFCA`, `DDR_VREFDQ`) with both `DDR3L_BYTE0` (`0.1238 mm`, `48.4586`–`48.5824 mm`) and `DDR3L_BYTE1` (`0.0860 mm`, `48.9277`–`49.0137 mm`) length-matched `<= 0.25 mm`, HDMI-A TX + AC coupling caps (`C10`–`C17`), USB-C + `USBLC6-2SC6` + `ACM2012` CMC + `CP2102N` QFN-24, 4-rail `TLV62569` buck tree + `In3.Cu` `auto_island` (`+1V0`, `+1V35` over `+3V3` background), `W25Q64` QSPI flash, `100 MHz` oscillator, JTAG, and RGMII header.
  - Live KiCad 10.0.9 acceptance (`--no-cache`): single-page `PASS` in `79.038 s` (`1,872` segs, `377` vias, `0` rip-up rounds) and 4-sheet multi-page `PASS` in `74.448 s`, with `ERC=0/0`, `Unconn(DRC=0, AST=0)`, `DRC=0`, `SI=(0, 0, info=0, waived=0)`, `PI-001=0`, `SI-007=0`, `BOM-001` (`87/94` valid LCSC, `0` err/`0` warn), `CPL-001` (`0` err/`0` warn), and `gerber_validation` (`411` drill hits, `min_diam_mm=0.15`, `oob=0`, `duplicates=0`).
- **Dual-BGA Routing, DDR3L Tuning & Power/Silkscreen Refinements**:
  - `scripts/_routing/bga_fanout.py`: inner-ring-first sorting, tightened diff-edge proximity guard (`1.15 * pitch`), and partner-BGA-only `F.Cu` preference on `ring_idx == 1` VIP balls so local passives (`DDR_ZQ`/`DDR_VREFCA`) escape cleanly via inner layers.
  - `scripts/_routing/astar.py`: tier priority `F.Cu B2B -> bga_local -> b2b -> other`, length-group channel spacing penalty with `turn_pen_45 <= 0.05`, split/widened unobstructed inner power trunk sub-spans, parallel power via clustering, and courtyard neckdown fallback.
  - `scripts/_routing/ddr_tuning.py`: skip unconnected multi-island nets (`_connected_group_lengths`), `orig_seg` 3W clearance guard, and tighter target tolerances (`0.50 * tol` / `0.60 * tol`).
  - `scripts/calc_impedance.py`: 6-layer `LOGIC` track width set to `0.15 mm`.
  - `scripts/_placement/silkscreen.py` & `scripts/_pipeline/actionable_fixes.py`: collision-free Reference label placement and root-cause-first diagnostics with hotspot pin counts and 4L-to-6L guidance.
- **Acceptance, Docs & Tests**:
  - Wired `demo6` / `demo6-multipage` and `demo6_acceptance_issues` into `demo/run_acceptance.py`, added `tests/test_demo6_boss.py` and `demo/demo6_spartan7_ddr3l_devboard/README.md`, and restructured `README.md` / `README.zh-TW.md` with default-to-advanced flow and Demo 6 renders (`docs/images/demo6_boss_6l_ddr3l_{top,bottom}.png`).
  - Non-regression under KiCad 10.0.9: `demo4` `PASS` (`25.837 s`, `DDR3L_BYTE0` `0.0702 mm`, `PI-001=0`, `SI-007=0`); `demo3` `PASS` (`35.015 s`, `PI-001=1`, `SI-007=0`).
  - Full regression suite: `502` tests (`501` passed, `1` skipped [`FREEROUTING_JAR`], `0` failed, `0` errors; `compileall` exit `0`, `AST > 120: 0 []`).

## [0.7.3] - 2026-12-27

### Added & Changed
- **7.3A — Exam B Dual Rule Fixes (`scripts/_pipeline/return_path.py`, `scripts/calc_impedance.py`, `resources/high_speed_4layer.kicad_dru`, `scripts/_routing/astar.py`)**:
  - `SI-007` now exempts pad-launch gaps fully inside a net's own `thru_hole` pad antipad (corner diagonal / drill radius `+ 0.45 mm`, `bool(before) != bool(after)` launch-only guard), while still flagging foreign PTH cutouts and split-plane transitions. On Exam B (`1226 demo/2`, `stm32h7_comms_board.kicad_pcb`), `split_plane_crossings` dropped from **`3` -> `0`** (`errors`: `4` -> `1`).
  - Lowered `Fine-Pitch Power Pad Neckdown` from `0.25mm` to `0.20mm` in `scripts/calc_impedance.py` and `resources/high_speed_4layer.kicad_dru` (retaining `A.intersectsCourtyard('*')` as the last DRU rule), and added `widen_outer_power_outside_courtyard()` in `scripts/_routing/astar.py` for outer-layer `POWER` segments outside courtyards.
- **7.3B — 4L Density Preflight, `allow_in2_short_routing`, `ZONE_FILLER` Timeout Guard & Targeted Incremental Reroute (`scripts/_scaffold/`, `resources/contract.schema.json`, `scripts/_routing/astar.py`, `scripts/_pipeline/cache.py`, `scripts/run_pipeline.py`)**:
  - Added `VAL-ROUTE-002` high-density 4-layer preflight warning (confirmed on Exam B `design.json`: `98 components, 3 fine-pitch ICs, 401 pins in 29.2 cm^2; 3.35 comps/cm^2, 13.7 pins/cm^2`) recommending `allow_in2_short_routing=true`, larger outline, or 6L.
  - Added opt-in `routing.astar.allow_in2_short_routing` allowing `<= 8 mm` non-HS/non-diff/non-power escapes on a non-GND `In2.Cu` plane in 4L boards (`try_in2_short_route()`).
  - Added `ZONE_FILLER` timeout guard (`routing.zone_refill_timeout_sec` / `KICAD_ZONE_REFILL_TIMEOUT_SEC`, clamped 10–300 s, `ISLAND_REMOVAL_MODE_ALWAYS`, explicit timeout diagnostic).
  - Added `compute_incremental_reroute_targets()` and `_prepare_incremental_reroute()` to preserve unaffected routed nets and only rip up/reroute moved, colliding, or incomplete nets on ECO iterations.
- **7.3C — `--route-only` Standalone Entry & 3-in-1 Modular Skill Split (`scripts/_pipeline/route_only.py`, `scripts/run_pipeline.py`, `skills/{design,audit,route}/SKILL.md`, `.claude-plugin/`, `SKILL.md`)**:
  - Added `run_pipeline.py --route-only <board.kicad_pcb>` (`--contract`, `--out`/`--out-dir`, `--enable-vip`, `--skip-preview`) to route an already-placed PCB into a separate output directory without modifying the source board.
  - Split user-facing guidance into `skills/design/SKILL.md` (`<= 150` lines), `skills/audit/SKILL.md` (`<= 120` lines, incl. Design Review triage guidance that does not force existing production boards to zero all warnings), and `skills/route/SKILL.md` (`<= 120` lines); registered all three in `.claude-plugin/plugin.json` and bumped manifests to `0.7.3`.
- **7.3D — Real-Board Audit Precision (`scripts/audit_si_emc.py`, `scripts/_pipeline/power_integrity.py`)**:
  - `SI-002` now bridges 4-pin common-mode chokes (`L*`/`T*`/`FL*`/`CMC*`, e.g., `DLW*`/`ACM*`) across diff continuation chains and inherits the strictest named interface skew limit (e.g., USB `1.0 mm`).
  - `PI-001` adds a leaf micro-load branch heuristic (`branch_load_heuristic`) downgrading narrow branches feeding pull-up resistors (`>= 1 kΩ`), indicator LEDs, or single-pin tiny monitors to `info` and excluding them from rail `peak_current_density_a_mm2`/`max_est_temp_rise_c`, while keeping trunk warnings conservative.
- **7.3E — Regression Verification (`tests/test_v073_rules.py`, `tests/test_si002_cmc_and_pi_branch.py`, `tests/test_v073_density_and_speed.py`, `tests/test_route_only_and_skills.py`)**:
  - `python -m compileall -q scripts tests`: exit `0`; `AST > 120: 0 []` across all `scripts/**/*.py`.
  - Full suite (`python -m unittest discover -s tests`): **`Ran 463 tests in 456.707s — OK (skipped=1)`** (`462` passed, `1` skipped [`FREEROUTING_JAR`], `0` failed, `0` errors).

## [0.7.2] - 2026-12-26

- Add the PCB-only review entry point (`--audit-only`), read-only `SI-007` (split-plane crossings) and `SI-008` (return stitching vias) checks, and compact `actionable_fixes` summaries (`<= 30` lines).
- Refined `SI-007` to avoid classifying single-ended `DEFAULT` `*_N` nets (e.g., `CAN1_TERM_N`) as differential pairs and to forgive pairs of overlapping local via antipads on continuous reference planes while still flagging 3+ via slots and plane transitions.
- Add a validation-only command (`--validate-only`) and track generated inputs for safe cache reuse across audit and routing changes.
- Run independent native fabrication exports in parallel (`max_workers=5`) and overlap preview rendering with export when all four Iron Laws pass; Demo 3 cold-run (`--no-cache`, preview overlapped with export, no `--skip-preview`) improved from `142.156 s` to `86.907 s` (`-38.9%` paired `compare_acceptance.py`) and `50.684 s` (`-64.3%`) on the latest solo run (`PI-001: 7 -> 2`).
- Protect non-background inner-plane zone outlines during split-plane recovery, route high-current split rails off inner planes first, cap recovery A* expansions (`15000`), and polish recovered traces to eliminate sharp `SI-001` bends.
- Enable VIP fan-out for `< 0.95 mm` pitch BGAs (deferring poured-less power escapes and fine-pitch signal escapes so neighboring VIP vias can land first), use `0.12 mm` inner escape stubs with higher BFS pop budgets (`pref_pops=2000`, `fallback_pops=1200`) on `< 0.95 mm` BGAs, add diagonal `< 0.45 mm` BFS escape steps, prioritize `length_groups` nets in A*, and add `0.25 mm` partial meander + `2W` fallback passes in `ddr_tuning.py`.
- Update `jlcpcb-6l-highspeed` board design rules to support `0.35 mm` pad / `0.15 mm` drill (`0.10 mm` annular ring) VIPPO vias and lower `Low-Voltage Reference Plane Clearance` in `resources/high_speed_4layer.kicad_dru` to `0.15 mm` so VIP vias on `0.80 mm` pitch BGAs retain copper webs and satisfy `>= 0.250 mm` hole clearance.
- Converge `demo4_fpga_ddr3l_carrier` (`32.501 s` cold run `--no-cache`, preview overlapped with export, `ERC=0`, `Unconn(DRC=0, AST=0)`, `DRC=0`, `SI=(0, 0, 0 info)`, `SI-007=0`, `PI-001=0`, `DDR3L_BYTE0` **11/11** routed at `48.7806`–`48.8652 mm`, **`skew=0.0846 mm`**, BOM/CPL/Gerber passed) and retain explicit preflight reporting for unsupported large-BGA or multidrop DDR designs (`demo5_fpga_sfp_frontier`).
- Isolate `APPDATA`/`LOCALAPPDATA`/`KICAD_CONFIG_HOME`/`XDG_CONFIG_HOME` in `test_compute_rail_power_widths_and_pro_kicad10_drc` and filter benign Windows wxWidgets registry stderr noise (`unittest`: `Ran 446 tests in 447.444s`, `445` passed, `1` skipped [`FREEROUTING_JAR`], `0` failed).
- Add named built-in blocks (`buck_1v0_tlv62569`, `buck_1v8_tlv62569`, `buck_3v3_2a`, `usb_c_power_esd`, `ldo_1v8_1v0`, `can_rs485_transceiver`) bringing `resources/blocks/` to 11 validated blocks (`tests/test_blocks_v072.py`).
- Run KiCad 10 acceptance on Ubuntu with native `pcbnew` bindings. Keep the KiCad 8 and 9 container checks.

## [0.7.1] - 2026-12-24

### Added
- **7.1A — Offline & Opt-In Online BOM / LCSC Audit (`scripts/_pipeline/bom_audit.py`, `kicad_gate.py`, `run_pipeline.py`)**:
  - Offline `BOM-001` checks `C<digits>` LCSC format, missing IDs on active parts, and conflicting same-LCSC footprint/value assignments (exempting mechanical/functional label parts sharing the same footprint).
  - Opt-in stdlib `--check-lcsc-online` (`BOM-002`) with 24h TTL JSON cache (`--lcsc-cache`) and graceful degradation (`online_check_skipped`) on timeout/network failure.
- **7.1B — JLCPCB CPL Rotation Table SSOT, `CPL-001` & Orientation SVG (`resources/jlcpcb_rot_table.json`, `scripts/_pipeline/cpl_orientation.py`, `fab_pack.py`)**:
  - Consolidated package rotation offsets into `resources/jlcpcb_rot_table.json` (most-specific rules first, `needs_3d_review` flags) with per-component `jlcpcb_rot_offset` override support.
  - Added `CPL-001` audit (`--strict-cpl` promotes review advisories to warnings) and pure-Python `fab/cpl_orientation_check.svg` visual verification chart (red Pin 1 dot, blue 0-deg post-offset arrow, orange review box).
- **7.1C — Cross-Series AC-Coupling Capacitor `SI-002` Skew Merging (`scripts/audit_si_emc.py`)**:
  - Added `analyze_diff_pair_skews()` tracing 2-pin series AC-coupling capacitors and 0-ohm jumpers across differential continuation pairs while excluding parallel terminations and power/GND nets; emitted top-level `diff_pair_skews` in audit JSON.
- **7.1D — Experimental DDR3 Byte-Lane Length-Group Tuning (`scripts/_routing/ddr_tuning.py`, `resources/contract.schema.json`, `scripts/_scaffold/contract.py`)**:
  - Added optional Contract v2 `length_groups` (`name`, `reference_net`, `members`, `tolerance_mm`, `min_amplitude_mm`, `package_delay_mm`).
  - Reuses `BoardRouter` chamfered trombone & uniform meander geometry with `>= 3W` foreign-segment clearance enforcement and clean rollback on congested nets (scoped strictly to single DDR3 `FBGA-96` 0.8 mm pitch + `<= 256`-ball host; no DDR4/fly-by/VTT).
- **7.1F — Layer-Aware Power Track Width & Parallel Power Via Stitching (`scripts/calc_impedance.py`, `scripts/_routing/common.py`, `scripts/_routing/astar.py`, `scripts/_routing/bga_fanout.py`, `route_astar.py`, `run_pipeline.py`)**:
  - Persists per-rail outer (`1.0 oz`) and inner (`0.5 oz`) IPC-2221 widths under `.kicad_pro` `kicad_hybrid_designer.power_rail_widths` (verified zero warnings under KiCad 10.0.9 `kicad-cli pcb drc`).
  - Adds outer-layer cost biasing for power trunks, post-route `widen_inner_power_trunks()`, and non-BGA `stitch_parallel_power_vias()` (with `--no-power-widening` baseline toggle).
  - Demo 3 live KiCad 10.0.9 comparison: **`PI-001` reduced from `11` (`--no-power-widening`, `15` in `v0.7.0`) to `8`**, eliminating **4/4 `+5V` `In2.Cu` narrow inner traces (incl. `23.41 mm`)** and adding **5 parallel `+5V` stitching vias** with `0` ERC/Unconn/DRC/SI errors.
- **7.1E — Claude Plugin Manifest & Documentation Sync (`.claude-plugin/plugin.json`, `.claude-plugin/marketplace.json`)**:
  - Added `.claude-plugin/` manifests enabling `/plugin marketplace add Asher0830/kicad-hybrid-designer-skill`.
  - Synced `README.md`, `README.zh-TW.md`, `docs/acceptance.md`, `SKILL.md`, and `AGENTS.md` with KiCad 10.0.9 verified results.
  - Full regression suite (Ubuntu 24.04 / Python 3.12 / KiCad 10.0.9): `Ran 424 tests in 406.869s` — **`423` passed, `1` skipped (`test_live_freerouting_v26_hybrid_4layer_qfn_all_4_iron_laws`: `FREEROUTING_JAR` not set), `0` failed, `0` errors**.

## [0.7.0] - 2026-12-24

### Added
- **Track 7A — Canonical 12-Class NetClass SSOT, Expanded Stackups, DRU Templates & Footprint Aliases (`scripts/_scaffold/netclasses.py`, `scripts/calc_impedance.py`, `scripts/_scaffold/footprints.py`, `resources/`)**:
  - Consolidated all NetClass definitions into `scripts/_scaffold/netclasses.py` as the 12-class single source of truth (adding `TMDS_DIFF`, `CAN_DIFF`, and `LVDS`), wired across contract schema, validation, impedance/DRU generation, routing, SI/EMC audit, docs, and tests.
  - Added `jlc-4l-2116`, `jlc-6l-2116`, and `jlc-6l-7628` stackups plus custom `resources/stackups/*.json` loading in `scripts/calc_impedance.py`.
  - Added `resources/rf_50ohm.kicad_dru` and `resources/high_voltage_creepage.kicad_dru` templates, and cross-version footprint library aliasing (`Connector_Video <-> Connector_HDMI`) in `scripts/_scaffold/footprints.py`.
- **Track 7B — Native BGA Fan-Out, Fine-Pitch River-Routing & Copper Cleanup (`scripts/_routing/bga_fanout.py`, `scripts/_routing/fine_pitch.py`, `scripts/_routing/astar.py`)**:
  - Added native pure-stdlib BGA fan-out supporting packages up to 256 balls (`>= 0.80 mm` pitch) with 4-quadrant dog-bone escape, optional 6L+ VIP (`routing.astar.enable_vip`), ring-0 outward stubs with `bga_escape_anchors`, `diff_edges`/`diff_sigs` dog-bone avoidance, checkerboard multi-layer escape across inner/bottom layers, and destination-aware preferred-side BFS escape.
  - Added fine-pitch courtyard track-vs-via clearance relaxation, 2-pass ordered differential-pair river-route bundle routing (`scripts/_routing/fine_pitch.py`), 45° chamfered U-trombone meander fallback, collinear overlap deduplication, same-net redundant copper & 1-hop acute hairpin pruning (protecting `prefanout_soft`, failed nets, true preloaded segment IDs, and pad-interior anchor contacts), `auto_island` `plane_nets_via_only`, PathFinder endpoint history-cost bumping, and unconditional final `SI-003` return-via sweep. (DDR3 byte-lane length-matching is deferred to `v0.7.1`.)
- **Track 7C — Auto Power Split Islands & Multi-Page Hierarchical Schematics (`scripts/_routing/auto_island.py`, `scripts/_scaffold/`, `scripts/scaffold_kicad.py`, `scripts/run_pipeline.py`)**:
  - Added post-routing, pre-refill inner-layer split power island generation (`auto_island: true` over `background: true` plane pours) using orthogonal Voronoi partitioning, flood-fill bridging, and AABB-culled greedy polygon simplification (`<= 30` vertices, `0` `VAL-POUR-002` errors).
  - Added hierarchical multi-page schematic generation via `--sch-multipage` / `schematic.multipage: true | "auto"` partitioning multi-unit ICs and circuitry into `banks`, `power`, and `peripherals` sub-sheets (smoke-tested on Demo 3: 4 valid `.kicad_sch` AST files).
- **Track 7D — Pure-Python Gerber/Excellon Verifier & Review Bundle (`scripts/validate_gerbers.py`, `scripts/_pipeline/review_bundle.py`, `scripts/run_pipeline.py`)**:
  - Added standalone and export-hooked 6-point RS-274X + Excellon `.drl` verifier supporting `%AM` multi-line aperture macros, `G36`/`G37` regions, `G85` oval drill slots, and directory / `fab_pack` / `.zip` inputs (`--json`, exit `0`/`1`).
  - Added `run_pipeline.py --export-review-bundle` emitting `<out-dir>/reports/review_bundle.json` (`schema_version="1.0"`, 15 summary keys).
- **Flagship Demo 3 Upgrade & Test Suites (`demo/demo3_artix7_fpga_carrier/design.json`, `tests/`)**:
  - Upgraded `demo/demo3_artix7_fpga_carrier/design.json` from 36 handwritten `routes` and handwritten `In3.Cu` polygons to **0 handwritten routes**, `TMDS_DIFF`, `routing.astar.enable_vip: true`, and `In3.Cu` `+1V0`/`+1V8` `auto_island: true` over `+3V3` `background: true` (`demo3` spec shrunk from ~3,991 to ~2,148 lines; `tests/test_demo_specs.py` updated accordingly).
  - Added 5 new test suites (`tests/test_netclasses_v070.py`, `tests/test_bga_fanout.py`, `tests/test_fine_pitch_courtyard.py`, `tests/test_auto_island.py`, `tests/test_validate_gerbers.py`) and updated import-hygiene allowlists in `tests/test_scaffold_kicad.py` (`netclasses`) and `tests/test_v020_phase5.py` (`validate_gerbers`).
  - **KiCad 10.0.8 Compatibility & Closed-Loop Hardening**:
    - Version-aware KiCad library sorting (`10.x` before `9.x`/`7.x`) in `scripts/_scaffold/footprints.py` and `scripts/_scaffold/symbols.py`, plus KiCad 10 string `(net "<name>")` support across `scripts/_routing/auto_island.py` and `scripts/_eco/common.py`.
    - Replaced class-wide differential `skew` rules in `resources/high_speed_4layer.kicad_dru` with per-pair skew rules emitted by `scripts/calc_impedance.py`.
    - Updated `scripts/_pipeline/power_integrity.py` (`eff_nw = nw * parallel_webs` in `_check_pour_necks`, `zones`-gated `is_trunk`), and filtered empty Gerber/mask/zero-drill blockers in `scripts/run_pipeline.py` when `not require_routed or routing_skipped`.
    - Added true stepped/cross-shaped closed `F.CrtYd`/`B.CrtYd` polygon extraction (`courtyard_polys`, `has_real_courtyard`, `fp_circle` 16-gon) in `scripts/_routing/common.py` and exact polygon courtyard intersection in `scripts/_routing/astar.py`, resolving KiCad 10 DRU `"Fine-Pitch Pad Fanout Clearance"` false positives while keeping track-vs-via courtyard relaxation intact.
    - Hardened `scripts/_routing/astar.py` (`_prune_redundant_same_net_copper` preloaded width, cycle-chord pruning on `failed_nets`, octilinear Pass 4 Subcase B + Subcase C dog-leg; PathFinder via-blocker scoring using `"at"`, non-failed diff-pair protection, monotonic quality-key acceptance; `route_residual_2via_escape` stitch-via relocation and VIP multi-layer awareness; `place_gnd_stitch_near` duplicate-via guard), `scripts/_routing/bga_fanout.py` (`fp_courtyards` fallback and `pad_layer`-aware escape stubs), and `scripts/_routing/auto_island.py` (4-neighbor bridge stroke).
    - Added per-rail `fab.rail_currents_a` budgets to `demo1`, `demo2`, `ref4l`, and `demo3` contracts (leaving `fab.power_current_a` and `astar.py` unchanged) and physics-based `PI-001` noise reduction in `scripts/_pipeline/power_integrity.py` (submerged-trace exclusion, inner-layer escape-via stub exemption, single-tie plane pocket filtering using true narrow-run length `_measure_narrow_run_len_mm`, minor secondary fill-fragment skipping, parallel dual-plane current sharing, and active/long trunk gating in `_build_layer_components`).
    - Added `tests/test_power_integrity.py` coverage for all 4 new `PI-001` noise-reduction behaviors.
  - Flagship Demo 3 & cross-tier live verification on **Windows 11 / Python 3.14 / KiCad 10.0.8** (`--no-cache`, zero handwritten routes on Demo 3, all 4 Iron Laws `all_passed == True`):

| Target | Wall Time | Segs / Vias | 4 Iron Laws (`ERC/Unconn/DRC/SI`) | Key Highlights |
| :--- | ---: | :---: | :---: | :--- |
| `demo1_diy_pwm_driver` (1L) | `7.234 s` | `96 / 0` | `0 / 0 / 0 / (0, 0)` | `validate_deep=(0, 0)`, `PI-001=0` |
| `demo2_stm32_data_logger` (4L) | `30.709 s` | `506 / 132` | `0 / 0 / 0 / (0, 0)` | `4` diff pairs (`skew=0`), **`PI-001=0`** (down from `8`) |
| `reference_4l_highspeed_eth` (4L) | `66.389 s` | `436 / 121` | `0 / 0 / 0 / (0, 2)` | `0` `SI-001`/`SI-002`, `2` `SI-003` warnings, **`PI-001=0`** (down from `4` warn / `32` info) |
| `demo3_artix7_fpga_carrier` (6L) | `85.529 s` | `1,078 / 327` | `0 / 0 / 0 / (0, 15*)` | `bga_fanout` + TMDS river-routed (`skew=0`) + `auto_island`, **`PI-001=15`** (down from `74`) |
| `demo3` (`--sch-multipage --skip-preview`) | `81.798 s` | `1,071 / 321` | `0 / 0 / 0 / (0, 11*)` | `4` `.kicad_sch` sheets, `ERC=0`, `0` DRC, `0` SI errors, **`PI-001=11`** (down from `77`) |

  - *Notes: `SI` reports `(unwaived_errors, unwaived_warnings)`; Demo 3 warnings (`15*`, `11*`) are genuine `PI-001` power-integrity advisories after adding per-rail `fab.rail_currents_a` budgets and physics-based noise reduction in `scripts/_pipeline/power_integrity.py` (`0` `SI-001`/`SI-002`/`SI-003` errors). `ref4l` has `0` `SI-001`/`SI-002`/`PI-001` and `2` `SI-003` warnings (`missing_return_vias=2`). Gerber export (`--export-fab-pack`) was untouched and previously verified via `validate_gerbers.py` (`passed=True`, `0` dup hits).*

## [0.6.0] - 2026-12-23

### Added
- **Pillar 1 — Pre-Flight Validation & Pinout Contract Stub Emitter (`scripts/import_pkg_pinout.py`, `scripts/_scaffold/`, `scripts/_pipeline/diagnostics.py`, `SKILL.md`)**:
  - Added `--emit-contract-stub` (`--ref`, `--value`, `--lib-id`, `--io-map`, `--power-map`) to `scripts/import_pkg_pinout.py`, allowing standalone or combined `.kicad_sym` + Contract v2 component stub generation with `power_groups`, disjoint `nc`, and `diff_pair_hints`.
  - Refactored courtyard and world-pad extraction in `scripts/_scaffold/_validate_schema.py`, `_validate_geometry.py`, and `deep_validate.py` with concave `F.CrtYd`/`B.CrtYd` polygon ring support (`_chain_courtyard_segments`, `_extract_footprint_courtyard_polys_from_ast`, `_polys_overlap_xy`).
  - Added lazy single-symbol `.kicad_sym` slice extraction (`_extract_symbol_slice`, `_LazySymLib`) in `scripts/_scaffold/symbols.py`, accelerating Demo 3 `run_deep_validation()` from `9.323 s` to `0.379 s` with real KiCad libraries (`0.067 s` with `--no-kicad-lib`).
  - Added pre-flight checks `VAL-ROUTE-001` (same-layer crossings, acute/non-45°/high-speed bends, foreign pad/NPTH intersections, diff-pair 3W), `VAL-POUR-002` (missing tie vias, higher-priority pour occlusion with trim direction, SMD-only power pad info), and `VAL-MECH-002` (rotated/concave courtyard overlap & board overhang calibration).
  - Forwarded `at_mm`, `target`, and `suggested_action` from deep validation errors into `repair_suggestions` in `scripts/_pipeline/diagnostics.py`, and documented the new hard rules and CLI flags in `SKILL.md`.
- **Pillar 2 — Pipeline Placement Cache, Resumability & Observability (`scripts/_pipeline/cache.py`, `scripts/_pipeline/__init__.py`, `scripts/run_pipeline.py`)**:
  - Recorded `stage_timings_s` across all 9 pipeline stages (`validate_deep`, `fab_rules`, `project_sync`, `placement`, `routing`, `zone_refill`, `verification`, `preview`, `export`).
  - Added `--preview-mode {on-pass,always,never}` (default `on-pass`, rendering top-only diagnostic PNG on `REOPTIMIZE_PLACEMENT` / `PLACEMENT_LOCKED_CONGESTION`).
  - Added SHA-256 Placement caching (`.cache/placement_<sha>.json`), `--resume-from {placement,routing,pour,verify}` with contract `pours` re-sync and structural-change fallback, and `--no-cache`.
- **Pillar 3 — A\* Router Fast-Path & Placement Early Stopping (`scripts/_routing/astar.py`, `scripts/_routing/common.py`, `scripts/_placement/solvers.py`)**:
  - Added `_node_vec_nl` node-set tracking, flat 2 mm spatial hash grids with epoch deduplication and expanded pad bounds (zero `_pad_overflow_all`), lazy static obstacle grids with rectangular bytearray slice fill and inline primitive (`aa_rect`/`circle`/`aa_oval`) pad distances, and single-bucket empty fast-paths in `_seg_ok_grid`.
  - Replaced hot-loop A\* structures with flat numeric per-layer arrays, `base_ng` pre-pruning, and per-cell companion/corridor penalty-rate caching; added staged PathFinder `round_cap`.
  - Added memoization in `RoutingRules` and `net_track_width`, orthogonal fast branches in `_board_to_pad_local` / `_dist_segment_to_aabb`, representative-net clearance bounds (`rep_nets`), and `seen_vxy` deduplication plus Euclidean lower-bound pruning in `_try_belly_inward_via` / `drop_plane_vias`.
  - Added SA/GA early stopping in `scripts/_placement/solvers.py` (15 stagnant windows/generations, `< 0.5%` improvement, zero overlaps/outline/keepout violations).
- **Pillar 4 — Public Static Obstacle Query API (`scripts/_routing/astar.py`)**:
  - Exposed `BoardRouter.static_cell_state(...)` and `BoardRouter.is_static_blocked(...)` returning cached static clearance states (`_STATIC_FREE`, `_STATIC_HARD_BLOCKED`, `_STATIC_PAD_OWNER`).
- **Tests & Measured Benchmarks (`tests/test_v060_preflight.py`, `tests/test_pipeline_cache.py`, `tests/test_astar_fastpath_parity.py`)**:
  - Added 3 test suites covering pinout stub emission, `VAL-ROUTE-001` / `VAL-POUR-002` / `VAL-MECH-002`, cache hit/invalidation/`--resume-from`/`--preview-mode`, SA/GA early stopping, static query API, and 1,400+ randomized `point_ok`/`seg_ok` fast-vs-exact parity queries (0 mismatches).
  - Full suite: `366` tests (`332` passed, `33` skipped, `0` failures; single local error on `test_scaffold_kicad.py:841` due to Ubuntu KiCad 7.0.11 `MountingHole_3.2mm_M3_Pad.kicad_mod` using `fp_text value` instead of `property "Value"`; passes `14/14` in KiCad-less CI simulation).
  - Full-preflight end-to-end benchmarks (`skip_kicad_cli=True, skip_preview=True, use_cache=False`; local VM has no `kicad-cli`, and Ubuntu KiCad 7.0.11 libs lack Demo 3 `J2`/`U2`/`L1..L3`):

| Board / Fixture | `no_kicad_lib` | Baseline | v0.6.0 Wall | Routing | `validate_deep` | Speedup / Note |
| :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| `reference_2l_blocks_demo.json` | `True` | `4.12 s` | `2.29 s` | `1.28 s` | `0.003 s` | `1.80×` (`rc=0`) |
| `t4_03_rf_eth_4layer.json` | `True` | `5.47 s` | `1.94 s` | `1.54 s` | `0.001 s` | `2.82×` (`rc=0`) |
| `reference_4l_highspeed_eth.json` | `False` | — | `28.13 s` | `25.19 s` | `0.148 s` | Warm placement cache `0.125 s` vs `1.759 s` (`14×`) |
| `demo2_stm32_data_logger` | `False` | `153.6 s` | `50.36 s` | `48.46 s` | `0.244 s` | `3.05×` |
| `demo3_artix7_fpga_carrier` | `False` | `630.5 s` | `99.22 s` | `96.00 s` | `0.346 s` | `6.35×` (`validate_deep`: `9.323 s` → `0.379 s` standalone) |

## [0.4.3] - 2026-12-14

### Fixed
- **Zero-Net / NPTH Ghost Segment & Via Guard (`scripts/_routing/astar.py`)**: Added `_is_routable_net()` / `_is_routable_pad()` guards across `deduplicate_close_pads()`, `BoardRouter.__init__` (`pours_by_net`, `all_nets`, `net_pads`), `_bridge_adjacent_same_side_pads()`, `run_close_pad_deduplication()`, `drop_plane_vias()`, `fanout_belly_power_pads()`, `commit_polyline()`, and `emit_to_pcb_ast()` so unconnected (`<no net>` / `""`) or `np_thru_hole` pads never emit orphaned tracks or vias while remaining active clearance obstacles.
- **Locked Declarative Route & Via Duplicate Fanout Skip (`scripts/_routing/astar.py`)**: Added `_via_reaches_layer()` and `_locked_pad_plane_vias()` in `BoardRouter` so `drop_plane_vias()` and `fanout_belly_power_pads()` skip pads already connected via preloaded locked copper to a locked via reaching the target plane/layer, eliminating `SI-001` duplicate vias/stubs on locked pins.
- **Active CMOS Oscillator `VAL-CKT-005` False Positive (`scripts/_scaffold/_validate_schema.py`, `_validate_circuits.py`, `deep_validate.py`, `scripts/scaffold_kicad.py`)**: Extended active oscillator detection to inspect `"oscillator:"` in `lib_id`/`symbol`/`footprint` as well as power + output symbol pin names (`sym_pin_names_by_ref`), skipping passive crystal load-cap warnings (`VAL-CKT-005`) and emitting a non-warning `"VAL-CKT-005-INFO"` (`severity: "info"`) hint only when the oscillator's power rail lacks `< 4.7 uF` decoupling.
- **Cross-Version Connector Shield Pin Aliasing (`scripts/_scaffold/symbols.py`)**: Added `_SHIELD_PIN_ALIASES` (`SH`, `S1`, `SHIELD`, `SHELL`) fallback in `resolve_component_pins_with_symbol()` so connector specs using KiCad 10 `SH` or KiCad 8/9 `S1`/`11` resolve consistently across KiCad 8.0, 9.0, and 10.0 libraries.

### Added
- **Multi-Tier Showcase Demos & Visual Previews (`demo/`, `docs/images/`, `tests/fixtures/`)**: Added three verified closed-loop demos (`demo/demo1_diy_pwm_driver`, `demo/demo2_stm32_data_logger`, `demo/demo3_artix7_fpga_carrier` with bank-split `FPGA_Artix7_Demo3.kicad_sym` and `xc7a35tftg256pkg.txt`) plus five rendered board previews (`demo1_diy_bottom.png`, `demo2_4l_logger_top.png`, `demo2_4l_logger_bottom.png`, `demo3_6l_fpga_top.png`, `demo3_6l_fpga_bottom.png`), while preserving the `v0.4.1` reference specs in `tests/fixtures/` as automated regression fixtures.
- **Project Roadmap & Updated Multi-Tier Benchmarks (`ROADMAP.md`, `README.md`, `README.zh-TW.md`, `docs/acceptance.md`)**: Added `ROADMAP.md` (`v0.5.0`–`v0.7.0`) and published verified end-to-end `v0.4.3` benchmark tables for all three flagship demos.
- **v0.4.3 Bugfix Regression Tests (`tests/test_v043_bugfixes.py`, `tests/test_demo_specs.py`)**: Added 9 targeted unit tests for `<no net>` guards, locked via/route fanout skips, and active oscillator validation plus end-to-end contract & deep-validation coverage across all 3 showcase demos and 8 documentation preview PNGs.

## [0.4.2] - 2026-12-13

### Added
- **Placement Re-Optimization Repair Diagnostics & Automated GitHub Releases (`scripts/_pipeline/diagnostics.py`, `scripts/run_pipeline.py`, `SKILL.md`, `.github/workflows/release.yml`)**:
  - Emits structured `REOPTIMIZE_PLACEMENT` / `PLACEMENT_LOCKED_CONGESTION` repair suggestions naming congested components when `>= 5` non-pour nets stall or any differential pair fails.
  - Added `.github/workflows/release.yml` to extract `CHANGELOG.md` notes and attach `kicad-hybrid-designer-v*.zip` to GitHub Releases on every `v*` tag push.
  - Added 5 regression tests in `tests/test_v041_release.py` (`341 passed, 1 skipped, 0 failed`).

### Fixed
- **KiCad 8.0 / 9.0 Live CLI CI Compatibility (`demo/scenario_b_sample/`, `scripts/calc_impedance.py`, `scripts/_scaffold/generators.py`, `tests/`)**:
  - Downgraded `demo/scenario_b_sample/sample_ldo_board.kicad_sch` header to KiCad 8-compatible `version 20231120` (`generator_version "8.0"`).
  - Propagated `DEFAULT` netclass `track_width` and `clearance` into `"Default"` in `build_kicad_pro()` and `update_kicad_pro_netclasses()`, resolving KiCad 9.0 fallback `0.20 mm` clearance DRC errors.
  - Updated `test_v030_step3_hybrid_eco_fab.py` (KiCad 8 `version 20240108` PCB header and `pcb render`-less preview check on KiCad `< 9`) and `test_v041_release.py` (`--severity-error --severity-warning` for `kicad-cli sch erc` on KiCad 8.0).

## [0.4.1] - 2026-12-13

### Added
- **Multi-Unit FPGA Symbol Importer & Bank Placement (`scripts/import_pkg_pinout.py`, `scripts/_scaffold/symbols.py`, `scripts/_scaffold/generators.py`)**: Added AMD/Xilinx package pinout CSV/XDC importer producing bank-split multi-unit `.kicad_sym` libraries and clean schematic placement (`kicad-cli sch erc` 0 errors).
- **Calibrated Design Rules, Reference Demos & Regression Coverage (`references/`, `demo/`, `docs/acceptance.md`, `tests/test_demo_specs.py`, `tests/test_v041_release.py`)**: Calibrated JLCPCB SMT and IPC/high-speed EMC rulebooks, added `reference_2l_blocks_demo.json`, `reference_4l_highspeed_eth.json`, `sample_ldo_board.kicad_sch`, updated `README.md` / `README.zh-TW.md` / `SKILL.md` / `docs/images/*`, and added the `v0.4.1` release acceptance suite (`336 passed, 1 skipped, 0 failed`).

### Changed
- **G4 Validation Modularization (`scripts/_scaffold/deep_validate.py`, `_validate_schema.py`, `_validate_geometry.py`, `_validate_circuits.py`)**: Split `deep_validate.py` into schema, geometry, and circuit validation modules with every function bounded at `<= 120` lines.
- **100% Octilinear A\* Routing & Uniform Trombone Meanders (`scripts/_routing/astar.py`)**: Enforced `0°/45°/90°` octilinear geometry across stubs, belly fanouts, plane vias, and off-grid pad entries (`480/480` segments verified octilinear on the 4-layer ETH benchmark), along with uniform-amplitude (`>= 0.40 mm`), uniform-pitch 45° trombone meanders (`ETH_RX = 0.000 mm`, `ETH_TX = 0.211 mm`, `USB_D = 0.176 mm`).

### Fixed
- **Differential-Pair Escape, Intra-Pair Clearance & Plane Via Stalls (`scripts/_routing/astar.py`)**: Fixed `req_clearance()` intra-pair lookups from hitting 3W crosstalk rules (`max(gap, 0.12) + 0.002`), ordered Phase A SMD pad escapes far-first with odd stagger parity, removed premature stitch via flushing in `route_diff_pair_coupled`, and softened opposite-row power via penalties (`opp_pwr_rays`) in `drop_plane_vias()`.

## [0.4.0] - 2026-12-13

### Added
- **A\* Router Hardening (`scripts/_routing/astar.py`)**:
  - Fine-pitch dynamic `max_expansions` scaling (`>= 65,000` when `min_pitch <= 0.50 mm` while retaining `0.20 mm` global grid).
  - Alternate-layer (`B.Cu`) coupled differential-pair fallback when primary-layer routing fails or skew exceeds `6.0 mm`, complete with paired transition vias, 3W companion guidance, meander equalization, and L2 GND return stitching vias.
  - Monotonic Best-of `diff_priority_retry` comparing `(complete_critical_diff_pairs, complete_critical_single_nets, -failed_connections)` so priority retry never regresses routed net counts.
  - Residual 2-Via auto-escape template (`route_residual_2via_escape`) for `<= 3` remaining single-ended nets after PathFinder rip-up & reroute.
- **Hyperparameter Structs (`PlacementHyperParams`, `RoutingHyperParams`)**: Exposed frozen dataclass hyperparameter interfaces across placement (`scripts/_placement/`) and A\* routing (`scripts/_routing/astar.py`) with 100% preserved defaults.
- **Pipeline Defaults & Pre-Flight Guardrails (`scripts/run_pipeline.py`, `scripts/_scaffold/`)**:
  - Locked `routing.strategy="auto"` to built-in `astar` on `>= 4`-layer fine-pitch / differential-pair / `jlcpcb-4l-highspeed` / `6l` boards, emitting opt-in `freerouting_advisory` only when low-speed nets `>= 80` or residual low-speed nets `>= 5`.
  - Defaulted `jlcpcb-4l-highspeed` boards with `min_pitch <= 0.50 mm` to omit unforced `F.Cu` pours (`VAL-POUR-001` warning).
  - Added `local_mm` coordinates on `repair_suggestions`, `VAL-COORD-001` declarative route bounds checking, `VAL-REF-001` identifier validation (`^[A-Za-z][A-Za-z0-9_]*$`), and `VAL-MECH-001` mounting-hole pad edge clearance checks.

### Removed
- **External KiCad MCP Dependency (`setup_kicad_mcp.py`, `.mcp.json.example`, `tests/test_setup_kicad_mcp.py`)**: Removed unused MCP installer/config scaffolding in favor of native Python stdlib engines, headless `pcbnew` zone refill, and `kicad-cli` / `sync_eco.py`.

## [0.3.1] - 2026-12-11

### Added
- **Anti-Crowding & Breathing Placement (`scripts/_placement/evaluator.py`, `scripts/_placement/legalizer.py`)**:
  - Added smooth **Breathing Gap** soft penalty (`< 1.0 mm` courtyard clearance) and **4×3 Coarse-Grid Density Spreading** across usable board cells, synchronized across `evaluate_state()` and `IncrementalEvaluator`, while preserving `proximity_groups` max-distance bounds.
  - Added occupancy-aware legalization clearance tiers in `legalizer.py`: boards with `< 45%` component area occupancy prioritize `0.6 mm` courtyard clearance and automatically fall back to tighter tiers (`0.35 / 0.25 / 0.0 mm`) on high-density designs.
- **v0.3.0 / v0.3.1 Regression Coverage (`tests/test_v030_step1_placement_and_scaffold.py`, `tests/test_v030_step2_astar_upgrade.py`, `tests/test_v030_step3_hybrid_eco_fab.py`)**: Added placement parity, A\* stackup/corridor penalty, and hybrid ECO/fab verification tests (`315 passed, 1 skipped, 0 failed`).

### Changed
- **Fixed-Outline `bbox_area` Suppression (`scripts/_placement/evaluator.py`)**: Disabled bounding-box area compression penalty when a fixed `Edge.Cuts` board outline (`outline_polygons`) is present, eliminating corner crowding on under-populated boards.
- **Fine-Pitch Corridor Penalty Tuning (`scripts/_routing/astar.py`)**: Tuned fine-pitch corridor step penalty from `10.0 * step_len` back to `2.5 * step_len` to reduce detour detents while still protecting dense pin-escape channels.

### Fixed
- **A\* vs. `SI-002` Via Z-Axis Length Alignment (`scripts/_routing/common.py`, `scripts/_routing/astar.py`, `scripts/audit_si_emc.py`)**: Unified PCB copper layer stackup ordering (fixing KiCad 10 non-contiguous inner-layer IDs `0, 4, 6, 2`) and via Z-axis electrical length calculations so A\* diff-pair skew estimation matches `audit_si_emc.py` `SI-002`.
- **Off-Grid Endpoint Chamfering in Test Router (`tests/_e2e_helpers.py`)**: Fixed trace-width clearance checks, protected via nodes from collinear collapse, and repaired sub-`0.16 mm` off-grid T-junction/acute-angle geometry in `_route_board_nets()`.

## [0.3.0-beta] - 2026-12-08

### Added
- **Phase 3 Hybrid Routing (`--routing-strategy hybrid` in `run_pipeline.py`)**:
  - **Stage 1–2 Critical Pre-Route & Lock (`route_pcb_astar(..., critical_only=True, lock_mode="all")` / `route_astar.py --critical-only`)**: Completes EP-safe fine-pitch fanout, inner plane vias, `RF_50`/`HS_CLK`, meander-equalized differential pairs, `SPI`, and `SI-003` GND stitching vias, locking them natively in `.kicad_pcb` while deferring low-speed nets.
  - **Stage 3 Specctra `.dsn` Alignment & FreeRouting 2.6.0 Handoff (`scripts/_routing/specctra.py`)**: Exports dedicated single-net inner copper pours as `(type power)` + `(plane ...)` (safely keeping split planes as `signal`), emits DRU-aligned `(class_class ...)` rules (fine-pitch `0.15 mm` pad floor + typed `0.45 mm` / `0.60 mm` wire/via clearances), preserves 100% locked copper via `(type protect)` and geometry-matched `.ses` deduplication, and runs FreeRouting 2.6.0 with Java 25+ (`max_passes=15`, optimizer/fallback disabled).
  - **Stage 4 Built-In A\* Residual Fallback Finisher (`route_net_mst` fanout-via continuation)**: Routes any remaining unconnected low-speed nets directly from existing locked fanout vias without ever unlocking Stage 1–2 high-speed traces, followed by headless zone refill and 4-Iron-Law verification.
  - **Regression & Live Integration Suite (`tests/test_hybrid_routing.py`)**: Added unit, mock residual fallback, graceful missing-JAR fallback, and live FreeRouting 2.6.0 + KiCad 4-layer QFN E2E tests.

## [0.2.6] - 2026-12-03

### Changed
- **Documentation & Release Packaging**: Updated `README.md` and `README.zh-TW.md` (capability positioning, Scenario A/B workflow highlights, and `v0.2.6` release metadata) and verified clean `.zip` release packaging excluding `.git/` and `__pycache__/`.

### Fixed
- **KiCad 8.0 / 9.0 DRC Test Compatibility**: Updated `tests/test_calc_impedance_and_dru.py` to accept both KiCad 8/9 (`min width 1.5000 mm`) and KiCad 10 (`Motor & VM High-Current`) `track_width` DRC violation wording for `power_motor_emc.kicad_dru`, keeping live CI green across KiCad `8.0`, `9.0`, and `10.0`.

## [0.2.4] - 2026-12-03

### Added
- **Scenario B Schematic Importer & Read-Only Schematic Protection (`scripts/import_schematic.py`, `--preserve-sch`)**: Imports existing `.kicad_sch` (via `kicad-cli sch export netlist --format kicadsexpr` or offline `--net`) into Contract v2 `design.json` with `"source_of_truth": "schematic"`, incremental re-import preservation, and SHA-256 read-only `.kicad_sch` guards across `run_pipeline.py`, `sync_eco.py`, and `scaffold_kicad.py`.
- **Scenario A Local Library Search, Subcircuit Blocks & Modular `includes`**: Added `scaffold_kicad.py --search-lib` fuzzy local KiCad footprint/symbol search, 5 validated subcircuit blocks under `resources/blocks/` (`usb_c_5v_cc`, `ldo_3v3_ams1117`, `esp32_min_sys`, `i2c_pullups`, `diy_5v_check_header`), and top-level `includes` contract merging in `scripts/_scaffold/contract.py` & `resources/contract.schema.json`.
- **Parallel Stage 4 Verification & In-Process SI/EMC Audit**: Parallelized Stage 4 read-only checks (`connectivity.py`, `check_diy_water_wash`, `kicad-cli sch erc`, `kicad-cli pcb drc`) via `ThreadPoolExecutor`, switched `audit_si_emc` in `run_pipeline.py` to direct in-process execution, and modularized core helpers in `run_pipeline.py`, `contract.py`, and `_eco/forward.py`.
- **Dual-Entry `SKILL.md`, Evidence Tier Protocol & Repo Hygiene**: Added Scenario A/B routing, Spec Review Gate, Evidence Tier / No-Guess Pin Rule, 3-round repair-loop circuit breaker, explicit 4 hard physical out-of-scope boundaries, `.gitattributes` (LF enforcement), and `tests/test_v024_release.py`.

### Fixed
- **C1 (SI/EMC Silent False Pass & Stale Reports)**: `run_pipeline.py` now clears stale Stage 4 JSON reports before execution, and `diagnostics.py` marks Iron Law #4 failed (`audit_failed: true`) whenever `si_report` is missing.
- **C2 / H2 (`setup_kicad_mcp.py`)**: Fresh `--install` now properly schedules and executes `pip install -r requirements.txt` when present; `--update` rolls back to previous `HEAD` on SHA-1 verification mismatch.
- **C3 (`resolve_footprint_file` & CI Compatibility)**: `scripts/_scaffold/footprints.py` now resolves direct `.kicad_mod` file paths across Linux/macOS/Windows, fixing `test_deep_validation_preflight_halts_with_repair_suggestions` on KiCad-free CI runners.
- **H1 (`audit_si_emc.py` Diff-Pair False Positives)**: `extract_diff_pairs()` treats nets omitted from `.kicad_pro` `netclass_assignments` as `DEFAULT` and excludes common single-ended abbreviations (`EN/EP`, `VIN/VIP`, etc.) without separators.
- **H3 / M1–M3**: Inverted Y-axis in offline `pcb_ast` CPL fallback (`fab_pack.py`), added subprocess `timeout` defaults (`kicad_gate.py`, `run_pipeline.py`, `setup_kicad_mcp.py`), switched `write_utf8_no_bom()` to atomic `os.replace()`, and improved `connectivity.py` for same-net X-crossings and width-aware copper shorts.

## [0.2.3] - 2026-12-02

### Added
- **One-Command Closed-Loop Pipeline (`scripts/run_pipeline.py` & `scripts/_pipeline/`)**: Orchestrates deep pre-flight validation, stackup/DRU/PRO synthesis, auto-detected fresh scaffold vs. Forward ECO (`sync_eco.py`), constraint-aware placement, hybrid Stage 3 routing (`corridor`/`freerouting`/`auto`) + 45° chamfer polish, full 4-Iron-Law verification, and structured `pipeline_report.json` with coordinate-bearing `repair_suggestions`.
- **Pure-Python Physical Copper Connectivity Checker (`scripts/_pipeline/connectivity.py`)**: Verifies pad/segment/arc/via/filled-zone copper equivalence per net, reports disconnected island gaps, detects unfilled copper pour zones, and flags same-layer foreign-net copper shorts.
- **Lightweight Manufacturing Packs (`scripts/_pipeline/fab_pack.py` & `scripts/kicad_gate.py`)**: Integrated JLCPCB (`gerbers_and_drill.zip`, `jlcpcb_bom.csv` with `LCSC Part #`, `jlcpcb_cpl.csv`) and DIY single-sided water-wash (`etch_mirror_B_Cu.pdf`, drill map PDF via `--generate-map`, `diy_jumper_list.md` / `diy_jumper_list.csv`) exports without out-of-scope panelization.
- **ESP32 Single-Sided Reference Board & Reproducible 3-Way Comparison (`demo/`)**: Added `demo/reference_esp32_diy.json`, `demo/reference_esp32_closed_loop.json` (passes all 4 Iron Laws under live `kicad-cli`), and `demo/run_comparison.py` benchmarking Random (10-seed median) vs. Manual Baseline vs. `optimize_placement.py` with live KiCad DRC metrics.
- **Acceptance Criteria, Core+MCP Skill Dispatch & CI Smoke Coverage**: Added `docs/acceptance.md`, upgraded `SKILL.md` to the silent Core+MCP dispatch model (removing pre-flight install prompts and adding AI Spec-Builder & closed-loop ECO guidance), added `tests/test_v020_phase5.py`, and updated `README.md`, `README.zh-TW.md`, and `.github/workflows/ci.yml`.

## [0.2.2] - 2026-12-02

### Added
- **Contract v2 Routing Schema (`routing`, `routes`, `buses`)**: Formalized optional top-level `routing`, `routes`, and `buses` definitions in `resources/contract.schema.json` and `scripts/_scaffold/contract.py` (`ROUTING_STRATEGIES`, `BUS_SPACING_MODES`, `BUS_AXES`, `FREEROUTING_CLI_PROFILES`, `_normalize_routing()`, `_normalize_routes()`, `_normalize_buses()`), including `net_to_id` registration and single-sided `B.Cu`-only / zero-via guardrails for 1-layer and `diy-water-wash` boards.
- **Deterministic Corridor & Parallel Bus Router (`scripts/route_corridor.py`)**: Added `scripts/_routing/` (`__init__.py`, `common.py`, `corridor.py`) and `scripts/route_corridor.py` supporting declarative `routes` with endpoint pad snapping, parallel non-crossing `buses` (`dru`, `3w`, and `fixed` pitch modes; auto-inferred monotone corridors with keepout shift probing and mitered `waypoints_mm` spines with T-taps), DIY `free_bridge_refs` clearance auditing, `JMP*` `F.SilkS` jumper annotations, single-sided `B.Cu` guardrails, `--polish`, `--dry-run`, and automatic `.bak` backups.
- **45° Route Geometry Polisher (`scripts/polish_routes.py`)**: Added `scripts/_routing/polish.py` (`split_collinear_junctions`, `chamfer_bends_45deg`, `polish_pcb_ast`) and `scripts/polish_routes.py` to split collinear T-junctions and chamfer `<= 92°` corners to 45° (eliminating `SI-001` warnings) while protecting pad-anchored endpoints, vias, locked segments (override with `--include-locked`), and keepout zones.
- **Headless FreeRouting Bridge & Pure-Python Specctra `.dsn`/`.ses` Converter (`scripts/route_freerouting.py`)**: Added `scripts/_routing/specctra.py` (`parse_specctra_sexp`, `parse_specctra_sexp_all`, `dump_specctra_sexp`, `specctra_to_mm`, `export_pcb_to_dsn`, `import_ses_into_pcb`) and `scripts/route_freerouting.py` (`--check`, `--export-dsn`, `--import-ses`, headless Java 17+ & external `freerouting.jar` execution with `--cli-profile auto|v1.9|v2.0`, `--polish`, and graceful `.dsn` fallback / `--allow-missing` without bundling any GPLv3 binary).
- **Fixtures, Tests & Documentation**: Added `tests/fixtures/corridor_bus_spec.json`, `tests/fixtures/polish_bends_bad.kicad_pcb`, `tests/fixtures/polish_bends_clean.kicad_pcb`, and `tests/test_v020_phase4.py`; updated `references/freerouting_workflow.md`, `README.md`, and `README.zh-TW.md`.

## [0.2.1] - 2026-12-02

### Added
- **Constraint-Aware Placement & Legalization**: Extended `resources/contract.schema.json`, `scripts/_scaffold/contract.py`, `scripts/_placement/`, and `scripts/optimize_placement.py` with native `.kicad_pcb` `(zone (keepout ...))` layer-aware avoidance, `placement.groups` / `--group` edge-to-edge proximity constraints, `--contract`/`--spec`, adaptive solver budgets, deterministic post-processing legalization (`scripts/_placement/legalizer.py`, bringing 200-component benchmark overlaps to `0`), and optional `--grid-mm` grid snapping.
- **Bidirectional ECO Incremental Sync (`scripts/sync_eco.py`)**: Added `scripts/_eco/` (`forward.py`, `reverse.py`, `common.py`) and `scripts/sync_eco.py` for non-destructive `design.json` → KiCad forward ECO (preserving existing net IDs, unchanged component poses/locks, and surviving-net tracks/arcs/vias/filled pours, with `.bak` backups and `eco_diff.json`) and `.kicad_pcb` → `design.json` reverse ECO (syncing poses, locks, board outline, and keepouts while preserving `fab`/`placement`/`verification`/BOM metadata and 1-layer DIY `board.layers`).

## [0.2.0] - 2026-12-02

### Added
- **SI-006 Opt-in Differential Pair Via Audit & Gate Routing Completeness**: Added `SI-006` (`--forbid-diff-vias`) to `scripts/audit_si_emc.py`, `--require-routed` (`unconnected_items == 0` check), `--mode jlcpcb-6l-highspeed` (auto-enabling `SI-006`), optional `--sch` (PCB-only mode), and `--keepout` / `--waive-rule` forwarding in `scripts/kicad_gate.py`.
- **MCP Security Baseline & Config Management**: Added HTTPS-only repo validation, pinned `v2.9.0` commit SHA verification, `--expected-commit`, `--write-config` (non-destructive merge + `.bak`), and `--uninstall` (with safety checks & read-only `.git` cleanup) to `scripts/setup_kicad_mcp.py`.
- **Contract v2, Declarative Pours & 6-Layer Stackup**: Extended `resources/contract.schema.json` and `scripts/_scaffold/contract.py` / `generators.py` with `fab`, `pours` (copper zones), `lcsc`, `mpn`, `datasheet`, and `nc`; added JLCPCB 6-layer `jlc-6l-3313` stackup, `compute_fab_rules()`, `--contract`, `--merge-dru`, and `--emit-pro` to `scripts/calc_impedance.py`.
- **Official `.kicad_sym` Single-Unit Symbols & `PWR_FLAG`**: Added `scripts/_scaffold/symbols.py` to discover local `.kicad_sym` libraries, flatten `(extends ...)` inheritance, map pin numbers or unique symbol pin names to both schematic and PCB, auto-insert `power:PWR_FLAG` for undriven `power_in` nets, and gracefully fall back for multi-unit (`unit > 1`) or missing symbols.
- **Deep Pre-Flight Validation (`--validate --deep [--strict]`)**: Added `scripts/_scaffold/deep_validate.py` for Pin-to-Pad consistency (`VAL-P2P-001..004`, handling alphanumeric pins, thermal EP pads, and NPTH holes) and beginner subcircuit sanity checks (`VAL-CKT-001..006`).
- **CI Security Scanning**: Added `bandit` and GitHub CodeQL Python security jobs to `.github/workflows/ci.yml`.

### Fixed
- **MCP `--update` on Detached HEAD**: Changed `scripts/setup_kicad_mcp.py` `--update` flow from `git pull --ff-only` to `git fetch --depth 1` + `git checkout FETCH_HEAD` and added cross-platform macOS/Linux `find_kicad_cli()` discovery paths.
- **KiCad 10 LIBEVAL `.kicad_dru` Compatibility**: Updated `resources/power_motor_emc.kicad_dru` to use native LIBEVAL glob wildcards (`A.NetName == 'SW*'`, `A.NetName == 'MOTOR*'`) and ordered the stricter `0.8 mm` rule after the `0.5 mm` general rule; added live `kicad-cli pcb drc` validation for `power_motor_emc.kicad_dru`.
- **SI-002 / SI-005 Audit Accuracy**: Updated `scripts/audit_si_emc.py` so `SI-002` filters false positives using companion `.kicad_pro` NetClasses and `SI-005` enforces layer-aware polygon checks on native `.kicad_pcb` `(zone (keepout ...))` blocks.

## [0.1.0] - 2026-12-01

### Added
- **Hardware Contract Schema & Validation**: Added [`resources/contract.schema.json`](./resources/contract.schema.json) (JSON Schema Draft 2020-12) and `--validate` / `--json` pre-flight mode in `scripts/scaffold_kicad.py`.
- **Audit Rule Provenance & Waivers**: Added `RULE_CATALOG` (`SI-001`..`SI-005`) with `severity` and engineering `basis` metadata to `scripts/audit_si_emc.py`, plus `--waive <file.json>` and `--waive-rule RULE_ID[@TARGET]:REASON` (requiring a non-empty justification reason) and `--waive` forwarding from `scripts/kicad_gate.py`.
- **Placement Safety Guardrails**: Added `--dry-run` and automatic `.bak` backup on in-place `--out-pcb` overwrite (override with `--no-backup`) to `scripts/optimize_placement.py`, alongside deterministic `--seed` support and documented placement non-goals.
- **Modularized Package Architecture**: Split `scripts/scaffold_kicad.py` into `scripts/_scaffold/` (`contract.py`, `footprints.py`, `generators.py`), `scripts/optimize_placement.py` into `scripts/_placement/` (`geometry.py`, `problem.py`, `evaluator.py`, `solvers.py`), and `tests/test_e2e_workflows.py` into modular tier files (`_e2e_helpers.py`, `test_e2e_tier1.py`, `test_e2e_tier2.py`, `test_e2e_tier3_pairwise.py`, `test_e2e_tier4_5_scenarios.py`).
- **On-Demand KiCad MCP Helper**: Added `scripts/setup_kicad_mcp.py` (`--check`, `--install`, `--update`, `--print-config`, `--dry-run`) pinned by default to reviewed release `v2.9.0` (`--ref` to override) of upstream `mixelpixx/KiCAD-MCP-Server` (MIT), printing planned commands before user confirmation without bundling third-party MCP code.
- **Cross-Platform KiCad Discovery & CI**: Added macOS (`KiCad.app`, Homebrew) and Linux (`/usr/bin`, `/usr/local/bin`, `/snap/bin`, Flatpak) discovery paths to `kicad_gate.py` and `scripts/_scaffold/footprints.py`, and configured `.github/workflows/ci.yml` across Ubuntu/macOS/Windows (`Python 3.10/3.11/3.13`), README quickstart smoke tests, and live `kicad/kicad:8.0` & `9.0` Docker jobs.
- **Documentation & Licensing**: Added `README.md` with verified `usb_spi_mcu_2l` quickstart, limitations disclaimer, synthetic placement benchmark (runtime + HPWL reduction + caveats), and KiCad CC-BY-SA-4.0 library notice, plus `LICENSE` (MIT) and `.mcp.json.example`.
