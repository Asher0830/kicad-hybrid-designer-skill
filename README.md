# kicad-hybrid-designer

[![CI](https://img.shields.io/github/actions/workflow/status/Asher0830/kicad-hybrid-designer-skill/ci.yml?branch=main&label=CI)](./.github/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Release](https://img.shields.io/badge/version-v0.2.6-green.svg)](./CHANGELOG.md)

[繁體中文版 README](./README.zh-TW.md)

> This is my first public GitHub release—built just for fun while learning! If you spot any bugs or have suggestions, feel free to open an Issue (please go easy on me 🙏).

Zero-dependency Python (3.10+ stdlib only) helper scripts and Agent Skill for KiCad 8 / 9 / 10.

It mainly does three things:
1. **Closed-loop JSON-to-Fab pipeline**: Validate `design.json` (Contract v2), scaffold/ECO incrementally, place with zero overlaps, route via corridors or FreeRouting, and enforce **4 automated Iron Laws** (`ERC=0`, `unconnected=0`, `DRC=0`, `SI/EMC=0` unwaived) before exporting JLCPCB or DIY packs.
2. **Constraint-aware placement & bidirectional ECO**: Lock connectors/mounting holes, pull decoupling caps near ICs, avoid native PCB keepout zones, and sync layout edits bidirectionally without wiping copper.
3. **Static SI / EMC & DIY single-sided guardrails**: Catch acute/90° bends (and auto-chamfer to 45°), diff-pair skew/vias, missing return vias, far decoupling caps, keepout intrusions, and accidental `F.Cu`/via usage on DIY boards.

> Passing these scripts does not mean a board is bug-free or ready for mass production—see [docs/acceptance.md](./docs/acceptance.md) for verified boundaries and failure cases.

---

## Installation

**Requirements**: Python 3.10+ (stdlib only, no `pip install`). Local **KiCad 8 / 9 / 10** is required for live ERC/DRC/exports (`kicad_gate.py` / `run_pipeline.py`).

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

## Agent Skill Usage

Once installed, the agent loads `SKILL.md` automatically. Example prompts:

- **Scenario A (from scratch)**:
  `Design a 60x45 mm 2-layer ESP32-C3 USB-C board for JLCPCB SMT. Search local KiCad libs, reuse usb_c_5v_cc, and show BOM + pinout before running.`
- **Scenario B (existing schematic)**:
  `Import board.kicad_sch with --preserve-sch, lock J1,USB1,H1..H4, run 4-layer placement, and check all 4 Iron Laws.`
- **Existing PCB audit**:
  `Run audit_si_emc.py and KiCad DRC (jlcpcb-4l-highspeed) on board.kicad_pcb and list what fails.`

*In Scenario A, `SKILL.md` enforces a **No-Guess Pin Rule**: for > 48-pin parts, obscure/paywalled datasheets, or > 1 Gbps / > 48 V designs, put reference files in `project_docs/` or upload them when asked.*

---

## Closed-Loop Pipeline (`run_pipeline.py`)

### Scenario A: From `design.json` (Contract v2)

Auto-detects initial scaffold vs. Forward ECO, outputs `reports/pipeline_report.json` with coordinate-bearing `repair_suggestions`, and exports fab packs only when all 4 Iron Laws pass:

```bash
# Run the ESP32 DIY single-sided reference board end-to-end
python ./scripts/run_pipeline.py \
  --spec ./demo/reference_esp32_closed_loop.json \
  --out-dir ./_demo_build \
  --export-dir ./_demo_build/fab
```

### Scenario B: From Existing `.kicad_sch` (PCB Only)

Imports a flattened netlist from `.kicad_sch` into `design.json` (`"source_of_truth": "schematic"`), preserves layout fields on re-import, and keeps the original schematic read-only (SHA-256 checked):

```bash
# 1. Import existing schematic (supports hierarchical sheets & multi-unit symbols)
python ./scripts/import_schematic.py --sch board.kicad_sch --out design.json

# 2. Place, route, verify all 4 Iron Laws, and export without touching board.kicad_sch
python ./scripts/run_pipeline.py \
  --spec design.json \
  --out-dir ./build \
  --export-dir ./build/fab \
  --preserve-sch
```

### Fab Pack Outputs

- **JLCPCB** (`jlcpcb`, `jlcpcb-2l`, `jlcpcb-4l-highspeed`, `jlcpcb-6l-highspeed`, `power-motor-emc`): `gerbers_and_drill.zip`, `jlcpcb_bom.csv` (`Comment,Designator,Footprint,LCSC Part #`), `jlcpcb_cpl.csv` (`Designator,Mid X,Mid Y,Layer,Rotation`), `.step`, schematic PDF.
- **DIY Water-Wash** (`diy-water-wash`): 1:1 mirrored `etch_mirror_B_Cu.pdf`, `.drl` + `-drl_map.pdf`, `diy_jumper_list.md` / `.csv` (wires, `JP_5V_CHECK`, axial `Free-Bridge` parts), `.step`.

---

## Run Directly on Your Existing `.kicad_pcb`

```bash
# 1. Preview constraint-aware placement (--lock fixes mechanical parts)
python ./scripts/optimize_placement.py \
  --pcb board.kicad_pcb --mode zero-jumper --seed 42 \
  --lock J_PWR,USB1,H1,H2,H3,H4 --group U1:C1,C2:4.0 --grid-mm 0.5 --dry-run

# 2. Write a new placed PCB (in-place overwrites save .bak; 0-overlap legalization enabled)
python ./scripts/optimize_placement.py \
  --pcb board.kicad_pcb --mode zero-jumper --seed 42 \
  --lock J_PWR,USB1,H1,H2,H3,H4 --out-pcb board.placed.kicad_pcb

# 3. Run static SI/EMC checks (native PCB keepouts & .kicad_pro NetClasses; --forbid-diff-vias enables SI-006)
python ./scripts/audit_si_emc.py --pcb board.placed.kicad_pcb --keepout 40,0,60,20

# 4. Run KiCad CLI ERC/DRC, fab pack export & gate checks (--sch optional; --require-routed enforces 0 unconnected)
python ./scripts/kicad_gate.py \
  --sch board.kicad_sch --pcb board.placed.kicad_pcb \
  --mode diy-water-wash --si-audit --require-routed --report-dir ./reports --export-dir ./fab
```

### Static SI / EMC Audit Rules (`audit_si_emc.py`)

| Rule ID | Severity | Check | Notes / Waiver Target |
| :--- | :--- | :--- | :--- |
| `SI-001` | warning | Acute / 90° trace bends (`<= 92°` bend or `< 85°` junction) | Waivable via `--waive-rule SI-001[@NET]:REASON` |
| `SI-002` | error | Differential pair intra-pair skew (segments + arcs + via Z-length) | Uses companion `.kicad_pro` NetClasses to suppress false positives |
| `SI-003` | warning | High-speed signal via without nearby `GND` return via | Default search radius `2.0 mm` |
| `SI-004` | warning | Non-bulk decoupling cap pad-to-IC distance (`> 15.0 mm`) | Bulk caps `>= 4.7 uF` excluded |
| `SI-005` | error | Copper trace/arc entering keepout | Supports `--keepout x1,y1,x2,y2` and native `.kicad_pcb` keepouts |
| `SI-006` | error | Via placed on high-speed differential pair (`--forbid-diff-vias`) | Auto-enabled in `kicad_gate.py --mode jlcpcb-6l-highspeed` |

---

## Contract v2, ECO & Stage 3 Hybrid Routing

```bash
# Deep pre-flight validation (Schema + Pin-to-Pad + beginner subcircuits) & impedance rules
python ./scripts/scaffold_kicad.py --contract ./tests/fixtures/t4_02_usb_spi_mcu.json --validate --deep
python ./scripts/calc_impedance.py --stackup jlc-6l-3313 --json
python ./scripts/sync_eco.py --direction reverse --spec design.json --pcb board.placed.kicad_pcb

# Stage 3: Corridor/bus routing + 45° chamfer polish + optional Specctra/FreeRouting
python ./scripts/route_corridor.py --spec design.json --pcb board.placed.kicad_pcb --polish --out-pcb board.routed.kicad_pcb
python ./scripts/polish_routes.py --pcb board.routed.kicad_pcb --chamfer-mm 0.5 --out-pcb board.polished.kicad_pcb
python ./scripts/route_freerouting.py --pcb board.placed.kicad_pcb --spec design.json --polish --allow-missing
```

---

## Reference Benchmarks

### 1. ESP32 Single-Sided DIY Reference Board (`demo/run_comparison.py --seeds 10`)

Measured on Windows 11 / Python 3.14 / KiCad 10.0 `kicad-cli` (`demo/reference_esp32_diy.json`, `27` components, `10` locked, single-sided `B.Cu`, `diy_water_wash.kicad_dru`):

| Method | HPWL (mm) | Crossings | Overlaps | Jumpers Needed | KiCad DRC Unconnected | DRC Errors | Time (s) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Random Placement (median of 10 seeds) | 1258.8 | 33 | 0 | 21 | 21 | 12 | 0.10 |
| Manual Baseline | 692.6 | 2 | 0 | 10 | 10 | 0 | 0.00 |
| `optimize_placement.py` (`zero-jumper`, seed 42) | 686.5 | 1 | 0 | 11 | 11 | 0 | 1.02 |

### 2. Synthetic 2-Pin SMD Placement Scaling

Windows 11 / Python 3.14 / `--mode zero-jumper --seed 42` (with adaptive solver budgets & deterministic legalization):

| Components | Runtime | HPWL Delta | Crossings | Overlaps |
| :---: | :---: | :---: | :---: | :---: |
| 50 | 2.44 s | -78.9% | 264 → 5 | 17 → 0 |
| 100 | 5.63 s | -84.6% | 1014 → 13 | 27 → 0 |
| 200 | 13.77 s | -87.9% | 3689 → 43 | 59 → 0 |

---

## Limitations (When NOT to Use)

- Does not run SPICE circuit simulation, 3D EM field solving (`> 6 GHz`), BGA fanout, or panelization.
- `optimize_placement.py` avoids keepouts and enforces `placement.groups`, but does **not** perform thermal copper spreading or high-voltage creepage analysis—lock critical thermal/HV parts with `--lock`.
- **No bundled GPLv3 FreeRouting binary**: `route_freerouting.py` uses an external user-supplied `freerouting.jar` + Java 17+ (gracefully falls back to `.dsn` export when absent).
- See [docs/acceptance.md](./docs/acceptance.md) for fallback symbol ERC limits and documented failure/`--lock` intervention cases.

---

## Optional Add-ons (When Should You Install Them?)

The core package is pure Python stdlib and **does not bundle or auto-install** third-party binaries:

| Scenario | Recommended Add-on | Notes |
| :--- | :---: | :--- |
| 1-layer DIY water-wash or small 2-layer boards | **None needed** | Built-in corridor/bus router + 45° polish + 4 Iron Laws suffice |
| Medium/large 2/4/6-layer boards (30+ low-speed nets) | **FreeRouting** | User-installed Java 17+ & external `freerouting.jar` (GPLv3, not bundled) |
| Auto copper zone refill (`refill_zones`) / LCSC lookup | **KiCad MCP** | Optional [`mixelpixx/KiCAD-MCP-Server`](https://github.com/mixelpixx/KiCAD-MCP-Server) (`v2.9.0`, MIT); check via `python ./scripts/setup_kicad_mcp.py --check` |

> **Existing Schematic Workflow (Scenario B)**: Run `python ./scripts/import_schematic.py --sch board.kicad_sch --out design.json` followed by `python ./scripts/run_pipeline.py --spec design.json --out-dir ./build --preserve-sch` to keep your hand-drawn `.kicad_sch` read-only (SHA-256 verified).
---

## License & Acknowledgements

- **License**: [MIT](./LICENSE) (supports KiCad 8–10).
- **No Bundled KiCad Libraries**: This repo does not ship official KiCad symbol/footprint libraries; if read from your local KiCad install at runtime, official KiCad libraries are licensed under CC-BY-SA-4.0 (with KiCad's PCB-layout exception).
- **AI Collaboration**: **Antigravity / Gemini (Google DeepMind)** assisted with architecture, refactoring, and test engineering.
