# DIY Single-Sided Water-Wash PCB Design Rules

1. **Copper Layer Constraint**: Route all copper traces strictly on **`B.Cu`** (bottom layer). Crossovers must use insulated top-side wire jumpers or 0-ohm THT bridges annotated on `F.Silkscreen` / `User.Drawings`.
2. **Etching & Manual Drilling Tolerances**:
   - Minimum signal trace width (`DEFAULT`, `LOGIC`): **`>= 0.8 mm`**
   - Minimum `POWER` NetClass trace width (`12V`, `5V`, `VM`, `GND`): **`>= 1.8 mm`**
   - Minimum copper-to-copper / pad clearance: **`>= 0.6 mm`**
   - Minimum THT pad outer diameter: **`>= 2.2 mm`** (drill `0.9 ~ 1.0 mm` for standard 0.1" headers)
3. **Power & Bring-Up Safety**:
   - Place a **`JP_5V_CHECK`** 2-pin isolation jumper header between any DC-DC buck regulator output and sensitive MCU/servo 5V rails so the builder measures `5.0 V` before soldering/bridging power.
   - Add bulk electrolytic capacitors (`>= 470 uF`) near motor driver `VM` inputs and servo rails to prevent brownout resets.
   - Keep `LOGIC` NetClass `3.3 V` MCU GPIOs isolated from `5 V` sensors and `POWER` rails (prefer `3.3 V`-compatible modules or add voltage dividers).
4. **Exposure & Fabrication Outputs**:
   - 1:1 **mirrored** `B.Cu` PDF for UV exposure (toner/film contact side down)
   - Drill map PDF + `.drl` Excellon file
   - 3D `.step` model for mechanical enclosure interference verification
