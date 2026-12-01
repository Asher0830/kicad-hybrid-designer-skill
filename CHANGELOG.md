# Changelog

All notable changes to `kicad-hybrid-designer` are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2026-12-01

### Added
- **Hardware Contract Schema & Validation**: Added [`resources/contract.schema.json`](./resources/contract.schema.json) (JSON Schema Draft 2020-12) and `--validate` / `--json` pre-flight mode in `scripts/scaffold_kicad.py`.
- **Audit Rule Provenance & Waivers**: Added `RULE_CATALOG` (`SI-001`..`SI-005`) with `severity` and engineering `basis` metadata to `scripts/audit_si_emc.py`, plus `--waive <file.json>` and `--waive-rule RULE_ID[@TARGET]:REASON` (requiring a non-empty justification reason) and `--waive` forwarding from `scripts/kicad_gate.py`.
- **Placement Safety Guardrails**: Added `--dry-run` and automatic `.bak` backup on in-place `--out-pcb` overwrite (override with `--no-backup`) to `scripts/optimize_placement.py`, alongside deterministic `--seed` support and documented placement non-goals.
- **Modularized Package Architecture**: Split `scripts/scaffold_kicad.py` into `scripts/_scaffold/` (`contract.py`, `footprints.py`, `generators.py`), `scripts/optimize_placement.py` into `scripts/_placement/` (`geometry.py`, `problem.py`, `evaluator.py`, `solvers.py`), and `tests/test_e2e_workflows.py` into modular tier files (`_e2e_helpers.py`, `test_e2e_tier1.py`, `test_e2e_tier2.py`, `test_e2e_tier3_pairwise.py`, `test_e2e_tier4_5_scenarios.py`).
- **On-Demand KiCad MCP Helper**: Added `scripts/setup_kicad_mcp.py` (`--check`, `--install`, `--update`, `--print-config`, `--dry-run`) pinned by default to reviewed release `v2.9.0` (`--ref` to override) of upstream `mixelpixx/KiCAD-MCP-Server` (MIT), printing planned commands before user confirmation without bundling third-party MCP code.
- **Cross-Platform KiCad Discovery & CI**: Added macOS (`KiCad.app`, Homebrew) and Linux (`/usr/bin`, `/usr/local/bin`, `/snap/bin`, Flatpak) discovery paths to `kicad_gate.py` and `scripts/_scaffold/footprints.py`, and configured `.github/workflows/ci.yml` across Ubuntu/macOS/Windows (`Python 3.10/3.11/3.13`), README quickstart smoke tests, and live `kicad/kicad:8.0` & `9.0` Docker jobs.
- **Documentation & Licensing**: Added `README.md` with verified `usb_spi_mcu_2l` quickstart, limitations disclaimer, synthetic placement benchmark (runtime + HPWL reduction + caveats), and KiCad CC-BY-SA-4.0 library notice, plus `LICENSE` (MIT) and `.mcp.json.example`.
