# Changelog

All notable changes to `kicad-hybrid-designer` are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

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
