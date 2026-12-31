# kicad-hybrid-designer

[![CI](https://github.com/Asher0830/kicad-hybrid-designer-skill/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Asher0830/kicad-hybrid-designer-skill/actions/workflows/ci.yml)
[![Python 3.10+](https://badgen.net/badge/Python/3.10%2B%20%28stdlib%20only%29/3776AB)](https://www.python.org/)
[![KiCad 8 | 9 | 10](https://badgen.net/badge/KiCad/8%20%7C%209%20%7C%2010/314CB0)](https://www.kicad.org/)
[![Release](https://badgen.net/badge/version/v0.7.5/green)](./CHANGELOG.md)
[![License: MIT](https://badgen.net/badge/License/MIT/blue)](./LICENSE)

[English README](./README.md) · [快速上手](#quickstart) · [實板範例](#benchmarks) · [內部原理](#how-it-works) · [進階控制](#advanced) · [CLI 與 CI](#cli) · [適用邊界](#limits) · [驗收基準](./docs/acceptance.md) · [版本紀錄](./CHANGELOG.md) · [開發路線圖](./ROADMAP.md)

> **把設計紀律寫進工具硬閘門，而不是寫進祈禱式 Prompt。**
>
> *不懂細節走預設就能出板，想自己掌舵也能控到每一條線寬與規則。*

![KiCad Hybrid Designer v0.7.5 — 系統架構與閉環資料流動畫](./docs/images/architecture_demo.gif)

這個工具用來產生、佈線與檢查原生的 **KiCad 8 / 9 / 10** 板子（原理圖、PCB、整理過的絲印，以及可直接下單的 JLCPCB 或單面 DIY 檔案）。全程只用 **Python 3.10+ 標準函式庫** — 不用 `pip install`，不用裝 Java，也不用架 MCP server。

<a id="quickstart"></a>

## 快速上手：預設模式

如果你只想快點做出第一版能跑的板子，不想先搞懂疊構代號、阻抗公式或繞線參數，直接走預設模式就好。

### 1. 安裝 Skill

支援 Claude Code、Antigravity、Gemini CLI、Codex、Cursor 或任何能讀取 `SKILL.md` 的 Agent：

```bash
# 跨 Agent 一鍵安裝（skills.sh — 支援 Claude Code、Cursor、Codex、Antigravity、Gemini CLI、Windsurf 等）
npx skills add Asher0830/kicad-hybrid-designer-skill

# Claude Code Plugin Marketplace
/plugin marketplace add Asher0830/kicad-hybrid-designer-skill
/plugin install kicad-hybrid-designer@kicad-hybrid-designer-skill

# Gemini CLI
gemini skills install https://github.com/Asher0830/kicad-hybrid-designer-skill.git

# 或手動 clone（~/.claude/skills、~/.gemini/config/skills 或 .agents/skills）
git clone https://github.com/Asher0830/kicad-hybrid-designer-skill.git ~/.claude/skills/kicad-hybrid-designer
```

### 2. 用白話講出你想做的板子

> *「幫我做一塊 USB-C 供電的 ESP32 感測器小板，帶一組 I2C 排針，走 JLCPCB 貼片，跑完檢查並匯出打板檔案。」*

### 3. 預設模式會自動幫你做這些事

- 挑選安全的板層、線寬與過孔尺寸，自動擺件、佈線，並把壓到焊盤的絲印編號移開。
- 實際呼叫 KiCad 跑完檢查（ERC、DRC、連通性、訊號／電源／組裝規則），全部過關才算完成。
- 產出原生 KiCad 專案檔、正背面預覽圖與可以直接上傳下單的製造資料夾；如果沒過，會給你一份精簡的修改清單。

### 還沒裝 KiCad？10 秒離線試跑看看

```bash
git clone https://github.com/Asher0830/kicad-hybrid-designer-skill.git
cd kicad-hybrid-designer-skill
python ./scripts/run_pipeline.py --spec ./tests/fixtures/quickstart_usb_spi.json --out-dir ./_usb_spi --skip-kicad-cli --no-kicad-lib
```

跑完會在 `./_usb_spi` 產生範例 KiCad 專案與檢查報告，不會呼叫 `kicad-cli`。

<a id="benchmarks"></a>

## 實板預覽與實測基準（`v0.7.5`）

以下皆為 [demo/](./demo/) 通過 4 大鐵律後由 KiCad 渲染的成品圖（`reports/preview_pcb_*.png`）：

| Demo 1 · 單面 DIY PWM（`B.Cu`） | Demo 2 · 4 層 STM32 紀錄器（`F.Cu`） | Demo 3 · 6 層 Artix-7 FPGA（`F.Cu`） |
| :---: | :---: | :---: |
| ![Demo 1 DIY PWM B.Cu](./docs/images/demo1_diy_bottom.png) | ![Demo 2 4L STM32 Logger F.Cu](./docs/images/demo2_4l_logger_top.png) | ![Demo 3 6L Artix-7 FPGA F.Cu](./docs/images/demo3_6l_fpga_top.png) |
| `80×60 mm`、`21` 元件、`0` 過孔（[規格](./demo/demo1_diy_pwm_driver/design.json)） | `95×70 mm`、`63` 元件、USB-C/CAN/RS-485（[規格](./demo/demo2_stm32_data_logger/design.json)） | `90×70 mm`、`102` 元件、`0` 手寫路徑（[規格](./demo/demo3_artix7_fpga_carrier/design.json)） |

| Demo 6 · 6 層 Spartan-7 + 完整 16-bit DDR3L（`F.Cu`） | Demo 6 · 6 層 Spartan-7 + 完整 16-bit DDR3L（`B.Cu`） |
| :---: | :---: |
| ![Demo 6 6L Spartan-7 DDR3L F.Cu](./docs/images/demo6_boss_6l_ddr3l_top.png) | ![Demo 6 6L Spartan-7 DDR3L B.Cu](./docs/images/demo6_boss_6l_ddr3l_bottom.png) |
| `115×85 mm`、`94` 元件（`98` 封裝）、`124` 網路、`0` 手寫路徑（[規格](./demo/demo6_spartan7_ddr3l_devboard/design.json) · [說明](./demo/demo6_spartan7_ddr3l_devboard/README.md)） | 雙 0.8 mm BGA（`XC7S25` + `MT41K256M16LY`）、雙 byte lane 等長 `<= 0.25 mm`（`0.1238` / `0.0860 mm`） |

### 旗艦範例實測（KiCad 10 實機、`--no-cache`、零 Java / MCP）

| 範例 | 疊構 / 尺寸 | 元件 / 網路 | 冷跑耗時 | 4 大鐵律（`ERC / 未連 / DRC / SI 錯誤, 警告`） | 實測重點 |
| :--- | :--- | :---: | ---: | :---: | :--- |
| [Demo 1](./demo/demo1_diy_pwm_driver/design.json) | 1L `diy-water-wash`（`80×60 mm`） | `21 / 14` | `7.2–8.6 s` | **`0 / 0 / 0 / (0, 0)`** | `PI-001 = 0`、1:1 鏡像 DIY 蝕刻包 |
| [Demo 2](./demo/demo2_stm32_data_logger/design.json) | 4L `jlc-4l-3313`（`95×70 mm`） | `63 / 45` | `48.3 s` | **`0 / 0 / 0 / (0, 0)`** | `4` 組差動對（`skew = 0`）、`PI-001 = 0`、`SI-007 = 0` |
| [Demo 3](./demo/demo3_artix7_fpga_carrier/design.json) | 6L `jlc-6l-3313`（`90×70 mm`） | `102 / 51` | **`50.7 s`** | **`0 / 0 / 0 / (0, 2*)`** | 較 `v0.7.1` 快 `64.3%`、`PI-001 = 2`（自 `15` 下降）、原生 VIP + `auto_island` |
| [Demo 4](./demo/demo4_fpga_ddr3l_carrier/design.json) | 6L VIPPO（`100×75 mm`） | `39 / 54` | **`32.5 s`** | **`0 / 0 / 0 / (0, 0)`** | `DDR3L_BYTE0` `11/11` 等長至 `0.0846 mm`（`<= 0.25 mm`）、`PI-001 = 0`、BOM/CPL/Gerber 全過 |
| [Demo 6](./demo/demo6_spartan7_ddr3l_devboard/design.json) | 6L VIPPO（`115×85 mm`） | `94 / 124` | **`79.0 s`** | **`0 / 0 / 0 / (0, 0)`** | 雙 0.8 mm BGA、完整 16-bit DDR3L（`BYTE0` `0.1238 mm`、`BYTE1` `0.0860 mm`）、零豁免、`PI-001 = 0`、`SI-007 = 0`（[說明](./demo/demo6_spartan7_ddr3l_devboard/README.md)） |

*\*Demo 3 的 `2*` 是兩處擁擠的 `+5V` `F.Cu<->B.Cu` 單孔 `PI-001` warning（`0` error，4 大鐵律仍全過；最新 KiCad 10.0.9 回歸實跑降至 `PI-001 = 1`、耗時 `35.0 s`；Demo 4 達 `25.8 s` / `0.0702 mm` skew）。Demo 5（[邊界測試檔](./demo/demo5_fpga_sfp_frontier/design.json)，`484`-ball + SFP+）會在前置檢查安全退出 `1` 並回報超出範圍。完整測試方法與數據見 [docs/acceptance.md](./docs/acceptance.md)。*

<a id="how-it-works"></a>

## 內部原理與把關機制

### 為什麼這樣設計

- **用 `kicad-cli` 硬閘門取代運氣**：不會因為 AI 說「畫好了」就算過，必須同時通過即時 ERC、連通性、DRC、SI/EMC、PI 與 BOM/CPL 檢查。
- **直接讀寫 KiCad 純文字 AST，不碰 MCP / Java / `pip install`**：不靠不穩定的 GUI 點按，結果固定可重現，方便丟進 Git diff 或 CI 自動跑。
- **不破壞原本的工作檔**：`--audit-only` 不碰原始 `.kicad_pcb`、`--route-only` 會先複製到 `--out` 再佈線、`--preserve-sch` 會用 SHA-256 鎖住手繪原理圖。

### 跑完會產出什麼

```text
<out-dir>/
  <board>.kicad_{sch,pcb,pro,dru}       # 原生 KiCad 8/9/10 專案
  reports/
    actionable_fixes.txt                # <= 30 行摘要，根因優先排在最上面
    pipeline_report.json                # 機器可讀的閘門與各階段統計
    review_bundle.json                  # 加上 --export-review-bundle 時產生
    preview_pcb_{top,bottom}.png        # 本機有 kicad-cli 時渲染
<export-dir>/
  gerbers_and_drill.zip                 # RS-274X + Excellon 鑽孔壓縮包
  gerber_validation.json                # 6 項 Gerber／鑽孔檢查結果
  jlcpcb_bom.csv / jlcpcb_cpl.csv       # SMT 檔（DIY 模式為 etch_mirror_B_Cu.pdf）
  cpl_orientation_check.svg             # Pin 1 與旋轉角度覆核圖
```

### 4 大自動化鐵律

同時通過以下 4 項即時 `kicad-cli` 閘門才會判定 `"all_passed": true`；未過時會對受影響區塊做局部增量重繞，並輸出 `reports/actionable_fixes.txt`。新建板卡在佈線後預設也會跑一次絲印防碰撞重排，把壓到焊盤、絲印線或板邊的 Reference 編號挪開（可於 `placement.optimize_silkscreen` 關閉）。

1. **`erc_zero_errors`**：`kicad-cli sch erc` 錯誤數 `= 0`（純 PCB 模式明確標記略過）。
2. **`routed_100_percent`**：`DRC 未連線 = 0`、AST `incomplete_nets = 0` 且 `同層短路 = 0`。
3. **`drc_zero_errors`**：對照產出的 `.kicad_dru` 達成 `DRC 錯誤 = 0`（單面 DIY 另強制 `B.Cu` 零違規）。
4. **`si_emc_zero_unwaived`**：`SI-001`..`SI-008` 與 `PI-001` 未豁免錯誤數 `= 0`（`BOM-001/002` 與 `CPL-001` 則於匯出及 `--audit-only` 同步稽核）。

### `reports/actionable_fixes.txt` 輸出示意

以下是檢查抓到問題時的格式示意（實際格式由 [actionable_fixes.py](./scripts/_pipeline/actionable_fixes.py) 產生，上限 30 行，根因類錯誤置頂）：

```text
[REOPTIMIZE_PLACEMENT] error U1: Routing stalled with 6 unrouted net(s); congested unlocked component(s): U1 (6 pins). -> Inspect reports/preview_pcb_top.png, adjust IC orientation / placement.groups / component spacing around U1, and re-run run_pipeline.py with --reoptimize-placement (or try a different --seed). On a dense <=4-layer board, also consider...
[SI-002] error USB_DP/USB_DM: Diff pair 'USB_DP/USB_DM' skew 1.84 mm (limit 1.0 mm), via difference 1. -> Match P/N via counts and lengths in design.json routes or via KiCad interactive length tuning.
[PI-001] warning +5V: Power net '+5V' transitions F.Cu<->B.Cu via 1 barrel(s) (capacity 1.12 A < 2.00 A, J=142.3 A/mm^2); recommend >= 2 vias. -> Add parallel power stitching vias on '+5V' (F.Cu<->B.Cu) up to >= 2 vias (or enlarge via drill).
[CPL-001] warning U1: Verify CPL orientation for 'U1' (LQFP-64, offset=+270 deg, source=table, confidence=medium) in cpl_orientation_check.svg & JLCPCB 3D preview. -> Inspect fab/cpl_orientation_check.svg and JLCPCB 3D preview, then set jlcpcb_rot_offset on 'U1' if needed.
```

<details>
<summary>靜態 SI / EMC / PI / 製造稽核規則明細與佈線後處理</summary>

| 規則 ID | 檢查項目 | 攔截重點（`v0.7.5`） |
| :--- | :--- | :--- |
| `SI-001` | 銳角／90° 轉角 | 夾角 `<= 90°`、影響高頻阻抗連續性的轉折 |
| `SI-002` | 差動對偏斜／過孔 | `+`/`-` 線長偏斜（可跨 AC 耦合電容、`0 Ω` 跳線與 4 腳 CMC `L*`/`T*`/`FL*`/`CMC*` 計算；繼承具名介面最嚴上限如 USB `1.0 mm`） |
| `SI-003` / `SI-008` | 回流與縫合過孔 | 高速訊號換層處缺少鄰近 GND 回流／縫合過孔 |
| `SI-004` | 退耦電容距離 | 退耦電容距離 IC 電源腳 `> 12 mm` |
| `SI-005` | 禁區入侵 | 銅線、過孔或元件侵入 `RF_ANT` 或機構禁區 |
| `SI-006` / `SI-007` | 參考平面與裂縫跨越 | 參考平面缺損與跨分割檢核（豁免自有 PTH 焊盤反焊盤出線，仍會攔截他網挖孔與真實分割） |
| `PI-001` | 電源完整性 | 銅線頸縮、單孔載流與電流密度（`branch_load_heuristic` 將 `>= 1 kΩ` 上拉／LED 微負載降為 `info`；外層細間距電源頸縮下修至 `0.20 mm`） |
| `BOM-001/002` & `CPL-001` | 組裝資料稽核 | 離線／線上 LCSC BOM 檢核 + CPL 旋轉方向對照 [jlcpcb_rot_table.json](./resources/jlcpcb_rot_table.json) |

`v0.7.5` 內建佈線後處理：無碰撞絲印 Reference 標號重排（[silkscreen.py](./scripts/_placement/silkscreen.py)）、壅塞內層電源主幹的局部區段加寬（`>= 0.60 mm`）、依實際銅箔連通關係分群的並聯電源過孔，以及電源焊盤逃逸受阻時的 courtyard neckdown 回退。

</details>

<a id="advanced"></a>

## 進階用法：細節控制模式

一樣可以讓 AI 從零畫板（或接手既有專案），只是改成把電氣、機構與製造規格鎖死，不依賴預設值。

### 預設 vs 進階可控項目

| 面向 | 預設模式 | 進階控制（寫在 Prompt 或 `design.json`） |
| :--- | :--- | :--- |
| **疊構與機構** | 自動挑 2L/4L 矩形板 | 指定 `fab.mode`（`diy-water-wash`、`jlcpcb-4l-highspeed`、`jlcpcb-6l-highspeed`、`power-motor-emc`）、疊構代號（如 `jlc-4l-3313`）、自訂板框、安裝孔、`RF_ANT` 禁區 |
| **電氣與電源** | 標準線寬 | 寫明各軌電流 `fab.rail_currents_a`（決定線寬與並聯過孔）、12 組標準 `netclasses`（USB 90Ω、ETH 100Ω、RF 50Ω、CAN）、內層 `auto_island` 分割電源島、DDR3L `length_groups` |
| **擺件與絲印** | 自動擺件與清絲印 | 用 `x_mm`/`y_mm`/`rot_deg` + `locked: true` 釘死連接器或按鍵、用 `placement.groups` 綁定退耦電容距離，或設 `placement.optimize_silkscreen: false` 關掉絲印重排 |
| **特殊封裝與庫** | 單頁原理圖、系統庫 | 開啟 6L+ BGA VIPPO（`routing.astar.enable_vip`）、手寫 `buses`/`routes`、多頁階層原理圖（`--sch-multipage`），或自訂 `--symbols-dir`（優先於系統庫搜尋） |
| **審查嚴格度** | 有未豁免 error 才擋 | 在 `verification.waivers` 記錄有理由的豁免，或開啟 `--si-strict`、`--check-lcsc-online`（線上查 LCSC 庫存）、`--strict-cpl` |

進階 Prompt 範例（同樣從零開始，直接把關鍵約束講清楚）：

> *「幫我設計一塊 4 層 STM32G474 資料紀錄器（`95×70 mm`、`jlc-4l-3313`），USB-C 鎖在板子左側，含 CAN 與 RS-485，電源軌電流 `+5V: 0.8 A`、`+3V3: 0.5 A`，跑完 4 大鐵律並匯出 JLCPCB 製造包。」*

### 只交給它其中一段

入口路由（[SKILL.md](./SKILL.md)）將流程拆成三個精簡子 Skill，只會載入符合你起點的指南：**`kicad-design`**（[skill](./skills/design/SKILL.md)）、**`kicad-audit`**（[skill](./skills/audit/SKILL.md)）與 **`kicad-route`**（[skill](./skills/route/SKILL.md)）。

- **只做打板前審查（`kicad-audit`）**：唯讀檢查既有 `.kicad_pcb` + BOM/CPL，把真正會報廢的錯誤跟可評估接受的警訊分開列。
- **自己擺完件，只交給它佈線（`kicad-route`）**：保留你的元件位置，另存新目錄做自動佈線、鋪銅重填與絲印整理。
- **保留手繪原理圖（`--preserve-sch`）**：匯入 `.kicad_sch` 成 `design.json`，以 SHA-256 鎖住手繪原理圖只自動化 PCB，改完還能用反向 ECO 同步回來。

內建兩條 AI 護欄：**禁止猜腳位**（僅限本機 `.kicad_sym`、已驗證積木或官方 Datasheet）與 **3 回合修錯斷路器**（卡住滿 3 回合就停下來問你，不鬼打牆）。

<details>
<summary><code>design.json</code> 覆寫片段範例與 11 組已驗證積木</summary>

```json
{
  "fab": {
    "mode": "jlcpcb-4l-highspeed",
    "stackup": "jlc-4l-3313",
    "rail_currents_a": { "+5V": 0.8, "+3V3": 0.5 }
  },
  "components": [
    { "ref": "J1", "x_mm": 6.0, "y_mm": 35.0, "rot_deg": 90.0, "locked": true }
  ],
  "placement": {
    "optimize_silkscreen": true,
    "groups": [
      { "anchor": "U1", "members": ["C1", "C2"], "max_dist_mm": 5.0 }
    ]
  },
  "verification": {
    "waivers": [
      { "rule_id": "PI-001", "target": "+5V", "reason": "Peak pulse load only; verified bench margin" }
    ]
  }
}
```

**11 組已驗證積木（[resources/blocks/](./resources/blocks/)）**：`buck_1v0_tlv62569`、`buck_1v8_tlv62569`、`buck_3v3_2a`、`ldo_1v8_1v0`、`ldo_3v3_ams1117`、`usb_c_5v_cc`、`usb_c_power_esd`、`can_rs485_transceiver`、`esp32_min_sys`、`i2c_pullups`、`diy_5v_check_header`。

</details>

<a id="cli"></a>

## 純 CLI 與 CI 用法（不用 AI 也能跑）

如果你想寫自動化腳本、塞進 CI，或單純不想開 AI，直接呼叫底層 CLI 就行。只需 **Python 3.10+**（純標準庫）與本機 **KiCad 8 / 9 / 10**（供即時 ERC/DRC、鋪銅重填、預覽圖與製造包匯出）。

```bash
# 1. 唯讀審查既有板卡（不改原始 .kicad_pcb）
python ./scripts/run_pipeline.py --audit-only ./my_board.kicad_pcb --out-dir ./review --bom ./bom.csv --cpl ./cpl.csv

# 2. 為已擺件板卡自動佈線，輸出到獨立目錄（含鋪銅重填與絲印重排）
python ./scripts/run_pipeline.py --route-only ./placed.kicad_pcb --out ./routed_build --enable-vip --skip-preview

# 3. 從規格檔閉環建板（4 層 STM32 範例 → JLCPCB 製造包）
python ./scripts/run_pipeline.py --spec ./demo/demo2_stm32_data_logger/design.json --out-dir ./_demo2 --export-dir ./_demo2/fab

# 4. Scenario B：鎖定手繪 .kicad_sch（SHA-256 唯讀）+ 反向 ECO
python ./scripts/import_schematic.py --sch ./demo/scenario_b_sample/sample_ldo_board.kicad_sch --out ./_scb/design.json --mode jlcpcb-2l --width-mm 50 --height-mm 35 --layers 2
python ./scripts/run_pipeline.py --spec ./_scb/design.json --out-dir ./_scb/out --export-dir ./_scb/fab --preserve-sch
python ./scripts/sync_eco.py --direction reverse --spec ./_scb/design.json --pcb ./_scb/out/sample_ldo_board.kicad_pcb
```

<details>
<summary>更多 CLI 選項：前置檢查、Demo 4 / 6、5 種疊構模式與 14 支獨立腳本</summary>

```bash
# < 1 秒前置檢查（VAL-ROUTE-001/002 四層高密度預警、VAL-POUR-002、VAL-MECH-002）
python ./scripts/run_pipeline.py --spec ./demo/demo2_stm32_data_logger/design.json --validate-only

# Demo 4 與 Demo 6 驗收實跑（6 層 VIPPO FPGA + DDR3L byte-lane 等長基準）
python ./demo/run_acceptance.py demo4
python ./demo/run_acceptance.py demo6
```

- **支援層別（`--mode`）**：`diy-water-wash`（單面 `B.Cu` + 1:1 鏡像蝕刻 PDF）、`jlcpcb-2l`、`jlcpcb-4l-highspeed`、`jlcpcb-6l-highspeed`（VIPPO + `auto_island`）、`power-motor-emc`。
- **14 支獨立純 Python 腳本（[scripts/](./scripts/)）**：`run_pipeline.py`、`import_schematic.py`、`import_pkg_pinout.py`、`scaffold_kicad.py`、`calc_impedance.py`、`optimize_placement.py`、`route_astar.py`、`route_corridor.py`、`polish_routes.py`、`route_freerouting.py`、`sync_eco.py`、`audit_si_emc.py`、`validate_gerbers.py`、`kicad_gate.py`（每支皆支援 `--help`）。

</details>

<a id="limits"></a>

## 適用範圍與限制

**適合做的板子**
- 單面 DIY（`B.Cu` + 1:1 鏡像蝕刻 PDF）與 2L / 4L / 6L JLCPCB 板卡。
- 原生 BGA 扇出（`<= 256` 球腳、`>= 0.80 mm` 間距、6L+ VIPPO）、內層電源分割島（`auto_island`）與差動對。
- 實驗性單顆 DDR3 `FBGA-96` byte-lane 等長調諧（`ddr_tuning.py`，搭配 `<= 256` 球腳主控）。
- 既有 `.kicad_pcb` 的唯讀健檢與另存目錄自動佈線。

**目前不做**
- SPICE 或 `> 6 GHz` 3D EM 模擬。
- `> 256` 球腳或 `< 0.80 mm` 間距 BGA、HDI 微盲埋孔。
- DDR4、fly-by / VTT、PCIe byte-lane 等長。
- 拼板／軟硬結合板（請改用 KiKit / KiBot）。
- `import_pkg_pinout.py` 以外的從零多單元 `.kicad_sym` 生成（請改走 `--preserve-sch`）。

**下單前提醒**
- 使用 `--no-kicad-lib` 時備援腳位預設為 `passive`，ERC 能抓到的問題有限。
- SMT 下單前務必人工核對 `fab/cpl_orientation_check.svg` 與 JLCPCB 3D 貼片預覽。
- 2–6 層板預設由零 Java 內建 A\* 處理；只有在 `freerouting_advisory` 觸發時，才需自行準備 `freerouting-executable.jar >= 2.1` + Java 25+ 改用 `--routing-strategy hybrid`。

## 測試、CI、參與貢獻與授權

- **測試套件**：**`502` 項測試**，指令 `python -m unittest discover -s tests -p "test_*.py" -v`（未設定 `FREEROUTING_JAR` 時略過 `1` 項）；`scripts/**/*.py` 強制維持單一函式 `AST <= 120` 行。
- **CI 矩陣**：Ubuntu / macOS / Windows（`Python 3.10–3.13`）、Bandit 與 CodeQL 掃描，以及官方 **KiCad `8.0` / `9.0` / `10.0`** 端到端與板卡驗收測試。
- **參與與免責**：這是我第一次公開發布開源硬體專案，歡迎開 Issue、回報 Bug 或發 PR（請各位大佬鞭小力點 🙏）。通過腳本閘門不代表板子能直接量產，量產前仍請由工程師覆核（[docs/acceptance.md](./docs/acceptance.md)）。
- **授權與致謝**：程式碼（[MIT](./LICENSE)）· 規則與參考文件（[CC-BY-SA-4.0](https://creativecommons.org/licenses/by-sa/4.0/)）。由 **Antigravity / Gemini** 協助開發，致敬 **KiCad**、**FreeRouting** 與 **JLCPCB**。
