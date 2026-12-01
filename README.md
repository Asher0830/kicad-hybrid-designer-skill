# kicad-hybrid-designer

[![CI](https://img.shields.io/github/actions/workflow/status/your-username/kicad-hybrid-designer/ci.yml?branch=main&label=CI)](./.github/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Release](https://img.shields.io/badge/version-v0.1.0-green.svg)](./CHANGELOG.md)

[繁體中文版 README](./README.zh-TW.md)

> **Author's Note**: This is my first public GitHub release—built just for fun while learning and experimenting. If you spot any bugs or have suggestions, feel free to open an Issue (please go easy on me! 🙏).  
> （第一次公開發布 GitHub，只是做來玩玩的、還在努力學習中，有任何問題歡迎開 Issue，請各位大佬鞭小力點！）

**Practical KiCad 8/9/10 AI PCB & Schematic Engineering Skill** — combining **Code-as-EDA (Python stdlib)**, **multi-algorithm placement**, **microstrip/CBCPWG + solder-mask impedance**, **static SI/EMC auditing with waivers**, **pre-flight `kicad-cli` verification**, and **optional on-demand KiCad MCP integration**. See [`SKILL.md`](./SKILL.md#when-not-to-use) for out-of-scope use cases.

> **Important Disclaimer**: **Passing ERC, DRC, and static SI/EMC heuristics does NOT guarantee a bug-free, manufacturable, or EMI-compliant board.** These checks are deterministic pre-flight guardrails—not a substitute for SPICE simulation, 3D EM field solving, thermal analysis, or human engineering sign-off.

---

## End-to-End Quickstart (`contract → scaffold → optimize → gate`)

Requires **Python 3.10+** (zero third-party `pip` packages) and **KiCad 8/9/10 (`kicad-cli`)** for Stage 4 DRC/ERC & optional fabrication exports:

```bash
# 1. Validate the JSON Hardware Contract against resources/contract.schema.json
python ./scripts/scaffold_kicad.py \
  --contract ./tests/fixtures/t4_02_usb_spi_mcu.json --validate

# 2. Scaffold KiCad schematic, PCB, and project files (outputs demo_out/usb_spi_mcu_2l.*)
python ./scripts/scaffold_kicad.py \
  --contract ./tests/fixtures/t4_02_usb_spi_mcu.json --out-dir ./demo_out

# 3. Preview or apply placement optimization safely (non-destructive output; --seed for determinism)
python ./scripts/optimize_placement.py \
  --pcb ./demo_out/usb_spi_mcu_2l.kicad_pcb \
  --mode balanced --seed 42 \
  --out-pcb ./demo_out/usb_spi_mcu_2l.placed.kicad_pcb

# 4. After routing (via KiCad GUI/MCP or FreeRouting), run pre-flight ERC/DRC gate + SI/EMC audit
#    (Optionally add --export-dir ./demo_out/exports when ready to export Gerber/Drill/BOM/CPL/STEP)
python ./scripts/kicad_gate.py \
  --sch ./demo_out/usb_spi_mcu_2l.kicad_sch \
  --pcb ./demo_out/usb_spi_mcu_2l.placed.kicad_pcb \
  --mode jlcpcb-2l --si-audit \
  --report-dir ./demo_out/reports
```

---

## Architecture & Workflow

```mermaid
flowchart LR
  A["Hardware Contract JSON<br/>(resources/contract.schema.json)"] --> B["scaffold_kicad.py<br/>(--validate & KiCad AST)"]
  C["calc_impedance.py<br/>(Microstrip / CBCPWG / Solder Mask)"] --> D[".kicad_dru Rules"]
  B --> E["optimize_placement.py<br/>(FD / SA / GA + --dry-run / .bak)"]
  E --> F["Optional KiCad MCP<br/>(On-demand mixelpixx/KiCAD-MCP-Server)<br/>or FreeRouting .dsn/.ses"]
  D --> G["kicad_gate.py + audit_si_emc.py<br/>(kicad-cli ERC/DRC + SI/EMC + --waive + Gerber/BOM/CPL)"]
  F --> G
```

---

## Key Features

### 1. Hardware Contract Schema & Scaffolder ([`scripts/scaffold_kicad.py`](./scripts/scaffold_kicad.py))
- Formal schema documented in [`resources/contract.schema.json`](./resources/contract.schema.json) (JSON Schema Draft 2020-12).
- Pre-flight `--validate` (and `--json`) validates dimensions, layer counts (`1/2/4/6`), canonical NetClasses, component pins, mounting holes, and keepouts without writing any files.
- Resolves local KiCad `.kicad_mod` footprints across Windows, macOS, and Linux (including Flatpak/Homebrew), with a clean parametric fallback when libraries are absent.

### 2. Static SI/EMC/PI Audit with Provenance & Waivers ([`scripts/audit_si_emc.py`](./scripts/audit_si_emc.py))
Every finding is tagged with `rule_id`, `severity`, and engineering `basis`:

| Rule ID | Severity | Check | Engineering Basis |
| :--- | :--- | :--- | :--- |
| `SI-001` | `warning` | `acute_or_90deg_bends` (T-junctions excluded) | IPC-2221 acid-trap etching & impedance discontinuity heuristic |
| `SI-002` | `error` | `diff_pair_skew_warnings` (includes arcs & vias) | USB 2.0 / IEEE 802.3 intra-pair skew budget (`<= 0.5 mm` default) |
| `SI-003` | `warning` | `missing_return_vias` | EMC return-path loop inductance & $\lambda/10$ stitching rule |
| `SI-004` | `warning` | `far_decoupling_caps` (pad-to-pad; excludes bulk `>= 4.7 uF`) | Power Integrity (PI) local decoupling loop inductance rule |
| `SI-005` | `error` | `keepout_intrusions` (Liang-Barsky + arc sampling) | RF antenna / mechanical exclusion zone clearance |

- **Mandatory-Reason Waivers**: Agents and engineers do not get trapped by justified false positives—pass `--waive waivers.json` or `--waive-rule SI-004@C12:Bulk bypass near connector` (also forwarded via `kicad_gate.py --waive`). Empty reasons are rejected with Exit Code `1`, and all waived items remain logged under `waived_findings` in `si_emc_audit.json`.

### 3. Safe Placement Optimizer ([`scripts/optimize_placement.py`](./scripts/optimize_placement.py))
- **Safety Guardrails**: `--dry-run` computes deltas without touching disk; writing `--out-pcb` to the same path as `--pcb` automatically creates a `<pcb>.bak` backup (unless `--no-backup` is passed); `--seed` guarantees deterministic runs.
- **Placement Non-Goals (Known Constraints NOT Handled)**:
  - Does **not** enforce decoupling capacitor proximity to IC power pins, RF antenna keepout exclusion, thermal copper spreading, or high-voltage creepage/clearance. Always lock critical components (`U*`, crystals, RF modules, SMPS hot loops, bypass caps) with `--lock` or native KiCad `(locked)`.
- **Measured Placement Benchmark** (Windows 11, Python 3.14, `--mode zero-jumper --seed 42`, synthetic scattered 2-pin SMD boards):

| Components | Signal Nets | Runtime | HPWL (Baseline → Winner) | Crossings (Base → Win) | Overlaps (Base → Win) |
| :---: | :---: | :---: | :---: | :---: | :---: |
| 50 | 25 | 2.99 s | 3446.7 → 298.2 mm (**-91.3%**) | 225 → 11 | 2 → 0 |
| 100 | 50 | 8.85 s | 7163.6 → 665.8 mm (**-90.7%**) | 1286 → 44 | 7 → 0 |
| 200 | 100 | 33.87 s | 14871.4 → 1579.0 mm (**-89.4%**) | 4807 → 198 | 40 → 24 |

> **Benchmark Caveat**: Above numbers are from synthetic randomly scattered 2-pin SMD boards (note that dense 200-component boards can leave residual overlaps under default SA/GA iteration budgets). Evaluating `audit_si_emc.py` and `optimize_placement.py` on real open-source KiCad projects (cataloging false positives, false negatives, and fabricated board photos) is scheduled for `v0.2.0`.

### 4. Stackup Impedance & Custom `.kicad_dru` ([`scripts/calc_impedance.py`](./scripts/calc_impedance.py))
- Hammerstad-Jensen microstrip and Hilberg/Wadell CBCPWG (`--mode cpwg --coplanar-gap-mm`) with solder-mask $\Delta\varepsilon_{\text{eff}}$ loading (`--solder-mask-thickness-mm`, `--solder-mask-er`), IPC-2221 power trace widths, and canonical NetClass `.kicad_dru` emission (`--emit-dru`).

### 5. Optional On-Demand KiCad MCP Integration ([`scripts/setup_kicad_mcp.py`](./scripts/setup_kicad_mcp.py))
This repository bundles **zero third-party MCP server code**. Check prerequisites, preview planned commands, and install the pinned reviewed release (`v2.9.0`, override with `--ref`) of [`mixelpixx/KiCAD-MCP-Server`](https://github.com/mixelpixx/KiCAD-MCP-Server) (MIT License) only when needed:

```bash
python ./scripts/setup_kicad_mcp.py --check
python ./scripts/setup_kicad_mcp.py --install --dry-run
python ./scripts/setup_kicad_mcp.py --install --yes
```

See [`.mcp.json.example`](./.mcp.json.example) for client configuration. Compatible with [`Konnect-EDA`](https://github.com/Orchis-ai-LLC/Konnect-EDA) as well.

---

## Modular Repository Structure

```text
kicad-hybrid-designer/
├── SKILL.md                          # Agent skill definition, triggers, When NOT to Use, 4-stage flow
├── CHANGELOG.md                      # Version history (Keep a Changelog)
├── LICENSE                           # MIT License
├── resources/
│   ├── contract.schema.json          # JSON Schema Draft 2020-12 for Hardware Contracts
│   └── *.kicad_dru                   # Custom DRC rules (water-wash, 4L high-speed, power/motor EMC)
├── references/                       # Domain design guides (water-wash, JLCPCB SMT, RF/EMC, FreeRouting)
├── scripts/
│   ├── _sexp.py                      # Shared stdlib iterative S-expression AST parser/serializer
│   ├── _scaffold/                    # Modular scaffolder internals (contract, footprints, generators)
│   ├── _placement/                   # Modular placement internals (geometry, problem, evaluator, solvers)
│   ├── scaffold_kicad.py             # Hardware Contract validator & KiCad project generator CLI
│   ├── optimize_placement.py         # Multi-algorithm placement optimizer CLI
│   ├── calc_impedance.py             # Microstrip / CBCPWG / solder-mask & IPC-2221 calculator
│   ├── audit_si_emc.py               # Static SI/EMC/PI auditor with rule provenance & waivers
│   ├── kicad_gate.py                 # Cross-platform kicad-cli ERC/DRC & fabrication export gate
│   └── setup_kicad_mcp.py            # On-demand external KiCAD-MCP-Server installer/updater
└── tests/
    ├── _e2e_helpers.py               # Shared E2E board builders and routing helpers
    ├── test_e2e_tier1.py             # Tier 1 core functional specs
    ├── test_e2e_tier2.py             # Tier 2 boundary & negative specs
    ├── test_e2e_tier3_pairwise.py    # Tier 3 cross-tool pipeline specs
    ├── test_e2e_tier4_5_scenarios.py # Tier 4 real-world & Tier 5 adversarial specs
    ├── test_v010_features.py         # Schema/--validate, waivers, --dry-run/.bak, cross-platform tests
    └── test_*.py                     # Per-module unit test suites + tests/fixtures/
```

---

## Testing & Verification

```bash
python -m compileall -q scripts tests
python -m unittest discover -s tests -v
```

Tests that invoke live `kicad-cli` or local KiCad `.pretty` libraries skip cleanly when KiCad is absent on CI runners.

---

## Licensing & KiCad Library Notice

- **This Repository**: Released under the [MIT License](./LICENSE).
- **No Bundled KiCad Libraries**: This repository does **not** redistribute any official KiCad symbol or footprint libraries. `scaffold_kicad.py` optionally reads the user's own local KiCad installation at runtime (with an MIT parametric fallback when absent). Official KiCad libraries are licensed under **CC-BY-SA-4.0** with KiCad's standard PCB-layout exception allowing users to embed footprints into their own board designs without viral copyleft on the PCB itself.
- **Optional MCP Ecosystem**: Designed to work standalone or alongside [`mixelpixx/KiCAD-MCP-Server`](https://github.com/mixelpixx/KiCAD-MCP-Server) (MIT License) or [`Konnect-EDA`](https://github.com/Orchis-ai-LLC/Konnect-EDA).
