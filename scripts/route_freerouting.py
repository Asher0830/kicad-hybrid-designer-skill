#!/usr/bin/env python3
"""Headless FreeRouting bridge & Specctra .dsn/.ses CLI for KiCad PCBs (stdlib only)."""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shutil
import subprocess  # nosec B404 - used with explicit list args (shell=False) for local Java/FreeRouting invocation
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

if __package__ == "scripts":
    from ._routing.common import backup_file, write_utf8_no_bom
    from ._routing.specctra import export_pcb_to_dsn, import_ses_into_pcb
    from ._sexp import dump_sexp, parse_sexp
else:
    from _routing.common import backup_file, write_utf8_no_bom
    from _routing.specctra import export_pcb_to_dsn, import_ses_into_pcb
    from _sexp import dump_sexp, parse_sexp

RECOMMENDED_FREEROUTING_VERSION = "1.9.0"
MIN_JAVA_MAJOR_VERSION = 17
UPSTREAM_RELEASES_URL = "https://github.com/freerouting/freerouting/releases"

_VALID_CLI_PROFILES = ("auto", "v1.9", "v2.0", "v2.6")
_JAR_NAME_VER_RE = re.compile(r"freerouting[-_]?(\d+)\.(\d+)(?:\.(\d+))?", re.IGNORECASE)
_MANIFEST_VER_RE = re.compile(r"(?:Implementation-Version|Bundle-Version)\s*:\s*(\d+)\.(\d+)(?:\.(\d+))?", re.IGNORECASE)
_JAVA_QUOTED_VER_RE = re.compile(r'"(\d+)(?:\.(\d+))?[^"]*"')
_JAVA_BARE_VER_RE = re.compile(r"(?:version\s+|java\s+|openjdk\s+)(\d+)(?:\.(\d+))?", re.IGNORECASE)
_JAVA_FALLBACK_VER_RE = re.compile(r"\b(\d+)(?:\.(\d+))?")


def detect_freerouting_jar_version(jar_path: str | Path | None) -> tuple[int, int, int] | None:
    """Detect FreeRouting (major, minor, patch) version from JAR filename or MANIFEST.MF."""
    if not jar_path:
        return None
    p = Path(jar_path)
    m = _JAR_NAME_VER_RE.search(p.name)
    if m:
        return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))
    if p.is_file() and zipfile.is_zipfile(p):
        try:
            with zipfile.ZipFile(p, "r") as zf:
                if "META-INF/MANIFEST.MF" in zf.namelist():
                    manifest = zf.read("META-INF/MANIFEST.MF").decode("utf-8", errors="ignore")
                    mm = _MANIFEST_VER_RE.search(manifest)
                    if mm:
                        return (int(mm.group(1)), int(mm.group(2)), int(mm.group(3) or 0))
        except (OSError, zipfile.BadZipFile):
            pass
    return None


def required_java_major_for_jar(jar_path: str | Path | None) -> int:
    """Return minimum required Java major version for the given FreeRouting JAR."""
    ver = detect_freerouting_jar_version(jar_path)
    if ver is None:
        return MIN_JAVA_MAJOR_VERSION
    if ver >= (2, 6, 0):
        return 25
    if ver >= (2, 0, 0):
        return 21
    return 17


def _resolve_effective_cli_profile(cli_profile: str, jar_path: str | Path | None) -> str:
    profile = str(cli_profile or "auto").strip().lower()
    if profile not in _VALID_CLI_PROFILES:
        raise ValueError(
            f"Unsupported FreeRouting cli_profile {cli_profile!r}; expected one of {_VALID_CLI_PROFILES}."
        )
    if profile != "auto":
        return profile
    ver = detect_freerouting_jar_version(jar_path)
    if ver is not None and ver >= (2, 6, 0):
        return "v2.6"
    if ver is not None and ver >= (2, 0, 0):
        return "v2.0"
    return "v1.9"


def parse_java_major_version(version_output: str) -> int | None:
    """Parse Java major version from `java -version` output (e.g. '1.8.0_401' -> 8, '17.0.10' -> 17)."""
    if not version_output:
        return None
    for pattern in (_JAVA_QUOTED_VER_RE, _JAVA_BARE_VER_RE, _JAVA_FALLBACK_VER_RE):
        m = pattern.search(version_output)
        if not m:
            continue
        major = int(m.group(1))
        minor = int(m.group(2)) if m.group(2) is not None else None
        if major == 1 and minor is not None:
            return minor
        return major
    return None


def _candidate_java_executables(explicit_java: str | None = None) -> list[str]:
    candidates: list[str] = []
    seen: set[str] = set()

    def _add(path_str: str | None) -> None:
        if not path_str:
            return
        p = Path(path_str)
        if p.is_file():
            resolved = str(p.resolve())
            if resolved not in seen:
                seen.add(resolved)
                candidates.append(resolved)

    if explicit_java:
        ep = Path(explicit_java)
        if ep.is_file():
            _add(str(ep))
        else:
            _add(shutil.which(explicit_java))
        return candidates

    java_home = os.environ.get("JAVA_HOME")
    if java_home:
        exe_name = "java.exe" if os.name == "nt" else "java"
        _add(str(Path(java_home) / "bin" / exe_name))

    _add(shutil.which("java"))

    os_patterns = [
        r"C:\Program Files\Java\jdk*\bin\java.exe",
        r"C:\Program Files\Eclipse Adoptium\jdk*\bin\java.exe",
        r"C:\Program Files\Microsoft\jdk*\bin\java.exe",
        r"C:\Program Files\Zulu\zulu*\bin\java.exe",
        "/Library/Java/JavaVirtualMachines/*/Contents/Home/bin/java",
        "/opt/homebrew/opt/openjdk*/bin/java",
        "/usr/lib/jvm/*/bin/java",
        "/usr/bin/java",
        "/usr/local/bin/java",
    ]
    for pat in os_patterns:
        for match in sorted(glob.glob(pat), reverse=True):
            _add(match)
    return candidates


def find_java(explicit_java: str | None = None) -> tuple[str | None, int | None, str]:
    """Locate a Java executable and inspect its major version via `java -version`."""
    for java_exe in _candidate_java_executables(explicit_java):
        try:
            proc = subprocess.run(  # nosec B603 - explicit list args, shell=False, probes local Java version
                [java_exe, "-version"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        raw = "\n".join(part for part in (proc.stderr, proc.stdout) if part).strip()
        major = parse_java_major_version(raw)
        if major is not None or proc.returncode == 0:
            return java_exe, major, raw
    return None, None, ""


def find_freerouting_jar(explicit_jar: str | None = None) -> str | None:
    """Locate an externally installed FreeRouting JAR (never bundled in this repo)."""
    if explicit_jar:
        p = Path(explicit_jar)
        return str(p.resolve()) if p.is_file() else None

    env_jar = os.environ.get("FREEROUTING_JAR")
    if env_jar:
        p = Path(env_jar)
        if p.is_file():
            return str(p.resolve())

    search_dirs: list[Path] = [
        Path.home() / ".local" / "share" / "freerouting",
        Path.home() / "freerouting",
        Path("/opt/freerouting"),
        Path("/usr/local/share/freerouting"),
    ]
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        search_dirs.insert(0, Path(local_appdata) / "freerouting")

    for base_dir in search_dirs:
        if not base_dir.is_dir():
            continue
        jars = sorted(base_dir.glob("freerouting*.jar"), reverse=True)
        for jar in jars:
            if jar.is_file():
                return str(jar.resolve())

    # KiCad 3rdparty plugin locations
    kicad_roots: list[Path] = [
        Path.home() / ".local" / "share" / "kicad",
        Path.home() / "Documents" / "KiCad",
        Path.home() / "Library" / "Application Support" / "kicad",
    ]
    appdata = os.environ.get("APPDATA")
    if appdata:
        kicad_roots.insert(0, Path(appdata) / "kicad")

    for kroot in kicad_roots:
        if not kroot.is_dir():
            continue
        for jar in sorted(kroot.glob("*/3rdparty/plugins/*/freerouting*.jar"), reverse=True):
            if jar.is_file():
                return str(jar.resolve())
        for jar in sorted(kroot.glob("3rdparty/plugins/*/freerouting*.jar"), reverse=True):
            if jar.is_file():
                return str(jar.resolve())

    return None


def check_freerouting_env(
    explicit_java: str | None = None,
    explicit_jar: str | None = None,
) -> dict[str, Any]:
    """Check Java runtime (version-matched to JAR) and external FreeRouting JAR availability."""
    java_path, java_major, java_raw = find_java(explicit_java=explicit_java)
    jar_path = find_freerouting_jar(explicit_jar=explicit_jar)
    jar_ver = detect_freerouting_jar_version(jar_path)
    min_java = required_java_major_for_jar(jar_path)

    missing_reasons: list[str] = []
    if java_path is None:
        missing_reasons.append(f"Java runtime not found (requires Java {min_java}+).")
    elif java_major is None:
        missing_reasons.append(
            f"Unable to parse Java version from {java_path} (requires Java {min_java}+)."
        )
    elif java_major < min_java:
        missing_reasons.append(
            f"Java {java_major} found at {java_path}, but FreeRouting requires Java {min_java}+."
        )

    if jar_path is None:
        missing_reasons.append(
            "freerouting.jar not found (set FREEROUTING_JAR or pass --jar; "
            f"download v{RECOMMENDED_FREEROUTING_VERSION} from {UPSTREAM_RELEASES_URL})."
        )

    ready = (
        java_path is not None
        and java_major is not None
        and java_major >= min_java
        and jar_path is not None
    )

    return {
        "ready": ready,
        "java_path": java_path,
        "java_major": java_major,
        "java_version_raw": java_raw,
        "freerouting_jar": jar_path,
        "detected_jar_version": ".".join(str(x) for x in jar_ver) if jar_ver else None,
        "recommended_version": RECOMMENDED_FREEROUTING_VERSION,
        "min_java_major": min_java,
        "releases_url": UPSTREAM_RELEASES_URL,
        "missing_reasons": missing_reasons,
    }


def build_freerouting_cmd(
    java_exe: str | Path,
    jar_path: str | Path,
    dsn_path: str | Path,
    ses_path: str | Path,
    *,
    max_passes: int = 25,
    cli_profile: str = "auto",
    user_data_dir: str | Path | None = None,
) -> list[str]:
    """Construct the headless FreeRouting CLI command list for v1.9, v2.0, or v2.6+."""
    profile = _resolve_effective_cli_profile(cli_profile, jar_path)
    if int(max_passes) < 1:
        raise ValueError(f"max_passes must be >= 1, got {max_passes!r}")

    if profile == "v2.6":
        cmd = [str(java_exe)]
        if user_data_dir is not None:
            cmd.append(f"-Duser.home={user_data_dir}")
        cmd.extend(
            [
                "-jar",
                str(jar_path),
                "-de",
                str(dsn_path),
                "-do",
                str(ses_path),
                "--gui.enabled=false",
                "--usage_and_diagnostic_data.disable_analytics=true",
                f"--router.autorouter.max_passes={int(max_passes)}",
                "--router.optimizer.enabled=false",
                "--router.autorouter.fallback_strategies=none",
            ]
        )
        return cmd

    cmd = [
        str(java_exe),
        "-jar",
        str(jar_path),
        "-de",
        str(dsn_path),
        "-do",
        str(ses_path),
        "-mp",
        str(int(max_passes)),
    ]
    if profile == "v2.0":
        cmd.extend(["--gui.enabled=false", "-da"])
    return cmd


def run_freerouting_cli(
    java_exe: str | Path,
    jar_path: str | Path,
    dsn_path: str | Path,
    ses_path: str | Path,
    *,
    max_passes: int = 25,
    timeout_sec: float = 300.0,
    cli_profile: str = "auto",
) -> dict[str, Any]:
    """Execute FreeRouting headlessly via subprocess with timeout and error diagnostics."""
    min_java = required_java_major_for_jar(jar_path)
    with tempfile.TemporaryDirectory(prefix="freerouting_home_") as tmp_home:
        cmd = build_freerouting_cmd(
            java_exe,
            jar_path,
            dsn_path,
            ses_path,
            max_passes=max_passes,
            cli_profile=cli_profile,
            user_data_dir=tmp_home,
        )
        sub_env = dict(os.environ)
        sub_env["APPDATA"] = tmp_home
        sub_env["LOCALAPPDATA"] = tmp_home
        sub_env["USERPROFILE"] = tmp_home
        sub_env["HOME"] = tmp_home
        try:
            proc = subprocess.run(  # nosec B603 - explicit list args, shell=False, runs user-installed FreeRouting JAR
                cmd,
                timeout=float(timeout_sec),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                env=sub_env,
            )
        except subprocess.TimeoutExpired as exc:
            return {
                "ok": False,
                "returncode": None,
                "timed_out": True,
                "cmd": cmd,
                "error": (
                    f"FreeRouting timed out after {timeout_sec}s; "
                    "try increasing --timeout-sec or reducing --max-passes."
                ),
                "stdout_tail": (exc.stdout or "").splitlines()[-10:] if isinstance(exc.stdout, str) else [],
                "stderr_tail": (exc.stderr or "").splitlines()[-10:] if isinstance(exc.stderr, str) else [],
            }
        except OSError as exc:
            return {
                "ok": False,
                "returncode": None,
                "timed_out": False,
                "cmd": cmd,
                "error": f"Failed to launch Java/FreeRouting: {exc}",
                "stdout_tail": [],
                "stderr_tail": [],
            }

    stdout_str = proc.stdout or ""
    stderr_str = proc.stderr or ""
    combined = f"{stderr_str}\n{stdout_str}"
    ses_exists = Path(ses_path).is_file()

    error_msg: str | None = None
    if "UnsupportedClassVersionError" in combined:
        error_msg = (
            "Java runtime is too old for this freerouting.jar (UnsupportedClassVersionError). "
            f"Install Java {min_java}+ and retry."
        )
    elif proc.returncode != 0:
        error_msg = f"FreeRouting exited with code {proc.returncode}."
    elif not ses_exists:
        error_msg = f"FreeRouting exited 0 but did not produce output session file: {ses_path}"

    pass_nums = [int(m.group(1)) for m in re.finditer(r"Auto-?routing\s+pass\s+#?(\d+)", combined, re.IGNORECASE)]
    if not pass_nums:
        pass_nums = [int(m.group(1)) for m in re.finditer(r"(?:pass(?:es)?\s*[:#]?\s*)(\d+)", combined, re.IGNORECASE)]
    passes_observed = max(pass_nums) if pass_nums else None
    fixable_match = re.search(r"(\d+)\s+potentially\s+fixable\s+violation", combined, re.IGNORECASE)
    preexist_match = re.search(r"Board\s+has\s+(\d+)\s+pre-existing\s+clearance\s+violation", combined, re.IGNORECASE)
    fixable_startup_violations = int(fixable_match.group(1)) if fixable_match else 0
    preexisting_clearance_violations = int(preexist_match.group(1)) if preexist_match else 0
    startup_violations = [
        line.strip()
        for line in combined.splitlines()
        if re.search(r"(?:clearance\s+violation|unconnected|drc\s+error|startup\s+violation)", line, re.IGNORECASE)
    ][:20]

    return {
        "ok": proc.returncode == 0 and ses_exists and error_msg is None,
        "returncode": proc.returncode,
        "timed_out": False,
        "cmd": cmd,
        "error": error_msg,
        "passes_observed": passes_observed,
        "startup_violations": startup_violations,
        "fixable_startup_violations": fixable_startup_violations,
        "preexisting_clearance_violations": preexisting_clearance_violations,
        "stdout_tail": stdout_str.strip().splitlines()[-10:] if stdout_str.strip() else [],
        "stderr_tail": stderr_str.strip().splitlines()[-10:] if stderr_str.strip() else [],
    }


def _lazy_polish_pcb_ast(
    pcb_root: list,
    *,
    chamfer_mm: float = 0.5,
    max_bend_angle_deg: float = 92.0,
    respect_locked: bool = True,
    split_junctions: bool = True,
) -> dict[str, Any]:
    if __package__ == "scripts":
        from ._routing.polish import polish_pcb_ast
    else:
        from _routing.polish import polish_pcb_ast
    return polish_pcb_ast(
        pcb_root,
        chamfer_mm=chamfer_mm,
        max_bend_angle_deg=max_bend_angle_deg,
        respect_locked=respect_locked,
        split_junctions=split_junctions,
    )


def _load_contract(spec_path: Path | None) -> dict[str, Any] | None:
    if spec_path is None:
        return None
    data = json.loads(spec_path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"Contract spec must be a JSON object: {spec_path}")
    return data


def _resolve_routing_options(
    args: argparse.Namespace,
    contract: dict[str, Any] | None,
) -> tuple[int, float, str, bool, float]:
    routing_cfg = (contract or {}).get("routing")
    if not isinstance(routing_cfg, dict):
        routing_cfg = {}
    fr_cfg = routing_cfg.get("freerouting")
    if not isinstance(fr_cfg, dict):
        fr_cfg = {}

    max_passes = args.max_passes if args.max_passes is not None else int(fr_cfg.get("max_passes", 25))
    timeout_sec = args.timeout_sec if args.timeout_sec is not None else float(fr_cfg.get("timeout_sec", 300.0))
    cli_profile = args.cli_profile if args.cli_profile is not None else str(fr_cfg.get("cli_profile", "auto"))
    if args.polish is True:
        use_polish = True
    elif args.polish is False:
        use_polish = False
    else:
        use_polish = bool(routing_cfg.get("polish_45deg", False))
    chamfer_mm = args.chamfer_mm if args.chamfer_mm is not None else float(routing_cfg.get("chamfer_mm", 0.5))
    return max_passes, timeout_sec, cli_profile, use_polish, chamfer_mm


def _emit_output(payload: dict[str, Any], *, as_json: bool, out_json: Path | None, dry_run: bool) -> None:
    if out_json is not None and not dry_run:
        write_utf8_no_bom(out_json, json.dumps(payload, indent=2) + "\n")
    if as_json:
        print(json.dumps(payload, indent=2))


def _export_dsn_cli(args, pcb_root, contract):
    try:
        dsn_text, dsn_meta = export_pcb_to_dsn(
            pcb_root,
            pcb_path=args.pcb,
            contract=contract,
            protect_existing=args.protect_existing,
            ripup_unlocked=args.ripup_unlocked,
        )
    except ValueError as exc:
        print(f"[FAIL] DSN export failed: {exc}", file=sys.stderr)
        return 1
    if not args.dry_run:
        write_utf8_no_bom(args.export_dsn, dsn_text)
    payload = {
        "status": "dry_run" if args.dry_run else "ok",
        "mode": "export_dsn",
        "pcb": str(args.pcb),
        "dsn_path": str(args.export_dsn),
        "dsn_meta": dsn_meta,
    }
    _emit_output(payload, as_json=args.json, out_json=args.out_json, dry_run=args.dry_run)
    if not args.json:
        tag = "DRY-RUN" if args.dry_run else "OK"
        print(
            f"[{tag}] Exported Specctra DSN -> {args.export_dsn} "
            f"(nets={dsn_meta['nets_exported']}, keepouts={dsn_meta['keepouts_exported']}, "
            f"wires={dsn_meta['wires_exported']})"
        )
    return 0


def _import_ses_cli(args, pcb_root, out_pcb, use_polish, chamfer_mm):
    if not args.import_ses.is_file():
        print(f"[FAIL] Specctra .ses file not found: {args.import_ses}", file=sys.stderr)
        return 1
    try:
        ses_text = args.import_ses.read_text(encoding="utf-8-sig")
        imp_summary = import_ses_into_pcb(
            pcb_root,
            ses_text,
            keep_locked=not args.include_locked,
            replace_routed_nets=True,
        )
        polish_summary: dict[str, Any] | None = None
        if use_polish:
            polish_summary = _lazy_polish_pcb_ast(
                pcb_root,
                chamfer_mm=chamfer_mm,
                max_bend_angle_deg=92.0,
                respect_locked=not args.include_locked,
                split_junctions=True,
            )
    except (OSError, ValueError, ImportError) as exc:
        print(f"[FAIL] SES import failed: {exc}", file=sys.stderr)
        return 1

    bak_path: Path | None = None
    if not args.dry_run:
        if not args.no_backup:
            bak_path = backup_file(out_pcb)
        write_utf8_no_bom(out_pcb, dump_sexp(pcb_root) + "\n")

    payload = {
        "status": "dry_run" if args.dry_run else "ok",
        "mode": "import_ses",
        "pcb": str(args.pcb),
        "ses_path": str(args.import_ses),
        "out_pcb": str(out_pcb),
        "backup_path": str(bak_path) if bak_path else None,
        "import_summary": imp_summary,
        "polish_summary": polish_summary,
    }
    _emit_output(payload, as_json=args.json, out_json=args.out_json, dry_run=args.dry_run)
    if not args.json:
        tag = "DRY-RUN" if args.dry_run else "OK"
        print(
            f"[{tag}] Imported Specctra SES -> {out_pcb} "
            f"(nets={imp_summary['nets_imported']}, segs=+{imp_summary['segments_added']}, "
            f"vias=+{imp_summary['vias_added']}, locked_kept={imp_summary['locked_preserved']})"
        )
    return 0


def _apply_route_session(args, pcb_root, out_pcb, use_polish, chamfer_mm, dsn_path, ses_path, dsn_meta, run_res):
    try:
        ses_text = ses_path.read_text(encoding="utf-8-sig")
        imp_summary = import_ses_into_pcb(
            pcb_root,
            ses_text,
            keep_locked=not args.include_locked,
            replace_routed_nets=True,
        )
        polish_summary = None
        if use_polish:
            polish_summary = _lazy_polish_pcb_ast(
                pcb_root,
                chamfer_mm=chamfer_mm,
                max_bend_angle_deg=92.0,
                respect_locked=not args.include_locked,
                split_junctions=True,
            )
    except (OSError, ValueError, ImportError) as exc:
        print(f"[FAIL] Post-routing import failed: {exc}", file=sys.stderr)
        return 1

    if dsn_meta["nets_exported"] > 0 and imp_summary["nets_imported"] == 0:
        err_msg = (
            f"FreeRouting imported 0 of {dsn_meta['nets_exported']} exported net(s); "
            "refusing to report success (check DSN pin syntax or FreeRouting logs)."
        )
        payload = {
            "status": "failed",
            "mode": "end_to_end",
            "pcb": str(args.pcb),
            "dsn_path": str(dsn_path),
            "ses_path": str(ses_path),
            "dsn_meta": dsn_meta,
            "freerouting": run_res,
            "import_summary": imp_summary,
            "error": err_msg,
        }
        _emit_output(payload, as_json=args.json, out_json=args.out_json, dry_run=False)
        if not args.json:
            print(f"[FAIL] {err_msg}", file=sys.stderr)
        return 1

    bak_path = None if args.no_backup else backup_file(out_pcb)
    write_utf8_no_bom(out_pcb, dump_sexp(pcb_root) + "\n")

    payload = {
        "status": "ok",
        "mode": "end_to_end",
        "pcb": str(args.pcb),
        "out_pcb": str(out_pcb),
        "backup_path": str(bak_path) if bak_path else None,
        "dsn_path": str(dsn_path),
        "ses_path": str(ses_path),
        "dsn_meta": dsn_meta,
        "freerouting": run_res,
        "import_summary": imp_summary,
        "polish_summary": polish_summary,
    }
    _emit_output(payload, as_json=args.json, out_json=args.out_json, dry_run=False)
    if not args.json:
        print(
            f"[OK] FreeRouting completed -> {out_pcb} "
            f"(nets={imp_summary['nets_imported']}, segs=+{imp_summary['segments_added']}, "
            f"vias=+{imp_summary['vias_added']}, locked_kept={imp_summary['locked_preserved']})"
        )
    return 0


def _route_end_to_end(args, pcb_root, contract, out_pcb, max_passes, timeout_sec, cli_profile, use_polish, chamfer_mm):
    # End-to-end mode: export .dsn -> invoke FreeRouting -> import .ses (-> optional polish)
    dsn_path = args.dsn or args.pcb.with_suffix(".dsn")
    ses_path = args.ses or args.pcb.with_suffix(".ses")

    try:
        dsn_text, dsn_meta = export_pcb_to_dsn(
            pcb_root,
            pcb_path=args.pcb,
            contract=contract,
            protect_existing=args.protect_existing,
            ripup_unlocked=args.ripup_unlocked,
        )
    except ValueError as exc:
        print(f"[FAIL] DSN export failed: {exc}", file=sys.stderr)
        return 1

    if not args.dry_run:
        write_utf8_no_bom(dsn_path, dsn_text)

    env = check_freerouting_env(explicit_java=args.java, explicit_jar=args.jar)
    if not env["ready"]:
        hints = [
            f"For zero-Java built-in routing, run: python scripts/route_astar.py --pcb {args.pcb}",
            f"For FreeRouting v2.6+, install Java 25+ (or Java {MIN_JAVA_MAJOR_VERSION}+ for v{RECOMMENDED_FREEROUTING_VERSION}) from {UPSTREAM_RELEASES_URL}.",
            "Set FREEROUTING_JAR=/path/to/freerouting.jar (or pass --jar).",
            f"Or import {dsn_path} in KiCad PCB Editor / FreeRouting GUI, save {ses_path}, and run: python scripts/route_freerouting.py --pcb {args.pcb} --import-ses {ses_path}",
            f"For bus/point-to-point routing without Java, use scripts/route_corridor.py --pcb {args.pcb}.",
        ]
        payload = {
            "status": "skipped_missing_tool",
            "mode": "end_to_end",
            "pcb": str(args.pcb),
            "dsn_path": str(dsn_path),
            "dsn_exported": not args.dry_run,
            "dsn_meta": dsn_meta,
            "env": env,
            "hints": hints,
        }
        _emit_output(payload, as_json=args.json, out_json=args.out_json, dry_run=args.dry_run)
        if not args.json:
            print(f"[SKIP] FreeRouting prerequisites missing; exported DSN -> {dsn_path}" if not args.dry_run else f"[SKIP] FreeRouting prerequisites missing (dry-run; would export DSN -> {dsn_path})")
            for reason in env["missing_reasons"]:
                print(f"  - {reason}")
            for hint in hints:
                print(f"  Hint: {hint}")
        return 0 if args.allow_missing else 2

    if args.dry_run:
        planned_cmd = build_freerouting_cmd(
            env["java_path"],
            env["freerouting_jar"],
            dsn_path,
            ses_path,
            max_passes=max_passes,
            cli_profile=cli_profile,
        )
        payload = {
            "status": "dry_run",
            "mode": "end_to_end",
            "pcb": str(args.pcb),
            "out_pcb": str(out_pcb),
            "dsn_path": str(dsn_path),
            "ses_path": str(ses_path),
            "planned_cmd": planned_cmd,
            "polish": use_polish,
            "chamfer_mm": chamfer_mm,
            "dsn_meta": dsn_meta,
            "env": env,
        }
        _emit_output(payload, as_json=args.json, out_json=args.out_json, dry_run=True)
        if not args.json:
            print(f"[DRY-RUN] Planned FreeRouting command: {' '.join(planned_cmd)}")
        return 0

    run_res = run_freerouting_cli(
        env["java_path"],
        env["freerouting_jar"],
        dsn_path,
        ses_path,
        max_passes=max_passes,
        timeout_sec=timeout_sec,
        cli_profile=cli_profile,
    )
    if not run_res["ok"]:
        payload = {
            "status": "error",
            "mode": "end_to_end",
            "pcb": str(args.pcb),
            "dsn_path": str(dsn_path),
            "ses_path": str(ses_path),
            "freerouting": run_res,
            "dsn_meta": dsn_meta,
        }
        _emit_output(payload, as_json=args.json, out_json=args.out_json, dry_run=False)
        if not args.json:
            print(f"[FAIL] {run_res.get('error') or 'FreeRouting execution failed.'}", file=sys.stderr)
            for line in run_res.get("stderr_tail") or ():
                print(f"  stderr: {line}", file=sys.stderr)
        return 1

    return _apply_route_session(args, pcb_root, out_pcb, use_polish, chamfer_mm, dsn_path, ses_path, dsn_meta, run_res)


def _route_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Export KiCad PCB to Specctra .dsn, run headless FreeRouting, and import .ses."
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--check", action="store_true", help="Check Java 17+ and freerouting.jar availability")
    mode_group.add_argument("--export-dsn", type=Path, default=None, help="Export .kicad_pcb to Specctra .dsn only")
    mode_group.add_argument("--import-ses", type=Path, default=None, help="Import Specctra .ses into .kicad_pcb only")

    parser.add_argument("--pcb", type=Path, default=None, help="Input .kicad_pcb path")
    parser.add_argument("--spec", type=Path, default=None, help="Optional Hardware Contract JSON (design.json)")
    parser.add_argument("--out-pcb", type=Path, default=None, help="Output .kicad_pcb path (default: overwrite --pcb)")
    parser.add_argument("--dsn", type=Path, default=None, help="Specctra .dsn path (default: alongside --pcb)")
    parser.add_argument("--ses", type=Path, default=None, help="Specctra .ses path (default: alongside --pcb)")
    parser.add_argument("--java", default=None, help="Explicit path to java executable")
    parser.add_argument("--jar", default=None, help="Explicit path to freerouting.jar")
    parser.add_argument("--max-passes", type=int, default=None, help="FreeRouting max optimization passes (-mp)")
    parser.add_argument("--timeout-sec", type=float, default=None, help="FreeRouting subprocess timeout in seconds")
    parser.add_argument(
        "--cli-profile",
        choices=_VALID_CLI_PROFILES,
        default=None,
        help="FreeRouting CLI flag profile (auto, v1.9, v2.0, or v2.6)",
    )
    parser.add_argument(
        "--protect-existing",
        action="store_true",
        help="Mark all existing segments and vias as protected in .dsn",
    )
    parser.add_argument(
        "--ripup-unlocked",
        action="store_true",
        help="Omit unlocked segments and vias from .dsn so FreeRouting re-routes them",
    )
    parser.add_argument(
        "--include-locked",
        action="store_true",
        help="Allow replacing/polishing locked tracks on .ses import (disables locked protection)",
    )
    polish_grp = parser.add_mutually_exclusive_group()
    polish_grp.add_argument("--polish", dest="polish", action="store_true", default=None, help="Run 45-degree polish after import")
    polish_grp.add_argument("--no-polish", dest="polish", action="store_false", help="Skip 45-degree polish even if enabled in --spec")
    parser.add_argument("--chamfer-mm", type=float, default=None, help="Chamfer size (mm) when --polish is enabled")
    parser.add_argument(
        "--allow-missing",
        action="store_true",
        help="Exit 0 (with status='skipped_missing_tool') instead of 2 when Java/JAR is missing",
    )
    parser.add_argument("--dry-run", action="store_true", help="Plan actions without writing files or invoking Java")
    parser.add_argument("--no-backup", action="store_true", help="Do not create .bak before overwriting --out-pcb")
    parser.add_argument("--out-json", type=Path, default=None, help="Write structured JSON report to file")
    parser.add_argument("--json", action="store_true", help="Print structured JSON output to stdout")

    return parser


def main(argv: list[str] | None = None) -> int:
    args = _route_parser().parse_args(argv)

    if args.check:
        env = check_freerouting_env(explicit_java=args.java, explicit_jar=args.jar)
        payload = {"status": "ready" if env["ready"] else "missing_prerequisites", **env}
        _emit_output(payload, as_json=args.json, out_json=args.out_json, dry_run=args.dry_run)
        if not args.json:
            print(f"FreeRouting ready       : {env['ready']}")
            print(f"Java                    : {env['java_path'] or 'not found'} (major={env['java_major']})")
            print(f"FreeRouting JAR         : {env['freerouting_jar'] or 'not found'}")
            print(f"Recommended version     : v{env['recommended_version']} ({env['releases_url']})")
            for reason in env["missing_reasons"]:
                print(f"  [MISSING] {reason}")
        return 0

    if args.pcb is None:
        print("[FAIL] --pcb is required unless --check is specified.", file=sys.stderr)
        return 1
    if not args.pcb.is_file():
        print(f"[FAIL] PCB file not found: {args.pcb}", file=sys.stderr)
        return 1

    try:
        contract = _load_contract(args.spec)
        pcb_root = parse_sexp(args.pcb.read_text(encoding="utf-8-sig"))
        max_passes, timeout_sec, cli_profile, use_polish, chamfer_mm = _resolve_routing_options(args, contract)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 1

    out_pcb = args.out_pcb or args.pcb

    if args.export_dsn is not None:
        return _export_dsn_cli(args, pcb_root, contract)

    if args.import_ses is not None:
        return _import_ses_cli(args, pcb_root, out_pcb, use_polish, chamfer_mm)

    return _route_end_to_end(args, pcb_root, contract, out_pcb, max_passes, timeout_sec, cli_profile, use_polish, chamfer_mm)


if __name__ == "__main__":
    sys.exit(main())
