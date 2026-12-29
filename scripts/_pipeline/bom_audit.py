"""Offline BOM/LCSC consistency auditor & optional stdlib online stock cache (BOM-001 / BOM-002)."""

from __future__ import annotations

import csv
import json
import re
import time
import urllib.error
import urllib.request
from collections import defaultdict
from pathlib import Path
from typing import Any

LCSC_PART_RE = re.compile(r"^C\d+$")
_LCSC_DETAIL_URL = "https://wmsc.lcsc.com/ftps/wm/product/detail?productCode={lcsc_id}"
_DEFAULT_TTL_HOURS = 24.0
_ACTIVE_REF_RE = re.compile(r"^(?:U|IC|MOD|Q|D|LED|TVS|CR)(?:\d+|_|$)", re.IGNORECASE)
_EXCLUDED_REF_RE = re.compile(r"^(?:#|H|MH|TP|FID|JMP|JP|NT)(?:\d+|_|$)", re.IGNORECASE)
_VALUE_CONFLICT_REF_RE = re.compile(
    r"^(?:R|RN|C|L|FB|U|IC|MOD|Q|D|LED|TVS|CR|Y|X|OSC|F)(?:\d+|_|$)",
    re.IGNORECASE,
)
_LABEL_EXEMPT_REF_RE = re.compile(r"^(?:SW|J|CON|BTN|KEY)(?:\d+|_|$)", re.IGNORECASE)
_ELEC_VALUE_UNIT_RE = re.compile(
    r"(?<!\w)\d+(?:\.\d+)?\s*(?:[pnumµμkmgr]?[fhoΩ]|ohm|v|a|w|hz|khz|mhz|ghz)(?!\w)",
    re.IGNORECASE,
)


def _short_footprint(fp: str) -> str:
    text = str(fp or "").strip()
    return text.split(":", 1)[1].strip() if ":" in text else text


def _norm_fp(fp: str) -> str:
    return _short_footprint(fp).lower()


def _norm_value(val: str) -> str:
    return re.sub(r"\s+", " ", str(val or "").strip()).upper()


def _is_excluded_component(ref: str, value: str, fp: str, dnp: bool) -> bool:
    if dnp:
        return True
    ru = ref.strip().upper()
    fu = fp.strip().lower()
    vu = value.strip().upper()
    if not ru or ru.startswith("#") or _EXCLUDED_REF_RE.match(ru):
        return True
    if "mountinghole" in fu or "testpoint" in fu or "fiducial" in fu:
        return True
    if "WIRE_BRIDGE" in vu:
        return True
    return False


def _is_active_component(ref: str, fp: str) -> bool:
    ru = ref.strip().upper()
    if _ACTIVE_REF_RE.match(ru):
        return True
    fu = fp.strip().lower()
    return any(tok in fu for tok in ("soic", "lqfp", "tqfp", "qfn", "dfn", "bga", "sot-23", "diode", "led"))


def _is_electrical_value_checked(ref: str, value: str) -> bool:
    if _VALUE_CONFLICT_REF_RE.match(ref.strip()):
        return True
    if _LABEL_EXEMPT_REF_RE.match(ref.strip()):
        return bool(_ELEC_VALUE_UNIT_RE.search(value))
    return True


def _load_bom_csv_rows(bom_csv_path: Path | None) -> list[dict[str, Any]]:
    if bom_csv_path is None or not bom_csv_path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        with bom_csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                if isinstance(row, dict):
                    rows.append(row)
    except OSError:
        return []
    return rows


def _normalize_bom_entries(
    components: list[dict[str, Any]] | None,
    bom_rows: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Merge contract component dicts and exported BOM CSV rows into per-ref entries."""
    by_ref: dict[str, dict[str, Any]] = {}
    for comp in components or ():
        if not isinstance(comp, dict):
            continue
        ref = str(comp.get("ref") or "").strip()
        if not ref:
            continue
        pads = comp.get("pads")
        all_npth = bool(isinstance(pads, list) and pads and all(isinstance(p, dict) and p.get("is_npth") for p in pads))
        by_ref[ref] = {
            "ref": ref,
            "value": str(comp.get("value") or "").strip(),
            "footprint": str(comp.get("footprint") or "").strip(),
            "lcsc": str(comp.get("lcsc") or "").strip(),
            "dnp": bool(comp.get("dnp") or all_npth),
        }

    for row in bom_rows or ():
        if not isinstance(row, dict):
            continue
        designators = str(row.get("Designator") or row.get("Refs") or "").strip()
        val = str(row.get("Comment") or row.get("Value") or "").strip()
        fp = str(row.get("Footprint") or "").strip()
        lcsc = str(row.get("LCSC Part #") or row.get("LCSC") or "").strip()
        for raw_ref in designators.split(","):
            ref = raw_ref.strip()
            if not ref:
                continue
            if ref in by_ref:
                ent = by_ref[ref]
                if not ent["value"] and val:
                    ent["value"] = val
                if not ent["footprint"] and fp:
                    ent["footprint"] = fp
                if not ent["lcsc"] and lcsc:
                    ent["lcsc"] = lcsc
            else:
                by_ref[ref] = {"ref": ref, "value": val, "footprint": fp, "lcsc": lcsc, "dnp": False}
    return list(by_ref.values())


def _check_lcsc_conflicts(valid_entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    by_lcsc: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_val_fp: dict[tuple[str, str], dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))

    for ent in valid_entries:
        lcsc = ent["lcsc"]
        by_lcsc[lcsc].append(ent)
        nv = _norm_value(ent["value"])
        nf = _norm_fp(ent["footprint"])
        if nv and nf:
            by_val_fp[(nv, nf)][lcsc].append(ent["ref"])

    for lcsc, ents in sorted(by_lcsc.items()):
        fps = sorted({_norm_fp(e["footprint"]) for e in ents if _norm_fp(e["footprint"])})
        refs = sorted(e["ref"] for e in ents)
        if len(fps) > 1:
            findings.append(
                {
                    "rule_id": "BOM-001",
                    "kind": "lcsc_footprint_conflict",
                    "severity": "error",
                    "lcsc": lcsc,
                    "refs": refs,
                    "footprints": fps,
                    "message": f"LCSC part '{lcsc}' maps to conflicting footprints {fps} on refs {', '.join(refs)}.",
                }
            )
            continue
        elec_vals = sorted(
            {_norm_value(e["value"]) for e in ents if _norm_value(e["value"]) and _is_electrical_value_checked(e["ref"], e["value"])}
        )
        if len(elec_vals) > 1:
            findings.append(
                {
                    "rule_id": "BOM-001",
                    "kind": "lcsc_value_conflict",
                    "severity": "error",
                    "lcsc": lcsc,
                    "refs": refs,
                    "values": elec_vals,
                    "message": f"LCSC part '{lcsc}' maps to conflicting electrical values {elec_vals} on refs {', '.join(refs)}.",
                }
            )

    for (nv, nf), lcsc_map in sorted(by_val_fp.items()):
        if len(lcsc_map) > 1:
            lcsc_list = sorted(lcsc_map.keys())
            refs = sorted(r for rs in lcsc_map.values() for r in rs)
            findings.append(
                {
                    "rule_id": "BOM-001",
                    "kind": "duplicate_part_different_lcsc",
                    "severity": "info",
                    "refs": refs,
                    "lcsc_ids": lcsc_list,
                    "value": nv,
                    "footprint": nf,
                    "message": (
                        f"Identical part ({nv}, {nf}) uses multiple LCSC IDs {lcsc_list}; "
                        "consolidating may reduce JLCPCB feeder setup fees."
                    ),
                }
            )
    return findings


def validate_bom_offline(
    components: list[dict[str, Any]],
    bom_rows: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Run offline BOM-001 format, missing active LCSC, and consistency checks."""
    entries = _normalize_bom_entries(components, bom_rows)
    findings: list[dict[str, Any]] = []
    valid_entries: list[dict[str, Any]] = []

    for ent in sorted(entries, key=lambda e: e["ref"]):
        ref, val, fp, lcsc = ent["ref"], ent["value"], ent["footprint"], ent["lcsc"]
        if _is_excluded_component(ref, val, fp, ent["dnp"]):
            continue
        if not lcsc:
            if _is_active_component(ref, fp):
                findings.append(
                    {
                        "rule_id": "BOM-001",
                        "kind": "missing_active_lcsc",
                        "severity": "warning",
                        "refs": [ref],
                        "value": val,
                        "footprint": _short_footprint(fp),
                        "message": f"Active component '{ref}' ({val or _short_footprint(fp)}) is missing an LCSC part number.",
                    }
                )
            continue
        if not LCSC_PART_RE.match(lcsc):
            findings.append(
                {
                    "rule_id": "BOM-001",
                    "kind": "invalid_lcsc_format",
                    "severity": "error",
                    "refs": [ref],
                    "lcsc": lcsc,
                    "message": f"Invalid LCSC part number '{lcsc}' on '{ref}' (expected '^C\\d+$').",
                }
            )
            continue
        valid_entries.append(ent)

    findings.extend(_check_lcsc_conflicts(valid_entries))
    return findings


def _load_lcsc_cache(cache_path: Path | None) -> dict[str, dict[str, Any]]:
    if cache_path is None or not cache_path.is_file():
        return {}
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _save_lcsc_cache(cache_path: Path | None, cache_data: dict[str, dict[str, Any]]) -> None:
    if cache_path is None:
        return
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(cache_data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except OSError:
        pass


def _parse_lcsc_api_payload(raw_bytes: bytes, lcsc_id: str) -> dict[str, Any]:
    data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    if not isinstance(data, dict):
        return {"status": "skipped", "online_check_skipped": True, "reason": "unexpected response format"}
    result = data.get("result")
    if data.get("code") in (404, 40004) or (result is None and data.get("code") in (0, 200, "200")):
        return {"status": "not_found", "stock": 0, "library_type": "Unknown", "online_check_skipped": False}
    if not isinstance(result, dict):
        return {"status": "skipped", "online_check_skipped": True, "reason": "invalid result object"}

    is_discontinued = bool(result.get("isDiscontinued") or result.get("productStatus") == "discontinued")
    stock_raw = result.get("stockNumber", result.get("stock"))
    stock: int | None = None
    if isinstance(stock_raw, (int, float)) and not isinstance(stock_raw, bool):
        stock = max(0, int(stock_raw))
    raw_lib = str(result.get("componentLibraryType") or result.get("libraryType") or result.get("productType") or "").strip().lower()
    if "basic" in raw_lib:
        lib_type = "Basic"
    elif "extended" in raw_lib or "expand" in raw_lib:
        lib_type = "Extended"
    else:
        lib_type = "Unknown"
    return {
        "lcsc": lcsc_id,
        "status": "discontinued" if is_discontinued else "ok",
        "stock": stock,
        "library_type": lib_type,
        "online_check_skipped": False,
    }


def check_lcsc_online(
    lcsc_ids: list[str] | set[str],
    cache_path: Path | None,
    timeout_s: float = 8.0,
    *,
    ttl_hours: float = _DEFAULT_TTL_HOURS,
    opener: Any = None,
) -> dict[str, dict[str, Any]]:
    """Query public LCSC product status using stdlib urllib with TTL JSON cache."""
    now = time.time()
    ttl_s = max(0.0, float(ttl_hours)) * 3600.0
    cache = _load_lcsc_cache(cache_path)
    cache_dirty = False
    results: dict[str, dict[str, Any]] = {}
    open_fn = opener if opener is not None else urllib.request.urlopen

    for raw_id in sorted({str(x).strip().upper() for x in lcsc_ids if str(x).strip()}):
        if not LCSC_PART_RE.match(raw_id):
            continue
        cached = cache.get(raw_id)
        if isinstance(cached, dict) and cached.get("status") != "skipped":
            age = now - float(cached.get("fetched_at_epoch") or 0.0)
            if age <= ttl_s:
                entry = dict(cached)
                entry["cached"] = True
                results[raw_id] = entry
                continue

        url = _LCSC_DETAIL_URL.format(lcsc_id=raw_id)
        if not url.startswith("https://"):
            results[raw_id] = {"lcsc": raw_id, "status": "skipped", "online_check_skipped": True, "reason": "non-https url"}
            continue
        req = urllib.request.Request(url, headers={"User-Agent": "kicad-hybrid-designer/0.7.5", "Accept": "application/json"})
        try:
            with open_fn(req, timeout=float(timeout_s)) as resp:  # nosec B310
                parsed = _parse_lcsc_api_payload(resp.read(), raw_id)
            parsed["fetched_at_epoch"] = now
            parsed["cached"] = False
            results[raw_id] = parsed
            if parsed.get("status") != "skipped":
                cache[raw_id] = parsed
                cache_dirty = True
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError) as exc:
            if isinstance(exc, urllib.error.HTTPError):
                exc.close()
            if isinstance(exc, urllib.error.HTTPError) and exc.code == 404:
                results[raw_id] = {
                    "lcsc": raw_id, "status": "not_found", "stock": 0, "library_type": "Unknown",
                    "online_check_skipped": False, "cached": False, "fetched_at_epoch": now,
                }
                cache[raw_id] = results[raw_id]
                cache_dirty = True
                continue
            results[raw_id] = {
                "lcsc": raw_id,
                "status": "skipped",
                "stock": None,
                "library_type": "Unknown",
                "cached": False,
                "online_check_skipped": True,
                "reason": str(exc),
            }

    if cache_dirty:
        _save_lcsc_cache(cache_path, cache)
    return results


def _build_online_findings(
    valid_entries: list[dict[str, Any]],
    online_results: dict[str, dict[str, Any]],
    order_qty: int,
) -> list[dict[str, Any]]:
    counts: dict[str, list[str]] = defaultdict(list)
    for ent in valid_entries:
        counts[ent["lcsc"]].append(ent["ref"])

    findings: list[dict[str, Any]] = []
    for lcsc, refs in sorted(counts.items()):
        info = online_results.get(lcsc)
        if not isinstance(info, dict):
            continue
        status = str(info.get("status") or "skipped")
        needed = len(refs) * max(1, int(order_qty))
        stock = info.get("stock")
        lib_type = str(info.get("library_type") or "Unknown")
        if status == "skipped" or info.get("online_check_skipped"):
            findings.append(
                {
                    "rule_id": "BOM-002",
                    "kind": "online_check_skipped",
                    "severity": "info",
                    "lcsc": lcsc,
                    "refs": sorted(refs),
                    "online_check_skipped": True,
                    "message": f"Online LCSC check skipped for '{lcsc}': {info.get('reason', 'unavailable')}.",
                }
            )
        elif status in ("not_found", "discontinued"):
            findings.append(
                {
                    "rule_id": "BOM-002",
                    "kind": status,
                    "severity": "error",
                    "lcsc": lcsc,
                    "refs": sorted(refs),
                    "library_type": lib_type,
                    "message": f"LCSC part '{lcsc}' ({', '.join(sorted(refs))}) is {status}.",
                }
            )
        elif stock is not None and (stock == 0 or stock < needed):
            findings.append(
                {
                    "rule_id": "BOM-002",
                    "kind": "out_of_stock" if stock == 0 else "low_stock",
                    "severity": "warning",
                    "lcsc": lcsc,
                    "refs": sorted(refs),
                    "stock": stock,
                    "needed_qty": needed,
                    "library_type": lib_type,
                    "message": f"LCSC part '{lcsc}' ({lib_type}) stock {stock} < required {needed} for {order_qty} boards.",
                }
            )
    return findings


def audit_bom(
    contract: dict[str, Any] | None,
    bom_csv_path: Path | None,
    *,
    check_online: bool = False,
    cache_path: Path | None = None,
    timeout_s: float = 8.0,
    order_qty: int = 5,
    opener: Any = None,
) -> dict[str, Any]:
    """Run offline BOM-001 audit and optional BOM-002 online LCSC stock audit."""
    components = list((contract or {}).get("components") or ())
    bom_rows = _load_bom_csv_rows(bom_csv_path)
    entries = _normalize_bom_entries(components, bom_rows)
    findings = validate_bom_offline(components, bom_rows)
    valid_entries = [
        e for e in entries
        if (not _is_excluded_component(e["ref"], e["value"], e["footprint"], e["dnp"]))
        and LCSC_PART_RE.match(e["lcsc"])
    ]

    online_results: dict[str, dict[str, Any]] = {}
    if check_online and valid_entries:
        eff_cache = cache_path if cache_path is not None else Path("build") / ".cache" / "lcsc_cache.json"
        online_results = check_lcsc_online(
            [e["lcsc"] for e in valid_entries],
            eff_cache,
            timeout_s=timeout_s,
            opener=opener,
        )
        findings.extend(_build_online_findings(valid_entries, online_results, order_qty))

    err_cnt = sum(1 for f in findings if f["severity"] == "error")
    warn_cnt = sum(1 for f in findings if f["severity"] == "warning")
    info_cnt = sum(1 for f in findings if f["severity"] == "info")
    basic_cnt = sum(1 for r in online_results.values() if r.get("library_type") == "Basic")
    ext_cnt = sum(1 for r in online_results.values() if r.get("library_type") == "Extended")
    skipped_cnt = sum(1 for r in online_results.values() if r.get("online_check_skipped"))
    return {
        "schema_version": "1.0",
        "bom_csv": str(bom_csv_path) if bom_csv_path is not None else None,
        "online_checked": bool(check_online),
        "online_check_skipped": bool(check_online and skipped_cnt > 0),
        "summary": {
            "total_parts": len(entries),
            "valid_lcsc_parts": len(valid_entries),
            "missing_active_count": sum(1 for f in findings if f.get("kind") == "missing_active_lcsc"),
            "invalid_format_count": sum(1 for f in findings if f.get("kind") == "invalid_lcsc_format"),
            "conflict_count": sum(1 for f in findings if f.get("kind") in ("lcsc_footprint_conflict", "lcsc_value_conflict")),
            "online_issue_count": sum(1 for f in findings if f.get("rule_id") == "BOM-002" and f["severity"] in ("error", "warning")),
            "online_skipped_count": skipped_cnt,
            "basic_part_count": basic_cnt,
            "extended_part_count": ext_cnt,
            "error_count": err_cnt,
            "warning_count": warn_cnt,
            "info_count": info_cnt,
        },
        "findings": findings,
        "online_results": online_results,
    }


__all__ = [
    "LCSC_PART_RE",
    "audit_bom",
    "check_lcsc_online",
    "validate_bom_offline",
]
