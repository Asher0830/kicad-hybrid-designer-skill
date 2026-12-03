# kicad-hybrid-designer

[![CI](https://img.shields.io/github/actions/workflow/status/Asher0830/kicad-hybrid-designer-skill/ci.yml?branch=main&label=CI)](./.github/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Release](https://img.shields.io/badge/version-v0.2.6-green.svg)](./CHANGELOG.md)

[English README](./README.md)

> 第一次公開發布 GitHub，只是做來玩玩的，還在努力學習中！有任何問題或建議都歡迎開 Issue，請各位大佬鞭小力點 🙏

給 KiCad 8 / 9 / 10 用的純 Python（無外部套件）輔助腳本與 Agent Skill。

主要做三件事：
1. **一鍵閉環開板到製造包**：從 `design.json`（Contract v2）出發，自動判斷首次開板或增量 ECO、無重疊擺件、走廊／FreeRouting 佈線，並強制通過 **4 大自動化鐵律**（`ERC=0`、未連線`=0`、`DRC=0`、`SI/EMC=0` 未豁免錯誤）才輸出 JLCPCB 或 DIY 製造包。
2. **約束感知擺件與雙向 ECO 同步**：鎖住連接器與螺絲孔、把退耦電容拉近 IC、避開 PCB 原生禁區，並可在 `design.json` ↔ KiCad 之間雙向增量同步而不洗掉既有銅線。
3. **靜態 SI / EMC 與 DIY 單面水洗防呆**：檢查銳角／90° 轉角（含 45° 自動倒角）、差動對等長與過孔、回流孔、退耦距離、禁區入侵，以及單面 `F.Cu`/過孔誤畫。

> 通過腳本檢查不代表板子沒問題或能直接量產—詳細驗收邊界與失敗介入案例見 [docs/acceptance.md](./docs/acceptance.md)。

---

## 安裝方式

**環境需求**：Python 3.10+（純標準庫，不需 `pip install`）。執行即時 ERC/DRC 與出圖（`kicad_gate.py` / `run_pipeline.py`）時需本機安裝 **KiCad 8 / 9 / 10**。

**當作 Agent Skill 安裝**（clone 到對應的 skills 目錄讓 AI 讀取 `SKILL.md`）：

```bash
# Claude Code（全域）
git clone https://github.com/Asher0830/kicad-hybrid-designer-skill.git ~/.claude/skills/kicad-hybrid-designer

# Antigravity / Gemini（全域）
git clone https://github.com/Asher0830/kicad-hybrid-designer-skill.git ~/.gemini/config/skills/kicad-hybrid-designer

# 專案層級（通用）
git clone https://github.com/Asher0830/kicad-hybrid-designer-skill.git .agents/skills/kicad-hybrid-designer
```

**只當獨立 CLI 腳本使用**：

```bash
git clone https://github.com/Asher0830/kicad-hybrid-designer-skill.git
cd kicad-hybrid-designer-skill
```

---

## Agent Skill 用法

安裝後 Agent 會自動載入 `SKILL.md`。下指令範例：

- **情境 A（從零設計）**：
  `用 kicad-hybrid-designer 開一塊 60x45 mm 2 層 ESP32-C3 USB-C 感測板（JLCPCB SMT）。先查本機 KiCad 庫、套用 usb_c_5v_cc 積木，列出 BOM 和腳位確認後再跑 pipeline。`
- **情境 B（已有原理圖）**：
  `匯入 board.kicad_sch（--preserve-sch），鎖定 J1,USB1,H1..H4，跑 4 層約束擺件跟 4 大鐵律檢查。`
- **既有 PCB 檢查**：
  `對 board.kicad_pcb 跑 audit_si_emc.py 跟 KiCad DRC（jlcpcb-4l-highspeed），列出 fail 項目。`

*從零設計時，`SKILL.md` 會強制執行 **No-Guess Pin Rule**：遇到 > 48 腳 IC、冷門／受限 Datasheet，或 > 1 Gbps / > 48 V 設計，請將參考資料放進 `project_docs/` 或依提示提供。*

---

## 閉環管線（`run_pipeline.py`）

### 情境 A：從 `design.json` 出發（Contract v2）

自動判斷首次開板或 Forward ECO，輸出含座標建議的 `reports/pipeline_report.json`，4 大鐵律全過才匯出製造包：

```bash
# 執行 ESP32 DIY 單面參考板閉環範例
python ./scripts/run_pipeline.py \
  --spec ./demo/reference_esp32_closed_loop.json \
  --out-dir ./_demo_build \
  --export-dir ./_demo_build/fab
```

### 情境 B：從既有 `.kicad_sch` 出發（只畫 PCB）

從 `.kicad_sch` 匯出展平網表為 `design.json`（`"source_of_truth": "schematic"`），重匯時保留既有擺件設定，並以 `--preserve-sch` 確保原原理圖位元級零改動（SHA-256 驗證）：

```bash
# 1. 匯入既有原理圖（支援階層式原理圖與 Multi-unit 符號）
python ./scripts/import_schematic.py --sch board.kicad_sch --out design.json

# 2. 擺件、走線、驗證 4 大鐵律並出圖（不改動 board.kicad_sch）
python ./scripts/run_pipeline.py \
  --spec design.json \
  --out-dir ./build \
  --export-dir ./build/fab \
  --preserve-sch
```

### 製造包輸出

- **JLCPCB**（`jlcpcb`、`jlcpcb-2l`、`jlcpcb-4l-highspeed`、`jlcpcb-6l-highspeed`、`power-motor-emc`）：`gerbers_and_drill.zip`、`jlcpcb_bom.csv`（`Comment,Designator,Footprint,LCSC Part #`）、`jlcpcb_cpl.csv`（`Designator,Mid X,Mid Y,Layer,Rotation`）、`.step`、原理圖 PDF。
- **DIY 單面水洗**（`diy-water-wash`）：1:1 鏡像 `etch_mirror_B_Cu.pdf`、`.drl` + `-drl_map.pdf`、`diy_jumper_list.md` / `.csv`（跳線、`JP_5V_CHECK`、軸向 `Free-Bridge`）、`.step`。

---

## 直接拿現有 `.kicad_pcb` 跑

```bash
# 1. 約束感知擺件預覽（--lock 鎖機構件、--group 緊貼約束、--grid-mm 格點對齊）
python ./scripts/optimize_placement.py \
  --pcb board.kicad_pcb --mode zero-jumper --seed 42 \
  --lock J_PWR,USB1,H1,H2,H3,H4 --group U1:C1,C2:4.0 --grid-mm 0.5 --dry-run

# 2. 輸出新檔（原地覆寫自動備份 .bak，預設啟用 0 重疊合法化後處理）
python ./scripts/optimize_placement.py \
  --pcb board.kicad_pcb --mode zero-jumper --seed 42 \
  --lock J_PWR,USB1,H1,H2,H3,H4 --out-pcb board.placed.kicad_pcb

# 3. 跑靜態 SI/EMC 檢查（自動讀取 PCB 原生 keepout 與 .kicad_pro NetClass；--forbid-diff-vias 啟用 SI-006）
python ./scripts/audit_si_emc.py --pcb board.placed.kicad_pcb --keepout 40,0,60,20

# 4. 跑 KiCad CLI ERC/DRC、製造包匯出與關卡檢查（--sch 選填；--require-routed 強制未連線=0）
python ./scripts/kicad_gate.py \
  --sch board.kicad_sch --pcb board.placed.kicad_pcb \
  --mode diy-water-wash --si-audit --require-routed --report-dir ./reports --export-dir ./fab
```

### 靜態 SI / EMC 審計規則（`audit_si_emc.py`）

| 規則 ID | 嚴重度 | 檢查內容 | 備註／豁免支援 |
| :--- | :--- | :--- | :--- |
| `SI-001` | warning | 銳角／90° 轉角（`<= 92°` 或多叉點 `< 85°`） | 支援 `--waive-rule SI-001[@NET]:理由` |
| `SI-002` | error | 差動對長度不匹配（含圓弧與過孔 Z 軸長） | 自動讀取 `.kicad_pro` NetClass 過濾誤報 |
| `SI-003` | warning | 高速過孔周邊缺 `GND` 回流孔 | 預設搜尋半徑 `2.0 mm` |
| `SI-004` | warning | 退耦電容離 IC 過遠（`> 15.0 mm`） | 自動排除 `>= 4.7 uF` 大容量濾波電容 |
| `SI-005` | error | 銅線／圓弧闖入禁區 | 支援 `--keepout` 與 `.kicad_pcb` 原生禁區 |
| `SI-006` | error | 高速差動對打過孔換層（`--forbid-diff-vias`） | `kicad_gate.py --mode jlcpcb-6l-highspeed` 自動開啟 |

---

## Contract v2、ECO 與 Stage 3 混合走線

```bash
# 深度防呆（Schema + Pin-to-Pad + 新手子電路）與 6 層阻抗計算 / 雙向 ECO
python ./scripts/scaffold_kicad.py --contract ./tests/fixtures/t4_02_usb_spi_mcu.json --validate --deep
python ./scripts/calc_impedance.py --stackup jlc-6l-3313 --json
python ./scripts/sync_eco.py --direction reverse --spec design.json --pcb board.placed.kicad_pcb

# Stage 3：走廊／匯流排走線 ＋ 45° 倒角後處理 ＋ 選配 FreeRouting 橋接
python ./scripts/route_corridor.py --spec design.json --pcb board.placed.kicad_pcb --polish --out-pcb board.routed.kicad_pcb
python ./scripts/polish_routes.py --pcb board.routed.kicad_pcb --chamfer-mm 0.5 --out-pcb board.polished.kicad_pcb
python ./scripts/route_freerouting.py --pcb board.placed.kicad_pcb --spec design.json --polish --allow-missing
```

---

## 實測基準數據

### 1. ESP32 單面 DIY 參考板三方對照（`demo/run_comparison.py --seeds 10`）

Windows 11 / Python 3.14 / KiCad 10.0 `kicad-cli` 實測（`demo/reference_esp32_diy.json`、27 顆元件、10 顆鎖定機構／ESP32／排針、單面 `B.Cu`、`diy_water_wash.kicad_dru`）：

| 方法 | HPWL (mm) | 交叉數 | 重疊數 | 需跳線數 | KiCad DRC 未連線 | DRC 錯誤 | 耗時 (s) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 隨機擺件（10 次種子中位數） | 1258.8 | 33 | 0 | 21 | 21 | 12 | 0.10 |
| 人工基準擺件 | 692.6 | 2 | 0 | 10 | 10 | 0 | 0.00 |
| `optimize_placement.py`（`zero-jumper`, seed 42） | 686.5 | 1 | 0 | 11 | 11 | 0 | 1.02 |

### 2. 合成 2-Pin SMD 板擺件擴展實測

Windows 11 / Python 3.14 / `--mode zero-jumper --seed 42`（含自適應步數與確定性合法化）：

| 元件數 | 耗時 | HPWL 變化 | 交叉數 | 重疊數 |
| :---: | :---: | :---: | :---: | :---: |
| 50 | 2.44 s | -78.9% | 264 → 5 | 17 → 0 |
| 100 | 5.63 s | -84.6% | 1014 → 13 | 27 → 0 |
| 200 | 13.77 s | -87.9% | 3689 → 43 | 59 → 0 |

---

## 限制（不適合什麼情況）

- 不做 SPICE 電路模擬、3D 電磁場模擬（`> 6 GHz`）、BGA 扇出或拼板（Panelization）。
- `optimize_placement.py` 已支援避開原生禁區與 `placement.groups`，但仍**不管**熱分佈散熱銅皮或高壓爬電距離，關鍵零件請先用 `--lock` 鎖定。
- **未打包 GPLv3 FreeRouting 執行檔**：`route_freerouting.py` 需使用本機 Java 17+ 與外部 `freerouting.jar`（缺少時自動退回匯出 `.dsn`）。
- 通用符號降級之 ERC 限制與失敗／`--lock` 介入實例詳見 [docs/acceptance.md](./docs/acceptance.md)。

---

## 選配工具（什麼時候才推薦安裝？）

本專案本體為純 Python 標準庫，**不預裝**第三方執行檔；你可以依板子複雜度決定是否選配：

| 使用情境 | 建議選配 | 說明 |
| :--- | :---: | :--- |
| 1 層 DIY 水洗板、小型 2 層板 | **不用裝** | 本體走廊／匯流排繞線 ＋ 45° 倒角 ＋ 4 大鐵律即可完成 |
| 中大型 2/4/6 層板（30+ 條中低速訊號） | **FreeRouting** | 自行安裝 Java 17+ 與外部 `freerouting.jar`（GPLv3，未隨本倉庫分發） |
| 全自動重算鋪銅、LCSC 查料／GUI 微調 | **KiCad MCP** | 選配 [`mixelpixx/KiCAD-MCP-Server`](https://github.com/mixelpixx/KiCAD-MCP-Server)（`v2.9.0`、MIT），檢查：`python ./scripts/setup_kicad_mcp.py --check` |

> **已有原理圖（情境 B）快速接入**：可先執行 `python ./scripts/import_schematic.py --sch board.kicad_sch --out design.json`，再執行 `python ./scripts/run_pipeline.py --spec design.json --out-dir ./build --preserve-sch`，全程保護原始 `.kicad_sch`（SHA-256 驗證零改動）。

---

## 授權與致謝

- 本專案：[MIT](./LICENSE)（支援 KiCad 8–10）。
- 本倉庫未打包任何 KiCad 官方函式庫；本機執行讀取到的 KiCad 官方庫採 CC-BY-SA-4.0（含 PCB 設計例外條款）。
- AI 協作：**Antigravity / Gemini (Google DeepMind)** 協助架構設計、重構與測試工程。
