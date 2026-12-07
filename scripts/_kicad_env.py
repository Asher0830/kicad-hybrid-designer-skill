#!/usr/bin/env python3
"""Shared KiCad CLI discovery helper (stdlib only)."""

from __future__ import annotations

import glob
import shutil
import subprocess  # nosec B404 - invokes kicad-cli --help with explicit list args (shell=False)
from pathlib import Path

_DRC_REFILL_FLAG_CACHE: dict[str, str | None] = {}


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
        matches = sorted(glob.glob(pat), reverse=True)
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
            for cand in sorted(frameworks_dir.glob("Python.framework/Versions/*/bin/python3"), reverse=True):
                if cand.is_file():
                    return str(cand)

    patterns = [
        r"C:\Program Files\KiCad\*\bin\python.exe",
        r"C:\Users\*\AppData\Local\Programs\KiCad\*\bin\python.exe",
        "/Applications/KiCad/KiCad.app/Contents/Frameworks/Python.framework/Versions/*/bin/python3",
        "/Applications/KiCad*/KiCad.app/Contents/Frameworks/Python.framework/Versions/*/bin/python3",
    ]
    for pat in patterns:
        matches = sorted(glob.glob(pat), reverse=True)
        for cand in matches:
            if Path(cand).is_file():
                return cand
    return None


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
