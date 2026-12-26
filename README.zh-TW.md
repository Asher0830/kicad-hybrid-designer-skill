# kicad-hybrid-designer

[![CI](https://img.shields.io/github/actions/workflow/status/Asher0830/kicad-hybrid-designer-skill/ci.yml?branch=main&label=CI)](./.github/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B%20(stdlib%20only)-3776AB.svg)](https://www.python.org/)
[![KiCad 8 | 9 | 10](https://img.shields.io/badge/KiCad-8%20%7C%209%20%7C%2010-314CB0.svg)](https://www.kicad.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Release](https://img.shields.io/badge/version-v0.7.1-green.svg)](./CHANGELOG.md)

[English README](./README.md) · [開發路線圖 (`ROADMAP.md`)](./ROADMAP.md) · [版本紀錄 (`CHANGELOG.md`)](./CHANGELOG.md) · [驗收基準](./docs/acceptance.md) · [Agent Skill (`SKILL.md`)](./SKILL.md) · [設計規則 (`references/`)](./references/)

> **把設計紀律寫進工具硬閘門，而不是寫進祈禱式 Prompt。**

> 第一次公開發布 GitHub，只是做來玩玩的，還在努力學習中！有任何問題或建議都歡迎開 Issue，請各位大佬鞭小力點 🙏

**給 KiCad 8 / 9 / 10 使用的純 Python（僅標準函式庫、零外部相依）閉環 PCB 工程引擎與 Agent Skill**—將宣告式硬體規格或既有電路圖直接轉化為通過驗證、可投入製造的電路板。

## 專案核心特色

1. **單一規格來源與雙向增量 ECO**：支援從宣告式 `design.json`（Contract v2）搭配模組化子電路積木開板（**Scenario A**），或匯入既有 `.kicad_sch` 並執行唯讀保護驗證（`run_pipeline.py --preserve-sch` SHA-256 鎖定，**Scenario B**）。後續修改皆可透過純 AST 雙向 ECO 與 KiCad GUI 增量同步，不洗掉未鎖定擺件與既有合法銅線。
2. **物理疊構阻抗計算與約束感知擺件**：內建微帶線 / CBCPWG 阻抗與層感知 IPC-2221 / IPC-2152 載流線寬計算器（外層 `1.0 oz`／內層 `0.5 oz` 分軌）以自動生成 `.kicad_dru` / `.kicad_pro` 規則；搭配決定性擺件最佳化引擎，支援連接器／螺絲孔鎖定、RF 禁區迴避、退耦電容就近吸附、呼吸間距控制與零重疊合法化。
3. **多策略原生佈線與銅線幾何拋光**：針對 2–6 層板提供純 Python A\* 佈線器（原生 ≤ 256 球腳 / `>= 0.80 mm` 間距 BGA dog-bone + 6 層以上 VIP 扇出、階梯形 courtyard 感知 QFN/LQFP 逃逸、兩階段差動對河道佈線與 45° U 型蛇形等長／回流縫合過孔、層感知電源線寬 + 主電源轉層並聯過孔、實驗性單顆 DDR3 `FBGA-96` byte-lane `length_groups` 等長調諧 `ddr_tuning.py`，以及 `auto_island` 內層電源島自動切割），針對單面 DIY 板提供有序匯流排走廊佈線器與 THT 腹底穿線，並自動完成 45° 倒角修整；超高網路數舊版複雜板亦可視需要銜接 FreeRouting。
4. **4 大自動化鐵律、SI/EMC/PI 與 BOM/CPL 防呆**：強制透過即時 `kicad-cli` 與無頭 `pcbnew` 鋪銅重填（zone refill），同時滿足 `ERC = 0`、`100% 物理銅連通`（`DRC 未連線 = 0` 且 AST `incomplete_nets = 0`）、`DRC = 0`、`SI-001`..`SI-006`（含 `SI-002` 跨串聯 AC 耦合電容／`0R` 合併）+ `PI-001`，以及 `BOM-001`/`BOM-002`（離線 LCSC 格式／衝突檢查與選配 `--check-lcsc-online` 24 小時快取）+ `CPL-001`（`resources/jlcpcb_rot_table.json` SSOT 與 `cpl_orientation_check.svg`）與 6 點 RS-274X/Excellon Gerber 驗證與 `--export-review-bundle` 才放行輸出，失敗時並回傳精確座標層級的 `repair_suggestions`。
5. **橫跨單面水洗 DIY 到 6 層 JLCPCB SMT（含視覺預覽）**：同一套管線即可涵蓋單面 DIY 水洗蝕刻包（1:1 鏡像 `etch_mirror_B_Cu.pdf`、鑽孔圖、跳線清單）至 2 / 4 / 6 層 JLCPCB SMT 與電源馬達 EMC 製造包（`gerbers_and_drill.zip`、LCSC BOM、Y 軸補償 CPL + `cpl_orientation_check.svg`、3D STEP），並自動繪製正反面 PNG 與電路圖 SVG 預覽。

> 通過腳本檢查不代表板子完全無誤或能直接量產—詳細驗收基準、實測邊界與失敗介入案例請參閱 [docs/acceptance.md](./docs/acceptance.md)。

---

## 實測成品視覺預覽

以下皆為 [`demo/`](./demo/) 內可一鍵重現規格通過 **4 大自動化鐵律** 後自動渲染的真實電路板預覽（`reports/preview_pcb_*.png`）：

| 範例 | 正面（`F.Cu`） | 背面（`B.Cu`） | 規格 |
| :--- | :---: | :---: | :--- |
| **Demo 1**<br>單面 DIY PWM 驅動板 | *—（單面僅 `B.Cu`）* | ![Demo 1 DIY 背面](./docs/images/demo1_diy_bottom.png) | 單面 `diy-water-wash`（`80 × 60 mm`，`21` 元件），零過孔 + 45° 倒角匯流排（[規格](./demo/demo1_diy_pwm_driver/design.json)） |
| **Demo 2**<br>4 層 STM32 資料紀錄器 | ![Demo 2 4L 正面](./docs/images/demo2_4l_logger_top.png) | ![Demo 2 4L 背面](./docs/images/demo2_4l_logger_bottom.png) | 4 層 `jlc-4l-3313`（`95 × 70 mm`，`63` 元件），STM32F405 LQFP-64 + USB-C + CAN + RS-485（[規格](./demo/demo2_stm32_data_logger/design.json)） |
| **Demo 3**<br>6 層 Artix-7 FPGA 載板 | ![Demo 3 6L 正面](./docs/images/demo3_6l_fpga_top.png) | ![Demo 3 6L 背面](./docs/images/demo3_6l_fpga_bottom.png) | 6 層 `jlc-6l-3313`（`90 × 70 mm`，`102` 元件），XC7A35T-FTG256 BGA（`0` 手寫路徑、原生 VIP + `auto_island`，[規格](./demo/demo3_artix7_fpga_carrier/design.json)） |

<details>
<summary>先前版本參考預覽圖（v0.4.1 回歸基準位於 tests/fixtures/）</summary>

| 4 層高速板正面（`F.Cu`） | 4 層高速板背面（`B.Cu`） | 單面水洗 DIY 背面（`B.Cu`） |
| :---: | :---: | :---: |
| ![4 層高速板正面](./docs/images/4l_highspeed_top.png) | ![4 層高速板背面](./docs/images/4l_highspeed_bottom.png) | ![單面 DIY 背面](./docs/images/diy_esp32_bottom.png) |
| ESP32-S3 + W5500 `0.50 mm` LQFP-48 + USB-C + 100M Ethernet（[規格](./tests/fixtures/reference_4l_highspeed_eth.json)） | 異層耦合 `USB_D` 差動對 + GND 鋪銅與回流縫合過孔 | 零過孔、`0` `F.Cu` 銅線、45° 倒角匯流排（[規格](./tests/fixtures/reference_esp32_closed_loop.json)） |

</details>

---

## 閉環架構圖

```mermaid
flowchart LR
    A["design.json (Contract v2) 或既有 .kicad_sch"] --> B["前置檢查與阻抗/DRU/PRO 規則產生"]
    B --> C["首次建板或增量 ECO 同步 (sync_eco.py)"]
    C --> D["約束感知擺件最佳化 (零重疊 + 呼吸間距)"]
    D --> E["原生佈線引擎 + 45 度倒角 + 無頭鋪銅重填"]
    E --> F["4 大自動化鐵律閘門 (ERC / AST+DRC / SI-EMC)"]
    F -->|4 項全過| G["JLCPCB 或 DIY 製造包 + PNG/SVG 預覽圖"]
    F -->|任一失敗| R["pipeline_report.json (含座標修復建議)"]
    R -->|依座標修正規格或佈線| A
```

---

## 安裝與快速開始

**環境需求**：Python `3.10+`（僅標準函式庫，不需 `pip install`）。執行即時 ERC/DRC、鋪銅重填與製造檔輸出時，需於本機安裝 **KiCad 8 / 9 / 10**（`kicad-cli` 與無頭 `pcbnew`）。

### 作為 Agent Skill 安裝（推薦）

可透過 **Claude Code Plugin Marketplace**（`.claude-plugin/`）一鍵安裝，或手動 clone 至 Agent 的 skills 目錄：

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

### 作為獨立 CLI 腳本使用

```bash
git clone https://github.com/Asher0830/kicad-hybrid-designer-skill.git
cd kicad-hybrid-designer-skill
```

#### 範例清單（[`demo/`](./demo/) 與 [`tests/fixtures/`](./tests/fixtures/) 自動化回歸基準）

| 範例 / 回歸基準檔案 | 流程 / 疊構 | 展示重點 |
| :--- | :--- | :--- |
| [`demo/demo1_diy_pwm_driver/design.json`](./demo/demo1_diy_pwm_driver/design.json) | 單面 `diy-water-wash`（`80 × 60 mm`） | `21` 元件 PWM 風扇與 LED 驅動板，零過孔 `B.Cu` 走廊佈線 + 鎖定軌線 |
| [`demo/demo2_stm32_data_logger/design.json`](./demo/demo2_stm32_data_logger/design.json) | 4 層 `jlcpcb-4l-highspeed`（`95 × 70 mm`） | `63` 元件工業級 STM32F405 LQFP-64 資料紀錄器（`45` 條網路、`3` 組鋪銅、內建 A\*） |
| [`demo/demo3_artix7_fpga_carrier/design.json`](./demo/demo3_artix7_fpga_carrier/design.json) | 6 層 `jlcpcb-6l-highspeed`（`90 × 70 mm`） | `102` 元件 XC7A35T-FTG256 FPGA 載板（`51` 條網路、**0 條手寫路徑**、原生 BGA VIP 扇出、兩階段 TMDS 河道佈線、`In3.Cu` `auto_island: true`、選配 `--sch-multipage`） |
| [`demo/scenario_b_sample/sample_ldo_board.kicad_sch`](./demo/scenario_b_sample/sample_ldo_board.kicad_sch) | 2 層既有 `.kicad_sch`（`50 × 35 mm`） | 端到端 Scenario B 網表匯入與 `--preserve-sch` 唯讀建板範本 |
| [`tests/fixtures/reference_4l_highspeed_eth.json`](./tests/fixtures/reference_4l_highspeed_eth.json) | 4 層 `jlcpcb-4l-highspeed`（`85 × 55 mm`） | `v0.4.1` 回歸基準：ESP32-S3 + W5500 + USB-C + Ethernet（`43` 元件、`3` 組差動對） |
| [`tests/fixtures/reference_2l_blocks_demo.json`](./tests/fixtures/reference_2l_blocks_demo.json) | 2 層 `jlcpcb-2l`（`60 × 40 mm`） | `v0.4.1` 回歸基準：模組化 `includes`（`ldo_3v3_ams1117` + `i2c_pullups` 積木） |
| [`tests/fixtures/reference_esp32_closed_loop.json`](./tests/fixtures/reference_esp32_closed_loop.json) | 單面 `diy-water-wash`（`100 × 65 mm`） | `v0.4.1` 回歸基準：單面 `B.Cu` 走廊佈線 + 1:1 鏡像蝕刻 PDF |
| [`tests/fixtures/reference_esp32_diy.json`](./tests/fixtures/reference_esp32_diy.json) + [`run_comparison.py`](./demo/run_comparison.py) | 單面擺件基準對照（`120 × 85 mm`） | 可重現三方擺件比較（隨機 vs 人工 vs 最佳化引擎） |

> *Demo 3（`v0.7.0`）：採用 **0 條手寫路徑** — BGA 扇出（`enable_vip: true`）、兩階段 TMDS 差動對河道佈線與 `In3.Cu` 多軌電源島切割（`+1V0`/`+1V8` `auto_island: true` 覆於 `+3V3` `background: true` 之上）皆由引擎自動合成；亦支援透過 `--sch-multipage` 產出 4 頁式階層電路圖。*

#### Scenario A：從規格出發一鍵閉環建板（`design.json` → 製造包）

可用下列命令驗證附有宣告式走線的雙層 USB／SPI 範例。

```bash
python ./scripts/run_pipeline.py --spec ./tests/fixtures/quickstart_usb_spi.json --out-dir ./_usb_spi_build --skip-kicad-cli --no-kicad-lib
```


```bash
# Demo 1：單面水洗 DIY PWM 風扇／LED 驅動板
python ./scripts/run_pipeline.py \
  --spec ./demo/demo1_diy_pwm_driver/design.json \
  --out-dir ./_demo1_build \
  --export-dir ./_demo1_build/fab

# Demo 2：4 層工業級 STM32F405 資料紀錄器（純 Python 內建 A*）
python ./scripts/run_pipeline.py \
  --spec ./demo/demo2_stm32_data_logger/design.json \
  --out-dir ./_demo2_build \
  --export-dir ./_demo2_build/fab

# Demo 3：6 層 Artix-7 XC7A35T FPGA 載板（需同時指定客製與系統 KiCad 符號庫目錄）
python ./scripts/run_pipeline.py \
  --spec ./demo/demo3_artix7_fpga_carrier/design.json \
  --symbols-dir ./demo/demo3_artix7_fpga_carrier/symbols \
  --symbols-dir <KICAD_SYMBOLS_DIR> \
  --out-dir ./_demo3_build \
  --export-dir ./_demo3_build/fab
```

- 首次執行會依序完成：`--validate --deep` 前置驗證 → 計算阻抗並產生 DRU/PRO → 生成原生 `.kicad_sch` / `.kicad_pcb` → 零重疊擺件最佳化 → 原生佈線與 45° 倒角 → 無頭鋪銅重填 → 4 大鐵律驗證 → 輸出製造包與 `reports/preview_*.png|.svg`（加上 `--skip-preview` 可略過預覽圖繪製）。
- 後續修改 `design.json` 並對同一 `--out-dir` 重跑時，會自動執行 Forward ECO 增量更新，保留未鎖定零件座標與既有合法銅線。
- 若驗證未過，請檢視 `<out-dir>/reports/pipeline_report.json` 中的 `repair_suggestions`（含板面座標與局部相對座標）。

#### 審查既有 KiCad 板

直接使用 PCB 檔檢查銅箔連通、組裝資料和高速回流路徑。

```bash
python ./scripts/run_pipeline.py --audit-only ./my_board.kicad_pcb --out-dir ./my_board_review
```

審查總表會列出推斷的參數和略過項目。若要在佈線前驗證設計合約，可搭配 --spec 使用 --validate-only。

#### Scenario B：既有電路圖匯入並啟用唯讀保護（`--preserve-sch`）

若已在 KiCad 繪製好 `.kicad_sch`，可直接用內建範本體驗：`import_schematic.py` 會匯出網表並轉為 Contract v2，接著由 `run_pipeline.py --preserve-sch` 以 SHA-256 保護原始 `.kicad_sch` 絕不被改寫：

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
```

*（支援透過 `kicad-cli sch export netlist --format kicadsexpr` 線上解析，或於無頭 CI 環境使用 `--net ./path/to/board.net` 離線匯入。）*

---

## 支援板卡層別與模組化子電路積木

| `--mode` | 目標疊構 | 核心防呆與輸出產物 |
| :--- | :--- | :--- |
| `diy-water-wash` | 單面 `B.Cu` + 頂面跳線 | 強制 `F.Cu` 走線/焊盤 `= 0` 且過孔 `= 0`；輸出 1:1 鏡像 `etch_mirror_B_Cu.pdf`、鑽孔圖 PDF、`diy_jumper_list.md/.csv` |
| `jlcpcb-2l` | 雙層板（`F.Cu` / `B.Cu`） | 產生 `calc_impedance.py` DRU 規則，輸出 `gerbers_and_drill.zip`、`jlcpcb_bom.csv`、`jlcpcb_cpl.csv`、STEP 3D 模型 |
| `jlcpcb-4l-highspeed` | 4 層板（`jlc-4l-3313`：Sig / GND / PWR / Sig） | 針對細間距 QFN/LQFP 與差動對自動採用內建 A\* 佈線；50 Ω / 90 Ω / 100 Ω 阻抗控制與 `SI-001`..`SI-005` 稽核 |
| `jlcpcb-6l-highspeed` | 6 層板（`jlc-6l-3313`） | 啟用多平面參考完整性檢查（`SI-006` 參考平面連續性與回流過孔查核） |
| `power-motor-emc` | 2 或 4 層（星狀接地） | 強制 `1.5–1.85 mm` 大電流主幹與 `1.0 mm` 切換節點間距防呆（亦相容通用 `jlcpcb` 模式） |

**可重用子電路積木（`resources/blocks/`，可在 `design.json` 中透過 `includes` 組合）**：
- `usb_c_5v_cc.json` — USB-C 16 腳 5V 受電端含雙 `5.1 kΩ` CC1/CC2 下拉電阻
- `ldo_3v3_ams1117.json` — AMS1117-3.3 線性穩壓與輸入／輸出儲能及退耦電容
- `esp32_min_sys.json` — ESP32-WROOM-32E 最小系統（`EN` RC 復位延遲、退耦電容與 `RF_ANT_KEEPOUT` 天線禁區）
- `i2c_pullups.json` — 3.3 V `4.7 kΩ` I2C SDA/SCL 上拉網路
- `diy_5v_check_header.json` — 單面 DIY 上電分段測試專用 `JP_5V_CHECK` 隔離排針

---

## 獨立 CLI 工具箱（14 支純 Python 腳本）

`scripts/` 下所有工具皆可於純 Python 標準函式庫獨立執行（`python ./scripts/<script>.py --help`）：

| 腳本 | 角色定位 | 核心能力 |
| :--- | :--- | :--- |
| `run_pipeline.py` | 端到端閉環總控管線 | 深度前置檢核、首次建板／ECO、SHA-256 擺件快取（`--resume-from`/`--no-cache`）、佈線（`--no-power-widening`）、`auto_island`、鋪銅重填、4 大鐵律、`--check-lcsc-online`/`--strict-cpl`、`--preserve-sch`、`--sch-multipage`、`--export-review-bundle` 與製造包／預覽圖 |
| `import_schematic.py` | Scenario B 電路圖匯入器 | 解析 `.kicad_sch`（經 `kicad-cli` 或 `--net`）轉為 Contract v2（`source_of_truth: "schematic"`） |
| `import_pkg_pinout.py` | FPGA 封裝腳位匯入器 | 解析 AMD/Xilinx `*pkg.txt` 腳位表，生成分 Bank 多單元 `.kicad_sym` 與 `--emit-contract-stub` |
| `scaffold_kicad.py` | 規格驗證與 KiCad 建構器 | `--validate --deep`（`VAL-ROUTE-001`、`VAL-POUR-002`、`VAL-MECH-002`）、`--search-lib`、單頁／多頁 `.kicad_sch`（`--sch-multipage`）與 `.kicad_pcb` |
| `calc_impedance.py` | 閉式阻抗與設計規則產生器 | 微帶線 / CBCPWG 計算（`jlc-2l`、`jlc-4l-{3313,2116}`、`jlc-6l-{3313,2116,7628}`、自訂 `resources/stackups/*.json`）、12 類 SSOT、層感知分軌 IPC-2221 電源線寬（`power_rail_widths`）、輸出每對獨立 `.kicad_dru`/`.kicad_pro` |
| `optimize_placement.py` | 約束感知擺件引擎 | 力導引 + 模擬退火／基因演算法（含早停機制）、禁區迴避、呼吸間距與 0 重疊合法化 |
| `route_astar.py` | **內建多層板與細間距 A\* 佈線器** | 原生 ≤ 256 球腳（`>= 0.80 mm`）BGA dog-bone + 6 層以上 VIP、階梯形 courtyard 感知 QFN/LQFP 逃逸、兩階段差動對河道佈線 + U 型蛇形等長、層感知電源線寬 + 並聯過孔（`--no-power-widening`）、PathFinder 拆線重繞 |
| `route_corridor.py` | 有序匯流排走廊佈線器 | 多軌平行匯流排求解，支援 `free_bridge_refs` THT 腹底穿線與單面跳線規劃 |
| `polish_routes.py` | 銅線幾何拋光器 | 將正交 90°／銳角轉折修整為 45° 倒角、合併共線線段並檢核焊盤間距 |
| `route_freerouting.py` | 選配 Specctra / FreeRouting 包裝器 | `.kicad_pcb` ↔ Specctra `.dsn`/`.ses` 轉換並保護鎖定銅線（需自備 JAR + Java 25+） |
| `sync_eco.py` | 雙向 AST ECO 同步引擎 | 純 S-expression 差異比對，支援 `forward`（規格→PCB）與 `reverse`（KiCad GUI→規格）（相容 KiCad 8/9/10） |
| `audit_si_emc.py` | 靜態 SI / EMC / PI 稽核器 | 執行 `SI-001`..`SI-006`（含 `SI-002` 跨串聯 AC 耦合電容合併）+ `PI-001` 掃描、產出 JSON/Markdown 報告，支援具理由之規則／網路 `--waive` |
| `validate_gerbers.py` | 純 Python Gerber/Excellon 驗證器 | 6 點 RS-274X + Excellon `.drl` 檢核（支援 `%AM`、`G36`/`G37`、`G85` 長孔、目錄／`fab_pack`／`.zip`、`--json`） |
| `kicad_gate.py` | 即時 KiCad ERC/DRC 與出圖閘門 | 執行 `kicad-cli` ERC、DRC、STEP、SVG/PDF、BOM/CPL（`BOM-001`/`BOM-002`/`CPL-001` + `cpl_orientation_check.svg`）、鑽孔圖（`--generate-map`）與 DIY 單面防呆 |

*（`v0.7.1` 新增內部子模組：`bom_audit.py`、`cpl_orientation.py` + `resources/jlcpcb_rot_table.json`，以及實驗性 `ddr_tuning.py`。）*

### 常用 CLI 指令範例

<details>
<summary>展開查看：佈線、前置阻抗與驗證、擺件／雙向 ECO、SI/EMC 與出圖閘門指令</summary>

```bash
# 1. 內建 A* 佈線器（2–6 層與細間距板卡主力原生佈線器）
python ./scripts/route_astar.py --pcb ./board.kicad_pcb --pro ./board.kicad_pro --out-pcb ./board.routed.kicad_pcb

# 2. 將 90°／銳角轉折修整為 45° 倒角
python ./scripts/polish_routes.py --pcb ./board.routed.kicad_pcb --out-pcb ./board.polished.kicad_pcb

# 3. 深度前置驗證 Contract v2 與模糊搜尋本機 KiCad 符號／封裝庫
python ./scripts/scaffold_kicad.py --contract ./design.json --validate --deep
python ./scripts/scaffold_kicad.py --search-lib "ESP32"

# 4. 計算 50 Ω / 90 Ω 阻抗並輸出客製化 .kicad_dru
python ./scripts/calc_impedance.py --stackup jlc-4l-3313 --mode microstrip --z0 50 --zdiff 90 --current-a 3.0 --emit-dru ./board.kicad_dru

# 5. 鎖定板邊連接器最佳化擺件，並將 KiCad GUI 手動調整反向同步回 design.json
python ./scripts/optimize_placement.py --pcb ./board.kicad_pcb --mode zero-jumper --lock J_PWR,J_USB --seed 42 --out-pcb ./board.placed.kicad_pcb
python ./scripts/sync_eco.py --direction reverse --spec ./design.json --pcb ./board.kicad_pcb

# 6. 獨立執行 SI/EMC/PI 審計、Gerber 驗證與即時 KiCad 閘門出圖
python ./scripts/audit_si_emc.py --pcb ./board.kicad_pcb --pro ./board.kicad_pro --waive ./waivers.json --out-json ./si_report.json
python ./scripts/validate_gerbers.py ./fab_out/gerbers_and_drill.zip --expected-layers 4 --expected-size 95x70 --json
python ./scripts/kicad_gate.py --sch ./board.kicad_sch --pcb ./board.kicad_pcb --mode jlcpcb-4l-highspeed --fab-pack ./fab_out

# 7. 將 AMD/Xilinx *pkg.txt 腳位表轉為分 Bank 多單元 .kicad_sym 符號庫
python ./scripts/import_pkg_pinout.py --pkg ./demo/demo3_artix7_fpga_carrier/xc7a35tftg256pkg.txt --out ./FPGA_Artix7.kicad_sym --symbol-name XC7A35T-FTG256 --footprint Package_BGA:Xilinx_FTG256
```

</details>

### 靜態 SI / EMC / PI / 製造稽核規則

| 規則 ID | 檢查項目 | 攔截對象 |
| :--- | :--- | :--- |
| `SI-001` | 銳角／90° 轉角 | 夾角小於約 `120°`（`<= 90°`）之高頻／阻抗突變轉折 |
| `SI-002` | 差動對等長／偏斜／過孔 | `+`/`-` 線長偏斜超標（支援跨串聯 AC 耦合電容與 `0R` 跳線合併、排除並聯終端電阻）、過孔數不對稱或缺乏伴隨走線 |
| `SI-003` | 高速換層回流孔 | `RF_50` / `HS_CLK` / `DIFF_PAIR` 跨層過孔旁缺少 GND 回流縫合過孔 |
| `SI-004` | 退耦電容距離 | IC 電源腳周邊退耦電容距離過遠（`> 12 mm` 發出警告） |
| `SI-005` | 禁區入侵 | 銅線、過孔或零件本體侵入 `RF_ANT`／機構禁區多邊形 |
| `SI-006` | 參考平面連續性 | 高速訊號跨越參考平面裂縫或錯誤鄰近層（含 6 層 `JLC06161H-3313` 檢核） |
| `PI-001` | 電源銅皮頸縮／直流電流密度 | 電源走線頸縮、鋪銅連接頸部、載流不足單孔或偏高直流電流密度（警告／資訊層級） |
| `BOM-001` / `BOM-002` | 離線 / 選配線上 LCSC 稽核 | 主動元件缺 LCSC 料號、`C<digits>` 格式錯誤、同料號封裝／數值衝突，以及 `--check-lcsc-online` 狀態／庫存查詢（24 小時 TTL 快取、逾時自動降級略過） |
| `CPL-001` | JLCPCB CPL 旋轉方向檢查 | 依據 `resources/jlcpcb_rot_table.json` SSOT 標註未驗證或 `needs_3d_review` 封裝（`--strict-cpl` 可升為 warning，並輸出 `fab/cpl_orientation_check.svg`） |

---

## 實測效能與基準數據

### 1. 三階官方代表性範例實測數據（`v0.7.1`，KiCad 10.0.9 實機閉環）

於 **Ubuntu 24.04 / Python 3.12 / KiCad 10.0.9 `kicad-cli` + 無頭 `pcbnew`** 環境以 `run_pipeline.py --no-cache` 進行端到端實測（零外部 Java / FreeRouting 與 MCP 依賴）：

| 官方範例 | 層別疊構 / 尺寸 | 元件 / 網路 | 總耗時 | 線段 / 過孔 | 4 大鐵律（`ERC/未連/DRC/SI`）與實測明細 |
| :--- | :--- | :---: | ---: | :---: | :--- |
| [`demo1_diy_pwm_driver`](./demo/demo1_diy_pwm_driver/design.json) | 單面 `diy-water-wash`（`80 × 60 mm`） | `21 / 14` | **`8.611 s`** | `96 / 0` | **`0/0/0/(0, 0)`**、`PI-001=0`、DIY 蝕刻包 + `review_bundle.json` |
| [`demo2_stm32_data_logger`](./demo/demo2_stm32_data_logger/design.json) | 4 層 `jlcpcb-4l-highspeed`（`95 × 70 mm`） | `63 / 45` | **`50.026 s`** | `506 / 132` | **`0/0/0/(0, 0)`**、`4` 組差動對（`skew=0`）、**`PI-001=0`**、BOM `40/63`（`0` err / `8` warn）、CPL SVG OK、Gerber `passed=True` |
| [`demo3_artix7_fpga_carrier`](./demo/demo3_artix7_fpga_carrier/design.json) | 6 層 `jlcpcb-6l-highspeed`（`90 × 70 mm`） | `102 / 51` | **`154.156 s`** | `1,100 / 331` | **`0/0/0/(0, 8*)`**、**`0` 條手寫路徑**、`auto_island: true`、**`PI-001=8`**（由 `v0.7.0` 的 `15` / `--no-power-widening` 的 `11` 下降）、**新增 `5` 顆 `+5V` 並聯過孔**、Gerber `passed=True` |
| `demo3`（`--sch-multipage --skip-preview`） | 6 層 `jlcpcb-6l-highspeed`（`90 × 70 mm`） | `102 / 51` | **`126.567 s`** | `1,096 / 332` | **`0/0/0/(0, 8*)`**、`4` 份階層式 `.kicad_sch`、`ERC=0`、**`PI-001=8`**、**新增 `5` 顆 `+5V` 並聯過孔** |

> *註：`未連` 同時檢核 `drc_unconnected == 0` 與 `ast_incomplete == 0`；`SI` 為 `(未豁免 errors, 未豁免 warnings)`。啟用 7.1F 層感知電源佈線後，Demo 3 **全部 4 條 `+5V` `In2.Cu` 內層細線（含 `23.41 mm` 長段）已全數消除**、`+3V3` `In2.Cu` 細線由 `14.20 mm` 縮至 `3.04 mm`、`+5V` 單孔警告由 `3` 降至 `2`。關閉開關之 `--no-power-widening` 回歸對照組亦通過 4 大鐵律（`138.339 s`、`0/0/0/(0, 11)`）。*

### 2. 4 層高速嵌入式參考板（[`tests/fixtures/reference_4l_highspeed_eth.json`](./tests/fixtures/reference_4l_highspeed_eth.json)，純內建 A\*）

於 **Ubuntu 24.04 / Python 3.12 / KiCad 10.0.9 `kicad-cli`** 環境實測 **ESP32-S3 + W5500 + USB-C + 100M Ethernet** 4 層板（`43` 顆元件、`0.50 mm` 細間距 QFN/LQFP、`3` 組阻抗差動對），全程使用 **內建純 Python A\***（`--routing-strategy astar`，零 Java、零外部 MCP）：

| 指標 | 實測結果（內建 A\*） | 通過門檻 |
| :--- | :--- | :--- |
| **端到端閉環總耗時** | **`98.203 s`**（佈線 `78.7 s`、鋪銅重填 `3.3 s`、`--no-cache`） | 4 大自動化鐵律閘門 |
| **鐵律 #1（`ERC`）** | **`0` errors** | `0` |
| **鐵律 #2（`100% 連通`）** | **`0` DRC 未連線 / `0` AST 斷線 / `0` 短路** | `0 / 0 / 0` |
| **鐵律 #3（`DRC`）** | **`0` errors**（對照 `high_speed_4layer.kicad_dru` 每對獨立 skew 規則） | `0` |
| **鐵律 #4（`SI/EMC/PI`）** | **`0` errors, `2` warnings**（`2` 筆 `SI-003` 回流孔警告、**`0` 筆 `PI-001` 警告**） | `0` 未豁免錯誤 |
| **BOM / CPL / 差動對偏斜** | `42/43` LCSC（`0` err / `0` warn）、CPL SVG OK；`ETH_RX` `0.02 mm`、`ETH_TX` `0.05 mm`、`USB_D` `0.02 mm` | `<= 1.5 mm` / `<= 1.0 mm` |
| **佈線統計與 Gerber 驗證** | `436` 條線段、`121` 顆過孔；Gerber `passed=True` | 100% 通過 DRC |

### 3. 單面水洗 DIY 三方擺件對照（`demo/run_comparison.py`）

以 `python ./demo/run_comparison.py --seeds 10` 實測 `tests/fixtures/reference_esp32_diy.json`（`27` 顆元件、鎖定 `10` 個機構與天線腳位、`120 × 85 mm` 單面 `B.Cu`、即時 KiCad 10 `kicad-cli pcb drc`）：

| 方法 | HPWL (mm) | 交叉數 | 重疊數 | 需跳線數 | KiCad DRC 未連線 | DRC 錯誤 | 耗時 (s) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 隨機擺件（10 組 seed 中位數） | 1258.8 | 33 | 0 | 21 | 21 | 12 | 0.10 |
| 人工基準擺件 | 692.6 | 2 | 0 | 10 | 10 | 0 | 0.00 |
| `optimize_placement.py --mode zero-jumper --seed 42` | 686.5 | 1 | 0 | 11 | 11 | 0 | 1.02 |

### 4. 合成雙腳 SMD 網格縮放基準（`optimize_placement.py --mode balanced`）

| 元件數量 | 耗時 (s) | 線長變化 (HPWL Δ) | 交叉數（初始 → 最佳化後） | 重疊數（初始 → 最佳化後） |
| :---: | :---: | :---: | :---: | :---: |
| 50 | 2.44 | -78.9% | 264 → 5 | 17 → 0 |
| 100 | 5.63 | -84.6% | 1014 → 13 | 27 → 0 |
| 200 | 13.77 | -87.9% | 3689 → 43 | 59 → 0 |

---

## 適用邊界、防呆限制與選配元件

- **明確超出範圍**：SPICE 電路模擬、`> 6 GHz` 全波 3D 電磁場求解、超大型或極細間距 BGA（`> 256` 球腳或 `< 0.80 mm` 間距）／HDI 微盲埋孔／DDR4／fly-by／VTT／PCIe byte-lane 等長調諧（原生 BGA 扇出支援 ≤ 256 球腳 `>= 0.80 mm` 間距與 6 層以上 VIP；實驗性 `ddr_tuning.py` `length_groups` **僅支援單顆 DDR3 `FBGA-96` 0.8 mm 間距 + `<= 256` 球腳主控**；其餘僅支援對既有 `.kicad_pcb` 靜態稽核）、拼板或軟硬結合板 3D 彎折包絡（拼板請使用 KiKit / KiBot），以及**除 AMD/Xilinx `*pkg.txt` 可透過 `import_pkg_pinout.py` 生成分 Bank 多單元 `.kicad_sym` 外，不支援任意 IC 從零自動生成多單元符號**（既有其他多單元電路圖請走 Scenario B `import_schematic.py` + `run_pipeline.py --preserve-sch`）。
- **通用方框備援符號 ERC 邊界**：若執行環境缺乏本機 KiCad `.kicad_sym` 符號庫（`--no-kicad-lib` 或無 KiCad 的 CI 環境），備援方框腳位會以 `passive` 定義，因此 `kicad-cli sch erc` 無法抓出該元件的未驅動電源或輸出衝突。
- **JLCPCB SMT 貼片方向覆核**：送單前請務必檢視 `fab/cpl_orientation_check.svg` 並於 JLCPCB 3D 貼片預覽頁面確認元件零度旋轉方向（可於 `design.json` 以 `jlcpcb_rot_offset` 微調角度，SSOT 為 `resources/jlcpcb_rot_table.json`）。
- **選配外部 FreeRouting 附加元件**：2–6 層板預設由零 Java 的內建 A\* 引擎直接完成。僅當低速網路數多且流程報告主動發出 `freerouting_advisory`（低速網路 `>= 80` 條，或內建 A\* 後仍剩 `>= 5` 條低速未連線）時，方可視需求安裝 **Java 25+** 與獨立 `freerouting-executable.jar`（`>= 2.1`，因 FreeRouting 採 GPLv3 而本專案採 MIT 授權故不隨附打包）以啟用 `--routing-strategy hybrid`。

---

## 測試與 CI 驗證矩陣

```bash
python -m unittest discover -s tests -p "test_*.py" -v
```

- **424 項自動化單元與整合測試**（`423` 通過、`1` 跳過〔未設定 `FREEROUTING_JAR`〕、`0` 失敗）已於 **KiCad 10.0.9** 實機驗證，並涵蓋 **Ubuntu、macOS、Windows** 跨平台與 **Python `3.10`、`3.11`、`3.13`** CI，結合 **Bandit** 與 **CodeQL** 靜態安全掃描。
- **官方 KiCad Docker 即時矩陣**：CI 針對官方 `kicad/kicad:8.0`、`9.0`、`10.0` 容器映象執行真實 ERC、DRC、鋪銅重填與製造包輸出測試。

## 授權與致謝

- **程式碼（`scripts/`、`tests/`、`demo/`）**：[MIT License](./LICENSE)
- **設計規則與參考文件（`resources/*.kicad_dru`, `references/`）**：[CC-BY-SA-4.0](https://creativecommons.org/licenses/by-sa/4.0/)
- 由 **Antigravity / Gemini** 協助建構開發，並參考致敬 **KiCad**、**FreeRouting** 與 **JLCPCB** 開源硬體生態流程。
