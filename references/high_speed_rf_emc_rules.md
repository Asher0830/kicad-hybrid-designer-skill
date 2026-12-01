# High-Speed Digital, RF & EMC/PI Design Rules

Use this reference whenever a board includes USB, SPI (> 10 MHz), Ethernet, CAN, Wi-Fi/BLE RF antennas, switching regulators (SMPS), or motor drivers.

## 1. Layer Stackup Discipline
- **2-Layer Boards** (low/medium speed + motor/MCU):
  - Route signals primarily on `F.Cu` and dedicate `B.Cu` as an **unbroken ground pour** (`GND`) with minimal short jumpers.
- **4-Layer Boards** (high-speed USB/ETH/SDIO/RF):
  - **Recommended stackup**: `L1: Signal + RF` / `L2: Solid GND` / `L3: Power + Low-Speed` / `L4: Signal + GND pour`.
  - Never route high-speed signals across a split or slot in `L2 GND` — interrupted return paths create large loop antennas and radiated EMI.

## 2. Controlled Impedance & Differential Pairs
Run `scripts/calc_impedance.py` for the target fab stackup (e.g., `jlc-4l-3313`, `jlc-4l-7628`) before creating canonical NetClasses (`RF_50`, `DIFF_PAIR`, `USB_DIFF`, `ETH_DIFF`). Include solder-mask loading via `--solder-mask-thickness-mm` (default `0.025` mm, `0.0` for uncoated) and `--solder-mask-er` (default `3.5`), and use `--mode cpwg --coplanar-gap-mm <gap>` for coplanar-waveguide RF lines:
- **USB 2.0 (`90 Ω` diff, `USB_DIFF`)**: Match `D+`/`D-` skew `< 0.5 mm`, maintain `>= 3W` clearance to adjacent traces, avoid stubs and vias where possible.
- **100BASE-TX / 1000BASE-T Ethernet (`100 Ω` diff, `ETH_DIFF`)**: Keep magnetics/RJ45 boundary isolated; route TX/RX pairs symmetrically with `<= 0.5 mm` intra-pair skew.
- **Generic Differential Pairs (`DIFF_PAIR`)**: Use for LVDS/CAN-FD/MIPI interfaces requiring controlled differential impedance and `<= 0.5 mm` skew.
- **50 Ω RF Feed (`RF_50`, ESP32 external antenna / u.FL / SMA)**: Compute width with `--mode microstrip` or `--mode cpwg --coplanar-gap-mm 0.2` and stitch with `GND` fence vias along both sides.

## 3. Return Path & Stitching Vias
- Every time a high-speed signal (`HS_CLK`, `SPI`, `USB_DIFF`, `ETH_DIFF`, `RF_50`) transitions between layers via a signal via, place a **`GND` return stitching via within `1.5–2.0 mm`** connecting the reference planes.
- Keep `GND` stitching vias around board perimeter and RF sections spaced `<= λ/10` (`~6–10 mm` for 2.4 GHz).

## 4. RF Antenna & Crystal Placement
- **ESP32 / BLE PCB Antenna**: Overhang the antenna past the main board edge or enforce an all-layer copper keepout (`RF_KEEPOUT` zone: no tracks, no ground pour, no silk/components underneath).
- **Crystals / Oscillators (`HS_CLK`)**: Place within `<= 5 mm` of MCU XTAL pins, guard with a local `GND` island connected to main `GND` at one clean point, and forbid switching/PWM traces underneath.

## 5. Power Integrity (PI) & SMPS / Motor EMC
- **Decoupling Capacitors (`POWER`, `LOGIC`, `DEFAULT`)**: Place `100 nF` MLCCs within `<= 3–5 mm` of every IC `VCC/VDD` pin; route `IC_VCC -> Cap Pad -> Power Plane` (never via-before-cap).
- **Buck Regulator Hot Loop (`POWER`)**: Minimize loop area of `VIN Cap -> High-Side Switch -> SW Inductor -> GND`. Keep the `SW` copper pour compact (low area, wide enough for current) so it doesn't radiate `dV/dt` noise.
- **Motor Drivers (Star Ground, `POWER` vs `LOGIC`)**: Separate high-current motor `PGND` (`VM` bulk cap + stepper/H-bridge return in `POWER`) from sensitive `3.3V` MCU/sensor `AGND/DGND` (`LOGIC`), joining cleanly at the main power entry capacitor.

## 6. KiCad LIBEVAL `.kicad_dru` Syntax Caveat (`==` Wildcards vs `.matches()`)
- **Canonical NetClass Assignment**: Assign high-current, SMPS switching (`SW*`), and motor (`MOTOR*`) nets to the canonical `POWER` NetClass and sensitive `3.3 V` MCU/sensor nets to `LOGIC`.
- **KiCad LIBEVAL Compatibility Note**: `resources/power_motor_emc.kicad_dru` uses `A.NetName.matches('^SW.*')` / `A.NetName.matches('^MOTOR.*')` alongside `A.NetClass == 'POWER'` and `B.NetClass == 'LOGIC'` for cross-checker compatibility. However, KiCad's native LIBEVAL DRC engine uses glob wildcards (`A.NetName == 'SW*'`, `A.NetName == 'MOTOR*'`) and does **not** support `.matches(...)` — in KiCad 10 `kicad-cli pcb drc`, any `.kicad_dru` containing `.matches(...)` fails LIBEVAL rule compilation silently and skips the rules in that file. For live `kicad-cli pcb drc` enforcement on `SW*`/`MOTOR*` nets, either assign those nets to `POWER` in a board `.kicad_dru` without `.matches(...)` or use native `A.NetName == 'SW*'` / `A.NetName == 'MOTOR*'` wildcards locally.

