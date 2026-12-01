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
   - In KiCad PCB Editor: **File -> Export -> Specctra DSN** (`board.dsn`).
   - Run FreeRouting CLI (if installed locally):
     ```powershell
     java -jar freerouting.jar -de board.dsn -do board.ses -mp 20
     ```
   - FreeRouting respects all KiCad NetClass track widths and clearances while cleanly pushing-and-shoving 45° routes for the remaining GPIO/bus nets.
4. **Re-Import `.ses` & Pour Ground Planes**:
   - **File -> Import -> Specctra Session** (`board.ses`).
   - Add `GND` copper zones (`B.Cu` on 2-layer; `In1.Cu` + outer pours on 4-layer) and refill zones (`B` in KiCad or `refill_zones` via KiCad MCP).
5. **Mandatory Verification**:
   - Run `scripts/kicad_gate.py --si-audit` to confirm 0 ERC/DRC errors and clean SI/EMC metrics!
