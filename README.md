# kicad-hybrid-designer

[![CI](https://img.shields.io/github/actions/workflow/status/Asher0830/kicad-hybrid-designer-skill/ci.yml?branch=main&label=CI)](./.github/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Release](https://img.shields.io/badge/version-v0.1.0-green.svg)](./CHANGELOG.md)

[繁體中文版 README](./README.zh-TW.md)

> This is my first public GitHub release—built just for fun while learning! If you spot any bugs or have suggestions, feel free to open an Issue (please go easy on me 🙏).

Zero-dependency Python (3.10+ stdlib only) helper scripts and Agent Skill for KiCad 8 / 9 / 10.

It mainly does three things:
1. **Semi-auto placement**: Lock connectors and mounting holes, then optimize remaining parts to cut wirelength and crossings.
2. **Static SI / EMC checks**: Flag 90° bends, differential-pair skew (including arcs), missing return vias, decoupling distance, and keepout intrusions.
3. **DIY single-sided water-wash guardrails**: Catch accidental `F.Cu` tracks/zones, enforce minimum trace widths, and export mirrored `B.Cu` exposure PDFs.

> Passing these scripts does not mean a board is bug-free or ready for mass production—always review critical signals and power loops yourself.

---

## Installation

**Requirements**: Python 3.10+ (stdlib only, no `pip install`). Local **KiCad 8 / 9 / 10** is only required when running `kicad_gate.py` (ERC/DRC/exports).

**As an Agent Skill** (clone into your agent's skills directory so it loads `SKILL.md`):

```bash
# Claude Code (user-level)
git clone https://github.com/Asher0830/kicad-hybrid-designer-skill.git ~/.claude/skills/kicad-hybrid-designer

# Antigravity / Gemini (user-level)
git clone https://github.com/Asher0830/kicad-hybrid-designer-skill.git ~/.gemini/config/skills/kicad-hybrid-designer

# Project-level (generic)
git clone https://github.com/Asher0830/kicad-hybrid-designer-skill.git .agents/skills/kicad-hybrid-designer
```

**As standalone CLI scripts**:

```bash
git clone https://github.com/Asher0830/kicad-hybrid-designer-skill.git
cd kicad-hybrid-designer-skill
```

---

## Run Directly on Your Existing `.kicad_pcb`

No `pip install` and no config files required—just Python 3.10+:

```bash
# 1. Preview placement moves without modifying the original file (--lock fixes mechanical parts)
python ./scripts/optimize_placement.py \
  --pcb board.kicad_pcb --mode zero-jumper --seed 42 \
  --lock J_PWR,USB1,H1,H2,H3,H4 --dry-run

# 2. Write a new placed PCB (in-place overwrites automatically save a .bak backup)
python ./scripts/optimize_placement.py \
  --pcb board.kicad_pcb --mode zero-jumper --seed 42 \
  --lock J_PWR,USB1,H1,H2,H3,H4 --out-pcb board.placed.kicad_pcb

# 3. Run static SI/EMC checks (use --waive-rule SI-004:reason to waive false positives)
python ./scripts/audit_si_emc.py --pcb board.placed.kicad_pcb --keepout 40,0,60,20

# 4. Run KiCad CLI ERC/DRC & single-sided checks (requires KiCad 8–10; add --export-dir for PDF/Gerbers)
python ./scripts/kicad_gate.py \
  --sch board.kicad_sch --pcb board.placed.kicad_pcb \
  --mode diy-water-wash --si-audit --report-dir ./reports
```

---

## Optional: Scaffold from JSON

To let an AI generate `.kicad_sch` / `.kicad_pcb` skeletons from a hardware spec, see [`resources/contract.schema.json`](./resources/contract.schema.json):

```bash
python ./scripts/scaffold_kicad.py --contract ./tests/fixtures/t4_02_usb_spi_mcu.json --validate
python ./scripts/scaffold_kicad.py --contract ./tests/fixtures/t4_02_usb_spi_mcu.json --out-dir ./demo_out
```

---

## Limitations (When NOT to Use)

- Does not run SPICE circuit simulation or 3D EM field solving (use a proper field solver above 6 GHz).
- `optimize_placement.py` does **not** keep decoupling caps near ICs, avoid RF keepout zones, or handle thermal/creepage constraints—lock those parts first with `--lock`.
- 4-layer high-speed and motor/SMPS rules are basic guardrails only; when using FreeRouting, route and lock critical high-speed and power loops by hand first.

---

## Placement Benchmark (Synthetic 2-Pin SMD Boards)

Windows 11 / Python 3.14 / `--mode zero-jumper --seed 42`:

| Components | Runtime | HPWL Delta | Crossings | Overlaps |
| :---: | :---: | :---: | :---: | :---: |
| 50 | 2.99 s | -91.3% | 225 → 11 | 2 → 0 |
| 100 | 8.85 s | -90.7% | 1286 → 44 | 7 → 0 |
| 200 | 33.87 s | -89.4% | 4807 → 198 | 40 → 24 |

> Note: Dense 200-component boards can leave residual overlaps under default iteration budgets; benchmarks on real open-source KiCad boards are planned for a future update.

---

## Optional: KiCad MCP

This repo bundles zero third-party MCP code. If you want interactive KiCad GUI editing or LCSC parts lookup, install upstream [`mixelpixx/KiCAD-MCP-Server`](https://github.com/mixelpixx/KiCAD-MCP-Server) separately (pinned to `v2.9.0`, MIT; previews commands before asking):

```bash
python ./scripts/setup_kicad_mcp.py --check
python ./scripts/setup_kicad_mcp.py --install --dry-run
```

---

## License & Acknowledgements

- **License**: [MIT](./LICENSE) (supports KiCad 8–10).
- **No Bundled KiCad Libraries**: This repo does not ship official KiCad symbol/footprint libraries; if read from your local KiCad install at runtime, official KiCad libraries are licensed under CC-BY-SA-4.0 (with KiCad's PCB-layout exception).
- **AI Collaboration**: **Antigravity / Gemini (Google DeepMind)** assisted with architecture, refactoring, and test engineering.
