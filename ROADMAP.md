# KiCad Hybrid Designer Skill — Roadmap

> 專案：`Asher0830/kicad-hybrid-designer-skill`
> 現況：v0.7.3（2026-12-28）
> 已完成版本紀錄與基準測試數據請見 [CHANGELOG.md](./CHANGELOG.md) 與 [docs/acceptance.md](./docs/acceptance.md)。

## 未來三個目標

更準的佈線（ML）
更快的速度（優化流程或程式）
擴大適用性（加規範、加功能）

## v0.5.0 — 更準的佈線（ML）
ML 動態調參。

## v0.6.0 — 更快的速度（已完成）
完成 pre-flight 幾何與鋪銅驗證、`import_pkg_pinout.py --emit-contract-stub`、SHA-256 Placement 快取與 `--resume-from`、A\* fast-path（Demo 3 6.35×、Demo 2 3.05× 加速）與靜態障礙查詢 API。

## v0.7.0 — 擴大適用性（已完成）
完成 7A（12 類 canonical NetClass SSOT、擴充 4L/6L 疊層與客製疊層、`rf_50ohm`/`high_voltage_creepage` DRU 模板與跨版本封裝別名）、7B（原生 ≤ 256-ball BGA fan-out 與 6L+ VIP、細間距 courtyard 鬆弛與差對 river-route 束線、45° U-trombone 與無條件 `SI-003` 回流孔掃描）、7C（自動內層電源分割島 `auto_island` 與多頁階層原理圖 `--sch-multipage`）、7D（純 Python RS-274X/Excellon 六點驗證器 `validate_gerbers.py` 與 `--export-review-bundle`），旗艦 Demo 3 達成 0 條手寫 `routes`、`70.875 s`、0 短路、0 SI 錯誤/警告（DDR3 byte-lane 等長調校延至 `v0.7.1`）。
