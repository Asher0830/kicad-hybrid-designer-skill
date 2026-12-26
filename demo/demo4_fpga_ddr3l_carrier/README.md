# Demo 4 DDR3L routing benchmark

This six-layer, 100 × 75 mm design exercises automatic routing between an XC7S25 in a CSGA225 package and the lower byte lane of an MT41K256M16LY in a 96-ball package. It also exercises TMDS with series coupling capacitors, USB 2.0 and an RGMII header. External supplies feed the rail header. The design covers the DDR3L byte-lane interconnect and leaves memory command, address and the upper byte lane outside its scope.

The design starts with locked component locations and zero hand-routed traces. The 0.45 mm through-via diameter meets the active fabrication rule. The two +1V0 capacitors near the FPGA face the same direction so their rail pads can connect without routing past a ground pad. The DRAM no-connect list includes the five unbonded package balls. [Micron MT41K256M16LY data sheet, Figure 7](https://www.alliancememory.com/wp-content/uploads/pdf/micron/Micron_4Gb_DDR3_SDRAM_PartNo.MT41K256M16LY-107.pdf#page=18)

From the repository root with KiCad 10 and its libraries installed, run:

```sh
python demo/run_acceptance.py demo4
```

Acceptance requires clean ERC and DRC, complete copper connectivity, zero SI errors and zero SI-007 crossings. It also requires at most three PI-001 findings, measured byte-lane spread of at most 0.25 mm, and the BOM, CPL and Gerber checks. Review the reports under `_acceptance/demo4/reports/`. The previous prototype had two open power nets and exceeded the byte-lane limit. The updated contract passed preflight and awaits a fresh routing run.
