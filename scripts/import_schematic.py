#!/usr/bin/env python3
"""Import an existing KiCad `.kicad_sch` (via `kicad-cli` S-expr netlist or `--net`) into Contract v2 `design.json`."""

from __future__ import annotations

import argparse
import copy
import json
import re
import sys
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

if __package__ == "scripts":
    from . import kicad_gate
    from ._eco.common import write_utf8_no_bom
    from ._sexp import find_all_sub, find_sub, is_gnd_name, parse_sexp
else:
    import kicad_gate
    from _eco.common import write_utf8_no_bom
    from _sexp import find_all_sub, find_sub, is_gnd_name, parse_sexp


_PWR_TOKENS = ("3V3", "3.3V", "5V", "12V", "24V", "1V8", "2V5", "VCC", "VDD", "VIN", "VBUS", "VBAT", "VM", "VSYS")
_USB_RE = re.compile(r"(?:^|_)USB.*(?:D[_]?[PN]|[+-])$|^D[+-]$", re.IGNORECASE)
_ETH_RE = re.compile(r"(?:^|_)ETH.*(?:[PN]|[+-])$", re.IGNORECASE)
_RF_RE = re.compile(r"(?:^|_)(?:RF|ANT)(?:_|$)", re.IGNORECASE)
_SPI_RE = re.compile(r"(?:^|_)(?:SPI|QSPI|MOSI|MISO|SCK|SCLK)(?:_|\d|$)", re.IGNORECASE)
_CLK_RE = re.compile(r"(?:^|_)(?:CLK|MCLK|XTAL|XIN|XOUT|OSC)(?:_|\d|$)", re.IGNORECASE)
_DIFF_RE = re.compile(r"(?:_DIFF|LVDS|MIPI|CAN[HL]|GTX_.*[PN]|MGTREFCLK.*[PN])$", re.IGNORECASE)


def _infer_netclass(net_name: str) -> str:
    if not net_name:
        return "DEFAULT"
    if is_gnd_name(net_name):
        return "POWER"
    upper = net_name.upper()
    if any(tok in upper for tok in _PWR_TOKENS):
        return "POWER"
    if _USB_RE.search(net_name):
        return "USB_DIFF"
    if _ETH_RE.search(net_name):
        return "ETH_DIFF"
    if _RF_RE.search(net_name):
        return "RF_50"
    if _SPI_RE.search(net_name):
        return "SPI"
    if _CLK_RE.search(net_name):
        return "HS_CLK"
    if _DIFF_RE.search(net_name):
        return "DIFF_PAIR"
    return "DEFAULT"


def _natural_ref_key(ref: str) -> tuple[str, int, str]:
    m = re.match(r"^([A-Za-z_#]+)(\d+)(.*)$", ref.strip())
    if m:
        return (m.group(1).upper(), int(m.group(2)), m.group(3))
    return (ref.strip().upper(), 0, "")


def _is_virtual_ref(ref: str) -> bool:
    r = ref.strip()
    return not r or r.startswith("#")


def _extract_comp_properties(comp_node: list) -> dict[str, str]:
    props: dict[str, str] = {}
    for prop in find_all_sub(comp_node, "property"):
        name_sub = find_sub(prop, "name")
        val_sub = find_sub(prop, "value")
        if name_sub and len(name_sub) >= 2 and val_sub and len(val_sub) >= 2:
            props[str(name_sub[1]).strip()] = str(val_sub[1]).strip()
    fields = find_sub(comp_node, "fields")
    if fields:
        for fld in find_all_sub(fields, "field"):
            name_sub = find_sub(fld, "name")
            if name_sub and len(name_sub) >= 2 and len(fld) >= 3:
                # Format: (field (name "LCSC") "C12345")
                val = next((str(tok).strip() for tok in fld[1:] if not isinstance(tok, list)), "")
                if val:
                    props.setdefault(str(name_sub[1]).strip(), val)
    return props


def parse_kicad_netlist(net_text: str) -> tuple[list[dict[str, Any]], dict[str, list[str]], list[str]]:
    """Parse a KiCad S-expression `.net` file into `(components, netclasses, warnings)`."""
    root = parse_sexp(net_text)
    if not isinstance(root, list) or not root or root[0] != "export":
        raise ValueError("Invalid KiCad S-expression netlist (expected top-level 'export' form)")

    comps_node = find_sub(root, "components")
    nets_node = find_sub(root, "nets")

    pins_by_ref: dict[str, dict[str, str]] = defaultdict(dict)
    netclasses_acc: dict[str, list[str]] = defaultdict(list)

    if nets_node:
        for net_entry in find_all_sub(nets_node, "net"):
            name_sub = find_sub(net_entry, "name")
            net_name = str(name_sub[1]).strip() if name_sub and len(name_sub) >= 2 else ""
            if not net_name or net_name.lower().startswith("unconnected-"):
                continue
            cls_sub = find_sub(net_entry, "class")
            explicit_cls = str(cls_sub[1]).strip().upper() if cls_sub and len(cls_sub) >= 2 else ""
            chosen_cls = (
                explicit_cls
                if explicit_cls in ("DEFAULT", "POWER", "RF_50", "DIFF_PAIR", "USB_DIFF", "ETH_DIFF", "HS_CLK", "SPI", "LOGIC")
                else _infer_netclass(net_name)
            )
            if chosen_cls != "DEFAULT" and net_name not in netclasses_acc[chosen_cls]:
                netclasses_acc[chosen_cls].append(net_name)

            for node_entry in find_all_sub(net_entry, "node"):
                ref_sub = find_sub(node_entry, "ref")
                pin_sub = find_sub(node_entry, "pin")
                if not ref_sub or len(ref_sub) < 2 or not pin_sub or len(pin_sub) < 2:
                    continue
                ref = str(ref_sub[1]).strip()
                pin = str(pin_sub[1]).strip()
                if _is_virtual_ref(ref) or not pin:
                    continue
                pins_by_ref[ref][pin] = net_name

    components: list[dict[str, Any]] = []
    warnings: list[str] = []

    if comps_node:
        for comp_entry in find_all_sub(comps_node, "comp"):
            ref_sub = find_sub(comp_entry, "ref")
            ref = str(ref_sub[1]).strip() if ref_sub and len(ref_sub) >= 2 else ""
            if _is_virtual_ref(ref):
                continue

            val_sub = find_sub(comp_entry, "value")
            value = str(val_sub[1]).strip() if val_sub and len(val_sub) >= 2 else ref

            fp_sub = find_sub(comp_entry, "footprint")
            footprint = str(fp_sub[1]).strip() if fp_sub and len(fp_sub) >= 2 else ""
            if not footprint:
                warnings.append(f"Component '{ref}' ({value}) has no footprint assigned in schematic.")

            lib_sub = find_sub(comp_entry, "libsource")
            lib_id = ""
            if lib_sub:
                l_sub = find_sub(lib_sub, "lib")
                p_sub = find_sub(lib_sub, "part")
                if l_sub and len(l_sub) >= 2 and p_sub and len(p_sub) >= 2:
                    lib_id = f"{str(l_sub[1]).strip()}:{str(p_sub[1]).strip()}"

            ds_sub = find_sub(comp_entry, "datasheet")
            datasheet = str(ds_sub[1]).strip() if ds_sub and len(ds_sub) >= 2 else ""
            if datasheet == "~":
                datasheet = ""

            props = _extract_comp_properties(comp_entry)
            lcsc = props.get("LCSC") or props.get("LCSC Part #") or props.get("LCSC_Part") or ""
            mpn = props.get("MPN") or props.get("Manufacturer_Part_Number") or ""

            tstamp_sub = find_sub(comp_entry, "tstamp")
            comp_tstamp = str(tstamp_sub[1]).strip() if tstamp_sub and len(tstamp_sub) >= 2 else ""
            sheet_sub = find_sub(comp_entry, "sheetpath")
            sheet_tstamps = ""
            if sheet_sub:
                ts_sub = find_sub(sheet_sub, "tstamps")
                if ts_sub and len(ts_sub) >= 2:
                    sheet_tstamps = str(ts_sub[1]).strip()
            sch_path = ""
            if comp_tstamp:
                prefix = sheet_tstamps.rstrip("/") if sheet_tstamps else ""
                sch_path = f"{prefix}/{comp_tstamp}" if prefix else f"/{comp_tstamp}"
            elif sheet_tstamps:
                sch_path = sheet_tstamps

            dnp_prop = find_sub(comp_entry, "property") is not None and any(
                k.lower() == "dnp" and v.lower() in ("1", "true", "yes") for k, v in props.items()
            )
            if not dnp_prop:
                dnp_prop = any(
                    isinstance(tok, list) and tok and tok[0] == "property" and len(tok) >= 2 and str(tok[1]).lower() == "dnp"
                    for tok in comp_entry[1:]
                )

            entry: dict[str, Any] = {
                "ref": ref,
                "value": value,
                "footprint": footprint or "Resistor_SMD:R_0805_2012Metric",
                "pins": dict(sorted(pins_by_ref.get(ref, {}).items())),
            }
            if lib_id:
                entry["lib_id"] = lib_id
            if sch_path:
                entry["sch_path"] = sch_path
            if lcsc:
                entry["lcsc"] = lcsc
            if mpn:
                entry["mpn"] = mpn
            if datasheet:
                entry["datasheet"] = datasheet
            if dnp_prop:
                entry["dnp"] = True
            components.append(entry)

    components.sort(key=lambda c: _natural_ref_key(c["ref"]))
    return components, dict(netclasses_acc), warnings


def export_netlist_via_kicad_cli(sch_path: Path, out_net: Path, *, kicad_cli: str | None = None) -> None:
    """Export a KiCad S-expression netlist from `.kicad_sch` via `kicad-cli`."""
    exe = kicad_cli or kicad_gate.find_kicad_cli()
    if not exe:
        raise FileNotFoundError(
            "kicad-cli not found; install KiCad 8/9/10 or pass a pre-exported --net <.net> file."
        )
    proc = kicad_gate.run_cmd(
        [
            exe,
            "sch",
            "export",
            "netlist",
            "--format",
            "kicadsexpr",
            "-o",
            str(out_net),
            str(sch_path),
        ]
    )
    if proc.returncode != 0 or not out_net.is_file():
        detail = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"kicad-cli netlist export failed (exit {proc.returncode}): {detail}")


def import_schematic_to_contract(
    sch_path: Path,
    out_spec_path: Path,
    *,
    net_path: Path | None = None,
    mode: str = "jlcpcb-2l",
    width_mm: float = 80.0,
    height_mm: float = 60.0,
    layers: int = 2,
    kicad_cli: str | None = None,
) -> dict[str, Any]:
    """Import `.kicad_sch` (or `.net`) into Contract v2 `design.json` with incremental preservation."""
    sch_resolved = sch_path.resolve()
    out_resolved = out_spec_path.resolve()

    if net_path is not None:
        net_text = net_path.resolve().read_text(encoding="utf-8-sig")
    else:
        with tempfile.TemporaryDirectory(prefix="khd_net_") as tmp:
            tmp_net = Path(tmp) / f"{sch_resolved.stem}.net"
            export_netlist_via_kicad_cli(sch_resolved, tmp_net, kicad_cli=kicad_cli)
            net_text = tmp_net.read_text(encoding="utf-8-sig")

    imported_comps, imported_netclasses, warnings = parse_kicad_netlist(net_text)

    # Incremental re-import: preserve existing layout/fab/routing/verification metadata if out_spec exists
    existing: dict[str, Any] = {}
    if out_resolved.is_file():
        try:
            loaded = json.loads(out_resolved.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, json.JSONDecodeError, ValueError):
            existing = {}

    existing_by_ref: dict[str, dict[str, Any]] = {}
    for c in existing.get("components") or []:
        if isinstance(c, dict) and c.get("ref"):
            existing_by_ref[str(c["ref"]).strip()] = c

    merged_comps: list[dict[str, Any]] = []
    preserved_fields = ("x_mm", "y_mm", "rot_deg", "layer", "locked", "nc")
    for comp in imported_comps:
        prev = existing_by_ref.get(comp["ref"])
        if prev:
            for k in preserved_fields:
                if k in prev:
                    comp[k] = copy.deepcopy(prev[k])
            for opt_k in ("lcsc", "mpn", "datasheet"):
                if opt_k not in comp and prev.get(opt_k):
                    comp[opt_k] = prev[opt_k]
        merged_comps.append(comp)

    merged_netclasses: dict[str, list[str]] = {k: list(v) for k, v in imported_netclasses.items()}
    if isinstance(existing.get("netclasses"), dict):
        for nc_name, nets_val in existing["netclasses"].items():
            if isinstance(nets_val, list):
                bucket = merged_netclasses.setdefault(nc_name, [])
                for n in nets_val:
                    if n not in bucket:
                        bucket.append(n)

    try:
        rel_sch = str(sch_resolved.relative_to(out_resolved.parent)).replace("\\", "/")
    except ValueError:
        rel_sch = str(sch_resolved)

    contract: dict[str, Any] = copy.deepcopy(existing) if existing else {}
    contract.setdefault("project", sch_resolved.stem)
    contract["source_of_truth"] = "schematic"
    contract["source_schematic"] = rel_sch
    contract.setdefault("board", {"width_mm": float(width_mm), "height_mm": float(height_mm), "layers": int(layers)})
    contract.setdefault("fab", {"mode": mode})
    contract["components"] = merged_comps
    if merged_netclasses:
        contract["netclasses"] = merged_netclasses

    write_utf8_no_bom(out_resolved, json.dumps(contract, indent=2) + "\n")

    return {
        "status": "ok",
        "sch": str(sch_resolved),
        "out_spec": str(out_resolved),
        "incremental": bool(existing),
        "components_count": len(merged_comps),
        "netclasses_count": len(merged_netclasses),
        "warnings": warnings,
    }


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Import an existing KiCad .kicad_sch (or .net netlist) into a Contract v2 design.json.",
    )
    parser.add_argument("--sch", required=True, help="Path to existing .kicad_sch file")
    parser.add_argument("--net", default=None, help="Optional pre-exported KiCad S-expression .net file (offline mode)")
    parser.add_argument("--out", required=True, help="Output design.json path (preserves layout metadata if file exists)")
    parser.add_argument("--mode", default="jlcpcb-2l", help="Default fab.mode when creating a new design.json")
    parser.add_argument("--width-mm", type=float, default=80.0, help="Default board width (mm)")
    parser.add_argument("--height-mm", type=float, default=60.0, help="Default board height (mm)")
    parser.add_argument("--layers", type=int, default=2, choices=(1, 2, 4, 6), help="Default copper layer count")
    parser.add_argument("--kicad-cli", default=None, help="Optional explicit path to kicad-cli")
    parser.add_argument("--json", action="store_true", help="Print JSON summary to stdout")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    sch_path = Path(args.sch)
    if not sch_path.is_file():
        print(f"[FAIL] Schematic file not found: {sch_path}", file=sys.stderr)
        return 1
    try:
        summary = import_schematic_to_contract(
            sch_path,
            Path(args.out),
            net_path=Path(args.net) if args.net else None,
            mode=args.mode,
            width_mm=args.width_mm,
            height_mm=args.height_mm,
            layers=args.layers,
            kicad_cli=args.kicad_cli,
        )
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"[FAIL] Schematic import failed: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        mode_tag = "incremental" if summary["incremental"] else "fresh"
        print(
            f"[PASS] Imported schematic ({mode_tag}) -> {summary['out_spec']} "
            f"(components={summary['components_count']}, netclasses={summary['netclasses_count']}, "
            f"warnings={len(summary['warnings'])})"
        )
        for w in summary["warnings"]:
            print(f"  [WARN] {w}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
