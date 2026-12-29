# Demo 6 Spartan-7 dual-BGA DDR3L devboard benchmark

This six-layer, 115 × 85 mm design (`jlcpcb-6l-highspeed` / `jlc-6l-3313`) exercises full automatic routing across 94 components (98 footprints including four M3 mounting holes) and 124 nets with zero hand-routed traces. It uses locked component locations, 0.35 mm pad / 0.15 mm drill VIPPO vias, and zero rule waivers.

## Hardware scope

- **Dual 0.8 mm BGAs**: `XC7S25-1CSGA225C` (`U1`, 225 balls, 141 connected pins + 84 NC) and `MT41K256M16LY-107:N` (`U2`, 96 balls, 91 connected pins + 5 unbonded NC balls).
- **Full 16-bit DDR3L interface**: 49 DDR3L signal nets plus `DDR_ZQ`, `DDR_VREFCA`, and `DDR_VREFDQ`. Both byte lanes (`DDR3L_BYTE0` and `DDR3L_BYTE1`, 11 nets each) are length-matched to within 0.25 mm using Xilinx UG586 Bank 34 pin rules (`B3/B4`, `D3/E3`, `J1/K1`).
- **High-speed peripherals**: HDMI-A transmitter with series AC coupling capacitors (`C10`–`C17`), USB-C with `USBLC6-2SC6` ESD protection, `ACM2012` common-mode choke, and `CP2102N` QFN-24 UART bridge, plus `W25Q64` QSPI flash, 100 MHz oscillator, JTAG header, RGMII PHY header, and status LEDs.
- **4-rail power tree**: Four `TLV62569` buck converters (`+1V0`, `+1V35`, `+1V8`, `+3V3`) feeding `In3.Cu` split power islands (`+1V0` and `+1V35` via `auto_island: true` over `+3V3` `background: true`).

## Reproducing acceptance

From the repository root with KiCad 10 and its libraries installed, run:

```sh
python demo/run_acceptance.py demo6
python demo/run_acceptance.py demo6-multipage
```

Acceptance requires clean ERC and DRC, complete copper connectivity, zero SI/EMC/PI errors, warnings, and waivers, zero SI-007 crossings, both DDR3L byte lanes within 0.25 mm skew (11/11 nets each), and clean BOM, CPL, and Gerber checks.

## Measured results (KiCad 10.0.9, `--no-cache`)

- **Single-page (`demo6`)**: `PASS` in `79.038 s` (`routing: 57.972 s`, `verification: 8.997 s`, `zone_refill: 6.571 s`, `export: 4.836 s`, `0` PathFinder rip-up rounds). `1,872` segments, `377` vias, `ERC=0/0`, `Unconn(DRC=0, AST=0)`, `DRC=0`, `SI=(0, 0, info=0, waived=0)`, `SI-007=0`, `PI-001=0`.
- **Byte lanes**: `DDR3L_BYTE0` 11/11 matched to `0.1238 mm` (`48.4586`–`48.5824 mm`); `DDR3L_BYTE1` 11/11 matched to `0.0860 mm` (`48.9277`–`49.0137 mm`).
- **Auto-island & fab checks**: `In3.Cu` generated 2 islands (`+1V0`, `+1V35`, max 30 vertices, `0` `VAL-POUR-002` errors). `BOM-001` passed (`87/94` valid LCSC, `0` errors/warnings), `CPL-001` passed (`0` errors/warnings, `cpl_orientation_check.svg` generated), and `gerber_validation` passed (`411` drill hits, `min_diam_mm=0.15`, `0` duplicates/OOB).
- **Multi-page (`demo6-multipage`)**: `PASS` in `74.448 s` across 4 hierarchical `.kicad_sch` sheets (`routing: 54.436 s`, `verification: 9.060 s`, `zone_refill: 6.568 s`), with identical zero-error/zero-warning gate results and byte-lane skews (`0.1238 mm` / `0.0860 mm`).
