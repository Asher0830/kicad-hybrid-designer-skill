# Hybrid Autorouting Workflow (`--routing-strategy hybrid`)

Never ask an LLM to manually guess 100 coordinate segments for dense multi-net routing, and never let an autorouter freely scramble RF, differential pairs, or switching power loops. By default, `kicad-hybrid-designer` routes boards with its zero-Java built-in 3-tuple A* engine (`scripts/route_astar.py`). **Opt-in threshold (hidden unless needed)**: only ask the user to opt into `--routing-strategy hybrid` (external FreeRouting + Java) when a board has **>= 80 low-speed nets** or when built-in A\* leaves **>= 5 residual low-speed nets** after retry.

## 4-Stage Automated Hybrid Pipeline (`run_pipeline.py --routing-strategy hybrid`)

1. **Stage 1–2 — Built-In A\* Critical Pre-Route & Lock (`critical_only=True, lock_mode="all"`)**:
   - Performs EP-safe fine-pitch fanout (`<= 0.65 mm` pitch, outward-only when Exposed Pad is present), inner-layer plane vias (`In1.Cu` GND / `In2.Cu` PWR), and routes `RF_50`, `HS_CLK`, differential pairs (`DIFF_PAIR`, `USB_DIFF`, `ETH_DIFF`, `TMDS_DIFF`, `CAN_DIFF`, `LVDS` with 45° meander length equalization), `SPI`, and `SI-003` GND stitching vias.
   - Marks all Stage 1–2 segments and vias natively `(locked yes)` in `.kicad_pcb`, deferring `LOGIC` / `DEFAULT` low-speed nets (while keeping `POWER` / `GND` plane nets on inner layers).
2. **Stage 3 — Specctra `.dsn` Handoff to FreeRouting 2.6.0 (`Java 25+`)**:
   - `scripts/_routing/specctra.py` exports locked copper as `(type protect)`, single-net inner planes as `(layer ... (type power))` + `(plane ...)`, keepout zones, NPTH holes, and dynamic `(class_class ...)` clearances (`0.15 mm` fine-pitch pad floor + `0.45 mm` low-speed/HS + `0.60 mm` power/HS).
   - `scripts/route_freerouting.py` launches external `freerouting.jar` (never bundled; pass `--jar` or set `FREEROUTING_JAR`) using v2.6+ headless flags (`--gui.enabled=false`, `--usage_and_diagnostic_data.disable_analytics=true`, `--router.autorouter.max_passes=15`, `--router.optimizer.enabled=false`, `--router.autorouter.fallback_strategies=none`) with isolated `user.home`/`APPDATA`.
   - On `.ses` re-import, all Stage 1–2 `(locked yes)` tracks and vias are 100% preserved (never unlocked or re-routed).
3. **Stage 4 — Built-In A\* Residual Fallback Finisher (No Critical Unlocking)**:
   - If FreeRouting leaves any unconnected low-speed nets (or if Java 25+ / `freerouting.jar` is unavailable), `run_pipeline.py` invokes `route_pcb_astar(..., target_nets=residual_nets)` directly from existing locked fanout vias to close remaining gaps without touching any locked high-speed traces.
4. **Stage 3.5 & Stage 4 — Headless Zone Refill & 4 Iron Laws Gate**:
   - Runs headless `pcbnew.ZONE_FILLER` (or `kicad-cli pcb drc --refill-all-zones`) + plane island recovery, followed by parallel ERC, DRC, AST connectivity, and `SI-001`..`SI-006` verification.

## Standalone FreeRouting CLI Usage

- Check local Java (`25+` for FreeRouting v2.6+, `17+` for v1.9) and external `freerouting.jar`:
  ```bash
  python scripts/route_freerouting.py --check
  ```
- Export Specctra `.dsn` / import `.ses` in pure Python:
  ```bash
  python scripts/route_freerouting.py --pcb out/board.kicad_pcb --export-dsn out/board.dsn
  python scripts/route_freerouting.py --pcb out/board.kicad_pcb --import-ses out/board.ses --polish
  ```
- Run standalone headless FreeRouting round-trip:
  ```bash
  python scripts/route_freerouting.py --pcb out/board.kicad_pcb --spec design.json --jar path/to/freerouting-2.6.0.jar --polish --chamfer-mm 0.5
  ```
  - If Java or `freerouting.jar` is missing, the script still exports `out/board.dsn` and exits `2` (or `0` with `--allow-missing`), recommending zero-Java `scripts/route_astar.py`.
