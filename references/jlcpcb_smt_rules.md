# JLCPCB Multi-Layer & LCSC SMT Design Rules

## 1. JLCPCB Copper & Via Capabilities (2-Layer vs. 4/6-Layer)

| Tier | Min Trace / Space | Practical Signal Default | Min Via Drill / Pad (`free` tier) | Recommended Practical Via |
| :--- | :--- | :--- | :--- | :--- |
| **Standard 2-Layer (`jlcpcb-2l`)** | `>= 0.127 mm (5 mil)` | `>= 0.20 mm` (`DEFAULT`/`LOGIC`), `>= 0.80 mm` (`POWER`) or `calc_impedance.py` | `0.30 / 0.60 mm` | `0.30 / 0.60 mm` (2L free standard) |
| **4/6-Layer High-Speed (`jlcpcb-4l-highspeed` / `6l`)** | `>= 0.09 mm (3.5 mil)` | `>= 0.15 mm` (`0.12 mm` IC escape neckdown), impedance widths via `calc_impedance.py` | `0.30 / 0.45 mm` | `0.25 / 0.50 mm` or `0.30 / 0.50 mm` (robust annular ring yield) |

- Prefer continuous `GND` copper pour on `B.Cu` (2-layer) or a solid, unbroken inner `In1.Cu` (`L2`) ground plane (4/6-layer).
- Use canonical NetClasses (`DEFAULT`, `POWER`, `RF_50`, `DIFF_PAIR`, `USB_DIFF`, `ETH_DIFF`, `TMDS_DIFF`, `CAN_DIFF`, `LVDS`, `HS_CLK`, `SPI`, `LOGIC`) computed via `scripts/calc_impedance.py` rather than ad-hoc names.

## 2. SMT Assembly & Board-Edge Guardrails
- **Via-in-Pad Prohibited (Standard Process)**: Do **not** place standard through-hole vias inside SMD component pads without paid **POFV (Plated Over Filled Via)** resin plug + cap plating — open via holes inside pads wick molten solder during reflow, causing voids or tombstoning. Fan out fine-pitch SMD pads to adjacent vias with short octilinear stubs instead.
- **Via Tenting Default**: Enable **Via Tenting** (soldermask tented over via pads) by default to prevent solder bridges and flux entrapment near fine-pitch pads.
- **Board-Edge Clearances**:
  - Copper (`tracks`, `pads`, `vias`, `pours`) to `Edge.Cuts`: **`>= 0.30 mm`** (`>= 0.50 mm` preferred for inner planes and V-cut edges).
  - SMT component bodies to `Edge.Cuts`: **`>= 1.0–1.5 mm`** clearance to avoid pick-and-place conveyor rail clamping interference and depaneling mechanical stress.

## 3. LCSC / JLCPCB SMT Cost Optimization
- Prefer **Basic** parts over **Extended** parts whenever available in the JLCPCB/LCSC catalog (`lcsc` field) to avoid per-reel loading fees.
- Verify stock availability, pin-1 orientation (`jlcpcb_rot_offset` if needed), and footprint-to-BOM polarity before locking BOM.

## 4. Fabrication Outputs
- Gerber archive (`F.Cu`, `B.Cu`, `F.Mask`, `B.Mask`, `F.Silkscreen`, `Edge.Cuts`, plus `In1.Cu`..`In4.Cu` for 4/6-layer)
- Excellon drill files (`.drl`)
- Pick-and-place CPL (`.csv`) + BOM (`.csv`) with LCSC part numbers + 3D `.step`
