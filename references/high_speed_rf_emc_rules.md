# High-Speed Digital, RF & EMC/PI Design Rules

Use this reference whenever a board includes USB, SPI (> 10 MHz), Ethernet, CAN, Wi-Fi/BLE RF antennas, switching regulators (SMPS), or motor drivers.

## 1. Layer Stackup & Grounding Discipline
- **2-Layer Boards** (low/medium speed + motor/MCU):
  - Route signals primarily on `F.Cu` and dedicate `B.Cu` as an **unbroken ground pour** (`GND`) with minimal short jumpers.
  - Because 2-layer boards lack a solid internal reference plane, isolate noisy high-current `PGND` (`VM` / motor / SMPS return) from sensitive `AGND`/`DGND` (`LOGIC`) using clean **single-point Star Grounding** at the main power entry bulk capacitor.
- **4/6-Layer Boards** (high-speed USB/ETH/SDIO/RF):
  - **Recommended 4L stackup**: `L1: Signal + RF` / `L2: Solid GND` / `L3: Power + Low-Speed` / `L4: Signal + GND pour`.
  - **Unbroken `L2 GND` + Spatial Partitioning**: Maintain a **single continuous, unbroken `L2 GND` plane** across the digital board and control return currents via **spatial component partitioning** (grouping RF, SMPS, PHY, and MCU cleanly into separate board zones). Do **not** cut slots or isolated islands into `L2 GND` under crystals or digital ICs, and never route high-speed traces across any split in `L2`.

## 2. Controlled Impedance, Differential Skew & Ethernet Isolation
Run `scripts/calc_impedance.py` for the target fab stackup (e.g., `jlc-4l-3313`, `jlc-4l-2116`, `jlc-4l-7628`, `jlc-6l-3313`, `jlc-6l-2116`, `jlc-6l-7628`) before creating canonical NetClasses (`RF_50`, `DIFF_PAIR`, `USB_DIFF`, `ETH_DIFF`, `TMDS_DIFF`, `CAN_DIFF`, `LVDS`). Include solder-mask loading via `--solder-mask-thickness-mm` (default `0.025` mm, `0.0` for uncoated) and `--solder-mask-er` (default `3.5`), and use `--mode cpwg --coplanar-gap-mm <gap>` for coplanar-waveguide RF lines:
- **Differential Skew Tiers**: Target **`<= 0.5 mm`** intra-pair skew as the general design objective; respect protocol specification ceilings (**`0.15 mm`** for HDMI/DVI `TMDS_DIFF`, **`0.25 mm`** for `LVDS`, **`1.0 mm`** for USB 2.0 `USB_DIFF` and `CAN_DIFF`, **`1.5 mm`** for 100M Ethernet `ETH_DIFF`, **`0.5 mm`** for `DIFF_PAIR`). Use uniform-amplitude (`>= 0.40 mm`), uniform-pitch 45° trombone meanders only where skew exceeds target—avoid fragmented micro-bumps.
- **USB 2.0 (`90 Ω` diff, `USB_DIFF`)**: `<= 0.5 mm` target (`1.0 mm` ceiling), maintain `>= 3W` clearance to adjacent traces, avoid stubs and vias where possible.
- **100BASE-TX / 1000BASE-T Ethernet (`100 Ω` diff, `ETH_DIFF`)**:
  - Route TX/RX pairs symmetrically with `<= 0.5 mm` target (`1.5 mm` ceiling).
  - **MagJack / Transformer Isolation Moat**: Enforce a **`>= 1.5–2.0 mm` all-layer copper-free isolation moat** between primary line side (`RJ45` cable side / Chassis `GND`) and secondary `PHY` digital `GND` (`1500 Vrms` RMS isolation withstand). Forbid extending internal `L2`/`L3`/`L4` `GND` planes under RJ45 MagJack primary pins.
- **HDMI / DVI (`100 Ω` diff, `TMDS_DIFF`)**: `<= 0.15 mm` intra-pair skew, monotonic lane ordering, `>= 3W` isolation.
- **CAN / CAN-FD (`120 Ω` diff, `CAN_DIFF`)**: `<= 1.0 mm` skew, prioritize common-mode symmetry and short stubs to TVS/choke protection.
- **LVDS (`100 Ω` diff, `LVDS`)**: `<= 0.25 mm` skew, `>= 3W` isolation.
- **Generic Differential Pairs (`DIFF_PAIR`)**: Use for general impedance-controlled differential pairs requiring `<= 0.5 mm` skew.
- **50 Ω RF Feed (`RF_50`, ESP32 external antenna / u.FL / SMA)**: Compute width with `--mode microstrip` or `--mode cpwg --coplanar-gap-mm 0.2` and stitch with `GND` fence vias along both sides.

## 3. Return Path & 2.4 GHz Stitching Vias
- Every time a high-speed signal (`HS_CLK`, `SPI`, `USB_DIFF`, `ETH_DIFF`, `TMDS_DIFF`, `LVDS`, `RF_50`) transitions between layers via a signal via, place a **`GND` return stitching via within `1.5–2.0 mm`** connecting the reference planes.
- **2.4 GHz RF Fence & Perimeter Stitching**: Account for FR-4 dielectric constant ($\varepsilon_r \approx$ 4.2–4.4 $\Rightarrow \lambda_g \approx 60\text{ mm}$ at 2.4 GHz); space `GND` stitching vias around RF feeds and board perimeter at **`3–6 mm`** ($\lambda_g / 20$ to $\lambda_g / 10$).

## 4. RF Antenna & Crystal Placement
- **ESP32 / BLE PCB Antenna**: Overhang the antenna past the main board edge or enforce an all-layer copper keepout (`RF_KEEPOUT` zone: no tracks, no ground pour, no silk/components underneath — avoid duplicating keepouts already embedded inside official KiCad `RF_Module` footprints).
- **Crystals / Oscillators (`HS_CLK`)**: Place within `<= 5 mm` of MCU XTAL pins and forbid switching/PWM traces underneath:
  - **4-Layer+**: Surround the crystal on `L1` with a copper **Guard Ring** stitched directly into the **unbroken `L2 GND` plane** (no isolated cutout in `L2`).
  - **2-Layer**: Shield with a local `GND` island tied to main `GND` at a single clean point near the MCU XTAL return pin.

## 5. Power Integrity (PI) & SMPS / Motor EMC
- **Decoupling Capacitors (`POWER`, `LOGIC`, `DEFAULT`)**: Place `100 nF` MLCCs within `<= 3–5 mm` of every IC `VCC/VDD` pin; route `IC_VCC -> Cap Pad -> Power Plane` (never via-before-cap).
- **Buck Regulator Hot Loop (`POWER`)**: Minimize loop area of `VIN Cap -> High-Side Switch -> SW Inductor -> GND`. Keep the `SW` copper pour compact (low area, wide enough for current) so it doesn't radiate `dV/dt` noise.
- **Motor Drivers (`POWER` vs `LOGIC`)**: Isolate high-current `VM` bulk cap and H-bridge/stepper return (`POWER`) from sensitive `3.3 V` MCU/sensor (`LOGIC`) via spatial partitioning on 4L+ boards or single-point Star Grounding at the bulk entry capacitor on 2L boards.
- **Lightweight Power Copper Necking & DC Current Density (`PI-001`)**: `scripts/audit_si_emc.py` checks `POWER` traces (exempting short pad escapes `<= 3.0 mm`), copper pour / split-island bridges (summing parallel webs between foreign antipads), and inter-layer via transitions using IPC-2221 ampacity, outer vs inner copper weight (`1 oz` outer / `0.5 oz` inner default on `>= 4L`), and DC current density (`A/mm²`). Provide budgets via `design.json` (`fab.power_current_a`, `fab.inner_copper_oz`, `fab.rail_currents_a`, `fab.max_current_density_a_mm2`) or CLI flags (`--power-current-a`, `--rail-current NET=AMPS`, `--inner-copper-oz`, `--max-current-density`).

## 6. KiCad LIBEVAL `.kicad_dru` Syntax (`==` Glob Wildcards vs `.matches()`)
- **Canonical NetClass Assignment**: Assign high-current, SMPS switching (`SW*`), and motor (`MOTOR*`) nets to the canonical `POWER` NetClass and sensitive `3.3 V` MCU/sensor nets to `LOGIC`.
- **KiCad LIBEVAL Compatibility**: `resources/power_motor_emc.kicad_dru` uses native KiCad LIBEVAL glob wildcards (`A.NetName == 'SW*'` and `A.NetName == 'MOTOR*'`) alongside `A.NetClass == 'POWER'` and `B.NetClass == 'LOGIC'`. Do **not** use `.matches(...)` in `.kicad_dru` files—KiCad's LIBEVAL DRC engine does not support `.matches(...)`, causing the entire `.kicad_dru` file to fail compilation silently and skip rule enforcement in `kicad-cli pcb drc`.
