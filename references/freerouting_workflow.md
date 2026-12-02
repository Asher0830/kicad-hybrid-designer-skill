# Hybrid Autorouting Workflow (Floorplan + Critical Routes + FreeRouting)

Never ask an LLM to manually guess 100 coordinate segments for dense multi-net routing, and never let an autorouter freely scramble RF or switching power loops. Combine **human/AI critical routing** with **FreeRouting** for medium/low-speed signal completion.

## 5-Step Hybrid Routing Pipeline

1. **Electromagnetic Floorplanning & NetClasses**:
   - Group footprints by domain (Power/Motor, Analog/Sensors, Digital MCU, RF/Connectors).
   - Place decoupling caps right next to IC supply pins.
   - Assign canonical NetClasses (`DEFAULT`, `POWER`, `RF_50`, `DIFF_PAIR`, `USB_DIFF`, `ETH_DIFF`, `HS_CLK`, `SPI`, `LOGIC` — see `SKILL.md`) using `calc_impedance.py` outputs and attach the `.kicad_dru` ruleset.
2. **Pre-Route & Lock Critical Traces First**:
   - Route and lock (via KiCad GUI interactive router or Python/MCP) all sensitive paths:
     - SMPS buck hot loops (`VIN`, `SW`, `FB` in `POWER`)
     - Crystal traces (`HS_CLK`)
     - `90 Ω` / `100 Ω` differential pairs (`DIFF_PAIR`, `USB_DIFF`, `ETH_DIFF` — using KiCad interactive diff-pair + length tuning `7`)
     - `50 Ω` RF feed lines (`RF_50`)
     - Heavy motor/power trunks (`POWER`) and high-speed `SPI` buses
3. **Export Specctra `.dsn` & Run FreeRouting Headless**:
   - Check local Java 17+ and external `freerouting.jar` availability (recommended v1.9.0 from `https://github.com/freerouting/freerouting/releases`; never bundled in this repo):
     ```bash
     python scripts/route_freerouting.py --check
     ```
   - Export Specctra `.dsn` cleanly in pure Python (no Java needed; preserves `locked` traces as `(type protect)`, NetClass rules, keepout zones, NPTH mounting holes, and 1-layer DIY `F.Cu`/`via` restrictions):
     ```bash
     python scripts/route_freerouting.py --pcb out/board.kicad_pcb --export-dsn out/board.dsn
     ```
   - Or run the full headless FreeRouting round-trip with automatic 45° chamfer post-processing (`--polish`):
     ```bash
     python scripts/route_freerouting.py --pcb out/board.kicad_pcb --spec design.json --polish --chamfer-mm 0.5
     ```
     - Pass `--cli-profile v2.0` if using FreeRouting 2.x (`--gui.enabled=false -da`).
     - If Java 17+ or `freerouting.jar` is missing, the script still exports `out/board.dsn` and exits `2` (or `0` with `--allow-missing`), printing fallback instructions for `scripts/route_corridor.py` or KiCad GUI manual routing.
   - **KiCad GUI Fallback**: In KiCad PCB Editor, use **File -> Export -> Specctra DSN** (`board.dsn`), or run FreeRouting GUI/CLI directly:
     ```bash
     java -jar freerouting.jar -de board.dsn -do board.ses -mp 20
     ```
   - FreeRouting respects all KiCad NetClass track widths and clearances while cleanly pushing-and-shoving 45° routes for the remaining GPIO/bus nets.
4. **Re-Import `.ses` & Pour Ground Planes**:
   - Import the routed `.ses` back into `.kicad_pcb` (pure Python, no Java needed; preserves existing `locked` copper and all `(zone ...)` copper pours, with optional `--polish`):
     ```bash
     python scripts/route_freerouting.py --pcb out/board.kicad_pcb --import-ses out/board.ses --polish
     ```
   - **KiCad GUI Fallback**: **File -> Import -> Specctra Session** (`board.ses`).
   - Add `GND` copper zones (`B.Cu` on 2-layer; `In1.Cu` + outer pours on 4-layer) and refill zones (`B` in KiCad or `refill_zones` via KiCad MCP).
5. **Mandatory Verification**:
   - Run `scripts/kicad_gate.py --si-audit` to confirm 0 ERC/DRC errors and clean SI/EMC metrics!
