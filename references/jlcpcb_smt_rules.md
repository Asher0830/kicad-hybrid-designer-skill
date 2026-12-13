# JLCPCB Multi-Layer & LCSC SMT Design Rules

1. **Standard 2/4-Layer Capabilities**:
   - Minimum trace width / spacing: `>= 0.127 mm (5 mil)` (prefer `>= 0.2 mm` for `DEFAULT`/`LOGIC` signals, `>= 0.8 mm` for `POWER`, or `calc_impedance.py` widths for `RF_50`/`DIFF_PAIR`/`USB_DIFF`/`ETH_DIFF`/`HS_CLK`/`SPI`)
   - Minimum via drill / diameter: `0.3 mm / 0.6 mm`
   - Prefer continuous `GND` copper pour on `B.Cu` (2-layer) or dedicated inner ground plane (4-layer)
2. **LCSC / JLCPCB SMT Cost Optimization**:
   - Prefer **Basic** parts over **Extended** parts whenever available in JLCPCB/LCSC catalog (`lcsc` field) to avoid per-reel loading fees.
   - Verify stock availability and package-to-footprint pin-1 polarity before locking BOM.
3. **Fabrication Outputs**:
   - Gerber archive (`F.Cu`, `B.Cu`, `F.Mask`, `B.Mask`, `F.Silkscreen`, `Edge.Cuts`, plus `In1.Cu`/`In2.Cu` if 4-layer)
   - Excellon drill files (`.drl`)
   - Pick-and-place CPL (`.csv`) + BOM (`.csv`) with LCSC part numbers + 3D `.step`
