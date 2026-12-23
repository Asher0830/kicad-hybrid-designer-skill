#!/usr/bin/env python3
"""AMD/Xilinx *pkg.txt -> multi-unit KiCad 8/9/10 .kicad_sym symbol importer (stdlib only)."""

from __future__ import annotations

import argparse
import csv
import fnmatch
import json
import math
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

if __package__ == "scripts":
    from ._sexp import QuotedStr, dump_sexp
else:
    from _sexp import QuotedStr, dump_sexp

_BALL_RE = re.compile(r"^([A-Za-z]{0,2})(\d+)$")
_DIFF_PAIR_RE = re.compile(r"^IO_L(\d+)([PN])(?:_|$)", re.IGNORECASE)
_VCCO_BANK_RE = re.compile(r"^VCCO_(\d+)$", re.IGNORECASE)
_NUM_TOKEN_RE = re.compile(r"(\d+)")

_MGT_POWER_PREFIXES = ("MGTAVCC", "MGTAVTT", "MGTVCCAUX")
_CORE_POWER_PREFIXES = (
    "VCCINT",
    "VCCAUX",
    "VCCBRAM",
    "VCCADC",
    "VCCBATT",
    "VBATT",
    "VCC",
)
_OUTPUT_PREFIXES = (
    "TDO",
    "MGTHTXP",
    "MGTHTXN",
    "MGTTXP",
    "MGTTXN",
    "MGTPTXP",
    "MGTPTXN",
    "MGTYTXP",
    "MGTYTXN",
)
_INPUT_PREFIXES = (
    "MGTHRXP",
    "MGTHRXN",
    "MGTRXP",
    "MGTRXN",
    "MGTPRXP",
    "MGTPRXN",
    "MGTYRXP",
    "MGTYRXN",
    "MGTREFCLK",
    "MGTRREF",
    "MGTAVTTRCAL",
    "TCK",
    "TDI",
    "TMS",
    "PROGRAM_B",
    "CFGBVS",
    "PUDC_B",
    "EMCCLK",
    "M0",
    "M1",
    "M2",
    "VP",
    "VN",
    "VREFP",
    "VREFN",
    "DXP",
    "DXN",
)


def _rf(val: float) -> float:
    rounded = round(float(val), 6)
    return 0.0 if rounded == 0.0 else rounded


def _read_pkg_text(path: Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1", errors="replace")


def _split_pkg_row(line: str, delimiter: str | None) -> list[str]:
    if delimiter == ",":
        return [c.strip() for c in next(csv.reader([line]))]
    if delimiter == "\t":
        return [c.strip() for c in line.split("\t")]
    return line.split()


def _detect_delimiter_and_header(lines: list[str]) -> tuple[int, str | None, dict[str, int]]:
    for idx, line in enumerate(lines):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        delim: str | None = "," if ("," in s and "Pin" in s) else ("\t" if "\t" in s else None)
        cols = _split_pkg_row(s, delim)
        lowered = [c.lower().replace(" ", "_") for c in cols]
        if "pin" in lowered and ("pin_name" in lowered or "name" in lowered or (len(cols) >= 2 and cols[0] == "Pin")):
            col_map: dict[str, int] = {}
            if delim is None and "Pin Name" in s:
                # Whitespace-separated multi-word headers: map standard Xilinx columns canonically
                col_map = {
                    "pin": 0,
                    "pin_name": 1,
                    "mem_byte_group": 2,
                    "bank": 3,
                    "vccaux_group": 4,
                    "slr": 5,
                    "io_type": 6,
                    "no_connect": 7,
                }
            else:
                for c_idx, key in enumerate(lowered):
                    col_map[key] = c_idx
            return idx, delim, col_map
    raise ValueError("Could not locate 'Pin' / 'Pin Name' header row in package file")


def parse_xilinx_pkg_txt(path: Path) -> dict[str, Any]:
    """Parse an AMD/Xilinx *pkg.txt (whitespace, TSV, or CSV) pinout file."""
    text = _read_pkg_text(path)
    lines = text.splitlines()
    device_package = ""
    expected_total: int | None = None

    for line in lines:
        s = line.strip()
        m_dev = re.match(r"^Device/Package\s+(\S+)", s, re.IGNORECASE)
        if m_dev and not device_package:
            device_package = m_dev.group(1).strip()
        m_tot = re.search(r"Total Number of Pins Generated[,\s]+(\d+)", s, re.IGNORECASE)
        if m_tot:
            expected_total = int(m_tot.group(1))

    if not device_package:
        device_package = re.sub(r"pkg$", "", path.stem, flags=re.IGNORECASE) or path.stem

    hdr_idx, delim, col_map = _detect_delimiter_and_header(lines)
    i_pin = col_map.get("pin", 0)
    i_name = col_map.get("pin_name", col_map.get("name", 1))
    i_mbg = col_map.get("memory_byte_group", col_map.get("mem_byte_group", 2))
    i_bank = col_map.get("bank", 3)
    i_vaux = col_map.get("vccaux_group", 4)
    i_slr = col_map.get("super_logic_region", col_map.get("slr", 5))
    i_io = col_map.get("i/o_type", col_map.get("io_type", 6))
    i_nc = col_map.get("no-connect", col_map.get("no_connect", 7))

    def _cell(cols: list[str], idx: int) -> str:
        return cols[idx].strip() if 0 <= idx < len(cols) and cols[idx].strip() else "NA"

    pins: list[dict[str, str]] = []
    for line in lines[hdr_idx + 1 :]:
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("-"):
            continue
        if s.lower().startswith("total number of pins"):
            break
        cols = _split_pkg_row(s, delim)
        if len(cols) <= max(i_pin, i_name):
            continue
        ball = cols[i_pin].strip()
        if not _BALL_RE.match(ball):
            continue
        pins.append(
            {
                "pin": ball,
                "pin_name": cols[i_name].strip(),
                "mem_byte_group": _cell(cols, i_mbg),
                "bank": _cell(cols, i_bank),
                "vccaux_group": _cell(cols, i_vaux),
                "slr": _cell(cols, i_slr),
                "io_type": _cell(cols, i_io),
                "no_connect": _cell(cols, i_nc),
            }
        )

    if not pins:
        raise ValueError(f"No valid pin rows parsed from '{path}'")

    return {
        "device_package": device_package,
        "expected_total": expected_total,
        "pins": pins,
    }


def classify_pin_electrical_type(
    pin_name: str,
    io_type: str = "NA",
    no_connect: str = "NA",
) -> str:
    """Map an AMD/Xilinx FPGA pin name to a real KiCad electrical pin type (never passive)."""
    up = pin_name.strip().upper()
    nc_flag = no_connect.strip().upper()

    if up == "NC" or up.startswith("NC_") or (up == "NC" and nc_flag not in ("", "NA", "-")):
        return "no_connect"

    if up == "GND" or up.startswith("GNDADC"):
        return "power_in"

    if not up.startswith("MGTAVTTRCAL"):
        if up.startswith(_MGT_POWER_PREFIXES) or up.startswith("VCCO_") or up.startswith(_CORE_POWER_PREFIXES):
            return "power_in"

    for pfx in _OUTPUT_PREFIXES:
        if up == pfx or up.startswith(pfx + "_") or up.startswith(pfx):
            return "output"

    for pfx in _INPUT_PREFIXES:
        if up == pfx or up.startswith(pfx + "_") or up.startswith(pfx):
            return "input"

    # IO_*, DONE*, INIT_B*, CCLK*, CS_B*, and any other user/config bidirectional signals
    return "bidirectional"


def _ball_sort_key(pin: dict[str, str]) -> tuple[int, str, int]:
    m = _BALL_RE.match(pin["pin"].upper())
    if not m:
        return (99, pin["pin"], 0)
    row, col = m.group(1), int(m.group(2))
    return (len(row), row, col)


def _natural_name_sort_key(pin: dict[str, str]) -> tuple[Any, ...]:
    name = pin["pin_name"].upper()
    m_diff = _DIFF_PAIR_RE.match(name)
    if m_diff:
        return (0, int(m_diff.group(1)), 0 if m_diff.group(2) == "P" else 1, name, _ball_sort_key(pin))
    parts = [int(tok) if tok.isdigit() else tok for tok in _NUM_TOKEN_RE.split(name) if tok]
    return (1, tuple(str(p).zfill(6) if isinstance(p, int) else p for p in parts), _ball_sort_key(pin))


def _is_mgt_signal(pin: dict[str, str]) -> bool:
    up = pin["pin_name"].strip().upper()
    io_up = pin.get("io_type", "NA").strip().upper()
    bank_s = pin.get("bank", "NA").strip()
    if up.startswith(_MGT_POWER_PREFIXES):
        return False
    if io_up in {"GTX", "GTH", "GTP", "GTY"}:
        return True
    if bank_s.isdigit() and int(bank_s) >= 100:
        return True
    return up.startswith(("MGTH", "MGTR", "MGTP", "MGTY", "MGTAVTTRCAL"))


def _split_balanced(pins: list[dict[str, str]]) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    mid = (len(pins) + 1) // 2
    return pins[:mid], pins[mid:]


def group_fpga_pins(
    pins: list[dict[str, str]],
    *,
    max_gnd_per_unit: int = 40,
) -> list[dict[str, Any]]:
    """Group parsed FPGA pins into multi-unit schematic sections (I/O banks, MGT, Config, Power, GND)."""
    if max_gnd_per_unit < 1:
        raise ValueError("max_gnd_per_unit must be >= 1")

    io_banks: dict[int, list[dict[str, str]]] = {}
    mgt_banks: dict[int, list[dict[str, str]]] = {}
    config_pins: list[dict[str, str]] = []
    nc_pins: list[dict[str, str]] = []
    pwr_core: list[dict[str, str]] = []
    pwr_vcco: list[dict[str, str]] = []
    pwr_mgt: list[dict[str, str]] = []
    gnd_pins: list[dict[str, str]] = []

    for rec in pins:
        up = rec["pin_name"].strip().upper()
        bank_s = rec.get("bank", "NA").strip()
        io_up = rec.get("io_type", "NA").strip().upper()
        etype = classify_pin_electrical_type(rec["pin_name"], rec.get("io_type", "NA"), rec.get("no_connect", "NA"))
        enriched = {**rec, "elec_type": etype}

        if etype == "no_connect":
            nc_pins.append(enriched)
        elif up == "GND" or up.startswith("GNDADC"):
            gnd_pins.append(enriched)
        elif etype == "power_in":
            if up.startswith(_MGT_POWER_PREFIXES):
                pwr_mgt.append(enriched)
            elif _VCCO_BANK_RE.match(up) and up != "VCCO_0":
                pwr_vcco.append(enriched)
            else:
                pwr_core.append(enriched)
        elif _is_mgt_signal(enriched):
            bnum = int(bank_s) if bank_s.isdigit() else 999
            mgt_banks.setdefault(bnum, []).append(enriched)
        elif bank_s.isdigit() and int(bank_s) > 0 and io_up != "CONFIG":
            io_banks.setdefault(int(bank_s), []).append(enriched)
        else:
            config_pins.append(enriched)

    units: list[dict[str, Any]] = []

    def _add_unit(title: str, kind: str, left: list[dict[str, str]], right: list[dict[str, str]]) -> None:
        if not left and not right:
            return
        units.append(
            {
                "unit": len(units) + 1,
                "title": title,
                "kind": kind,
                "left_pins": left,
                "right_pins": right,
                "pins": [*left, *right],
            }
        )

    for bnum in sorted(io_banks):
        b_pins = sorted(io_banks[bnum], key=_natural_name_sort_key)
        io_types = sorted({p["io_type"] for p in b_pins if p.get("io_type", "NA") not in ("", "NA")})
        title = f"Bank {bnum} ({'/'.join(io_types)})" if io_types else f"Bank {bnum}"
        left, right = _split_balanced(b_pins)
        _add_unit(title, "io_bank", left, right)

    for bnum in sorted(mgt_banks):
        b_pins = sorted(mgt_banks[bnum], key=_natural_name_sort_key)
        left_m = [p for p in b_pins if p["elec_type"] != "output"]
        right_m = [p for p in b_pins if p["elec_type"] == "output"]
        if not left_m or not right_m:
            left_m, right_m = _split_balanced(b_pins)
        title = f"MGT Bank {bnum}" if bnum != 999 else "MGT Bank"
        _add_unit(title, "mgt_bank", left_m, right_m)

    if config_pins:
        c_sorted = sorted(config_pins, key=_natural_name_sort_key)
        left_c = [p for p in c_sorted if p["elec_type"] == "input"]
        right_c = [p for p in c_sorted if p["elec_type"] != "input"]
        if not left_c or not right_c:
            left_c, right_c = _split_balanced(c_sorted)
        _add_unit("Config / JTAG / Dedicated", "config", left_c, right_c)

    if nc_pins:
        left_nc, right_nc = _split_balanced(sorted(nc_pins, key=_ball_sort_key))
        _add_unit("NC", "nc", left_nc, right_nc)

    if pwr_core:
        left_pc, right_pc = _split_balanced(sorted(pwr_core, key=lambda p: (p["pin_name"], _ball_sort_key(p))))
        _add_unit("Power: Core & Aux", "power", left_pc, right_pc)

    if pwr_vcco:
        vcco_sorted = sorted(
            pwr_vcco,
            key=lambda p: (
                int(_VCCO_BANK_RE.match(p["pin_name"]).group(1)) if _VCCO_BANK_RE.match(p["pin_name"]) else 999,
                _ball_sort_key(p),
            ),
        )
        left_pv, right_pv = _split_balanced(vcco_sorted)
        _add_unit("Power: Bank VCCO", "power", left_pv, right_pv)

    if pwr_mgt:
        left_pm, right_pm = _split_balanced(sorted(pwr_mgt, key=lambda p: (p["pin_name"], _ball_sort_key(p))))
        _add_unit("Power: MGT", "power", left_pm, right_pm)

    if gnd_pins:
        gnd_sorted = sorted(gnd_pins, key=_ball_sort_key)
        chunks = [gnd_sorted[i : i + max_gnd_per_unit] for i in range(0, len(gnd_sorted), max_gnd_per_unit)]
        total_chunks = len(chunks)
        for idx_c, chunk in enumerate(chunks, start=1):
            title = "GND" if total_chunks == 1 else f"GND ({idx_c}/{total_chunks})"
            left_g, right_g = _split_balanced(chunk)
            _add_unit(title, "gnd", left_g, right_g)

    return units


def _build_unit_subsymbols(
    symbol_name: str,
    unit_spec: dict[str, Any],
) -> tuple[list[Any], list[Any]]:
    """Build `(symbol_<u_idx>_0, symbol_<u_idx>_1)` AST nodes on an exact 2.54 mm grid."""
    u_idx = int(unit_spec["unit"])
    left_pins: list[dict[str, str]] = unit_spec["left_pins"]
    right_pins: list[dict[str, str]] = unit_spec["right_pins"]
    rows = max(len(left_pins), len(right_pins), 1)

    max_chars = max([len(p["pin_name"]) for p in (*left_pins, *right_pins)] or [4])
    title_chars = len(str(unit_spec["title"]))
    need_hw = max(10.16, max_chars * 1.27 + 3.81, title_chars * 0.75 + 2.54)
    body_hw = _rf(math.ceil(need_hw / 2.54) * 2.54)
    pin_len = 5.08
    x_tip = _rf(body_hw + pin_len)

    top_y = _rf((rows // 2) * 2.54) if rows > 1 else 0.0
    bottom_y = _rf(top_y - (rows - 1) * 2.54)
    rect_top = _rf(top_y + 2.54)
    rect_bottom = _rf(bottom_y - 2.54)

    gfx_node: list[Any] = [
        "symbol",
        QuotedStr(f"{symbol_name}_{u_idx}_0"),
        [
            "rectangle",
            ["start", -body_hw, rect_top],
            ["end", body_hw, rect_bottom],
            ["stroke", ["width", 0.254], ["type", "default"]],
            ["fill", ["type", "background"]],
        ],
        [
            "text",
            QuotedStr(str(unit_spec["title"])),
            ["at", 0, _rf(rect_top - 1.27), 0],
            ["effects", ["font", ["size", 1.27, 1.27]]],
        ],
    ]

    pins_node: list[Any] = ["symbol", QuotedStr(f"{symbol_name}_{u_idx}_1")]
    for idx, p in enumerate(left_pins):
        py = _rf(top_y - idx * 2.54)
        pins_node.append(
            [
                "pin",
                p["elec_type"],
                "line",
                ["at", -x_tip, py, 0],
                ["length", pin_len],
                ["name", QuotedStr(p["pin_name"]), ["effects", ["font", ["size", 1.27, 1.27]]]],
                ["number", QuotedStr(p["pin"]), ["effects", ["font", ["size", 1.27, 1.27]]]],
            ]
        )
    for idx, p in enumerate(right_pins):
        py = _rf(top_y - idx * 2.54)
        pins_node.append(
            [
                "pin",
                p["elec_type"],
                "line",
                ["at", x_tip, py, 180],
                ["length", pin_len],
                ["name", QuotedStr(p["pin_name"]), ["effects", ["font", ["size", 1.27, 1.27]]]],
                ["number", QuotedStr(p["pin"]), ["effects", ["font", ["size", 1.27, 1.27]]]],
            ]
        )

    return gfx_node, pins_node


def build_fpga_kicad_sym(
    symbol_name: str,
    units: list[dict[str, Any]],
    *,
    footprint: str = "",
    datasheet: str = "",
    description: str = "",
) -> list:
    """Build a KiCad 8/9/10 multi-unit `(kicad_symbol_lib ...)` AST."""
    desc_text = description or f"Multi-unit AMD/Xilinx FPGA symbol ({symbol_name})"
    sym_node: list[Any] = [
        "symbol",
        QuotedStr(symbol_name),
        ["pin_names", ["offset", 1.016]],
        ["exclude_from_sim", "no"],
        ["in_bom", "yes"],
        ["on_board", "yes"],
        [
            "property",
            QuotedStr("Reference"),
            QuotedStr("U"),
            ["at", 0, 2.54, 0],
            ["effects", ["font", ["size", 1.27, 1.27]]],
        ],
        [
            "property",
            QuotedStr("Value"),
            QuotedStr(symbol_name),
            ["at", 0, -2.54, 0],
            ["effects", ["font", ["size", 1.27, 1.27]]],
        ],
        [
            "property",
            QuotedStr("Footprint"),
            QuotedStr(footprint),
            ["at", 0, 0, 0],
            ["effects", ["font", ["size", 1.27, 1.27]], ["hide", "yes"]],
        ],
        [
            "property",
            QuotedStr("Datasheet"),
            QuotedStr(datasheet),
            ["at", 0, 0, 0],
            ["effects", ["font", ["size", 1.27, 1.27]], ["hide", "yes"]],
        ],
        [
            "property",
            QuotedStr("Description"),
            QuotedStr(desc_text),
            ["at", 0, 0, 0],
            ["effects", ["font", ["size", 1.27, 1.27]], ["hide", "yes"]],
        ],
        [
            "property",
            QuotedStr("ki_keywords"),
            QuotedStr("FPGA Xilinx AMD"),
            ["at", 0, 0, 0],
            ["effects", ["font", ["size", 1.27, 1.27]], ["hide", "yes"]],
        ],
    ]

    for unit_spec in units:
        gfx_node, pins_node = _build_unit_subsymbols(symbol_name, unit_spec)
        sym_node.append(gfx_node)
        sym_node.append(pins_node)

    return [
        "kicad_symbol_lib",
        ["version", 20231120],
        ["generator", QuotedStr("import_pkg_pinout")],
        ["generator_version", QuotedStr("0.4.1")],
        sym_node,
    ]


def _write_utf8_no_bom(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def import_pkg_to_kicad_sym(
    pkg_path: Path,
    out_sym_path: Path,
    *,
    symbol_name: str | None = None,
    footprint: str = "",
    datasheet: str = "",
    max_gnd_per_unit: int = 40,
) -> dict[str, Any]:
    """Parse `*pkg.txt`, group into multi-unit sections, and write a `.kicad_sym` file."""
    parsed = parse_xilinx_pkg_txt(pkg_path)
    sym_name = (symbol_name or parsed["device_package"]).strip()
    units = group_fpga_pins(parsed["pins"], max_gnd_per_unit=max_gnd_per_unit)
    ast = build_fpga_kicad_sym(
        sym_name,
        units,
        footprint=footprint,
        datasheet=datasheet,
        description=f"AMD/Xilinx {parsed['device_package']} ({len(parsed['pins'])} pins, {len(units)} units)",
    )
    _write_utf8_no_bom(out_sym_path, dump_sexp(ast) + "\n")

    elec_counts: dict[str, int] = {}
    for u in units:
        for p in u["pins"]:
            et = p["elec_type"]
            elec_counts[et] = elec_counts.get(et, 0) + 1

    return {
        "pkg_path": str(pkg_path),
        "out_path": str(out_sym_path),
        "device_package": parsed["device_package"],
        "symbol_name": sym_name,
        "pin_count": len(parsed["pins"]),
        "expected_total": parsed["expected_total"],
        "unit_count": len(units),
        "units": [{"unit": u["unit"], "title": u["title"], "kind": u["kind"], "pin_count": len(u["pins"])} for u in units],
        "electrical_type_counts": elec_counts,
    }


def _load_io_map_csv(path: Path) -> dict[str, str]:
    """Load optional ball->net CSV override map (empty/NC forces no-connect)."""
    text = _read_pkg_text(path)
    out: dict[str, str] = {}
    reader = csv.reader(text.splitlines())
    first_data = True
    for raw_row in reader:
        row = [c.strip() for c in raw_row]
        if not row or not row[0] or row[0].startswith("#"):
            continue
        ball_raw = row[0]
        net_raw = row[1] if len(row) >= 2 else ""
        if first_data and ball_raw.lower() in {"ball", "pin", "pad"} and net_raw.lower() in {
            "net",
            "net_name",
            "signal",
            "name",
            "",
        }:
            first_data = False
            continue
        first_data = False
        out[ball_raw.upper()] = net_raw
    return out


def _load_power_map_json(path: Path) -> dict[str, str]:
    """Load optional JSON power-rail override map (exact, canonical group, or wildcard)."""
    raw = json.loads(_read_pkg_text(path))
    if not isinstance(raw, dict):
        raise ValueError(f"Power map JSON '{path}' must be an object mapping group/pin names to net names")
    out: dict[str, str] = {}
    for key, val in raw.items():
        k = str(key).strip().upper()
        v = str(val).strip() if val is not None else ""
        if k and v:
            out[k] = v
    return out


def _canonical_power_group(pin_name: str) -> str:
    up = pin_name.strip().upper()
    if up == "GND" or up.startswith("GNDADC"):
        return "GND"
    m_vcco = _VCCO_BANK_RE.match(up)
    if m_vcco:
        return f"VCCO_{m_vcco.group(1)}"
    for pfx in _MGT_POWER_PREFIXES:
        if up.startswith(pfx):
            return pfx
    for pfx in ("VCCINT", "VCCBRAM", "VCCAUX", "VCCADC", "VCCBATT", "VBATT"):
        if up.startswith(pfx):
            return pfx
    return up


def _resolve_default_power_rail(pin_name: str, power_map: dict[str, str] | None = None) -> str:
    """Resolve default power rail net name for a power_in pin, applying optional overrides."""
    up = pin_name.strip().upper()
    canon = _canonical_power_group(up)
    if power_map:
        if up in power_map:
            return power_map[up]
        if canon in power_map:
            return power_map[canon]
        for pat, rail in power_map.items():
            if any(ch in pat for ch in ("*", "?", "[")):
                if fnmatch.fnmatchcase(up, pat) or fnmatch.fnmatchcase(canon, pat):
                    return rail
    return canon


def _extract_diff_pair_hints(pins: list[dict[str, str]]) -> list[dict[str, str]]:
    """Pair differential I/O pins by (bank, pair index) using AMD/Xilinx IO_L<n>[PN] naming."""
    pairs: dict[tuple[str, int], dict[str, tuple[str, str]]] = {}
    for rec in pins:
        name = rec["pin_name"].strip()
        m = _DIFF_PAIR_RE.match(name.upper())
        if not m:
            continue
        pidx = int(m.group(1))
        pol = m.group(2).upper()
        bank = str(rec.get("bank", "NA")).strip()
        pairs.setdefault((bank, pidx), {})[pol] = (rec["pin"], name)

    hints: list[dict[str, str]] = []
    for (bank, pidx), sides in sorted(
        pairs.items(),
        key=lambda item: (0 if item[0][0].isdigit() else 1, int(item[0][0]) if item[0][0].isdigit() else 9999, item[0][1]),
    ):
        if "P" in sides and "N" in sides:
            hints.append(
                {
                    "bank": bank,
                    "pair": f"IO_L{pidx}",
                    "p_ball": sides["P"][0],
                    "p_name": sides["P"][1],
                    "n_ball": sides["N"][0],
                    "n_name": sides["N"][1],
                }
            )
    return hints


def build_contract_component_stub(
    parsed: dict[str, Any],
    *,
    ref: str = "U1",
    value: str | None = None,
    lib_id: str | None = None,
    footprint: str = "",
    io_map: dict[str, str] | None = None,
    power_map: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Build a Contract v2 component stub JSON object from parsed *pkg.txt data."""
    dev_pkg = str(parsed["device_package"]).strip()
    eff_value = (value or dev_pkg).strip()
    eff_lib_id = (lib_id or f"FPGA:{dev_pkg}").strip()
    io_norm = {k.strip().upper(): v.strip() for k, v in (io_map or {}).items()}
    pwr_norm = {k.strip().upper(): v.strip() for k, v in (power_map or {}).items() if v and str(v).strip()}

    pins_out: dict[str, str] = {}
    nc_out: list[str] = []
    power_groups: dict[str, list[str]] = {}
    sorted_pins = sorted(parsed["pins"], key=_ball_sort_key)

    for rec in sorted_pins:
        ball = rec["pin"].strip()
        ball_up = ball.upper()
        etype = classify_pin_electrical_type(
            rec["pin_name"], rec.get("io_type", "NA"), rec.get("no_connect", "NA")
        )
        if ball_up in io_norm:
            net_override = io_norm[ball_up]
            if not net_override or net_override.upper() == "NC":
                nc_out.append(ball)
            else:
                pins_out[ball] = net_override
        elif etype == "power_in":
            rail = _resolve_default_power_rail(rec["pin_name"], pwr_norm)
            pins_out[ball] = rail
            power_groups.setdefault(rail, []).append(ball)
        else:
            nc_out.append(ball)

    return {
        "ref": ref.strip() or "U1",
        "value": eff_value,
        "lib_id": eff_lib_id,
        "footprint": footprint,
        "x_mm": 0.0,
        "y_mm": 0.0,
        "rot_deg": 0.0,
        "layer": "F.Cu",
        "locked": True,
        "pins": pins_out,
        "nc": nc_out,
        "power_groups": {k: power_groups[k] for k in sorted(power_groups)},
        "diff_pair_hints": _extract_diff_pair_hints(sorted_pins),
    }


def emit_pkg_contract_stub(
    pkg_path: Path,
    out_stub_path: Path,
    *,
    ref: str = "U1",
    value: str | None = None,
    lib_id: str | None = None,
    symbol_name: str | None = None,
    footprint: str = "",
    io_map_path: Path | None = None,
    power_map_path: Path | None = None,
) -> dict[str, Any]:
    """Parse `*pkg.txt` and write a Contract v2 component stub JSON file."""
    parsed = parse_xilinx_pkg_txt(pkg_path)
    sym_name = (symbol_name or parsed["device_package"]).strip()
    io_map = _load_io_map_csv(io_map_path) if io_map_path is not None else None
    power_map = _load_power_map_json(power_map_path) if power_map_path is not None else None
    stub = build_contract_component_stub(
        parsed,
        ref=ref,
        value=value or sym_name,
        lib_id=lib_id or f"FPGA:{sym_name}",
        footprint=footprint,
        io_map=io_map,
        power_map=power_map,
    )
    _write_utf8_no_bom(out_stub_path, json.dumps(stub, indent=2) + "\n")
    return {
        "pkg_path": str(pkg_path),
        "stub_path": str(out_stub_path),
        "device_package": parsed["device_package"],
        "symbol_name": sym_name,
        "ref": stub["ref"],
        "pin_count": len(parsed["pins"]),
        "connected_count": len(stub["pins"]),
        "nc_count": len(stub["nc"]),
        "power_group_counts": {k: len(v) for k, v in stub["power_groups"].items()},
        "diff_pair_hint_count": len(stub["diff_pair_hints"]),
        "stub": stub,
    }


def _build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Import AMD/Xilinx *pkg.txt pinout to multi-unit .kicad_sym and/or Contract v2 stub JSON"
    )
    ap.add_argument("--pkg", type=Path, required=True, help="Path to AMD/Xilinx *pkg.txt pinout file")
    ap.add_argument("--out", type=Path, default=None, help="Output .kicad_sym library path")
    ap.add_argument(
        "--emit-contract-stub",
        type=Path,
        default=None,
        help="Output Contract v2 component stub JSON path",
    )
    ap.add_argument("--ref", type=str, default="U1", help="Component reference for --emit-contract-stub (default: U1)")
    ap.add_argument("--value", type=str, default=None, help="Component value for --emit-contract-stub")
    ap.add_argument("--lib-id", type=str, default=None, help="Component lib_id for --emit-contract-stub")
    ap.add_argument("--io-map", type=Path, default=None, help="Optional CSV (ball,net_name) overrides for stub")
    ap.add_argument("--power-map", type=Path, default=None, help="Optional JSON power-rail override map for stub")
    ap.add_argument("--symbol-name", type=str, default=None, help="Symbol name (defaults to Device/Package header)")
    ap.add_argument("--footprint", type=str, default="", help="Default Footprint property string")
    ap.add_argument("--datasheet", type=str, default="", help="Default Datasheet URL or reference")
    ap.add_argument("--max-gnd-per-unit", type=int, default=40, help="Maximum GND pins per GND unit (default: 40)")
    ap.add_argument("--json", action="store_true", help="Emit JSON summary to stdout")
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = _build_arg_parser()
    args = ap.parse_args(argv)
    if args.out is None and args.emit_contract_stub is None:
        ap.error("At least one of --out or --emit-contract-stub is required")

    sym_summary: dict[str, Any] | None = None
    stub_summary: dict[str, Any] | None = None
    if args.out is not None:
        sym_summary = import_pkg_to_kicad_sym(
            args.pkg,
            args.out,
            symbol_name=args.symbol_name,
            footprint=args.footprint,
            datasheet=args.datasheet,
            max_gnd_per_unit=args.max_gnd_per_unit,
        )
    if args.emit_contract_stub is not None:
        eff_sym_name = (
            sym_summary["symbol_name"]
            if sym_summary is not None
            else args.symbol_name
        )
        eff_lib_id = args.lib_id
        if eff_lib_id is None and args.out is not None and sym_summary is not None:
            eff_lib_id = f"{args.out.stem}:{sym_summary['symbol_name']}"
        stub_summary = emit_pkg_contract_stub(
            args.pkg,
            args.emit_contract_stub,
            ref=args.ref,
            value=args.value,
            lib_id=eff_lib_id,
            symbol_name=eff_sym_name,
            footprint=args.footprint,
            io_map_path=args.io_map,
            power_map_path=args.power_map,
        )

    if args.json:
        if sym_summary is not None and stub_summary is not None:
            payload = {**sym_summary, "contract_stub": {k: v for k, v in stub_summary.items() if k != "stub"}}
        elif sym_summary is not None:
            payload = sym_summary
        else:
            payload = {k: v for k, v in (stub_summary or {}).items() if k != "stub"}
        print(json.dumps(payload, indent=2))
    else:
        if sym_summary is not None:
            print(
                f"Generated {sym_summary['out_path']} ({sym_summary['symbol_name']}: "
                f"{sym_summary['pin_count']} pins across {sym_summary['unit_count']} units)"
            )
        if stub_summary is not None:
            print(
                f"Generated contract stub {stub_summary['stub_path']} ({stub_summary['ref']}: "
                f"{stub_summary['connected_count']} mapped, {stub_summary['nc_count']} nc, "
                f"{stub_summary['diff_pair_hint_count']} diff-pair hints)"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
