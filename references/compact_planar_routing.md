# Compact, Shortest-Path & Low-Jumper PCB Layout Guide

80% of jumpers, long detours, and oversized boards are caused by **unaligned component placement and pin order**—not the router. Apply these 4 techniques before final routing:

## 1. Multi-Algorithm Placement Benchmarking (`optimize_placement.py`)
Run `scripts/optimize_placement.py` to benchmark the current layout against **Force-Directed**, **Simulated Annealing**, and **Genetic Algorithm** under your chosen objective:
- `--mode zero-jumper`: Heavily penalizes rat's-nest crossings to make single-sided `B.Cu` routing planar.
- `--mode compact`: Minimizes bounding-box area and HPWL to shrink PCB dimensions.
- `--mode balanced`: Balances wirelength, crossings, area, and zero overlaps.
Lock fixed mechanical connectors and mounting holes (`--lock J_PWR,H1,H2,H3,H4`), then apply the winner's move/rotation deltas in your Python PCB generator (or edit in KiCad GUI and pull back via `sync_eco.py --direction reverse`).

## 2. Pin-Order Alignment (Pin Swapping)
For swappable MCU GPIOs (`STEP/DIR`, `PWM`, `LIMIT`, `LED`), assign GPIO pins in the exact physical top-to-bottom / left-to-right order of their target headers/drivers. This alone eliminates most crossings and cuts wirelength by 30–50%. Assign all nets to the canonical NetClasses in `SKILL.md` (`DEFAULT`, `POWER`, `RF_50`, `DIFF_PAIR`, `USB_DIFF`, `ETH_DIFF`, `TMDS_DIFF`, `CAN_DIFF`, `LVDS`, `HS_CLK`, `SPI`, `LOGIC`).

## 3. Single-Sided DIY "Zero Extra Jumper" Tricks
- **Under-Component Routing**: Route `0.8 mm` signals through the `25.4 mm` belly gap between 30-pin ESP32/DevKit rows or under `10 mm`-pitch THT resistors instead of looping around the board perimeter.
- **Free-Bridge Resistors / Diodes**: If 1–2 crossings remain unavoidable, place an existing axial resistor or diode orthogonally across the trapped trace so the component body itself acts as the bridge (**0 extra jumper wires**).

## 4. High Jumper Penalty + 45° Chamfered Routing
- In `route_astar.py`, FreeRouting, or manual KiCad GUI routing, configure high via/jumper costs so the router prefers short planar detours before jumping layers.
- Always route with **45° chamfers** instead of 90° turns to shorten path length and eliminate acute/90° bends flagged by `audit_si_emc.py`.
