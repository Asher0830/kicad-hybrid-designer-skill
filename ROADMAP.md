# KiCad Hybrid Designer Skill — Roadmap

> 專案：`Asher0830/kicad-hybrid-designer-skill`
> 現況：v0.4.3（2026-12-14）
> 原則：閉環優先於新功能、誠實優先於好看、零依賴優先於方便、實測數據優先於宣稱
> 已完成版本紀錄與基準測試數據請見 [CHANGELOG.md](./CHANGELOG.md) 與 [docs/acceptance.md](./docs/acceptance.md)。

## 一句話版本

- **v0.5.0 — 更準：ML 幫 A\* 選參數**
- **v0.6.0 — 更快：流程與程式優化，消除 AI 外掛腳本，2 層板 30 分鐘內全過**
- **v0.7.0 — 更廣：加規範、加實驗性 BGA / 自動分割平面 / DDR、整合審查**

## 未來三個目標

未來只做三件事，不發散：

1. **更準的佈線（ML）** — 不是取代 A\*，是幫 A\* 選對參數，讓布線一次就過。
2. **更快的速度（優化流程或程式）** — 現在最大的痛點是一塊不大的板子也要十數分鐘以上，且複雜板仍需 AI 自行撰寫輔助腳本。
3. **擴大適用性（加規範、加功能）** — 加更多 stackup、DRU、NetClass，以及實驗性 BGA fanout / 自動分割平面 / DDR 能力。

這三個是三條平行線，每個版本都可以同時推進一點，但主軸要輪流換，一個版本只鎖定一個主軸。

## v0.5.0 — 更準的佈線（ML）

**主軸：ML 動態調參。只做這一件事。**

### 為什麼先做 ML

- `v0.4.3` 止血後確定性核心正式凍結，10 個超參數也已抽成 `PlacementHyperParams` / `RoutingHyperParams` dataclass，正是採樣的最佳時機。
- 再拖下去若核心又改動，前面採的訓練資料就會失真，雲端算力白花。
- 已讓 Stage B 雲端訓練全面免裝 JDK 與 FreeRouting，純 CPU 單組採樣更輕快。

### 做什麼

- 以凍結的 `v0.4.3` 引擎在雲端純 CPU（Spot VM）執行參數採樣。
- 學出來的模型不是取代 A\*，而是幫 A\* 選參數：依板子特徵預測 `max_expansions`、corridor 門檻與繞線策略。
- 推論端匯出為純 Python / JSON 輕量模型，維持核心零第三方執行期依賴（Python stdlib + KiCad）。

### 驗收

- 以 Demo 1、Demo 2、Demo 3 及標準測試板進行同板 A/B 比較（ML 選參數 vs 預設參數），比較三個指標：布通率、差分對 skew、總時間。
- ML 版必須在至少兩項指標勝過預設版，且零退化。
- 不在 `v0.5.0` 內混做速度重構或新功能，確保進步純粹來自 ML。

## v0.6.0 — 更快的速度

**主軸：讓端到端設計與 pipeline 變快，消除 AI 外掛腳本與無效修復迴圈。只做這一件事。**

### 為什麼接著做速度

- 實測痛點：單次 pipeline 只是冰山一角（4L Demo 2 約 150–165 s、6L Demo 3 約 600–630 s），端到端時間主要消耗在：寫 `design.json`（20–30 分鐘）、跑完才發現幾何/電源島衝突的修復迴圈（20–40 分鐘）、以及每輪重複算擺放與渲染預覽圖（10 分鐘）。
- Demo 3 實測顯示，AI 為避開漫長重跑而被迫手寫外部腳本做腳位匯入與 1 秒碰撞預檢；這些能力必須收歸引擎本身。

### 做什麼

**消除外掛腳本與修復前移（1 秒前哨稽核）：**

- `import_pkg_pinout.py --emit-contract-stub`：匯入 `*pkg.txt` 時一併產出可直接貼入 `design.json` 的元件骨架（自動綁定 `GND`/`VCCINT`/`VCCBRAM`/`VCCAUX`/`VCCO_*`，其餘腳位列為 `nc`）。
- `scripts/_scaffold/_validate_geometry.py` 1 秒幾何前哨稽核（跑 KiCad/A\* 之前先攔截）：
  - `VAL-ROUTE-001`：宣告式 `routes` 跨線、非 0°/45°/90° 折角、異網焊盤間距與 3W 檢查。
  - `VAL-POUR-002`：分割電源島 point-in-polygon 檢查，驗證目標軌焊盤確實落於島內且無高優先權異軌島遮蔽。
  - `VAL-MECH-002`：即使所有元件皆為 `locked: true`，仍強制執行 courtyard 重疊與板邊超限檢查。
- `SKILL.md` 補上工作流指引：優先使用 `--emit-contract-stub` 與 `--validate --deep` 前哨檢查，禁止另寫外部腳本。

**Pipeline 流程優化（不改核心演算法）：**

- `pipeline_report.json` 輸出分段計時（`scaffold` / `placement` / `routing` / `pour_refill` / `drc_erc` / `si_emc` / `preview` / `fab_pack`）。
- `--skip-preview` 改為預設，僅在四大鐵律全過時才自動渲染預覽圖。
- 修復迴圈支援 `--resume-from <stage>`，失敗在哪個 stage 就從該 stage 往後重跑。
- Placement 雜湊快取：同一個 `design.json` 的元件幾何未變動時，直接重用擺放結果。

**演算法優化：**

- A\* 的 `max_expansions` 改採動態爬升，不再對簡單網路一律開到 80,000。
- Placement 的 FD / SA / GA 放寬收斂停止條件，達標即停。
- 差分對等長蛇形集中於單一空曠區段產生標準 45° trombone，減少零碎波浪計算。

### 驗收

- 4 層標準基準板單次 pipeline 降至 `< 45 s`（Demo 2 顯著提速）。
- 一般 2 層板從撰寫 spec 到四大鐵律全過 `< 30 分鐘`。
- Demo 3 等級板子在改動 `design.json` 後，1 秒內即可透過 `--validate --deep` 抓出幾何、宣告式走線與電源島覆蓋錯誤，無需寫外部檢查腳本。

## v0.7.0 — 擴大適用性

**主軸：加規範、加原生複雜封裝與分割平面能力、加整合審查。等 ML 與速度穩定後再推進。**

### 加規範（最優先）

- 更多 JLCPCB stackup：在現有 `jlc-2l` / `jlc-4l-3313` / `jlc-6l-3313` 之外，補齊常見 4L/6L 疊構（如 `jlc-4l-7628`、`jlc-6l-2116`）。
- 更多 DRU 模板：在現有 3 個 `.kicad_dru` 之外，補齊馬達驅動大電流、RF 50 Ω、高壓爬電間距模板。
- 更多 NetClass：在現有 9 個之外，新增 `TMDS_DIFF`、`CAN_DIFF`、`LVDS`。

### 加功能（次優先）

- **實驗性 BGA fan-out（0.8–1.0 mm pitch、≤ 256 ball）**：
  - 現況：`v0.4.3` 已有細間距 QFN / LQFP 扇出（`fanout_fine_pitch_pads()`、腹底電源扇出），Demo 3 亦已驗證 `XC7A35T-FTG256`（256 球、1.0 mm pitch）可透過 36 條宣告式 `routes` 達成 100% 連通與 0 DRC。
  - `v0.7.0` 目標是將這套手工模式原生化：實作四象限 dog-bone 自動配置、內圈逃逸通道，以及 6 層以上 JLCPCB 免費盤中孔（via-in-pad，實驗性）；**驗收目標為 Demo 3 在「0 條手寫 `routes`」下達成 100% 連通與 4/4 鐵律全過**。超過 256 球或 `< 0.8 mm` pitch 仍明確標示不支援。
- **細間距連接器與 SOT-23-6 扇出增強**：針對 `0.5 mm` HDMI-A / USB-C 與 SOT-23-6 ESD 陣列，實作 courtyard 內細間距放寬、出 courtyard 後恢復 3W 間距的自動邏輯。
- **自動電源分割島生成器（`pours[].auto_island: true`）**：依同軌焊盤座標自動計算不重疊的直角多邊形電源島與安全間距，免去手算多邊形頂點。
- **實驗性 DDR3 長度匹配**：先支援 byte lane 內等長，不做完整 DDR4/5 調校。
- **多單元 symbol 完整支援**：完善 FPGA importer 的多頁原理圖佈局與跨單元連接。

### 加整合（最後）

- 與 `kicad-happy` 整合：本專案負責生成與閉環驗證，`kicad-happy` 負責 SPICE + EMC 聯合審查報告。
- Gerber 層級獨立檢查：新增 `validate_gerbers.py`，直接解析產出的 Gerber / Excellon 檔案進行最終出廠前核對。

### 驗收

- 每新增一項規範或功能，皆附帶獨立 demo 板與 benchmark 數據。
- Demo 3 以原生引擎（零手寫 `routes`、啟用 `auto_island`）達成 4/4 鐵律全過。
- 原有 1L / 2L / 4L / 6L 測試案例全數回歸通過，零破壞性退化。

## 對照表

| 目標 | 版本 | 主軸 | 驗收方式 |
| :--- | :--- | :--- | :--- |
| 更準的佈線 | v0.5.0 | ML 動態調參 | 同板 A/B 比較（Demo 1–3），ML 在 ≥ 2/3 指標勝過預設值 |
| 更快的速度 | v0.6.0 | 流程 + 前哨稽核 + 程式優化 | 4L 基準 < 45 s、2L 端到端 < 30 分鐘、1 秒預檢免外掛腳本 |
| 擴大適用性 | v0.7.0 | 規範 + 原生 BGA/分割島 + 整合 | 新功能各有 demo + benchmark、Demo 3 零手寫 `routes` 全過 |

## 非目標（明確不做）

- 不自己寫 SPICE 引擎、不做 > 6 GHz 3D EM、不做拼板（panelization）。
- 不取代 Altium / Cadence，不做雲端 SaaS 服務。
- 不做 > 256-ball BGA / HDI 微盲埋孔 / DDR4 / PCIe 的完整自動設計（`v0.7.0` 僅支援 ≤ 256-ball 實驗性 BGA fanout）。
- 不為了加功能而破壞零依賴原則：核心始終維持 Python stdlib + KiCad。
