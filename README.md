# kicad-hybrid-designer

[![CI](https://img.shields.io/github/actions/workflow/status/Asher0830/kicad-hybrid-designer-skill/ci.yml?branch=main&label=CI)](./.github/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Release](https://img.shields.io/badge/version-v0.2.2-green.svg)](./CHANGELOG.md)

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
# 1. Preview constraint-aware placement without modifying the original file (--lock fixes mechanical parts)
python ./scripts/optimize_placement.py \
  --pcb board.kicad_pcb --mode zero-jumper --seed 42 \
  --lock J_PWR,USB1,H1,H2,H3,H4 --group U1:C1,C2:4.0 --grid-mm 0.5 --dry-run

# 2. Write a new placed PCB (in-place overwrites automatically save a .bak backup; 0-overlap legalization enabled)
python ./scripts/optimize_placement.py \
  --pcb board.kicad_pcb --mode zero-jumper --seed 42 \
  --lock J_PWR,USB1,H1,H2,H3,H4 --out-pcb board.placed.kicad_pcb

# 3. Run static SI/EMC checks (reads native PCB keepout zones & .kicad_pro NetClasses; --forbid-diff-vias enables SI-006)
python ./scripts/audit_si_emc.py --pcb board.placed.kicad_pcb --keepout 40,0,60,20

# 4. Run KiCad CLI ERC/DRC & gate checks (--sch is optional for PCB-only checks; add --require-routed to enforce 0 unconnected items)
python ./scripts/kicad_gate.py \
  --sch board.kicad_sch --pcb board.placed.kicad_pcb \
  --mode diy-water-wash --si-audit --require-routed --report-dir ./reports
```

### Static SI / EMC Audit Rules (`audit_si_emc.py`)

| Rule ID | Severity | Check | Notes / Waiver Target |
| :--- | :--- | :--- | :--- |
| `SI-001` | warning | Acute / 90° trace bends (`<= 92°` bend or `< 85°` junction) | Waivable via `--waive-rule SI-001[@NET]:REASON` |
| `SI-002` | error | Differential pair intra-pair skew (segments + arcs + via Z-length) | Uses companion `.kicad_pro` NetClasses to suppress non-diff false positives |
| `SI-003` | warning | High-speed signal via without nearby `GND` return via | Default search radius `2.0 mm` |
| `SI-004` | warning | Non-bulk decoupling cap pad-to-IC distance (`> 15.0 mm`) | Bulk caps `>= 4.7 uF` excluded |
| `SI-005` | error | Copper trace/arc entering keepout | Supports both `--keepout x1,y1,x2,y2` and native `.kicad_pcb` `(zone (keepout ...))` polygons/layers |
| `SI-006` | warning | Via placed on high-speed differential pair (`--forbid-diff-vias`) | Opt-in; auto-enabled in `kicad_gate.py --mode jlcpcb-6l-highspeed` |

---

## Optional: Scaffold from JSON (Contract v2)

To let an AI generate `.kicad_sch` / `.kicad_pcb` / `.kicad_pro` / `.kicad_dru` skeletons from a hardware spec, see [`resources/contract.schema.json`](./resources/contract.schema.json):

```bash
# Schema + Pin-to-Pad + beginner subcircuit pre-flight check (--strict fails on warnings)
python ./scripts/scaffold_kicad.py --contract ./tests/fixtures/t4_02_usb_spi_mcu.json --validate --deep
python ./scripts/scaffold_kicad.py --contract ./tests/fixtures/t4_02_usb_spi_mcu.json --out-dir ./demo_out

# Calculate 6-layer JLC06161H-3313 impedance or sync fab rules from design.json
python ./scripts/calc_impedance.py --stackup jlc-6l-3313 --json
python ./scripts/calc_impedance.py --contract design.json --emit-dru board.kicad_dru --emit-pro board.kicad_pro
# Bidirectional ECO incremental sync (preserves existing copper tracks/vias/filled zones and engineering metadata)
python ./scripts/sync_eco.py --direction reverse --spec design.json --pcb board.placed.kicad_pcb
python ./scripts/sync_eco.py --direction forward --spec design.json --pcb board.placed.kicad_pcb --diff-json eco_diff.json
```

- **Official `.kicad_sym` Single-Unit Symbols**: Automatically discovers local KiCad symbol libraries, resolves `(extends ...)` inheritance, maps contract pin numbers or unique symbol pin names to PCB pads, and inserts `power:PWR_FLAG` to prevent false `power_pin_not_driven` ERC errors. Multi-unit symbols (`unit > 1`) or missing libraries gracefully fall back to generic boxes.
- **Constraint-Aware Placement & Bidirectional ECO**: `optimize_placement.py` automatically avoids native `.kicad_pcb` `(zone (keepout ...))` polygons, enforces `placement.groups` / `--group` edge-to-edge proximity, snaps to optional `--grid-mm`, and runs deterministic post-processing legalization to eliminate residual overlaps. `sync_eco.py` incrementally syncs `design.json` ↔ KiCad without wiping existing layouts or routing.

---

## Stage 3: Hybrid Routing & 45° Post-Processing

Three stdlib-only routing helpers work together (or standalone on existing `.kicad_pcb` files):

```bash
# 1. Deterministic corridor/bus routing from design.json (DRU pitch, DIY free_bridge_refs, --polish, --dry-run)
python ./scripts/route_corridor.py --spec design.json --pcb board.placed.kicad_pcb --polish --dry-run
python ./scripts/route_corridor.py --spec design.json --pcb board.placed.kicad_pcb --polish --out-pcb board.routed.kicad_pcb

# 2. 45° post-processing (split_collinear_junctions + pad/via/lock/keepout-safe chamfering to zero out SI-001)
python ./scripts/polish_routes.py --pcb board.routed.kicad_pcb --chamfer-mm 0.5 --out-pcb board.polished.kicad_pcb

# 3. Specctra .dsn/.ses & headless FreeRouting (Java 17+ & external freerouting.jar; falls back to .dsn if absent)
python ./scripts/route_freerouting.py --check
python ./scripts/route_freerouting.py --pcb board.placed.kicad_pcb --export-dsn board.dsn
python ./scripts/route_freerouting.py --pcb board.placed.kicad_pcb --spec design.json --polish --allow-missing
python ./scripts/route_freerouting.py --pcb board.placed.kicad_pcb --import-ses board.ses --polish
```

- **`route_corridor.py`**: Routes Contract v2 declarative `routes` and parallel non-crossing `buses` using DRU/`3w`/`fixed` spacing, audits DIY `free_bridge_refs` clearances, annotates `JMP*` bridges on `F.SilkS`, and enforces 1-layer `B.Cu`-only guardrails.
- **`polish_routes.py`**: Splits collinear T-junctions and chamfers `<= 92°` corners to 45° while protecting pad-anchored endpoints, vias, locked segments (unless `--include-locked`), and keepout zones.
- **`route_freerouting.py`**: Pure-Python Specctra `.dsn`/`.ses` converter (preserving locked copper as `(type protect)` and keeping existing zone pours) with optional headless FreeRouting execution (`--cli-profile auto|v1.9|v2.0`).

---

## Limitations (When NOT to Use)

- Does not run SPICE circuit simulation or 3D EM field solving (use a proper field solver above 6 GHz).
- `optimize_placement.py` avoids native keepout zones and supports `placement.groups` proximity, but does **not** perform thermal copper spreading or high-voltage creepage analysis—lock critical thermal/HV parts with `--lock`.
- **No bundled GPLv3 FreeRouting binary**: `route_freerouting.py` requires an external user-supplied `freerouting.jar` and Java 17+ (when missing, it gracefully exports `.dsn` for KiCad GUI / manual routing).
- **`route_corridor.py` scope**: Designed as a deterministic corridor/bus fan-out engine for parallel buses and declarative `routes`, not a general maze autorouter or BGA fanout tool.
- 4-layer high-speed and motor/SMPS rules are basic guardrails only; route and lock critical power loops first, and run manual review and length-tuning for high-speed differential pairs.

---

## Placement Benchmark (Synthetic 2-Pin SMD Boards)

Windows 11 / Python 3.14 / `--mode zero-jumper --seed 42` (with adaptive solver budgets & deterministic legalization):

| Components | Runtime | HPWL Delta | Crossings | Overlaps |
| :---: | :---: | :---: | :---: | :---: |
| 50 | 2.44 s | -78.9% | 264 → 5 | 17 → 0 |
| 100 | 5.63 s | -84.6% | 1014 → 13 | 27 → 0 |
| 200 | 13.77 s | -87.9% | 3689 → 43 | 59 → 0 |

> Note: Benchmarks on real open-source KiCad boards are planned for a future update.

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
