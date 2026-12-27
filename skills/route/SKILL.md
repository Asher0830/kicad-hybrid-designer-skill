---
name: kicad-route
description: >-
  Route an existing already-placed KiCad 8/9/10 .kicad_pcb using --route-only (BGA VIPPO/dog-bone
  fanout, fine-pitch escape, A*/PathFinder, optional DDR3 tuning, zone refill, DRC/SI gate).
---

# KiCad Existing-Board Routing (`kicad-route`)

Use this skill when the user already has a **placed `.kicad_pcb`** and only needs automated routing, zone refill, and verification. The original input PCB is never overwritten.

## 1. Command

```bash
# Basic placed-board routing
python scripts/run_pipeline.py --route-only path/to/board.kicad_pcb \
  --out path/to/routed_build \
  --skip-preview

# With optional Contract v2 rules (netclasses, length_groups, fab currents, waivers)
python scripts/run_pipeline.py --route-only path/to/board.kicad_pcb \
  --contract path/to/design.json \
  --out path/to/routed_build \
  --enable-vip
```

## 2. What `--route-only` Runs

1. Copies `.kicad_pcb` (plus sibling `.kicad_pro`/`.kicad_dru` if present) into `--out`.
2. Runs BGA dog-bone / VIPPO fanout (when `--enable-vip` or `routing.astar.enable_vip: true`), fine-pitch courtyard fanout, A*/PathFinder multi-layer routing, and 45° chamfer polish.
3. Runs experimental DDR3 byte-lane `length_groups` tuning when present in `--contract`.
4. Runs headless `ZONE_FILLER` refill (with island cleanup and timeout guard) + split-plane recovery.
5. Runs parallel DRC + AST connectivity + `SI-001..SI-008` + `PI-001` checks and writes `reports/actionable_fixes.txt` and `reports/pipeline_report.json`.

## 3. Useful Options & Next Steps

- **4L High-Density Boards**: If 4L leaves a few low-speed residual nets, set `routing.astar.allow_in2_short_routing: true` in `--contract` to allow `<= 8 mm` non-HS/non-diff escapes on a non-GND `In2.Cu` plane.
- **Inspecting Failures**: Read `<out>/reports/actionable_fixes.txt`. Adjust component placement, unlock congested parts, or review `SI-002`/`PI-001` items before re-running.
- **No `--skip-preview` on final pass**: Omit `--skip-preview` on the final run to generate top/bottom PNG previews.
