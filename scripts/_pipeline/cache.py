"""Deterministic SHA-256 placement caching and stage snapshot resume helpers (stdlib only)."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

if __package__ == "scripts._pipeline":
    from .._eco import write_utf8_no_bom
    from .._eco.forward import _build_pour_zone_node
    from .._placement.geometry import _is_finite_float, _parse_at_pose
    from .._placement.problem import apply_placement_to_ast
    from .._sexp import dump_sexp, find_all_sub, find_sub, parse_sexp
else:
    from _eco import write_utf8_no_bom
    from _eco.forward import _build_pour_zone_node
    from _placement.geometry import _is_finite_float, _parse_at_pose
    from _placement.problem import apply_placement_to_ast
    from _sexp import dump_sexp, find_all_sub, find_sub, parse_sexp

VALID_RESUME_STAGES: tuple[str, ...] = ("placement", "routing", "pour", "verify")
_STAGE_META_FILE = "stage_meta.json"
_PLACEMENT_HASH_FILE = "placement_hash.json"


def _sha256_json(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _comp_pose_key(comp: dict[str, Any], *, include_value_and_nc: bool = False) -> dict[str, Any]:
    item: dict[str, Any] = {
        "ref": str(comp.get("ref") or ""),
        "footprint": str(comp.get("footprint") or ""),
        "layer": str(comp.get("layer") or "F.Cu"),
        "locked": bool(comp.get("locked", False)),
        "dnp": bool(comp.get("dnp", False)),
        "x_mm": round(float(comp.get("x_mm", 0.0)), 4),
        "y_mm": round(float(comp.get("y_mm", 0.0)), 4),
        "rot_deg": round(float(comp.get("rot_deg", 0.0)) % 360.0, 4),
        "pins": sorted((str(k), str(v)) for k, v in (comp.get("pins") or {}).items()),
    }
    if include_value_and_nc:
        item["value"] = str(comp.get("value") or "")
        item["nc"] = sorted(str(n) for n in (comp.get("nc") or ()))
    return item


def compute_pipeline_hashes(
    eff_contract: dict[str, Any],
    *,
    fab_mode: str,
    placement_mode: str | None = None,
    seed: int | None = None,
    routing_strategy: str | None = None,
    forbid_diff_vias: bool = False,
    no_kicad_lib: bool = False,
    preserve_sch: bool = False,
    routing_options: dict[str, Any] | None = None,
    hparams: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Compute hierarchical SHA-256 hashes for stage resume and placement caching."""
    board = eff_contract.get("board") or {}
    board_key = {
        "width_mm": board.get("width_mm"),
        "height_mm": board.get("height_mm"),
        "origin_mm": board.get("origin_mm"),
        "thickness_mm": board.get("thickness_mm"),
        "layers": board.get("layers"),
        "outline": board.get("outline"),
        "outline_points_mm": board.get("outline_points_mm"),
    }
    keepouts = eff_contract.get("keepouts") or []
    mounting_holes = eff_contract.get("mounting_holes") or []
    comps = eff_contract.get("components") or []

    structure_sha = _sha256_json(
        {
            "board": board_key,
            "keepouts": keepouts,
            "mounting_holes": mounting_holes,
            "components": sorted(
                (_comp_pose_key(c, include_value_and_nc=True) for c in comps),
                key=lambda item: item["ref"],
            ),
            "netclasses": eff_contract.get("netclasses") or {},
            "fab": eff_contract.get("fab") or {},
            "no_kicad_lib": bool(no_kicad_lib),
            "preserve_sch": bool(preserve_sch),
        }
    )

    place_cfg = eff_contract.get("placement") if isinstance(eff_contract.get("placement"), dict) else {}
    eff_mode = placement_mode or place_cfg.get("mode") or ("zero-jumper" if fab_mode == "diy-water-wash" else "balanced")
    eff_seed = seed if seed is not None else int(place_cfg.get("seed", 42))
    placement_sha = _sha256_json(
        {
            "board": board_key,
            "keepouts": keepouts,
            "mounting_holes": mounting_holes,
            "components": sorted(
                (_comp_pose_key(c, include_value_and_nc=False) for c in comps),
                key=lambda item: item["ref"],
            ),
            "net_to_class": eff_contract.get("net_to_class") or {},
            "placement": {
                "mode": str(eff_mode).lower(),
                "seed": int(eff_seed),
                "groups": place_cfg.get("groups") or [],
                "grid_mm": place_cfg.get("grid_mm"),
                "hparams": hparams if hparams is not None else place_cfg.get("hparams"),
            },
            "fab_mode": fab_mode,
            "no_kicad_lib": bool(no_kicad_lib),
        }
    )

    routing_cfg = eff_contract.get("routing") if isinstance(eff_contract.get("routing"), dict) else {}
    eff_strategy = (routing_strategy or routing_cfg.get("strategy") or "auto").strip().lower()
    routing_sha = _sha256_json(
        {
            "placement_sha256": placement_sha,
            "routes": eff_contract.get("routes") or [],
            "buses": eff_contract.get("buses") or [],
            "routing": routing_cfg,
            "length_groups": eff_contract.get("length_groups") or [],
            "rail_rules": eff_contract.get("fab") or {},
            "routing_options": routing_options or {},
            "routing_strategy": eff_strategy,
            "forbid_diff_vias": bool(forbid_diff_vias),
        }
    )

    pour_sha = _sha256_json(
        {
            "routing_sha256": routing_sha,
            "pours": eff_contract.get("pours") or [],
        }
    )
    return {
        "structure_sha256": structure_sha,
        "placement_sha256": placement_sha,
        "routing_sha256": routing_sha,
        "pour_sha256": pour_sha,
    }


def _fp_ref(fp_node: list) -> str:
    for prop in find_all_sub(fp_node, "property"):
        if len(prop) >= 3 and str(prop[1]) == "Reference":
            return str(prop[2])
    for fpt in find_all_sub(fp_node, "fp_text"):
        if len(fpt) >= 3 and str(fpt[1]) == "reference":
            return str(fpt[2])
    return ""


def _is_native_locked(fp_node: list) -> bool:
    for elem in fp_node[1:]:
        if not isinstance(elem, list):
            if str(elem).lower() == "locked":
                return True
        elif elem and elem[0] == "locked":
            if len(elem) == 1 or str(elem[1]).lower() not in ("no", "false", "0"):
                return True
    return False


def extract_pcb_poses(pcb_path: Path) -> dict[str, list[float]]:
    """Extract `{ref: [x_mm, y_mm, rot_deg]}` from a `.kicad_pcb` file."""
    root = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
    poses: dict[str, list[float]] = {}
    for item in root:
        if not isinstance(item, list) or not item or item[0] != "footprint":
            continue
        ref = _fp_ref(item)
        pose = _parse_at_pose(find_sub(item, "at"))
        if ref and pose is not None:
            poses[ref] = [round(pose[0], 4), round(pose[1], 4), round(pose[2] % 360.0, 4)]
    return poses


def _placement_cache_file(cache_dir: Path, placement_sha256: str) -> Path:
    return cache_dir / f"placement_{placement_sha256[:24]}.json"


def load_placement_cache(cache_dir: Path, placement_sha256: str) -> dict[str, Any] | None:
    """Return cached placement payload if hash matches and poses are valid."""
    cpath = _placement_cache_file(cache_dir, placement_sha256)
    if not cpath.is_file():
        return None
    try:
        data = json.loads(cpath.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("sha256") != placement_sha256:
        return None
    if not isinstance(data.get("poses"), dict):
        return None
    return data


def save_placement_cache(
    cache_dir: Path,
    placement_sha256: str,
    *,
    pcb_path: Path,
    place_report: dict[str, Any],
    mode: str,
    seed: int,
) -> Path:
    """Persist placement poses indexed by SHA-256 and update `placement_hash.json`."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    poses = extract_pcb_poses(pcb_path)
    cpath = _placement_cache_file(cache_dir, placement_sha256)
    payload = {
        "sha256": placement_sha256,
        "mode": mode,
        "seed": int(seed),
        "winner": place_report.get("winner"),
        "deltas_count": len(place_report.get("deltas") or []),
        "poses": poses,
    }
    write_utf8_no_bom(cpath, json.dumps(payload, indent=2) + "\n")
    write_utf8_no_bom(
        cache_dir / _PLACEMENT_HASH_FILE,
        json.dumps({"latest_sha256": placement_sha256, "cache_file": cpath.name}, indent=2) + "\n",
    )
    return cpath


def apply_cached_poses_to_pcb(pcb_path: Path, cached_poses: dict[str, list[float]]) -> int:
    """Apply cached poses to unlocked footprints in `pcb_path` via `apply_placement_to_ast`."""
    root = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
    comps: list[dict[str, Any]] = []
    state: list[tuple[float, float, float]] = []
    for root_idx, item in enumerate(root):
        if not isinstance(item, list) or not item or item[0] != "footprint":
            continue
        ref = _fp_ref(item)
        if not ref or ref not in cached_poses or _is_native_locked(item):
            continue
        raw_pose = cached_poses[ref]
        if not isinstance(raw_pose, (list, tuple)) or len(raw_pose) < 3:
            continue
        ok_x, tx = _is_finite_float(raw_pose[0])
        ok_y, ty = _is_finite_float(raw_pose[1])
        ok_r, tr = _is_finite_float(raw_pose[2])
        if not (ok_x and ok_y and ok_r):
            continue
        cur = _parse_at_pose(find_sub(item, "at")) or (tx, ty, tr)
        comps.append({"ref": ref, "root_idx": root_idx, "rot": cur[2], "locked": False})
        state.append((tx, ty, tr))
    if not comps:
        return 0
    apply_placement_to_ast(root, {"components": comps}, state)
    write_utf8_no_bom(pcb_path, dump_sexp(root) + "\n")
    return len(comps)


def sync_contract_pours_to_pcb_file(pcb_path: Path, eff_contract: dict[str, Any]) -> bool:
    """Replace non-keepout copper pour `(zone ...)` nodes in `pcb_path` from `eff_contract['pours']`."""
    root = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
    net_to_id: dict[str, int] = {}
    for item in root:
        if isinstance(item, list) and len(item) >= 3 and item[0] == "net":
            try:
                net_to_id[str(item[2])] = int(item[1])
            except (TypeError, ValueError):
                pass
    next_id = max(net_to_id.values(), default=0) + 1
    pours = eff_contract.get("pours") or []
    for pour in pours:
        pnet = str(pour.get("net") or "").strip()
        if pnet and pnet not in net_to_id:
            net_to_id[pnet] = next_id
            insert_at = 1
            for idx, node in enumerate(root):
                if isinstance(node, list) and node and node[0] == "net":
                    insert_at = idx + 1
            root.insert(insert_at, ["net", next_id, pnet])
            next_id += 1

    new_root = [
        item for item in root
        if not (isinstance(item, list) and item and item[0] == "zone" and find_sub(item, "keepout") is None)
    ]
    for pour in pours:
        if pour.get("auto_island") and len(pour.get("points_mm") or ()) < 3:
            continue
        new_root.append(_build_pour_zone_node(pour, net_to_id))
    write_utf8_no_bom(pcb_path, dump_sexp(new_root) + "\n")
    return True


def _load_stage_meta(cache_dir: Path) -> dict[str, Any]:
    mpath = cache_dir / _STAGE_META_FILE
    if not mpath.is_file():
        return {"stages": {}}
    try:
        data = json.loads(mpath.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, ValueError):
        return {"stages": {}}
    if not isinstance(data, dict) or not isinstance(data.get("stages"), dict):
        return {"stages": {}}
    return data


def save_stage_snapshot(
    cache_dir: Path,
    stage_name: str,
    pcb_path: Path,
    hashes: dict[str, str],
    *,
    extra: dict[str, Any] | None = None,
) -> Path:
    """Save `stage_<name>.kicad_pcb` snapshot and record upstream hashes in `stage_meta.json`."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    snap_path = cache_dir / f"stage_{stage_name}.kicad_pcb"
    shutil.copy2(pcb_path, snap_path)
    meta = _load_stage_meta(cache_dir)
    entry: dict[str, Any] = {
        "snapshot": snap_path.name,
        "hashes": dict(hashes),
    }
    if extra:
        entry["extra"] = extra
    meta["stages"][stage_name] = entry
    write_utf8_no_bom(cache_dir / _STAGE_META_FILE, json.dumps(meta, indent=2) + "\n")
    return snap_path


def generated_project_fingerprints(paths: tuple[Path, ...]) -> dict[str, str]:
    """Match only unedited KiCad objects that were produced by the pipeline."""
    files = [path for path in paths if path.is_file()]
    for path in paths:
        if path.suffix == ".kicad_sch":
            files.extend(sorted(path.parent.glob(f"{path.stem}_*.kicad_sch")))
    return {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in files}


def same_generated_project(cache_dir: Path, paths: tuple[Path, ...]) -> bool:
    try:
        entry = _load_stage_meta(cache_dir)["stages"].get("pour") or {}
        fingerprint = (entry.get("extra") or {}).get("generated_project")
        return bool(fingerprint) and generated_project_fingerprints(paths) == fingerprint
    except OSError:
        return False


def cached_project_stage(cache_dir: Path, paths: tuple[Path, ...], hashes: dict[str, str]) -> str | None:
    """Select the earliest stage affected by changes to a pipeline-managed board."""
    if not same_generated_project(cache_dir, paths):
        return None
    entry = _load_stage_meta(cache_dir)["stages"].get("pour") or {}
    previous = entry.get("hashes") or {}
    if previous.get("placement_sha256") != hashes.get("placement_sha256"):
        return None
    if previous.get("structure_sha256") != hashes.get("structure_sha256"):
        return "rebuild"
    if previous.get("routing_sha256") != hashes.get("routing_sha256"):
        return "routing"
    return "verify" if previous.get("pour_sha256") == hashes.get("pour_sha256") else "pour"


def try_restore_stage_snapshot(
    cache_dir: Path,
    resume_from: str,
    *,
    pcb_path: Path,
    pro_path: Path,
    dru_path: Path,
    hashes: dict[str, str],
    eff_contract: dict[str, Any],
) -> tuple[bool, str, dict[str, Any]]:
    """Validate upstream SHA-256 manifest and restore snapshot for `--resume-from`."""
    req_map: dict[str, tuple[str, tuple[str, ...], bool]] = {
        "placement": ("sync", ("structure_sha256",), False),
        "routing": ("placement", ("structure_sha256", "placement_sha256"), True),
        "pour": ("routing", ("structure_sha256", "placement_sha256", "routing_sha256"), True),
        "verify": ("pour", ("structure_sha256", "placement_sha256", "routing_sha256", "pour_sha256"), False),
    }
    if resume_from not in req_map:
        return False, f"unknown_resume_stage:{resume_from}", {}
    snap_stage, req_keys, sync_pours = req_map[resume_from]
    meta = _load_stage_meta(cache_dir)
    entry = meta["stages"].get(snap_stage)
    if not isinstance(entry, dict):
        return False, f"missing_snapshot_meta:{snap_stage}", {}
    snap_name = str(entry.get("snapshot") or f"stage_{snap_stage}.kicad_pcb")
    snap_path = cache_dir / snap_name
    if not snap_path.is_file():
        return False, f"missing_snapshot_file:{snap_name}", {}
    if not pro_path.is_file() or not dru_path.is_file():
        return False, "missing_pro_or_dru", {}
    saved_hashes = entry.get("hashes") if isinstance(entry.get("hashes"), dict) else {}
    for key in req_keys:
        if saved_hashes.get(key) != hashes.get(key):
            return False, f"hash_mismatch:{key}", {}

    pcb_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(snap_path, pcb_path)
    pours_synced = False
    if sync_pours and saved_hashes.get("pour_sha256") != hashes.get("pour_sha256"):
        pours_synced = sync_contract_pours_to_pcb_file(pcb_path, eff_contract)
    info = {"snapshot": str(snap_path), "pours_synced": pours_synced, "extra": entry.get("extra") or {}}
    return True, "restored", info


__all__ = [
    "VALID_RESUME_STAGES",
    "apply_cached_poses_to_pcb",
    "compute_pipeline_hashes",
    "extract_pcb_poses",
    "load_placement_cache",
    "save_placement_cache",
    "save_stage_snapshot",
    "sync_contract_pours_to_pcb_file",
    "try_restore_stage_snapshot",
]
