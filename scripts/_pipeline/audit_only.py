"""Read-only audits of existing KiCad boards, with optional assembly and PI data."""
from __future__ import annotations

import csv
import json
import math
import shutil
import tempfile
import time
from pathlib import Path

from .bom_audit import audit_bom
from .cpl_orientation import apply_cpl_rotations, render_cpl_orientation_svg
from .diagnostics import build_repair_suggestions, evaluate_iron_laws
from .fab_pack import _merged_bom_components
from .review_bundle import build_review_bundle

if __package__ == "scripts._pipeline":
    from .. import audit_si_emc
    from .._eco.common import extract_pcb_board_outline
    from .._kicad_env import find_kicad_cli
    from .._sexp import find_sub, parse_sexp
else:
    import audit_si_emc
    from _eco.common import extract_pcb_board_outline
    from _kicad_env import find_kicad_cli
    from _sexp import find_sub, parse_sexp


def _json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")


def _positive(value) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def _currents(path) -> dict[str, float]:
    obj = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if isinstance(obj, dict):
        obj = obj.get("rail_currents_a", obj)
    if not isinstance(obj, dict) or not obj or any(not k.strip() or not _positive(i) for k, i in obj.items()):
        raise ValueError("--rail-currents expects a JSON mapping of net names to positive finite amperes")
    return obj


def _project_fab(pro: Path) -> tuple[dict, dict]:
    fab = {"copper_oz": 1.0, "inner_copper_oz": 0.5, "rail_currents_a": {}}
    sources = {"copper_oz": "default", "inner_copper_oz": "default", "rail_currents_a": "unknown"}
    if pro.is_file():
        obj = json.loads(pro.read_text(encoding="utf-8-sig"))
        if not isinstance(obj, dict):
            raise ValueError(f"Invalid project metadata in {pro}")
        meta = obj.get("kicad_hybrid_designer")
        rails = meta.get("power_rail_widths") if isinstance(meta, dict) else None
        for net, row in (rails.items() if isinstance(rails, dict) else ()):
            if not isinstance(row, dict):
                continue
            if _positive(row.get("current_a")):
                fab["rail_currents_a"][net] = row["current_a"]
                sources["rail_currents_a"] = "kicad_pro"
            for src, dst in (("outer_oz", "copper_oz"), ("inner_oz", "inner_copper_oz"), ("temp_rise_c", "temp_rise_c")):
                if _positive(row.get(src)):
                    fab[dst] = row[src]
                    sources[dst] = "kicad_pro"
    return fab, sources


def _stackup_weights(root: list, layers: list, fab: dict, sources: dict) -> None:
    stackup = find_sub(find_sub(root, "setup") or [], "stackup") or []
    for row in stackup[1:]:
        if not isinstance(row, list) or len(row) < 2 or row[0] != "layer" or row[1] not in layers:
            continue
        thickness = find_sub(row, "thickness")
        if not thickness or len(thickness) < 2:
            continue
        try:
            mm = float(thickness[1])
        except (TypeError, ValueError):
            continue
        if _positive(mm):
            key = "copper_oz" if row[1] in ("F.Cu", "B.Cu") else "inner_copper_oz"
            weight = round(mm / 0.035, 4)
            # PI-001 accepts one value per group; be conservative on asymmetric stacks.
            fab[key] = min(fab[key], weight) if sources[key] == "pcb_stackup" else weight
            sources[key] = "pcb_stackup"


def infer_board_context(pcb_path, pro_path=None, bom_csv=None, cpl_csv=None) -> dict:
    """Infer physical stack, network names and PI parameters without loading design.json."""
    board = Path(pcb_path).resolve()
    pro = Path(pro_path).resolve() if pro_path else board.with_suffix(".kicad_pro")
    root = parse_sexp(board.read_text(encoding="utf-8-sig"))
    if not root or root[0] != "kicad_pcb":
        raise ValueError(f"Expected a KiCad PCB in {board}")
    data = audit_si_emc.extract_board_data(root)
    layers = data["copper_layers"]
    names = set(data["nets"].values())
    for key in ("segments", "arcs", "vias", "copper_zones"):
        names.update(item["net"] for item in data[key])
    for fp in data["footprints"]:
        names.update(fp["nets"])
    names.discard("")
    mapping, patterns = audit_si_emc.load_netclass_map(pro)
    pairs = audit_si_emc.extract_diff_pairs(names, mapping, patterns)
    power = sorted(n for n in names if audit_si_emc._is_power_or_gnd_net(n, mapping, patterns))
    fab, sources = _project_fab(pro)
    _stackup_weights(root, layers, fab, sources)
    sources.update({"layers": "kicad_pcb" if layers else "unknown",
                    "netclasses": "kicad_pro" if mapping or patterns else "net_names",
                    "bom": "csv" if bom_csv else "pcb_properties",
                    "cpl": "csv" if cpl_csv else "pcb_footprints"})
    outline = extract_pcb_board_outline(root)
    outline.update({"layers": len(layers), "thickness_mm": data["board_thickness_mm"]})
    return {"pcb": str(board), "pro": str(pro) if pro.is_file() else None,
            "project": board.stem, "project_stem": board.stem,
            "board": outline, "layers": len(layers), "copper_layers": layers,
            "copper_oz": fab["copper_oz"], "inner_copper_oz": fab["inner_copper_oz"],
            "fab": fab, "diff_pairs": pairs, "power_nets": power, "sources": sources,
            "net_names": sorted(names), "pour_count": len(data["copper_zones"])}


def _csv_rows(path: Path, identifiers: set[str]) -> list[dict]:
    with path.open("r", encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if not identifiers.intersection(reader.fieldnames or ()):
            raise ValueError(f"{path} requires one of {sorted(identifiers)}")
        rows = list(reader)
    if not rows or any(not any(str(row.get(k) or "").strip() for k in identifiers) for row in rows):
        raise ValueError(f"Missing rows or references in {path}")
    return rows


def _bom(context, merged, csv_path, reports, check_online, cache_path):
    components = list(merged.values())
    if csv_path:
        # Supplied assembly data takes precedence over PCB properties.
        specified = {ref.strip() for row in _csv_rows(csv_path, {"Designator", "Refs"})
                     for ref in (row.get("Designator") or row.get("Refs") or "").split(",")}
        components = [dict(row, lcsc="") for ref, row in merged.items() if ref in specified]
    elif not any(c.get("lcsc") for c in components):
        context["sources"]["bom"] = "unavailable"
        return {"skipped_reason": "No BOM CSV or LCSC properties in PCB"}
    audit = audit_bom({"components": components}, csv_path, check_online=check_online, cache_path=cache_path)
    _json(reports / "bom_audit.json", audit)
    return audit


def _assembly_rows(csv_path, merged):
    if not csv_path:
        return [{"ref": ref, "raw_rot_deg": c["rot_deg"]} for ref, c in merged.items() if not c["dnp"]]
    rows = []
    for raw in _csv_rows(csv_path, {"Designator", "Ref"}):
        ref = str(raw.get("Designator") or raw.get("Ref")).strip()
        is_pos = "Rot" in raw
        try:
            angle = float(raw.get("Rot" if is_pos else "Rotation"))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Missing or invalid CPL rotation for {ref}") from exc
        if not math.isfinite(angle):
            raise ValueError(f"Nonfinite CPL rotation for {ref}")
        info = merged.get(ref, {})
        row = {"ref": ref, "footprint": info.get("footprint") or raw.get("Package") or raw.get("Footprint"),
               "raw_rot_deg": angle if is_pos else info.get("rot_deg", 0.0)}
        if not is_pos:
            row["supplied_rotation"] = angle % 360
        rows.append(row)
    return rows


def _cpl(context, merged, csv_path, reports, strict):
    rows = _assembly_rows(csv_path, merged)
    if not rows:
        context["sources"]["cpl"] = "unavailable"
        return {"skipped_reason": "No CPL CSV or populated PCB footprints"}
    rotated, findings = apply_cpl_rotations(rows, {"components": list(merged.values())}, strict_cpl=strict)
    for entry in rotated:
        # KiCad POS uses Rot. JLCPCB Rotation is already compensated, do not add it twice.
        actual, ref = entry.get("supplied_rotation"), entry["ref"]
        if actual is not None:
            expected = entry["final_rot_deg"]
            entry["final_rot_deg"] = actual
            if ref not in merged or abs(math.remainder(actual - expected, 360)) > 0.01:
                message = f"Review {ref} CPL angle {actual:g} deg, expected {expected:g} deg from PCB and rotation table."
                if ref not in merged:
                    message = f"Reference {ref} absent from PCB. Check assembly variant."
                findings.append({"rule_id": "CPL-001", "severity": "warning", "ref": ref, "message": message})
    svg = render_cpl_orientation_svg(Path(context["pcb"]), rotated, findings, reports / "cpl_orientation_check.svg")
    counts = {f"{s}_count": sum(row["source"] == s for row in rotated) for s in ("default", "rot_table", "override")}
    audit = {**counts, "manual_review_count": len({f["ref"] for f in findings}),
             "svg_path": str(svg), "findings": findings}
    _json(reports / "cpl_audit.json", audit)
    return audit


def _verify(pcb, reports, context, skip_cli, strict, forbid_vias):
    # Import lazily to reuse the standard verification stage without an import cycle.
    if __package__ == "scripts._pipeline":
        from ..run_pipeline import _stage_verify_parallel
    else:
        from run_pipeline import _stage_verify_parallel
    cli = None if skip_cli else find_kicad_cli()
    # KiCad can update project metadata. Keep all interactions with it in a scratch project.
    with tempfile.TemporaryDirectory(prefix="kicad-review-") as scratch:
        target = Path(scratch) / pcb.name
        for suffix in (".kicad_pcb", ".kicad_pro", ".kicad_dru"):
            if pcb.with_suffix(suffix).is_file():
                shutil.copyfile(pcb.with_suffix(suffix), target.with_suffix(suffix))
        result = _stage_verify_parallel(
            pcb_path=target, sch_path=target.with_suffix(".kicad_sch"), pro_path=target.with_suffix(".kicad_pro"),
            reports_dir=reports, eff_contract=context, fab_mode="audit_only", si_strict=strict,
            forbid_diff_vias=forbid_vias, skip_kicad_cli=not cli, kicad_cli=cli,
        )
    if result["si_report"]:
        result["si_report"]["pcb"] = str(pcb)
        _json(reports / "si_emc_audit.json", result["si_report"])
    return result


def _assess(result, context, skip_cli, bom, cpl):
    inputs = {k: result[k] for k in ("erc_report", "drc_report", "connectivity", "diy_errors", "si_report")}
    laws = evaluate_iron_laws(**inputs, require_routed=True, si_strict=result["eff_si_strict"],
                              kicad_cli_used=bool(result["kicad_cli"]), pcb_only=True, symbol_fallbacks=[])
    laws["erc_zero_errors"].update({"passed": None, "skipped_reason": "PCB-only review"})
    fixes = build_repair_suggestions(**inputs, fab_mode="audit_only", deep_validation=None,
                                     board_origin_mm=context["board"].get("origin_mm"), bom_audit=bom, cpl_audit=cpl)
    if not result["kicad_cli"]:
        reason = "Disabled by --skip-kicad-cli" if skip_cli else "kicad-cli not found"
        laws["drc_zero_errors"].update({"passed": None, "skipped_reason": reason})
        if not skip_cli:
            fixes.append({"priority": "high", "source": "drc", "code": "DRC_UNAVAILABLE",
                          "message": reason, "suggested_action": "Install KiCad CLI or request an offline audit."})
    if (not skip_cli and not result["kicad_cli"]) or (bom.get("summary") or {}).get("error_count"):
        laws.update({"all_passed": False, "status": "failed"})
    return laws, fixes


def _stage(value, source):
    if value.get("skipped_reason"):
        return {"status": "skipped", "skipped_reason": value["skipped_reason"]}
    errors = (value.get("summary") or {}).get("error_count")
    return {"status": "failed" if errors else "completed", "source": source}


def run_audit_only(pcb_path, *, bom_csv=None, cpl_csv=None, rail_currents_json=None, out_dir=None,
                   check_lcsc_online=False, lcsc_cache=None, strict_cpl=False,
                   skip_kicad_cli=False, si_strict=False, forbid_diff_vias=False) -> dict:
    """Audit a board in place without writing to the input project or requiring a contract."""
    from .actionable_fixes import write_actionable_fixes
    start = time.monotonic()
    pcb = Path(pcb_path).resolve()
    reports = (Path(out_dir).resolve() if out_dir else pcb.parent / f"{pcb.stem}_audit") / "reports"
    if pcb.suffix.lower() != ".kicad_pcb" or not pcb.is_file():
        raise ValueError(f"Expected an existing .kicad_pcb: {pcb}")
    reports.mkdir(parents=True, exist_ok=True)
    context = infer_board_context(pcb, bom_csv=bom_csv, cpl_csv=cpl_csv)
    if rail_currents_json:
        context["fab"]["rail_currents_a"].update(_currents(rail_currents_json))
        context["sources"]["rail_currents_a"] = "rail_currents_json"
    merged = _merged_bom_components(pcb_path=pcb, sch_path=None, contract=None)
    cache = Path(lcsc_cache) if lcsc_cache else reports.parent / ".cache" / "lcsc_cache.json"
    bom = _bom(context, merged, Path(bom_csv) if bom_csv else None, reports, check_lcsc_online, cache)
    cpl = _cpl(context, merged, Path(cpl_csv) if cpl_csv else None, reports, strict_cpl)
    assembly = time.monotonic()
    result = _verify(pcb, reports, context, skip_kicad_cli, si_strict, forbid_diff_vias)
    laws, fixes = _assess(result, context, skip_kicad_cli, bom, cpl)
    stages = {"verification": {"status": laws["status"]}, "bom_audit": _stage(bom, context["sources"]["bom"]),
              "cpl_orientation": _stage(cpl, context["sources"]["cpl"])}
    if not rail_currents_json:
        stages["rail_currents"] = {"status": "skipped", "skipped_reason": "No explicit rail current file",
                                   "fallback": context["sources"]["rail_currents_a"]}
    files = {"pcb": str(pcb), "review_bundle": str(reports / "review_bundle.json"),
             "pipeline_report": str(reports / "pipeline_report.json")}
    for key, present in (("bom_audit", not bom.get("skipped_reason")), ("cpl_audit", not cpl.get("skipped_reason")),
                         ("si_emc_audit", result["si_report"]), ("drc_report", result["drc_report"]["present"])):
        if present:
            files[key] = str(reports / f"{key}.json")
    timings = {"context_and_assembly": round(assembly - start, 4), "verification": round(time.monotonic() - assembly, 4)}
    report = {"mode": "audit_only", "project": pcb.stem, "files": files, "stages": stages, "board_context": context,
              "iron_laws": laws, "connectivity": result["connectivity"], "drc_report": result["drc_report"],
              "si_report": result["si_report"], "bom_audit": bom, "cpl_audit": cpl, "repair_suggestions": fixes,
              "exit_code": int(laws["status"] == "failed"), "stage_timings_s": timings}
    files["actionable_fixes"] = str(write_actionable_fixes(report, reports))
    report["elapsed_sec"] = round(time.monotonic() - start, 4)
    bundle = build_review_bundle(
        contract=context, eff_contract={**context, "components": list(merged.values()),
                                         "net_to_id": dict.fromkeys(context["net_names"]),
                                         "pours": [None] * context["pour_count"]},
        fab_mode="audit_only", files=files, previews={}, stages=stages, iron_laws=laws,
        connectivity=result["connectivity"], si_report=result["si_report"], exports_manifest=None,
        repair_suggestions=fixes, stage_timings_s=timings, elapsed_sec=report["elapsed_sec"],
        bom_audit=bom, cpl_audit=cpl,
    )
    bundle.update({"board_context": context, "stages": stages, "actionable_fixes": files["actionable_fixes"]})
    if bom.get("skipped_reason"):
        bundle["bom_audit"] = bom
    if cpl.get("skipped_reason"):
        bundle["cpl_orientation"] = cpl
    else:
        bundle["cpl_orientation"]["svg_path"] = cpl["svg_path"]
    _json(Path(files["review_bundle"]), bundle)
    _json(Path(files["pipeline_report"]), report)
    return report
