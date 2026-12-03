#!/usr/bin/env python3
"""Shared KiCad CLI discovery helper (stdlib only)."""

from __future__ import annotations

import glob
import shutil
from pathlib import Path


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
