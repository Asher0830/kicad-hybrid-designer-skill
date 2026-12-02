# kicad-hybrid-designer

[![CI](https://img.shields.io/github/actions/workflow/status/Asher0830/kicad-hybrid-designer-skill/ci.yml?branch=main&label=CI)](./.github/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Release](https://img.shields.io/badge/version-v0.2.2-green.svg)](./CHANGELOG.md)

[English README](./README.md)

> 第一次公開發布 GitHub，只是做來玩玩的，還在努力學習中！有任何問題或建議都歡迎開 Issue，請各位大佬鞭小力點 🙏

給 KiCad 8 / 9 / 10 用的純 Python（無外部套件）輔助腳本與 Agent Skill。

主要做三件事：
1. **半自動擺件**：鎖住連接器與螺絲孔，用演算法排剩下的零件、減少線長和交叉。
2. **靜態 SI / EMC 體檢**：檢查 90° 轉角、差動對等長（含圓弧）、回流孔、退耦距離與天線禁區。
3. **DIY 單面水洗板防呆**：抓 `F.Cu` 誤畫、線寬下限，並匯出鏡像 `B.Cu` 曝光底片 PDF。

> 通過腳本檢查不代表板子沒問題或能直接量產，重要訊號與電源迴路還是要自己看過。

---

## 安裝方式

**環境需求**：Python 3.10+（純標準庫，不需 `pip install`）。只有執行 `kicad_gate.py`（ERC/DRC/出圖）時才需要本機安裝 **KiCad 8 / 9 / 10**。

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

## 直接拿現有 `.kicad_pcb` 跑

不用裝套件、不用寫設定檔，有 Python 3.10+ 就能用：

```bash
# 1. 約束感知擺件預覽（不改原檔；--lock 鎖機構件、--group 緊貼約束、--grid-mm 格點對齊）
python ./scripts/optimize_placement.py \
  --pcb board.kicad_pcb --mode zero-jumper --seed 42 \
  --lock J_PWR,USB1,H1,H2,H3,H4 --group U1:C1,C2:4.0 --grid-mm 0.5 --dry-run

# 2. 輸出新檔（原地覆寫自動備份 .bak，預設啟用 0 重疊合法化後處理）
python ./scripts/optimize_placement.py \
  --pcb board.kicad_pcb --mode zero-jumper --seed 42 \
  --lock J_PWR,USB1,H1,H2,H3,H4 --out-pcb board.placed.kicad_pcb

# 3. 跑靜態 SI/EMC 檢查（自動讀取 PCB 原生 keepout 與 .kicad_pro NetClass；加 --forbid-diff-vias 啟用 SI-006）
python ./scripts/audit_si_emc.py --pcb board.placed.kicad_pcb --keepout 40,0,60,20

# 4. 跑 KiCad CLI ERC/DRC 與關卡檢查（支援純 --pcb 省略 --sch；加 --require-routed 強制未連線=0）
python ./scripts/kicad_gate.py \
  --sch board.kicad_sch --pcb board.placed.kicad_pcb \
  --mode diy-water-wash --si-audit --require-routed --report-dir ./reports
```

### 靜態 SI / EMC 審計規則（`audit_si_emc.py`）

| 規則 ID | 嚴重度 | 檢查內容 | 備註／豁免支援 |
| :--- | :--- | :--- | :--- |
| `SI-001` | warning | 銳角／90° 轉角（`<= 92°` 或多叉點 `< 85°`） | 支援 `--waive-rule SI-001[@NET]:理由` |
| `SI-002` | error | 差動對長度不匹配（含圓弧與過孔 Z 軸長） | 自動讀取 `.kicad_pro` NetClass 過濾一般訊號誤報 |
| `SI-003` | warning | 高速過孔周邊缺 `GND` 回流孔 | 預設搜尋半徑 `2.0 mm` |
| `SI-004` | warning | 退耦電容離 IC 過遠（`> 15.0 mm`） | 自動排除 `>= 4.7 uF` 大容量濾波電容 |
| `SI-005` | error | 銅線／圓弧闖入禁區 | 支援 `--keepout` 與 `.kicad_pcb` 原生 `(zone (keepout ...))` 多邊形分層 |
| `SI-006` | warning | 高速差動對打過孔換層（`--forbid-diff-vias`） | Opt-in 啟用；`kicad_gate.py --mode jlcpcb-6l-highspeed` 自動開啟 |

---

## 從 JSON 開板（Contract v2，選用）

想讓 AI 從規格檔直接生出 `.kicad_sch` / `.kicad_pcb` / `.kicad_pro` / `.kicad_dru`，契約格式見 [`resources/contract.schema.json`](./resources/contract.schema.json)：

```bash
# 契約結構 + Pin-to-Pad 一致性 + 新手子電路深度防呆（加 --strict 連 Warning 也攔截）
python ./scripts/scaffold_kicad.py --contract ./tests/fixtures/t4_02_usb_spi_mcu.json --validate --deep
python ./scripts/scaffold_kicad.py --contract ./tests/fixtures/t4_02_usb_spi_mcu.json --out-dir ./demo_out

# 計算 JLCPCB 6 層 JLC06161H-3313 阻抗或直接從 design.json 產出合併規則
python ./scripts/calc_impedance.py --stackup jlc-6l-3313 --json
python ./scripts/calc_impedance.py --contract design.json --emit-dru board.kicad_dru --emit-pro board.kicad_pro
# 雙向 ECO 增量同步（保留既有銅線／過孔／鋪銅與工程規格不洗掉）
python ./scripts/sync_eco.py --direction reverse --spec design.json --pcb board.placed.kicad_pcb
python ./scripts/sync_eco.py --direction forward --spec design.json --pcb board.placed.kicad_pcb --diff-json eco_diff.json
```

- **官方 `.kicad_sym` 單單元符號**：自動掃描本機 KiCad 符號庫、展開 `(extends ...)` 繼承、支援以腳號或符號腳名對映並同步至 PCB 焊盤，且自動補掛 `power:PWR_FLAG` 避免 `power_pin_not_driven` 誤報；遇到多單元符號（`unit > 1`）或本機找不到庫時優雅降級為通用方塊。
- **約束感知擺件 ＋ 雙向 ECO 同步**：`optimize_placement.py` 會自動避開 `.kicad_pcb` 原生 `(zone (keepout ...))` 禁區、依 `placement.groups`／`--group` 拉近退耦電容與晶振、支援 `--grid-mm` 格點對齊與確定性合法化消除重疊；`sync_eco.py` 支援 `design.json` ↔ KiCad 雙向增量同步而不洗掉既有佈局與走線。

---

## Stage 3：混合走線與 45° 幾何後處理

提供三個純標準庫走線腳本，可搭配 Contract v2 或單獨針對現有 `.kicad_pcb` 執行：

```bash
# 1. 從 design.json 執行確定性走廊／匯流排走線（DRU 間距、DIY free_bridge_refs 檢查、--polish、--dry-run）
python ./scripts/route_corridor.py --spec design.json --pcb board.placed.kicad_pcb --polish --dry-run
python ./scripts/route_corridor.py --spec design.json --pcb board.placed.kicad_pcb --polish --out-pcb board.routed.kicad_pcb

# 2. 45° 幾何後處理（切開共線 T 型接點 ＋ 保護焊盤／過孔／鎖定線／禁區的 45° 倒角，清零 SI-001）
python ./scripts/polish_routes.py --pcb board.routed.kicad_pcb --chamfer-mm 0.5 --out-pcb board.polished.kicad_pcb

# 3. Specctra .dsn/.ses 轉換與無頭 FreeRouting（需本機 Java 17+ 與外部 freerouting.jar；缺少時自動退回匯出 .dsn）
python ./scripts/route_freerouting.py --check
python ./scripts/route_freerouting.py --pcb board.placed.kicad_pcb --export-dsn board.dsn
python ./scripts/route_freerouting.py --pcb board.placed.kicad_pcb --spec design.json --polish --allow-missing
python ./scripts/route_freerouting.py --pcb board.placed.kicad_pcb --import-ses board.ses --polish
```

- **`route_corridor.py`**：依 Contract v2 的 `routes` 與平行無交叉 `buses` 進行走線（支援 DRU／`3w`／`fixed` 間距）、檢查 DIY `free_bridge_refs` 跨線淨空、於 `F.SilkS` 標註 `JMP*` 跳線，並強制單面 `B.Cu` 防呆。
- **`polish_routes.py`**：先執行 `split_collinear_junctions` 切開共線 T 型接點，再對 `<= 92°` 轉角倒角為 45°，同時保護焊盤端點、過孔、鎖定線段（除非加 `--include-locked`）與禁區。
- **`route_freerouting.py`**：純 Python 實作 Specctra `.dsn`/`.ses` 轉換（將鎖定銅線標為 `(type protect)` 並保留既有鋪銅），支援呼叫外部 FreeRouting CLI（`--cli-profile auto|v1.9|v2.0`）。

---

## 限制（不適合什麼情況）

- 不做 SPICE 電路模擬，也不做 3D 電磁場模擬（> 6 GHz 射頻請用專業場解算器）。
- `optimize_placement.py` 已支援避開原生禁區與 `placement.groups` 親近約束，但仍**不管**熱分佈散熱銅皮或高壓爬電距離，此類關鍵零件請先用 `--lock` 鎖定。
- **未打包 GPLv3 FreeRouting 執行檔**：`route_freerouting.py` 需使用本機 **Java 17+** 與使用者自行下載的外部 `freerouting.jar`（缺少時仍會優雅匯出 `.dsn` 供 KiCad GUI 或手動走線接續）。
- **`route_corridor.py` 定位**：它是確定性走廊／匯流排扇出引擎，專處理平行匯流排與宣告式 `routes`，並非通用迷宮自動走線器（maze router）或 BGA 扇出工具。
- 4 層高速板與馬達／電源規則只當基本防呆；關鍵功率迴路仍須先手拉鎖定，高速差動對亦建議搭配人工檢視與等長微調（length tuning）。

---

## 擺件速度實測（合成 2-pin SMD 板）

Windows 11 / Python 3.14 / `--mode zero-jumper --seed 42`（含自適應步數與確定性合法化）：

| 元件數 | 耗時 | HPWL 變化 | 交叉數 | 重疊數 |
| :---: | :---: | :---: | :---: | :---: |
| 50 | 2.44 s | -78.9% | 264 → 5 | 17 → 0 |
| 100 | 5.63 s | -84.6% | 1014 → 13 | 27 → 0 |
| 200 | 13.77 s | -87.9% | 3689 → 43 | 59 → 0 |

> 註：真實開源板實測預計後續補上。

---

## 選配：KiCad MCP

本倉庫沒包任何第三方 MCP 程式碼。需要 GUI 互動或查 LCSC 料號時，可透過腳本另外安裝 [`mixelpixx/KiCAD-MCP-Server`](https://github.com/mixelpixx/KiCAD-MCP-Server)（預設釘在 `v2.9.0`，MIT，執行前會列出指令）：

```bash
python ./scripts/setup_kicad_mcp.py --check
python ./scripts/setup_kicad_mcp.py --install --dry-run
```

---

## 授權與致謝

- 本專案：[MIT](./LICENSE)（支援 KiCad 8–10）。
- 本倉庫未打包任何 KiCad 官方函式庫；本機執行讀取到的 KiCad 官方庫採 CC-BY-SA-4.0（含 PCB 設計例外條款）。
- AI 協作：**Antigravity / Gemini (Google DeepMind)** 協助架構設計、重構與測試工程。
