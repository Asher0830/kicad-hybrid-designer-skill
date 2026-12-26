"""Validate all built-in subcircuit blocks in resources/blocks/."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from scripts._kicad_env import find_kicad_cli
from scripts._scaffold.contract import validate_and_normalize_contract
from scripts._scaffold.deep_validate import run_deep_validation

BLOCKS_DIR = Path(__file__).resolve().parents[1] / "resources" / "blocks"
NEW_V072_BLOCKS = ("usb_c_power_esd", "ldo_1v8_1v0", "can_rs485_transceiver")


def _minimal_contract_for_block(block_name: str) -> dict:
    return {
        "schema_version": 2,
        "project": f"block_smoke_{block_name}",
        "source_of_truth": "contract",
        "board": {
            "width_mm": 60.0,
            "height_mm": 45.0,
            "origin_mm": [0.0, 0.0],
            "thickness_mm": 1.6,
            "layers": 2,
            "outline": "rect",
        },
        "fab": {"mode": "jlcpcb-2l"},
        "blocks": [block_name],
        "components": [],
        "netclasses": {"POWER": ["GND"]},
    }


class TestBuiltinBlocks(unittest.TestCase):
    def test_all_builtin_blocks_expand_and_parse(self):
        block_files = sorted(BLOCKS_DIR.glob("*.json"))
        self.assertGreaterEqual(len(block_files), 11)
        for path in block_files:
            with self.subTest(block=path.stem):
                data = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(data.get("block_name"), path.stem)
                self.assertTrue(data.get("components"))
                with tempfile.TemporaryDirectory() as tmp:
                    spec = Path(tmp) / "design.json"
                    spec.write_text(json.dumps(_minimal_contract_for_block(path.stem)), encoding="utf-8")
                    contract = validate_and_normalize_contract(json.loads(spec.read_text(encoding="utf-8")), base_dir=tmp)
                    self.assertGreaterEqual(len(contract["components"]), len(data["components"]))
                    res = run_deep_validation(contract, no_kicad_lib=True)
                    errors = res.get("errors", [])
                    self.assertEqual(errors, [], f"{path.stem} failed deep validation: {errors}")

    def test_new_v072_blocks_scaffold_and_validate_with_kicad(self):
        kicad_cli = find_kicad_cli()
        if not kicad_cli:
            self.skipTest("kicad-cli not available")
        scripts_dir = Path(__file__).resolve().parents[1] / "scripts"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env = dict(os.environ)
            env["APPDATA"] = str(tmp_path / "kcfg")
            env["LOCALAPPDATA"] = str(tmp_path / "kcfg")
            env["KICAD_CONFIG_HOME"] = str(tmp_path / "kcfg")
            for block_name in NEW_V072_BLOCKS:
                with self.subTest(block=block_name):
                    spec = tmp_path / f"{block_name}.json"
                    out_dir = tmp_path / block_name
                    spec.write_text(json.dumps(_minimal_contract_for_block(block_name)), encoding="utf-8")
                    proc = subprocess.run(
                        [sys.executable, str(scripts_dir / "scaffold_kicad.py"),
                         "--contract", str(spec), "--out-dir", str(out_dir)],
                        capture_output=True, text=True, env=env, timeout=60,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
                    sch_files = list(out_dir.glob("*.kicad_sch"))
                    self.assertEqual(len(sch_files), 1)
                    erc_json = out_dir / "erc.json"
                    erc = subprocess.run(
                        [kicad_cli, "sch", "erc", "--format", "json", "-o", str(erc_json), str(sch_files[0])],
                        capture_output=True, text=True, env=env, timeout=60,
                    )
                    self.assertIn(erc.returncode, (0, 5), erc.stderr or erc.stdout)
                    self.assertTrue(erc_json.is_file())
