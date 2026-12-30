# AGENTS.md — KiCad Hybrid Designer Skill 開發者導覽

> **用途區隔**：本檔給**修改程式碼的 AI／開發者**閱讀，用於快速定位模組與守住工程不變量。
> 若你要**呼叫工具畫板**（設計流程、Contract 欄位、畫板規則），請改讀 [`SKILL.md`](SKILL.md)。

## 1. 專案定位與資料流

純 Python stdlib 的 KiCad 8/9/10 閉環 PCB 設計工具鏈（亦支援 `--reverse-eco` 與既有原理圖匯入）：

```text
design.json (Contract v2)  [選配入口: import_schematic.py / import_pkg_pinout.py]
  -> validate   (scripts/_scaffold/contract.py + deep_validate.py)
  -> rules      (scripts/calc_impedance.py -> .kicad_pro / .kicad_dru)
  -> scaffold   (scripts/scaffold_kicad.py / scripts/sync_eco.py -> .kicad_sch/.kicad_pcb/.kicad_pro)
  -> placement  (scripts/optimize_placement.py + scripts/_pipeline/cache.py)
  -> routing    (corridor -> bga_fanout/fine_pitch -> astar/freerouting -> polish)
  -> auto_island/refill (scripts/_routing/auto_island.py -> 內層電源島與覆銅重填)
  -> gate       (kicad_gate.py: ERC/DRC + audit_si_emc.py[SI/EMC/PI-001] + validate_gerbers.py)
  -> fab_pack & review_bundle (scripts/_pipeline/fab_pack.py -> review_bundle.py -> reports/review_bundle.json)
```

主調度入口為 `scripts/run_pipeline.py`；每階段的快取與斷點續跑由 `scripts/_pipeline/cache.py` 管理。

## 2. 「要改 X 功能去哪找」路由表

| 要改的功能 / 問題 | 首選檔案（主要入口） | 對應測試 |
| --- | --- | --- |
| 12 個 Canonical NetClass 定義 / 阻抗目標 / skew 上限 | `scripts/_scaffold/netclasses.py`（SSOT） | `tests/test_netclasses_v070.py` |
| 疊構阻抗（microstrip / CBCPWG / diff）、DRU / PRO 規則產生 | `scripts/calc_impedance.py`、`resources/*.kicad_dru` | `tests/test_calc_impedance_and_dru.py` |
| Contract v2 正規化、schema、深層預檢（`VAL-CKT`/`VAL-POUR`/`VAL-ROUTE-002`） | `scripts/_scaffold/contract.py`、`deep_validate.py`、`_validate_*.py`、`resources/contract.schema.json` | `tests/test_v060_preflight.py`、`tests/test_v073_density_and_speed.py` |
| 原理圖 / PCB / 專案檔產生、符號與封裝解析 | `scripts/_scaffold/generators.py`、`symbols.py`、`footprints.py` | `tests/test_scaffold_kicad.py` |
| 布局最佳化（FD / SA / GA）、評估器與合法化 | `scripts/_placement/solvers.py`、`evaluator.py`、`legalizer.py`、`problem.py` | `tests/test_optimize_placement.py` |
| BGA dog-bone / 內環逃逸 / via-in-pad fanout | `scripts/_routing/bga_fanout.py` | `tests/test_bga_fanout.py` |
| 細間距連接器喇叭口 / 內縮 GND fanout / 差對束 | `scripts/_routing/fine_pitch.py` | `tests/test_fine_pitch_courtyard.py` |
| A* 多層繞線、EP fanout、SI-003 縫合孔、SI-002 等長蛇形線 | `scripts/_routing/astar.py`、`scripts/route_astar.py` | `tests/test_routing_astar.py`、`tests/test_astar_fastpath_parity.py` |
| 匯流排 Corridor、FreeRouting（Specctra DSN/SES）、45° 倒角 | `scripts/_routing/corridor.py`、`specctra.py`、`polish.py` | `tests/test_hybrid_routing.py` |
| `auto_island` 內層電源分割島（Voronoi + flood-fill） | `scripts/_routing/auto_island.py` | `tests/test_auto_island.py` |
| 實驗性 DDR3 byte-lane `length_groups` 等長調諧 | `scripts/_routing/ddr_tuning.py`、`resources/contract.schema.json` | `tests/test_ddr_tuning.py` |
| `PI-001` 電流密度 / 銅皮頸縮 / 過孔載流 / DC 溫升與層感知電源佈線 | `scripts/_pipeline/power_integrity.py`、`scripts/calc_impedance.py`、`scripts/_routing/astar.py` | `tests/test_power_integrity.py`、`tests/test_power_routing_v071.py` |
| 靜態 SI / EMC 稽核規則（含 `SI-002` 跨串聯 AC 耦合電容 / 4-pin CMC、`SI-007` 自家 PTH 豁免） | `scripts/audit_si_emc.py`、`scripts/_pipeline/return_path.py` | `tests/test_audit_si_emc.py`、`tests/test_si002_ac_coupling.py`、`tests/test_si002_cmc_and_pi_branch.py`、`tests/test_v073_rules.py` |
| 離線 / 選配線上 BOM/LCSC 稽核（`BOM-001`/`BOM-002`） | `scripts/_pipeline/bom_audit.py` | `tests/test_bom_cpl_check.py` |
| JLCPCB 旋轉表 SSOT、`CPL-001` 與 `cpl_orientation_check.svg` | `resources/jlcpcb_rot_table.json`、`scripts/_pipeline/cpl_orientation.py`、`fab_pack.py` | `tests/test_bom_cpl_check.py` |
| ERC/DRC 解析、4 Iron Laws、AI 修復建議、銅箔連通等價檢查 | `scripts/kicad_gate.py`、`scripts/_pipeline/diagnostics.py`、`connectivity.py` | `tests/test_sexp_and_gate.py` |
| Gerber (RS-274X) 與 Excellon 鑽孔六點驗證 | `scripts/validate_gerbers.py` | `tests/test_validate_gerbers.py` |
| 既有已布局 `.kicad_pcb` 直接繞線（`--route-only`）與 3 合 1 子 Skill | `scripts/_pipeline/route_only.py`、`skills/{design,audit,route}/SKILL.md` | `tests/test_route_only_and_skills.py` |
| SHA-256 布局快取、增量重繞目標篩選與階段快照斷點續跑 | `scripts/_pipeline/cache.py` | `tests/test_pipeline_cache.py`、`tests/test_v073_density_and_speed.py` |
| JLCPCB BOM/CPL/ZIP、DIY 跳線清單、`review_bundle.json` | `scripts/_pipeline/fab_pack.py`、`review_bundle.py` | `tests/test_v040_release.py` |
| 雙向 ECO 同步、既有 `.kicad_sch` / Xilinx `*pkg.txt` 匯入 | `scripts/sync_eco.py`、`scripts/_eco/`、`import_schematic.py`、`import_pkg_pinout.py` | `tests/test_v030_step3_hybrid_eco_fab.py` |

## 3. 模組地圖

### `scripts/`（CLI 入口與共用底層）
- `run_pipeline.py`：閉環總調度 CLI（validate → rules → scaffold/ECO → place → route → island → gate → bom_audit → fab/review）。
- `scaffold_kicad.py`：Contract JSON → `.kicad_sch` / `.kicad_pcb` / `.kicad_pro` 腳手架 CLI。
- `optimize_placement.py`：多演算法布局最佳化與比較 CLI。
- `route_astar.py`：內建 3-tuple A* 多層繞線器 CLI。
- `route_corridor.py`：確定性 Corridor 匯流排與宣告式走線 CLI。
- `route_freerouting.py`：FreeRouting headless 橋接與 `.dsn`/`.ses` 轉換 CLI。
- `polish_routes.py`：共線 T 型切分與 45° 倒角後處理 CLI。
- `calc_impedance.py`：微帶線 / CBCPWG / 差對阻抗（含防焊）、IPC-2221 層感知分軌線寬與 DRU/PRO 同步器。
- `audit_si_emc.py`：KiCad 8/9/10 `.kicad_pcb` 靜態 SI / EMC / PI 稽核器 CLI。
- `kicad_gate.py`：統一 KiCad CLI ERC/DRC 驗證、SI/EMC/BOM/CPL 稽核與輸出閘門。
- `validate_gerbers.py`：純 Python RS-274X Gerber 與 Excellon 鑽孔六點驗證器。
- `sync_eco.py`：`design.json` 與 KiCad 專案雙向增量 ECO 同步 CLI。
- `import_schematic.py`：既有 `.kicad_sch` / netlist 匯入為 Contract v2。
- `import_pkg_pinout.py`：AMD/Xilinx `*pkg.txt` → 多單元 `.kicad_sym` 符號匯入器。
- `_sexp.py`：共用 KiCad S-expression AST 解析、序列化與樹狀查詢工具。
- `_kicad_env.py`：共用 `kicad-cli` / Python 環境偵測與 KiCad 格式版本設定。

### `scripts/_scaffold/`（合約、驗證、符號與封裝產生）
- `netclasses.py`：12 個 canonical NetClass 的單一事實來源（SSOT）。
- `contract.py`：Hardware Contract 驗證、正規化與共用常數。
- `deep_validate.py`：深層預檢協調器（整合 schema、geometry、circuits 與 waivers）。
- `_validate_schema.py`：欄位型別、識別碼、符號解析與 pin-to-pad 一致性檢查。
- `_validate_geometry.py`：板內座標邊界、安裝孔間距與 keepout 幾何驗證。
- `_validate_circuits.py`：電氣合理性與子電路檢查（`VAL-CKT-001..007`、`VAL-POUR-001`）。
- `symbols.py`：官方 `.kicad_sym` 單/多單元符號搜尋、`(extends ...)` 解析與 `PWR_FLAG` 工具。
- `footprints.py`：KiCad 封裝庫搜尋、參數化 fallback 與 AST 適配。
- `generators.py`：`.kicad_pcb`、`.kicad_sch`、`.kicad_pro` AST 建構器。

### `scripts/_placement/`（布局求解與合法化）
- `problem.py`：PCB S-expression 萃取與布局結果回寫 AST。
- `geometry.py`：幾何、courtyard、板框與座標轉換工具。
- `evaluator.py`：全量與增量評估器（HPWL、MST 交叉、courtyard 碰撞）。
- `solvers.py`：Force-Directed、Simulated Annealing、Genetic Algorithm 求解器。
- `legalizer.py`：確定性後處理合法化器（板框、keepout、重疊、間距、格點）。

### `scripts/_routing/`（混合繞線引擎與後處理）
- `common.py`：繞線共用 KiCad AST、DRU/PRO 規則與幾何輔助。
- `astar.py`：資料驅動 3-tuple A* 繞線器（EP fanout、層感知電源線寬與並聯過孔、SI-003 縫合孔、SI-002 等長）。
- `bga_fanout.py`：原生 BGA dog-bone / 內環逃逸 / 6L+ via-in-pad 引擎。
- `fine_pitch.py`：細間距連接器喇叭口 / 內縮 GND fanout 與有序差對束繞線。
- `corridor.py`：確定性 Corridor 匯流排、宣告式走線與 DIY 跳線支援。
- `ddr_tuning.py`：實驗性單顆 DDR3 byte-lane `length_groups` 等長蛇形調諧（`>= 3W` 淨空）。
- `auto_island.py`：自動內層電源分割島生成器（Voronoi + flood-fill + `VAL-POUR-002`）。
- `specctra.py`：純 Python Specctra `.dsn` / `.ses` 解析、序列化與 PCB 橋接。
- `polish.py`：共線 T-junction 切分與 45° 轉角倒角後處理。

### `scripts/_pipeline/`（管線診斷、PI、BOM/CPL、快取與輸出包）
- `bom_audit.py`：離線 `BOM-001` 與選配線上 `BOM-002`（24h TTL 快取）LCSC 料號稽核。
- `cpl_orientation.py`：JLCPCB 旋轉表 SSOT 解析、`CPL-001` 稽核與 `cpl_orientation_check.svg` 生成。
- `cache.py`：確定性 SHA-256 布局快取、增量重繞目標篩選與階段快照斷點續跑。
- `route_only.py`：既有已布局 `.kicad_pcb` 獨立繞線入口（`--route-only`），不覆寫原檔。
- `connectivity.py`：純 Python 實體銅箔連通等價檢查器。
- `diagnostics.py`：結構化 ERC/DRC 解析、4 Iron Laws 評估與 AI 修復建議。
- `power_integrity.py`：電源走線頸縮、葉端微負載支路啟發式（`branch_load_heuristic`）、銅皮橋接、過孔載流與 DC 電流密度（`PI-001`）。
- `fab_pack.py`：JLCPCB（ZIP/BOM/CPL/SVG）與 DIY 水洗製程輸出包生成器。
- `review_bundle.py`：設計審查總包 `reports/review_bundle.json` 建構器。

### `scripts/_eco/`（雙向 ECO）
- `common.py`：ECO 共用 AST 快照、備份與幾何工具。
- `forward.py`：Forward ECO（`design.json` 增量同步至 KiCad 專案）。
- `reverse.py`：Reverse ECO（`.kicad_pcb` 變更非破壞性回寫 `design.json`）。

### `resources/`、`demo/`、`tests/`
- `resources/contract.schema.json`：Contract v2 JSON Schema（含實驗性 `length_groups`）。
- `resources/jlcpcb_rot_table.json`：JLCPCB CPL 封裝旋轉補償規則單一事實來源（SSOT）。
- `resources/*.kicad_dru`：製程規則檔（`diy_water_wash`、`high_speed_4layer`、`high_voltage_creepage`、`power_motor_emc`、`rf_50ohm`）。
- `resources/blocks/*.json`：可重用子電路積木（`buck_1v0_tlv62569`、`buck_1v8_tlv62569`、`buck_3v3_2a`、`can_rs485_transceiver`、`diy_5v_check_header`、`esp32_min_sys`、`i2c_pullups`、`ldo_1v8_1v0`、`ldo_3v3_ams1117`、`usb_c_5v_cc`、`usb_c_power_esd`）。
- `demo/`：`demo1_diy_pwm_driver`、`demo2_stm32_data_logger`、`demo3_artix7_fpga_carrier`、`demo4_fpga_ddr3l_carrier`、`demo5_fpga_sfp_frontier`、`demo6_spartan7_ddr3l_devboard`、`scenario_b_sample` 與 `run_acceptance.py` / `compare_acceptance.py` / `run_comparison.py`。
- `tests/`：單元與整合測試（含 `fixtures/`、`test_e2e_tier1..4_5` 及各功能／版本回歸測試）。

## 4. 硬性工程不變量（Invariants）

1. **零第三方執行期依賴**：`scripts/` 全數僅使用 Python 3.10+ 標準函式庫（stdlib only），勿引入 `numpy`、`scipy`、`pcbnew` 等硬依賴。
2. **單一函式 AST 長度上限（`<= 120` 行）**：新增或重構函式須維持 `end_lineno - lineno + 1 <= 120`（如 `_scaffold/netclasses.py`、`_routing/auto_island.py`、`_routing/bga_fanout.py`、`_routing/fine_pitch.py`、`_routing/ddr_tuning.py`、`_pipeline/power_integrity.py`、`_pipeline/bom_audit.py`、`_pipeline/cpl_orientation.py`、`cache.py`、`review_bundle.py`、`validate_gerbers.py` 皆嚴格達標；舊模組尚未全數拆分，修改時勿讓函式繼續膨脹）。
3. **單一事實來源（SSOT）**：
   - NetClasses：`scripts/_scaffold/netclasses.py`（變更時須同步更新 `resources/contract.schema.json`、`resources/*.kicad_dru` 與 `tests/test_netclasses_v070.py` 驗證）。
   - Contract 規格：`resources/contract.schema.json` + `scripts/_scaffold/contract.py`。
   - 疊構阻抗與設計規則：`scripts/calc_impedance.py` + `resources/*.kicad_dru`。
   - JLCPCB CPL 旋轉偏移表：`resources/jlcpcb_rot_table.json`。
   - S-expression 與 KiCad CLI 偵測：`scripts/_sexp.py`、`scripts/_kicad_env.py`。
4. **文件邊界**：`SKILL.md` 僅放畫板操作規範；`AGENTS.md` 僅放開發者架構導覽。不要在 `AGENTS.md` 寫死程式碼行號或特定機器環境狀態。

## 5. 驗證與測試指令

```bash
# 語法編譯檢查
python3 -m compileall -q scripts tests

# AST 單一函式長度檢查（針對新/重構模組嚴守 <= 120 行）
python3 -c 'import ast, pathlib; [print(p, n.name, n.end_lineno-n.lineno+1) for p in sorted(pathlib.Path("scripts").rglob("*.py")) for n in ast.walk(ast.parse(p.read_text())) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.end_lineno-n.lineno+1 > 120]'

# 單模組快速測試（範例）
python3 -m pytest tests/test_netclasses_v070.py tests/test_auto_island.py tests/test_bga_fanout.py tests/test_power_integrity.py tests/test_validate_gerbers.py

# 全套測試（需要完整環境；部分 E2E 會呼叫 kicad-cli）
python3 -m pytest
```
