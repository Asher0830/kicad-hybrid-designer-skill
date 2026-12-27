# kicad-hybrid-designer

[![CI](https://img.shields.io/github/actions/workflow/status/Asher0830/kicad-hybrid-designer-skill/ci.yml?branch=main&label=CI)](./.github/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B%20(stdlib%20only)-3776AB.svg)](https://www.python.org/)
[![KiCad 8 | 9 | 10](https://img.shields.io/badge/KiCad-8%20%7C%209%20%7C%2010-314CB0.svg)](https://www.kicad.org/)
[![Release](https://img.shields.io/badge/version-v0.7.3-green.svg)](./CHANGELOG.md)
[![Tests](https://img.shields.io/badge/tests-462%20passed%20%7C%201%20skipped-10B981.svg)](./docs/acceptance.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)

[English README](./README.md) · [AI Skill](#track-1) · [Maker CLI](#track-2) · [實測基準](#benchmarks) · [適用邊界](#limits) · [驗收基準](./docs/acceptance.md) · [版本紀錄](./CHANGELOG.md) · [開發路線圖](./ROADMAP.md)

> **把設計紀律寫進工具硬閘門，而不是寫進祈禱式 Prompt。**
>
> *一句話讓 AI 快速開板驗證 · 決定性純 Python CLI 閘門留給認真的 KiCad Maker。*

![KiCad Hybrid Designer v0.7.3 — 系統架構與閉環資料流動畫](./docs/images/architecture_demo.gif)

零外部相依（**僅 Python 3.10+ 標準函式庫**），專為 **KiCad 8 / 9 / 10** 打造。這是我第一次公開發布開源硬體專案，歡迎開 Issue / PR（請各位大佬鞭小力點 🙏）。通過腳本閘門不代表板子能直接量產，量產前仍請由工程師覆核（[docs/acceptance.md](./docs/acceptance.md)）。

<a id="track-1"></a>

## 軌道一：一句話 AI 體驗（Agent Skill）

```bash
# Claude Code Plugin Marketplace（推薦一鍵安裝）
/plugin marketplace add Asher0830/kicad-hybrid-designer-skill

# 或 clone 至 Agent skills 目錄（~/.claude/skills、~/.gemini/config/skills 或 .agents/skills）
git clone https://github.com/Asher0830/kicad-hybrid-designer-skill.git ~/.claude/skills/kicad-hybrid-designer
```

`v0.7.3` 將流程拆為三個精簡子 Skill，AI 只會載入符合你起點的指南（完整路由：[SKILL.md](./SKILL.md)）：

| 子 Skill | 起點 | 可直接複製的一句話 Prompt |
| :--- | :--- | :--- |
| **`kicad-design`** ([skill](./skills/design/SKILL.md)) | 從零開始（`design.json` → 製造包） | *「幫我設計一塊 4 層 STM32F405 資料紀錄器（95×70 mm），含 USB-C、CAN 與 RS-485，走 JLCPCB SMT，跑完 4 大鐵律並匯出製造包。」* |
| **`kicad-audit`** ([skill](./skills/audit/SKILL.md)) | 唯讀審查既有 `.kicad_pcb` | *「用 `--audit-only` 唯讀審查 `./my_board.kicad_pcb`（SI-001..008、PI-001、BOM/CPL），區分必修風險與可接受的量產妥協。」* |
| **`kicad-route`** ([skill](./skills/route/SKILL.md)) | 為已完成擺件的 `.kicad_pcb` 自動佈線 | *「用 `--route-only`（6L VIPPO）為 `./placed.kicad_pcb` 自動佈線、鋪銅重填並回報 DRC/SI，不要改寫原檔。」* |

內建 AI 護欄：**嚴禁猜測腳位**（僅限本機 `.kicad_sym`、已驗證積木或官方 Datasheet）、**3 回合修錯斷路器**，以及 `kicad-audit` **Design Review 分級判讀**。

<a id="track-2"></a>

## 軌道二：專業 KiCad Maker CLI（零 AI 需求）

只需 **Python 3.10+**（零 `pip install`、免 Java / MCP）與本機 **KiCad 8 / 9 / 10**（供即時 ERC/DRC、鋪銅重填與製造包匯出）。

```bash
git clone https://github.com/Asher0830/kicad-hybrid-designer-skill.git
cd kicad-hybrid-designer-skill

# 1. 唯讀審查既有板卡（絕不修改原始 .kicad_pcb）
python ./scripts/run_pipeline.py --audit-only ./my_board.kicad_pcb --out-dir ./review --bom ./bom.csv --cpl ./cpl.csv

# 2. 為已擺件板卡自動佈線並輸出至獨立目錄（v0.7.3）
python ./scripts/run_pipeline.py --route-only ./placed.kicad_pcb --out ./routed_build --enable-vip --skip-preview

# 3. 從規格出發閉環建板（4 層 STM32 範例 → 製造包）
python ./scripts/run_pipeline.py --spec ./demo/demo2_stm32_data_logger/design.json --out-dir ./_demo2 --export-dir ./_demo2/fab
```

<details>
<summary>更多 CLI 工作流：Scenario B（<code>--preserve-sch</code>）、離線體驗、14 支腳本與 11 組積木</summary>

```bash
# 10 秒離線快速體驗（免安裝 KiCad）
python ./scripts/run_pipeline.py --spec ./tests/fixtures/quickstart_usb_spi.json --out-dir ./_usb_spi --skip-kicad-cli --no-kicad-lib

# < 1 秒前置檢查哨兵（VAL-ROUTE-001/002 四層高密度預警、VAL-POUR-002、VAL-MECH-002）
python ./scripts/run_pipeline.py --spec ./demo/demo2_stm32_data_logger/design.json --validate-only

# Scenario B：以 SHA-256 鎖定既有 .kicad_sch 為唯讀真相來源 + 反向 ECO
python ./scripts/import_schematic.py --sch ./demo/scenario_b_sample/sample_ldo_board.kicad_sch --out ./_scb/design.json --mode jlcpcb-2l --width-mm 50 --height-mm 35 --layers 2
python ./scripts/run_pipeline.py --spec ./_scb/design.json --out-dir ./_scb/out --export-dir ./_scb/fab --preserve-sch
python ./scripts/sync_eco.py --direction reverse --spec ./_scb/design.json --pcb ./_scb/out/sample_ldo_board.kicad_pcb

# Demo 4（6 層 VIPPO FPGA + DDR3L byte-lane 等長基準）
python ./demo/run_acceptance.py demo4
```

- **支援層別（`--mode`）**：`diy-water-wash`（單面 `B.Cu` + 1:1 鏡像蝕刻 PDF）· `jlcpcb-2l` · `jlcpcb-4l-highspeed` · `jlcpcb-6l-highspeed`（VIPPO + `auto_island`）· `power-motor-emc`。
- **11 組已驗證積木（[resources/blocks/](./resources/blocks/)）**：`buck_1v0_tlv62569`、`buck_1v8_tlv62569`、`buck_3v3_2a`、`ldo_1v8_1v0`、`ldo_3v3_ams1117`、`usb_c_5v_cc`、`usb_c_power_esd`、`can_rs485_transceiver`、`esp32_min_sys`、`i2c_pullups`、`diy_5v_check_header`。
- **14 支獨立純 Python 腳本（[scripts/](./scripts/)）**：`run_pipeline.py`、`import_schematic.py`、`import_pkg_pinout.py`、`scaffold_kicad.py`、`calc_impedance.py`、`optimize_placement.py`、`route_astar.py`、`route_corridor.py`、`polish_routes.py`、`route_freerouting.py`、`sync_eco.py`、`audit_si_emc.py`、`validate_gerbers.py`、`kicad_gate.py`（任一腳本皆支援 `--help`）。

</details>

## 4 大自動化鐵律

唯有同時通過以下 4 項即時 `kicad-cli` 閘門，管線才會判定 `"all_passed": true`；未通過時會輸出 `<= 30` 行的 `actionable_fixes.txt`，並僅對受影響區塊執行**局部增量重繞（Incremental Reroute）**：

1. **`erc_zero_errors`**：`kicad-cli sch erc` 錯誤數 `= 0`（純 PCB 模式明確標記略過）。
2. **`routed_100_percent`**：`DRC 未連線 = 0`、AST `incomplete_nets = 0` 且 `同層短路 = 0`。
3. **`drc_zero_errors`**：對照產出 `.kicad_dru` 達成 `DRC 錯誤 = 0`（單面 DIY 另強制 `B.Cu` 零違規）。
4. **`si_emc_zero_unwaived`**：**`SI-001`..`SI-008`**、**`PI-001`**、**`BOM-001/002`** 與 **`CPL-001`** 未豁免錯誤數 `= 0`。

<details>
<summary>靜態 SI / EMC / PI / 製造稽核規則一覽（v0.7.3）</summary>

| 規則 ID | 檢查項目 | 攔截重點（`v0.7.3`） |
| :--- | :--- | :--- |
| `SI-001` | 銳角／90° 轉角 | 夾角 `<= 90°` 且影響高頻阻抗連續性的轉折 |
| `SI-002` | 差動對偏斜／過孔 | `+`/`-` 線長偏斜（支援跨 AC 耦合電容、`0 Ω` 跳線與 **4 腳 CMC 共模電感**合併；繼承具名介面最嚴上限如 USB `1.0 mm`） |
| `SI-003` / `SI-008` | 回流與縫合過孔 | 高速訊號換層處缺少鄰近 GND 回流／縫合過孔 |
| `SI-004` | 退耦電容距離 | 退耦電容距離 IC 電源腳 `> 12 mm` |
| `SI-005` | 禁區入侵 | 銅線、過孔或元件侵入 `RF_ANT`／機構禁區 |
| `SI-006` / `SI-007` | 參考平面與裂縫跨越 | 參考平面缺損與跨分割檢核（**`v0.7.3` 豁免自有 PTH 焊盤反焊盤出線**，仍嚴格攔截他網挖孔與真實分割） |
| `PI-001` | 電源完整性 | 銅線頸縮、單孔載流與電流密度（**`v0.7.3` `branch_load_heuristic`** 將 `>= 1 kΩ` 上拉／LED 微負載降級為 `info`；外層細間距電源頸縮下修至 `0.20 mm`） |
| `BOM-001/002` & `CPL-001` | 組裝資料稽核 | 離線／線上 LCSC BOM 檢核 + CPL 旋轉方向對照 [jlcpcb_rot_table.json](./resources/jlcpcb_rot_table.json)（`cpl_orientation_check.svg`） |

</details>

<a id="benchmarks"></a>

## 真實實板預覽與實測基準（`v0.7.3`）

以下皆為 [demo/](./demo/) 通過 4 大鐵律後由 KiCad 自動渲染的真實成品圖（`reports/preview_pcb_*.png`），絕無假圖：

| Demo 1 · 單面 DIY PWM（`B.Cu`） | Demo 2 · 4 層 STM32 紀錄器（`F.Cu`） | Demo 3 · 6 層 Artix-7 FPGA（`F.Cu`） |
| :---: | :---: | :---: |
| ![Demo 1 DIY PWM B.Cu](./docs/images/demo1_diy_bottom.png) | ![Demo 2 4L STM32 Logger F.Cu](./docs/images/demo2_4l_logger_top.png) | ![Demo 3 6L Artix-7 FPGA F.Cu](./docs/images/demo3_6l_fpga_top.png) |
| `80×60 mm`、`21` 元件、`0` 過孔（[規格](./demo/demo1_diy_pwm_driver/design.json)） | `95×70 mm`、`63` 元件、USB-C/CAN/RS-485（[規格](./demo/demo2_stm32_data_logger/design.json)） | `90×70 mm`、`102` 元件、`0` 手寫路徑（[規格](./demo/demo3_artix7_fpga_carrier/design.json)） |

### 旗艦範例實測（KiCad 10 實機、`--no-cache`、零 Java / MCP）

| 範例 | 疊構 / 尺寸 | 元件 / 網路 | 冷跑耗時 | 4 大鐵律（`ERC/未連/DRC/SI`） | 實測亮點 |
| :--- | :--- | :---: | ---: | :---: | :--- |
| [Demo 1](./demo/demo1_diy_pwm_driver/design.json) | 1L `diy-water-wash`（`80×60 mm`） | `21 / 14` | `7.2–8.6 s` | **`0/0/0/(0, 0)`** | `PI-001 = 0`、1:1 鏡像 DIY 蝕刻包 |
| [Demo 2](./demo/demo2_stm32_data_logger/design.json) | 4L `jlc-4l-3313`（`95×70 mm`） | `63 / 45` | `48.3 s` | **`0/0/0/(0, 0)`** | `4` 組差動對（`skew = 0`）、`PI-001 = 0`、`SI-007 = 0` |
| [Demo 3](./demo/demo3_artix7_fpga_carrier/design.json) | 6L `jlc-6l-3313`（`90×70 mm`） | `102 / 51` | **`50.7 s`** | **`0/0/0/(0, 2*)`** | 較 `v0.7.1` **加速 `64.3%`**、**`PI-001 = 2`**（自 `15` 下降）、原生 VIP + `auto_island` |
| [Demo 4](./demo/demo4_fpga_ddr3l_carrier/design.json) | 6L VIPPO（`100×75 mm`） | `39 / 54` | **`32.5 s`** | **`0/0/0/(0, 0)`** | **`DDR3L_BYTE0` `11/11` 等長至 `0.0846 mm`**（`<= 0.25 mm`）、`PI-001 = 0`、BOM/CPL/Gerber 全過 |

*Demo 5（[邊界測試檔](./demo/demo5_fpga_sfp_frontier/design.json)，`484`-ball + SFP+）會於前置檢查安全退出 `1` 並回報超出範圍。完整測試環境、`v0.7.3` Exam B（`SI-007: 3 → 0`、`VAL-ROUTE-002`）與擺件縮放數據詳見 [docs/acceptance.md](./docs/acceptance.md)。*

<a id="limits"></a>

## 適用邊界

- **超出範圍**：SPICE／`> 6 GHz` 3D EM 模擬、`> 256` 球腳或 `< 0.80 mm` 間距 BGA、HDI 微盲埋孔、DDR4、fly-by / VTT、PCIe byte-lane 等長（原生 BGA 扇出支援 `<= 256` 球腳 `>= 0.80 mm` + 6L+ VIPPO；實驗性 `ddr_tuning.py` 僅支援單顆 DDR3 `FBGA-96` + `<= 256` 球腳主控）、拼板／軟硬結合板（請用 KiKit / KiBot），以及 `import_pkg_pinout.py` 以外的從零多單元 `.kicad_sym` 生成（請改走 `--preserve-sch`）。
- **驗證提醒**：無本機 `.kicad_sym`（`--no-kicad-lib`）時，備援方框腳位預設為 `passive`（ERC 能力受限）；JLCPCB 下單前務必檢查 `fab/cpl_orientation_check.svg` 與 3D 貼片預覽。
- **選配 FreeRouting**：2–6 層板預設由零 Java 內建 A\* 完成；僅當 `freerouting_advisory` 觸發時，才需自備 `freerouting-executable.jar >= 2.1` + Java 25+ 啟用 `--routing-strategy hybrid`。

## 測試、CI 與授權

- **`463` 項測試**（`462` 通過、`1` 跳過〔未設定 `FREEROUTING_JAR`〕、`0` 失敗）：`python -m unittest discover -s tests -p "test_*.py" -v`，全數 `scripts/**/*.py` 強制 **`AST <= 120` 行／函式**。
- **CI 矩陣**：Ubuntu / macOS / Windows（`Python 3.10–3.13`）、Bandit 與 CodeQL 安全掃描，以及官方 **KiCad `8.0` / `9.0` / `10.0`** 端到端實機驗證。
- **授權**：程式碼（[MIT](./LICENSE)）· 規則與參考文件（[CC-BY-SA-4.0](https://creativecommons.org/licenses/by-sa/4.0/)）。由 **Antigravity / Gemini** 協助開發，致敬 **KiCad**、**FreeRouting** 與 **JLCPCB**。
