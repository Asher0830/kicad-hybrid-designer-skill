# kicad-hybrid-designer

[![CI](https://img.shields.io/github/actions/workflow/status/Asher0830/kicad-hybrid-designer-skill/ci.yml?branch=main&label=CI)](./.github/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B%20(stdlib%20only)-3776AB.svg)](https://www.python.org/)
[![KiCad 8 | 9 | 10](https://img.shields.io/badge/KiCad-8%20%7C%209%20%7C%2010-314CB0.svg)](https://www.kicad.org/)
[![Release](https://img.shields.io/badge/version-v0.7.3-green.svg)](./CHANGELOG.md)
[![Tests](https://img.shields.io/badge/tests-462%20passed%20%7C%201%20skipped-10B981.svg)](./docs/acceptance.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)

[English README](./README.md) · [軌道一：一句話 AI 體驗](#track-1) · [軌道二：專業 Maker CLI](#track-2) · [閉環架構](#architecture) · [實測基準](#benchmarks) · [驗收基準](./docs/acceptance.md) · [版本紀錄](./CHANGELOG.md) · [開發路線圖](./ROADMAP.md)

> **把設計紀律寫進工具硬閘門，而不是寫進祈禱式 Prompt。**
>
> *一句話讓 AI 快速開板驗證 · 決定性純 Python CLI 閘門留給認真的 KiCad Maker。*

![KiCad Hybrid Designer v0.7.3 — 系統架構與閉環資料流動畫](./docs/images/architecture_demo.gif)

> *零外部相依（僅 Python 3.10+ 標準函式庫），專為 KiCad 8 / 9 / 10 打造。這是我第一次公開發布開源硬體專案，有任何問題或建議歡迎開 Issue / PR（請各位大佬鞭小力點 🙏）。通過腳本檢查不代表板子能直接量產，量產前仍請由工程師覆核；詳見 [docs/acceptance.md](./docs/acceptance.md)。*

---

## 選擇你的使用軌道

| | 軌道一：一句話 AI 體驗（Agent Skill） | 軌道二：專業 KiCad Maker CLI（零 AI 需求） |
| :--- | :--- | :--- |
| **適合對象** | 想快速從想法生成 PCB、讓 AI 協助審查既有板卡的開發者 | 需要決定性控制、CI 自動化與可重現結果的硬體工程師與 Maker |
| **起點** | 對 Claude Code、Gemini/Antigravity 或 Codex 說一句話 | 既有 `.kicad_pcb`、既有 `.kicad_sch` 或 `design.json` 規格檔 |
| **安裝方式** | 一行 Plugin 指令或 clone 進 Agent skills 目錄 | `git clone` 即可使用（免 `pip install`、免 Java / MCP） |
| **操作方式** | 按起點自動載入 `kicad-design`、`kicad-audit` 或 `kicad-route` | 獨立呼叫 `python ./scripts/...`，可整合至 CI/CD 流程 |
| **安全保證** | 嚴禁猜測腳位、3 回合修錯斷路器、Design Review 分級判讀 | SHA-256 唯讀 `.kicad_sch` 保護、非破壞性 `--audit-only` / `--route-only`、4 大自動化鐵律 |

---

<a id="track-1"></a>

## 軌道一：一句話 AI 體驗（Agent Skill）

### 步驟 1 — 安裝三合一模組化 Skill

```bash
# Claude Code Plugin Marketplace（推薦一鍵安裝）
/plugin marketplace add Asher0830/kicad-hybrid-designer-skill

# Claude Code（使用者層級手動安裝）
git clone https://github.com/Asher0830/kicad-hybrid-designer-skill.git ~/.claude/skills/kicad-hybrid-designer

# Antigravity / Gemini（使用者層級）
git clone https://github.com/Asher0830/kicad-hybrid-designer-skill.git ~/.gemini/config/skills/kicad-hybrid-designer

# 專案層級（通用）
git clone https://github.com/Asher0830/kicad-hybrid-designer-skill.git .agents/skills/kicad-hybrid-designer
```

### 步驟 2 — 依起點直接說一句話

`v0.7.3` 將使用指引拆分為三個獨立子 Skill，讓 AI 只載入符合你起點的精簡流程（完整路由請見 [`SKILL.md`](./SKILL.md)）：

| 子 Skill | 起點 | 可直接複製的一句話 Prompt |
| :--- | :--- | :--- |
| **`kicad-design`** ([`skills/design/SKILL.md`](./skills/design/SKILL.md)) | 從零開始（`design.json` → 製造包） | *「幫我設計一塊 4 層 STM32F405 資料紀錄器（95×70 mm），含 USB-C、CAN 與 RS-485，走 JLCPCB SMT，跑完 4 大鐵律並匯出製造包。」* |
| **`kicad-audit`** ([`skills/audit/SKILL.md`](./skills/audit/SKILL.md)) | 唯讀審查既有 `.kicad_pcb`（Design Review） | *「請用 `--audit-only` 唯讀審查 `./my_board.kicad_pcb`，執行 SI-001..SI-008、PI-001 與 BOM/CPL 方向檢查，並區分必須修正的風險與可接受的量產妥協。」* |
| **`kicad-route`** ([`skills/route/SKILL.md`](./skills/route/SKILL.md)) | 為已完成擺件的 `.kicad_pcb` 自動佈線（不改寫原檔） | *「我已經在 `./placed.kicad_pcb` 擺好零件了，請用 `--route-only`（啟用 6 層 VIPPO）幫我自動佈線、鋪銅重填，並回報 DRC/SI 結果。」* |

**內建 AI 安全護欄**：
- **嚴禁猜測腳位（No-Guess Pin Rule）**：所有元件腳位必須來自本機 `.kicad_sym`、已驗證的 `resources/blocks/*.json` 積木、官方 Datasheet 或使用者提供的腳位檔（如以 `import_pkg_pinout.py` 解析 `*pkg.txt`）。
- **3 回合修錯斷路器**：自動重試上限 3 回合（連續 2 回合錯誤數未下降即提早煞停），改由使用者決定板框放大、4L 升 6L 或腳位互換等架構取捨。
- **Design Review 分級判讀（`kicad-audit`）**：針對既有／量產板以資深審圖工程師角度分級回報—清楚區分真正風險（`SI-005`、真實 `SI-007` 跨裂縫、主電源幹道 `PI-001`）與合理妥協（`branch_load_heuristic` 資訊提示、自有 PTH 反焊盤豁免），不盲目逼迫所有計數歸零。

---

<a id="track-2"></a>

## 軌道二：專業 KiCad Maker CLI（不需 AI 也能跑）

**環境需求**：Python `3.10+`（**僅標準函式庫**，零 `pip install`）。執行即時 ERC/DRC、鋪銅重填與製造包輸出時，需於本機安裝 **KiCad 8 / 9 / 10**（`kicad-cli` 與無頭 `pcbnew`）。

```bash
git clone https://github.com/Asher0830/kicad-hybrid-designer-skill.git
cd kicad-hybrid-designer-skill
```

### A. 唯讀審查既有 `.kicad_pcb`（零風險）

在暫存副本上執行 DRC、連通性、`SI-001`..`SI-008`、`PI-001` 與組裝資料稽核，絕不修改原始電路板：

```bash
python ./scripts/run_pipeline.py --audit-only ./my_board.kicad_pcb \
  --out-dir ./my_board_review \
  --bom ./bom.csv \
  --cpl ./cpl.csv \
  --rail-currents ./rails.json
```

主要報告位於 `./my_board_review/reports/`：`actionable_fixes.txt`（`<= 30` 行精簡修復摘要）、`review_bundle.json`（含推斷參數與略過項目）、`si_emc_audit.json` 與 `cpl_orientation_check.svg`。可視需要加上 `--check-lcsc-online`（24 小時 TTL 快取）或 `--strict-cpl`。

### B. 為已完成擺件的 `.kicad_pcb` 自動佈線（`--route-only`，`v0.7.3`）

將既有已擺件 PCB 輸出到獨立資料夾進行自動佈線與驗證，不覆蓋原檔：

```bash
# 基本已擺件自動佈線（A*/PathFinder + 45° 倒角 + ZONE_FILLER + DRC/SI 閘門）
python ./scripts/run_pipeline.py --route-only ./placed.kicad_pcb \
  --out ./routed_build \
  --skip-preview

# 搭配 Contract v2 規則（NetClass、DDR3L length_groups、分軌電流、waiver）與 6L+ VIPPO
python ./scripts/run_pipeline.py --route-only ./placed.kicad_pcb \
  --contract ./design.json \
  --out ./routed_build \
  --enable-vip
```

### C. 保留既有 `.kicad_sch` 為唯一真相來源（`Scenario B: --preserve-sch`）

已在 KiCad 畫好電路圖？使用 `import_schematic.py` 轉為 Contract v2，並透過 `--preserve-sch` 以 SHA-256 鎖定原始 `.kicad_sch` 為唯讀：

```bash
python ./scripts/import_schematic.py \
  --sch ./demo/scenario_b_sample/sample_ldo_board.kicad_sch \
  --out ./_scenario_b_build/design.json \
  --mode jlcpcb-2l --width-mm 50 --height-mm 35 --layers 2

python ./scripts/run_pipeline.py \
  --spec ./_scenario_b_build/design.json \
  --out-dir ./_scenario_b_build/out \
  --export-dir ./_scenario_b_build/fab \
  --preserve-sch

# 將 KiCad GUI 手動調整的擺件／板框／禁區反向同步回 design.json
python ./scripts/sync_eco.py --direction reverse --spec ./_scenario_b_build/design.json --pcb ./_scenario_b_build/out/sample_ldo_board.kicad_pcb
```

*（支援透過 `kicad-cli sch export netlist --format kicadsexpr` 即時解析，或於無頭 CI 環境使用 `--net ./path/to/board.net` 離線匯入。）*

### D. 從規格出發閉環建板（`Scenario A: design.json` → 製造包）

```bash
# 1. 10 秒離線快速體驗（免安裝 KiCad）
python ./scripts/run_pipeline.py \
  --spec ./tests/fixtures/quickstart_usb_spi.json \
  --out-dir ./_usb_spi_build \
  --skip-kicad-cli --no-kicad-lib

# 2. < 1 秒前置檢查哨兵（VAL-ROUTE-001、VAL-ROUTE-002 四層高密度預警、VAL-POUR-002、VAL-MECH-002）
python ./scripts/run_pipeline.py --spec ./demo/demo2_stm32_data_logger/design.json --validate-only

# 3. 完整實機閉環範例（需本機 KiCad 8/9/10）
python ./scripts/run_pipeline.py --spec ./demo/demo1_diy_pwm_driver/design.json --out-dir ./_demo1 --export-dir ./_demo1/fab
python ./scripts/run_pipeline.py --spec ./demo/demo2_stm32_data_logger/design.json --out-dir ./_demo2 --export-dir ./_demo2/fab
python ./scripts/run_pipeline.py \
  --spec ./demo/demo3_artix7_fpga_carrier/design.json \
  --symbols-dir ./demo/demo3_artix7_fpga_carrier/symbols \
  --symbols-dir <KICAD_SYMBOLS_DIR> \
  --out-dir ./_demo3 --export-dir ./_demo3/fab

# 4. Demo 4（6 層 Artix-7/Spartan-7 + DDR3L byte-lane 等長基準）
python ./demo/run_acceptance.py demo4
```

- **高速迭代**：開發迭代時可加 `--skip-preview`，最終簽核再移除並加上 `--export-review-bundle`。預設啟用 SHA-256 擺件快取（`.cache/placement_<sha>.json`）與**局部增量重繞（Incremental Reroute）**，保留未受影響之合法銅線；若需完整冷重跑可加 `--no-cache`。

---

<a id="architecture"></a>

## 閉環架構與 4 大自動化鐵律

```mermaid
flowchart LR
    T1["軌道一：一句話 AI Prompt"] --> P
    T2["軌道二：design.json / .kicad_sch / .kicad_pcb"] --> P
    P["1. 前置檢查<br/>deep_validate · VAL-ROUTE-002 · 11 組積木"] --> R["2. 規則與疊構<br/>calc_impedance · 12 類 NetClass → .kicad_pro/.dru"]
    R --> S["3. 建板與擺件<br/>FD/SA/GA · SHA-256 快取 · 雙向 ECO"]
    S --> RT["4. 混合佈線引擎<br/>6L VIPPO → A*/PathFinder → DDR3L → auto_island → ZONE_FILLER"]
    RT --> G["5. 4 大鐵律閘門<br/>ERC · 100% 連通 · DRC · SI-001..008 · PI-001 · BOM/CPL"]
    G -->|全部通過| O["JLCPCB / DIY 製造包 + Gerber 驗證 + PNG/SVG 預覽"]
    G -->|未通過| F["actionable_fixes.txt (<= 30 行)"]
    F -->|局部增量重繞（僅重繞受影響區塊）| RT
```

唯有在即時 `kicad-cli` 驗證下同時滿足以下 **4 大自動化鐵律**，管線才會輸出 `"status": "passed"`（`"all_passed": true`）：

1. **`erc_zero_errors`**：`kicad-cli sch erc` 錯誤數 `= 0`（純 PCB 模式會明確標記略過原理圖檢查）。
2. **`routed_100_percent`**：`DRC 未連線 = 0`、AST `incomplete_nets = 0` 且 `同層短路 = 0`。
3. **`drc_zero_errors`**：對照產出之 `.kicad_dru` 達成 `DRC 錯誤 = 0`（單面 DIY 模式另強制 `B.Cu` 零違規）。
4. **`si_emc_zero_unwaived`**：`SI-001`..`SI-008` 與 `PI-001` 未豁免錯誤數 `= 0`（寫入 `verification.waivers` 之豁免皆須附具體工程理由）。

### 靜態 SI / EMC / PI / 製造稽核規則

| 規則 ID | 檢查項目 | 攔截重點（`v0.7.3`） |
| :--- | :--- | :--- |
| `SI-001` | 銳角／90° 轉角 | 夾角小於約 `120°`（`<= 90°`）且影響高頻／阻抗連續性的轉折 |
| `SI-002` | 差動對偏斜／過孔 | `+`/`-` 線長偏斜超標（支援跨串聯 AC 耦合電容、`0 Ω` 跳線**與 4 腳共模電感 CMC** `L*`/`T*`/`FL*`/`CMC*` 合併，並繼承具名介面最嚴上限，如 USB `1.0 mm`） |
| `SI-003` | 高速換層回流孔 | `RF_50` / `HS_CLK` / `DIFF_PAIR` 換層過孔旁缺少 GND 回流縫合過孔 |
| `SI-004` | 退耦電容距離 | IC 電源腳周邊退耦電容距離過遠（`> 12 mm` 警告） |
| `SI-005` | 禁區入侵 | 銅線、過孔或元件侵入 `RF_ANT`／機構禁區多邊形 |
| `SI-006` | 參考平面連續性 | 高速訊號跨越缺損或錯誤之參考平面（含 6 層 `JLC06161H-3313` 檢核） |
| `SI-007` | 參考平面裂縫跨越 | 偵測訊號跨越平面分割；**`v0.7.3` 豁免網路自有 `thru_hole` 焊盤反焊盤內之出線間隙**，仍嚴格標記他網 PTH 挖孔與真實分割跨越 |
| `SI-008` | 回流縫合過孔 | 稽核多層板高速訊號轉層處的參考地回流縫合過孔 |
| `PI-001` | 電源完整性 | 走線／鋪銅頸縮、單孔載流不足與直流電流密度；**`v0.7.3` `branch_load_heuristic`** 將末梢微負載分支（`>= 1 kΩ` 上拉電阻、指示 LED、單腳監控腳）降級為 `info`，主幹警告維持保守判定（外層細間距電源焊盤頸縮下修至 `0.20 mm`） |
| `BOM-001` / `BOM-002` | LCSC BOM 稽核 | 離線格式／缺料號／封裝衝突檢核（`BOM-001`）與選配 `--check-lcsc-online` 24 小時快取查詢（`BOM-002`） |
| `CPL-001` | CPL 旋轉方向檢查 | 對照 [`resources/jlcpcb_rot_table.json`](./resources/jlcpcb_rot_table.json) SSOT 檢查方向（`--strict-cpl` 與 `fab/cpl_orientation_check.svg`） |

---

<a id="benchmarks"></a>

## 真實實板預覽與實測基準數據（`v0.7.3`）

以下皆為 [`demo/`](./demo/) 可重現規格通過 **4 大自動化鐵律** 後由 KiCad 自動渲染的真實成品圖（`reports/preview_pcb_*.png`），絕無假圖：

| 範例 | 正面（`F.Cu`） | 背面（`B.Cu`） | 核心規格 |
| :--- | :---: | :---: | :--- |
| **Demo 1**<br>單面 DIY PWM 驅動板 | *—（單面僅 `B.Cu`）* | ![Demo 1 DIY 背面](./docs/images/demo1_diy_bottom.png) | 單面 `diy-water-wash`（`80 × 60 mm`，`21` 元件），`0` 過孔、45° 倒角匯流排（[規格](./demo/demo1_diy_pwm_driver/design.json)） |
| **Demo 2**<br>4 層 STM32 資料紀錄器 | ![Demo 2 4L 正面](./docs/images/demo2_4l_logger_top.png) | ![Demo 2 4L 背面](./docs/images/demo2_4l_logger_bottom.png) | 4 層 `jlc-4l-3313`（`95 × 70 mm`，`63` 元件），STM32F405 LQFP-64 + USB-C + CAN + RS-485（[規格](./demo/demo2_stm32_data_logger/design.json)） |
| **Demo 3**<br>6 層 Artix-7 FPGA 載板 | ![Demo 3 6L 正面](./docs/images/demo3_6l_fpga_top.png) | ![Demo 3 6L 背面](./docs/images/demo3_6l_fpga_bottom.png) | 6 層 `jlc-6l-3313`（`90 × 70 mm`，`102` 元件），XC7A35T-FTG256（`0` 手寫路徑、VIP + `auto_island`，[規格](./demo/demo3_artix7_fpga_carrier/design.json)） |

<details>
<summary>先前版本參考預覽圖（v0.4.1 回歸基準位於 tests/fixtures/）</summary>

| 4 層高速板正面（`F.Cu`） | 4 層高速板背面（`B.Cu`） | 單面水洗 DIY 背面（`B.Cu`） |
| :---: | :---: | :---: |
| ![4 層高速板正面](./docs/images/4l_highspeed_top.png) | ![4 層高速板背面](./docs/images/4l_highspeed_bottom.png) | ![單面 DIY 背面](./docs/images/diy_esp32_bottom.png) |
| ESP32-S3 + W5500 `0.50 mm` LQFP-48 + USB-C + 100M Ethernet（[規格](./tests/fixtures/reference_4l_highspeed_eth.json)） | 耦合 `USB_D` 差動對 + GND 鋪銅與回流縫合過孔 | 零過孔、`0` `F.Cu` 銅線、45° 倒角匯流排（[規格](./tests/fixtures/reference_esp32_closed_loop.json)） |

</details>

### 旗艦範例實測結果（KiCad 10 實機、`--no-cache`、零 Java / MCP）

| 範例 | 疊構 / 尺寸 | 元件 / 網路 | 冷跑耗時 | 4 大鐵律（`ERC/未連/DRC/SI`） | 實測亮點 |
| :--- | :--- | :---: | ---: | :---: | :--- |
| [**Demo 1**](./demo/demo1_diy_pwm_driver/design.json) | 1L `diy-water-wash`（`80 × 60 mm`） | `21 / 14` | `7.2–8.6 s` | **`0/0/0/(0, 0)`** | `PI-001 = 0`、1:1 鏡像 DIY 蝕刻包 + `review_bundle.json` |
| [**Demo 2**](./demo/demo2_stm32_data_logger/design.json) | 4L `jlc-4l-3313`（`95 × 70 mm`） | `63 / 45` | `48.3 s` | **`0/0/0/(0, 0)`** | `4` 組差動對（`skew = 0`）、`PI-001 = 0`、`SI-007 = 0`、通過 `--audit-only` |
| [**Demo 3**](./demo/demo3_artix7_fpga_carrier/design.json) | 6L `jlc-6l-3313`（`90 × 70 mm`） | `102 / 51` | **`50.7 s`** | **`0/0/0/(0, 2*)`** | **`0` 條手寫路徑**、較 `v0.7.1`（`142.2 s`）**加速 `64.3%`**、**`PI-001 = 2`**（自 `v0.7.0` 的 `15` 下降）、原生 VIP + `auto_island` |
| [**Demo 4**](./demo/demo4_fpga_ddr3l_carrier/design.json) | 6L VIPPO（`100 × 75 mm`） | `39 / 54` | **`32.5 s`** | **`0/0/0/(0, 0)`** | XC7S25 + DDR3L `MT41K256M16LY`、**`DDR3L_BYTE0` `11/11` 等長至 `0.0846 mm` skew**（`<= 0.25 mm`）、`SI-007 = 0`、`PI-001 = 0`、BOM/CPL/Gerber 全過 |
| [**Demo 5**](./demo/demo5_fpga_sfp_frontier/design.json) | 邊界測試檔（`120 × 85 mm`） | 484-ball + SFP+ | *前置檢查* | *安全退出 `1`* | 誠實回報超出支援範圍之 `> 256` 球 BGA 與 fly-by DDR3/VTT 於 `reports/frontier_preflight.json` |

> *註：數據引用自 [docs/acceptance.md](./docs/acceptance.md)（`v0.7.2` 同機 Windows / Python 3.14.6 / KiCad 10.0.8 與 `v0.7.1` commit `083175b` 對照，Demo 1 為 `v0.7.1` Ubuntu 24.04 / KiCad 10.0.9）。Demo 3 配對基準 `compare_acceptance.py` 實測 `86.9 s`（`-38.9%`），最新單獨冷跑為 `50.684 s`（預覽圖與製造檔匯出平行重疊）；其餘 2 筆 `PI-001`（`2*`）位於擁擠的 `+5V` `F.Cu<->B.Cu` 單孔轉層處。`v0.7.3` 於 **Exam B**（4 層 `65 × 45 mm` STM32H7、98 顆元件）成功即時觸發 `VAL-ROUTE-002` 預警，並將 `SI-007` `split_plane_crossings` 由 **`3 → 0`**。*

<details>
<summary>更多基準數據與完整範例／回歸測試清單</summary>

#### 4 層高速嵌入式參考板（[`tests/fixtures/reference_4l_highspeed_eth.json`](./tests/fixtures/reference_4l_highspeed_eth.json)，純內建 A\*）
- `43` 元件（`0.50 mm` QFN/LQFP、`3` 組差動對），`v0.7.2` 冷跑 `92.2 s`（`--no-cache`）：`ERC=0`、`Unconn(DRC=0, AST=0)`、`DRC=0`、`SI=(0, 2 [SI-003])`、`SI-007=0`、`PI-001=0`，通過 `--audit-only`。

#### 單面 DIY 三方擺件對照（[`demo/run_comparison.py`](./demo/run_comparison.py)）
執行 `python ./demo/run_comparison.py --seeds 10`（[`reference_esp32_diy.json`](./tests/fixtures/reference_esp32_diy.json)，`27` 元件、鎖定 `10` 個機構與天線腳位、`120 × 85 mm`、即時 KiCad 10 DRC）：

| 方法 | HPWL (mm) | 交叉數 | 重疊數 | 需跳線數 | DRC 未連線 | DRC 錯誤 | 耗時 (s) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 隨機擺件（10 組 seed 中位數） | 1258.8 | 33 | 0 | 21 | 21 | 12 | 0.10 |
| 人工基準擺件 | 692.6 | 2 | 0 | 10 | 10 | 0 | 0.00 |
| `optimize_placement.py --mode zero-jumper --seed 42` | 686.5 | 1 | 0 | 11 | 11 | 0 | 1.02 |

#### 合成雙腳 SMD 網格縮放基準（`optimize_placement.py --mode balanced`）

| 元件數量 | 耗時 (s) | 線長變化 (HPWL Δ) | 交叉數（初始 → 最佳化後） | 重疊數（初始 → 最佳化後） |
| :---: | :---: | :---: | :---: | :---: |
| 50 | 2.44 | -78.9% | 264 → 5 | 17 → 0 |
| 100 | 5.63 | -84.6% | 1014 → 13 | 27 → 0 |
| 200 | 13.77 | -87.9% | 3689 → 43 | 59 → 0 |

#### 完整範例與回歸測試檔案
- [`demo/demo1_diy_pwm_driver/design.json`](./demo/demo1_diy_pwm_driver/design.json) — 單面 DIY PWM 風扇／LED 驅動板
- [`demo/demo2_stm32_data_logger/design.json`](./demo/demo2_stm32_data_logger/design.json) — 4 層 STM32F405 + USB-C + CAN + RS-485
- [`demo/demo3_artix7_fpga_carrier/design.json`](./demo/demo3_artix7_fpga_carrier/design.json) — 6 層 XC7A35T-FTG256（`0` 手寫路徑，支援 `--sch-multipage`）
- [`demo/demo4_fpga_ddr3l_carrier/design.json`](./demo/demo4_fpga_ddr3l_carrier/design.json) — 6 層 VIPPO XC7S25 + DDR3L byte-lane 等長調諧
- [`demo/demo5_fpga_sfp_frontier/design.json`](./demo/demo5_fpga_sfp_frontier/design.json) — 邊界前置檢查測試檔（`484`-ball + SFP+ + fly-by DDR3）
- [`demo/scenario_b_sample/sample_ldo_board.kicad_sch`](./demo/scenario_b_sample/sample_ldo_board.kicad_sch) — Scenario B 唯讀電路圖匯入範本
- [`tests/fixtures/quickstart_usb_spi.json`](./tests/fixtures/quickstart_usb_spi.json) — 可攜式雙層離線快速體驗範例
- [`tests/fixtures/reference_4l_highspeed_eth.json`](./tests/fixtures/reference_4l_highspeed_eth.json) — 4 層 ESP32-S3 + W5500 + USB-C + Ethernet
- [`tests/fixtures/reference_2l_blocks_demo.json`](./tests/fixtures/reference_2l_blocks_demo.json) — 雙層模組化 `includes` 測試檔
- [`tests/fixtures/reference_esp32_closed_loop.json`](./tests/fixtures/reference_esp32_closed_loop.json) — 單面 DIY 閉環測試檔

</details>

---

## 支援層別、11 組內建積木與 14 支 CLI 工具

### 支援板卡層別（`--mode`）

| `--mode` | 目標疊構 | 核心防呆與輸出產物 |
| :--- | :--- | :--- |
| `diy-water-wash` | 單面 `B.Cu` + 頂面跳線 | 強制 `F.Cu` 走線/焊盤 `= 0` 且過孔 `= 0`；輸出 1:1 鏡像 `etch_mirror_B_Cu.pdf`、鑽孔圖 PDF、`diy_jumper_list.md/.csv` |
| `jlcpcb-2l` | 雙層板（`F.Cu` / `B.Cu`） | 產生 `calc_impedance.py` DRU 規則、`gerbers_and_drill.zip`、`jlcpcb_bom.csv`、`jlcpcb_cpl.csv` 與 STEP 3D 模型 |
| `jlcpcb-4l-highspeed` | 4 層板（`jlc-4l-3313` / `2116`） | 內建 A\* 處理細間距 QFN/LQFP 與差動對；50 Ω / 90 Ω / 100 Ω 阻抗控制；`VAL-ROUTE-002` 密度預警與選配 `allow_in2_short_routing` |
| `jlcpcb-6l-highspeed` | 6 層板（`jlc-6l-3313` / `2116` / `7628`） | 多平面參考檢核（`SI-006`..`SI-008`）、6 層 VIPPO（`0.35 mm` 焊盤 / `0.15 mm` 鑽孔）、`auto_island` 自動電源分割島 |
| `power-motor-emc` | 2 或 4 層（星狀接地） | 強制 `1.5–1.85 mm` 大電流主幹與 `1.0 mm` 切換節點間距防呆 |

### 11 組已驗證模組化子電路積木（[`resources/blocks/`](./resources/blocks/)）

- **電源**：`buck_1v0_tlv62569` · `buck_1v8_tlv62569` · `buck_3v3_2a` · `ldo_1v8_1v0` · `ldo_3v3_ams1117`
- **USB / 通訊 / MCU**：`usb_c_5v_cc` · `usb_c_power_esd` · `can_rs485_transceiver` · `esp32_min_sys` · `i2c_pullups`
- **DIY 測試**：`diy_5v_check_header`

### 14 支獨立純 Python CLI 腳本（[`scripts/`](./scripts/)）

所有工具皆可於純 Python 標準函式庫獨立執行（`python ./scripts/<script>.py --help`）：

| 腳本 | 角色定位 | 核心能力 |
| :--- | :--- | :--- |
| `run_pipeline.py` | 端到端閉環總控 | `--validate-only`、`--audit-only`、`--route-only`、`--preserve-sch`、`--sch-multipage`、`--export-review-bundle`、`--check-lcsc-online`、`--strict-cpl`、`--no-power-widening`、SHA-256 快取與增量 ECO |
| `import_schematic.py` | Scenario B 匯入器 | 解析 `.kicad_sch`（經 `kicad-cli` 或 `--net`）轉為 Contract v2（`source_of_truth: "schematic"`） |
| `import_pkg_pinout.py` | FPGA 腳位匯入器 | 解析 AMD/Xilinx `*pkg.txt`，生成分 Bank 多單元 `.kicad_sym` 與 `--emit-contract-stub` |
| `scaffold_kicad.py` | 驗證與建構器 | `--validate --deep`（`VAL-ROUTE-001/002`、`VAL-POUR-002`、`VAL-MECH-002`）、`--search-lib`、單頁／多頁 `.kicad_sch` 與 `.kicad_pcb` |
| `calc_impedance.py` | 阻抗與規則產生器 | 微帶線 / CBCPWG（`jlc-2l`、`jlc-4l-*`、`jlc-6l-*`、自訂 JSON）、12 類 SSOT、層感知 IPC-2221 線寬、`0.20 mm` 電源焊盤頸縮，輸出 `.kicad_dru` / `.kicad_pro` |
| `optimize_placement.py` | 約束感知擺件引擎 | 力導引 + 模擬退火／基因演算法（含早停）、禁區迴避、呼吸間距與 0 重疊合法化 |
| `route_astar.py` | 內建多層 A\* 佈線器 | ≤ 256 球腳（`>= 0.80 mm`）BGA dog-bone + 6L+ VIPPO、courtyard 感知 QFN/LQFP 逃逸、兩階段差動河道佈線、層感知電源加寬 + 並聯過孔、`allow_in2_short_routing`、PathFinder R&R |
| `route_corridor.py` | DIY 走廊佈線器 | 多軌平行匯流排求解，支援 `free_bridge_refs` THT 腹底穿線與單面跳線規劃 |
| `polish_routes.py` | 銅線幾何拋光器 | 將 90°／銳角轉折修整為 45° 倒角、合併共線線段並檢核焊盤間距 |
| `route_freerouting.py` | 選配 FreeRouting 包裝器 | `.kicad_pcb` ↔ Specctra `.dsn`/`.ses` 轉換並保護鎖定銅線（需自備 JAR + Java 25+） |
| `sync_eco.py` | 雙向 AST ECO 引擎 | 純 S-expression 差異比對，支援 `forward`（規格→PCB）與 `reverse`（KiCad GUI→規格） |
| `audit_si_emc.py` | 靜態 SI/EMC/PI 稽核器 | `SI-001`..`SI-008`（含 4 腳 CMC 與 AC 耦合 `SI-002`、自有 PTH `SI-007`）+ `PI-001` 分支啟發式判定、JSON/MD 報告與 `--waive` |
| `validate_gerbers.py` | Gerber/Excellon 驗證器 | 6 點 RS-274X + Excellon `.drl` 檢核（`%AM`、`G36`/`G37`、`G85` 長孔、目錄／`.zip`、`--json`） |
| `kicad_gate.py` | 即時 KiCad 閘門與出圖 | 平行執行 `kicad-cli` ERC、DRC、STEP、SVG/PDF、BOM/CPL（`BOM-001/002`、`CPL-001` + 方向預覽 SVG）、鑽孔圖與 DIY 防呆 |

*（`scripts/_pipeline/` 與 `scripts/_routing/` 內部子模組：`bom_audit.py`、`cpl_orientation.py`、`return_path.py`、`power_integrity.py`、`route_only.py`、`auto_island.py` 與實驗性 `ddr_tuning.py`。）*

<details>
<summary>常用進階 CLI 指令範例</summary>

```bash
# 1. 內建 A* 佈線與 45° 倒角拋光
python ./scripts/route_astar.py --pcb ./board.kicad_pcb --pro ./board.kicad_pro --out-pcb ./board.routed.kicad_pcb
python ./scripts/polish_routes.py --pcb ./board.routed.kicad_pcb --out-pcb ./board.polished.kicad_pcb

# 2. 深度前置驗證與搜尋本機 KiCad 符號／封裝庫
python ./scripts/scaffold_kicad.py --contract ./design.json --validate --deep
python ./scripts/scaffold_kicad.py --search-lib "ESP32"

# 3. 50 Ω / 90 Ω 阻抗計算與自訂 .kicad_dru 輸出
python ./scripts/calc_impedance.py --stackup jlc-4l-3313 --mode microstrip --z0 50 --zdiff 90 --current-a 3.0 --emit-dru ./board.kicad_dru

# 4. 鎖定板邊連接器之約束感知擺件最佳化
python ./scripts/optimize_placement.py --pcb ./board.kicad_pcb --mode zero-jumper --lock J_PWR,J_USB --seed 42 --out-pcb ./board.placed.kicad_pcb

# 5. 獨立執行 SI/EMC/PI 稽核、Gerber 驗證與即時 KiCad 閘門出圖
python ./scripts/audit_si_emc.py --pcb ./board.kicad_pcb --pro ./board.kicad_pro --waive ./waivers.json --out-json ./si_report.json
python ./scripts/validate_gerbers.py ./fab_out/gerbers_and_drill.zip --expected-layers 4 --expected-size 95x70 --json
python ./scripts/kicad_gate.py --sch ./board.kicad_sch --pcb ./board.kicad_pcb --mode jlcpcb-4l-highspeed --fab-pack ./fab_out

# 6. 將 AMD/Xilinx *pkg.txt 腳位表轉為分 Bank 多單元 .kicad_sym
python ./scripts/import_pkg_pinout.py --pkg ./demo/demo3_artix7_fpga_carrier/xc7a35tftg256pkg.txt --out ./FPGA_Artix7.kicad_sym --symbol-name XC7A35T-FTG256 --footprint Package_BGA:Xilinx_FTG256
```

</details>

---

## 適用邊界、防呆限制與選配元件

- **明確超出範圍**：SPICE 電路模擬、`> 6 GHz` 全波 3D 電磁場求解、超大型或極細間距 BGA（`> 256` 球腳或 `< 0.80 mm` 間距）、HDI 微盲埋孔、DDR4、fly-by / VTT 與 PCIe byte-lane 等長調諧（原生 BGA 扇出支援 ≤ 256 球腳 `>= 0.80 mm` 間距與 6 層以上 VIPPO；實驗性 `ddr_tuning.py` **僅支援單顆 DDR3 `FBGA-96` `0.8 mm` 間距 + `<= 256` 球腳主控**；其餘僅供靜態稽核）、拼板與軟硬結合板 3D 彎折包絡（請使用 KiKit / KiBot），以及除 `import_pkg_pinout.py` 以外的任意 IC 從零多單元 `.kicad_sym` 生成（其他既有元件請改走 Scenario B `--preserve-sch`）。
- **通用方框備援符號 ERC 邊界**：若缺乏本機 KiCad `.kicad_sym` 符號庫（`--no-kicad-lib` 或無 KiCad 之 CI），備援方框腳位預設為 `passive`，因此 ERC 無法抓出該元件的未驅動電源或輸出衝突。
- **JLCPCB SMT 貼片方向覆核**：送單前請務必檢視 `fab/cpl_orientation_check.svg` 並於 JLCPCB 3D 貼片預覽頁面確認方向（支援 `jlcpcb_rot_offset` 覆寫；SSOT：[`resources/jlcpcb_rot_table.json`](./resources/jlcpcb_rot_table.json)）。
- **選配外部 FreeRouting 附加元件**：2–6 層板預設由零 Java 的內建 A\* 完成。僅當 `run_pipeline.py` 主動發出 `freerouting_advisory`（低速網路 `>= 80` 條或殘餘未連線 `>= 5` 條）時，才需自行準備 **Java 25+** 與獨立 `freerouting-executable.jar`（`>= 2.1`，因 GPLv3 與本專案 MIT 授權差異故不隨附）以啟用 `--routing-strategy hybrid`。

---

## 測試與 CI 驗證矩陣

```bash
python -m unittest discover -s tests -p "test_*.py" -v
```

- **`463` 項自動化單元與整合測試**（`462` 通過、`1` 跳過〔未設定 `FREEROUTING_JAR`〕、`0` 失敗、`0` 錯誤），且 `v0.7.3` 全數 `scripts/**/*.py` 強制維持 **`AST <= 120` 行／函式**。
- **跨平台 CI 驗證矩陣**：涵蓋 Ubuntu、macOS、Windows（`Python 3.10`、`3.11`、`3.13`）、**Bandit** 與 **CodeQL** 靜態安全掃描，以及官方 **KiCad `8.0`、`9.0`、`10.0`** 端到端實機測試。

## 授權與致謝

- **程式碼（`scripts/`、`tests/`、`demo/`）**：[MIT License](./LICENSE)
- **設計規則與參考文件（`resources/*.kicad_dru`、[`references/`](./references/)）**：[CC-BY-SA-4.0](https://creativecommons.org/licenses/by-sa/4.0/)
- 由 **Antigravity / Gemini** 協助建構開發，並參考致敬 **KiCad**、**FreeRouting** 與 **JLCPCB** 開源硬體生態流程。
