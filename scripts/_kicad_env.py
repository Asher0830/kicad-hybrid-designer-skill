#!/usr/bin/env python3
"""Shared KiCad CLI discovery helper (stdlib only)."""

from __future__ import annotations

from contextvars import ContextVar
from functools import wraps
import glob
import re
import shutil
import subprocess  # nosec B404 - invokes kicad-cli with explicit list args (shell=False)
from pathlib import Path
from typing import Any

_DRC_REFILL_FLAG_CACHE: dict[str, str | None] = {}
_KICAD_VERSION_CACHE: dict[str, tuple[int, int, int] | None] = {}


_OFFLINE = ContextVar("kicad_offline", default=False)


def respect_offline_mode(func):
    """Keep format detection from starting KiCad in offline pipeline calls."""
    @wraps(func)
    def run(*args, **kwargs):
        token = _OFFLINE.set(_OFFLINE.get() or bool(kwargs.get("skip_kicad_cli")))
        try:
            return func(*args, **kwargs)
        finally:
            _OFFLINE.reset(token)
    return run


def _version_sort_key(path_str: str) -> tuple[tuple[int, ...], str]:
    """Sort paths so higher numeric versions (e.g., 10.0 > 9.0) sort first when reversed."""
    nums = tuple(int(tok) for tok in re.findall(r"\d+", path_str))
    return (nums, path_str)


def find_kicad_cli() -> str | None:
    """Locate kicad-cli on PATH or standard install locations across Windows, macOS, and Linux."""
    found = shutil.which("kicad-cli")
    if found:
        return found
    patterns = [
        # macOS standard KiCad.app bundles & Homebrew
        "/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli",
        "/Applications/KiCad*/KiCad.app/Contents/MacOS/kicad-cli",
        "/opt/homebrew/bin/kicad-cli",
        # Linux standard package & snap locations
        "/usr/bin/kicad-cli",
        "/usr/local/bin/kicad-cli",
        "/snap/bin/kicad-cli",
        # Windows standard & per-user installers
        r"C:\Program Files\KiCad\*\bin\kicad-cli.exe",
        r"C:\Users\*\AppData\Local\Programs\KiCad\*\bin\kicad-cli.exe",
    ]
    for pat in patterns:
        matches = sorted(glob.glob(pat), key=_version_sort_key, reverse=True)
        for cand in matches:
            if Path(cand).is_file():
                return cand
    return None


def find_kicad_python(kicad_cli: str | None = None) -> str | None:
    """Locate KiCad's bundled Python executable (with pcbnew) across Windows, macOS, and Linux."""
    if kicad_cli:
        cli_dir = Path(kicad_cli).resolve().parent
        for name in ("python.exe", "python3", "python"):
            cand = cli_dir / name
            if cand.is_file():
                return str(cand)
        # macOS bundle layout: KiCad.app/Contents/MacOS/kicad-cli -> Frameworks/Python.framework/...
        frameworks_dir = cli_dir.parent / "Frameworks"
        if frameworks_dir.is_dir():
            for cand in sorted(
                frameworks_dir.glob("Python.framework/Versions/*/bin/python3"),
                key=lambda p: _version_sort_key(str(p)),
                reverse=True,
            ):
                if cand.is_file():
                    return str(cand)

    patterns = [
        r"C:\Program Files\KiCad\*\bin\python.exe",
        r"C:\Users\*\AppData\Local\Programs\KiCad\*\bin\python.exe",
        "/Applications/KiCad/KiCad.app/Contents/Frameworks/Python.framework/Versions/*/bin/python3",
        "/Applications/KiCad*/KiCad.app/Contents/Frameworks/Python.framework/Versions/*/bin/python3",
    ]
    for pat in patterns:
        matches = sorted(glob.glob(pat), key=_version_sort_key, reverse=True)
        for cand in matches:
            if Path(cand).is_file():
                return cand
    return None


def detect_kicad_version(kicad_cli: str | None = None) -> tuple[int, int, int] | None:
    """Parse (major, minor, patch) from `kicad-cli --version` (cached)."""
    cli = kicad_cli if kicad_cli is not None else find_kicad_cli()
    if not cli:
        return None
    if cli in _KICAD_VERSION_CACHE:
        return _KICAD_VERSION_CACHE[cli]
    ver: tuple[int, int, int] | None = None
    try:
        proc = subprocess.run(  # nosec B603 - explicit list args, shell=False
            [cli, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=15.0,
        )
        if proc.returncode:
            return None
        out = f"{proc.stdout or ''}\n{proc.stderr or ''}"
        matches = re.findall(r"(?<!\d)(\d+)\.(\d+)(?:\.(\d+))?(?!\d)", out)
        # kicad-cli prints version on the last non-empty line; prefer matches with plausible KiCad major >= 6
        for m in reversed(matches):
            maj = int(m[0])
            if 6 <= maj <= 99:
                ver = (maj, int(m[1]), int(m[2] or 0))
                break
    except (OSError, subprocess.SubprocessError):
        ver = None
    _KICAD_VERSION_CACHE[cli] = ver
    return ver


def kicad_format_profile(major: int | None = None) -> dict[str, Any]:
    """Return native KiCad file format header & setup profile for KiCad 8/9/10.

    Defaults to KiCad 10 when no local `kicad-cli` is detected so freshly scaffolded
    boards open natively on KiCad 10 without legacy migration dialogs.
    """
    if major is None:
        detected = None if _OFFLINE.get() else detect_kicad_version()
        major = detected[0] if detected is not None else 10
    if major >= 10:
        return {
            "major": major,
            "pcb_version": 20260206,
            "sch_version": 20260306,
            "generator_version": "10.0",
            "tenting_style": "k10",
        }
    if major == 9:
        return {
            "major": 9,
            "pcb_version": 20241229,
            "sch_version": 20250114,
            "generator_version": "9.0",
            "tenting_style": "k9",
        }
    return {
        "major": 8,
        "pcb_version": 20240108,
        "sch_version": 20231120,
        "generator_version": "8.0",
        "tenting_style": "none",
    }


def detect_drc_refill_flag(kicad_cli: str) -> str | None:
    """Detect whether kicad-cli pcb drc supports --refill-zones or --refill-all-zones."""
    if kicad_cli in _DRC_REFILL_FLAG_CACHE:
        return _DRC_REFILL_FLAG_CACHE[kicad_cli]
    flag: str | None = None
    try:
        proc = subprocess.run(  # nosec B603 - explicit list args, shell=False
            [kicad_cli, "pcb", "drc", "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=15.0,
        )
        help_text = f"{proc.stdout or ''}\n{proc.stderr or ''}"
        if "--refill-zones" in help_text:
            flag = "--refill-zones"
        elif "--refill-all-zones" in help_text:
            flag = "--refill-all-zones"
    except (OSError, subprocess.SubprocessError):
        flag = None
    _DRC_REFILL_FLAG_CACHE[kicad_cli] = flag
    return flag
