#!/usr/bin/env python3
"""Tests for v0.7.3 Step 4 (7.3C): --route-only entrypoint and 3-in-1 skill split."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from scripts import run_pipeline  # noqa: E402


class TestRouteOnlyAndSkills(unittest.TestCase):
    def test_route_only_routes_placed_pcb_without_modifying_source(self) -> None:
        pcb_text = (
            '(kicad_pcb (version 20240108) (generator "pcbnew") (generator_version "8.0")\n'
            '  (general (thickness 1.6))\n'
            '  (paper "A4")\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user) (39 "F.CrtYd" user))\n'
            '  (net 0 "") (net 1 "SIG_1")\n'
            '  (gr_rect (start 0 0) (end 30 20) (stroke (width 0.1) (type solid)) (fill none) (layer "Edge.Cuts"))\n'
            '  (footprint "Resistor_SMD:R_0402" (layer "F.Cu") (at 8 10 0)\n'
            '    (property "Reference" "R1" (at 0 -1.5 0) (layer "F.SilkS"))\n'
            '    (property "Value" "1k" (at 0 1.5 0) (layer "F.Fab"))\n'
            '    (pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "SIG_1"))\n'
            '  )\n'
            '  (footprint "Resistor_SMD:R_0402" (layer "F.Cu") (at 22 10 0)\n'
            '    (property "Reference" "R2" (at 0 -1.5 0) (layer "F.SilkS"))\n'
            '    (property "Value" "1k" (at 0 1.5 0) (layer "F.Fab"))\n'
            '    (pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "SIG_1"))\n'
            '  )\n'
            ')\n'
        )
        with tempfile.TemporaryDirectory() as td:
            src_pcb = Path(td) / "placed.kicad_pcb"
            out_dir = Path(td) / "routed_out"
            src_pcb.write_text(pcb_text, encoding="utf-8")
            before_bytes = src_pcb.read_bytes()

            rc = run_pipeline.main([
                "--route-only", str(src_pcb),
                "--out", str(out_dir),
                "--skip-preview",
                "--skip-kicad-cli",
            ])
            self.assertEqual(rc, 0)
            self.assertEqual(src_pcb.read_bytes(), before_bytes)
            out_pcb = out_dir / "placed.kicad_pcb"
            self.assertTrue(out_pcb.is_file())
            self.assertIn("(segment", out_pcb.read_text(encoding="utf-8"))
            self.assertTrue((out_dir / "reports" / "pipeline_report.json").is_file())
            self.assertTrue((out_dir / "reports" / "actionable_fixes.txt").is_file())
            rep = json.loads((out_dir / "reports" / "pipeline_report.json").read_text(encoding="utf-8"))
            self.assertEqual(rep["mode"], "route_only")
            self.assertTrue(rep["iron_laws"]["routed_100_percent"]["passed"])

    def test_modular_skills_and_plugin_manifest(self) -> None:
        plugin = json.loads((REPO_ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        market = json.loads((REPO_ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
        self.assertEqual(plugin["version"], "0.7.5")
        self.assertEqual(plugin["author"]["name"], "Asher0830")
        self.assertTrue(plugin["homepage"])
        self.assertTrue(plugin["repository"])
        self.assertEqual(plugin["license"], "MIT")
        self.assertEqual(market["plugins"][0]["version"], "0.7.5")
        self.assertTrue(market["metadata"]["description"].strip())
        self.assertTrue(market["plugins"][0]["repository"])
        for rel in ("./", "./skills/design", "./skills/audit", "./skills/route"):
            self.assertIn(rel, plugin["skills"])

        root_skill_md = (REPO_ROOT / "SKILL.md").read_text(encoding="utf-8")
        for token in (
            "name: kicad-hybrid-designer",
            "license: MIT",
            "compatibility:",
            'version: "0.7.5"',
        ):
            self.assertIn(token, root_skill_md)

        for readme_name in ("README.md", "README.zh-TW.md"):
            readme_text = (REPO_ROOT / readme_name).read_text(encoding="utf-8")
            for cmd in (
                "npx skills add Asher0830/kicad-hybrid-designer-skill",
                "/plugin install kicad-hybrid-designer@kicad-hybrid-designer-skill",
                "gemini skills install https://github.com/Asher0830/kicad-hybrid-designer-skill.git",
            ):
                self.assertIn(cmd, readme_text, msg=f"{cmd} missing in {readme_name}")

        design_md = (REPO_ROOT / "skills" / "design" / "SKILL.md").read_text(encoding="utf-8")
        audit_md = (REPO_ROOT / "skills" / "audit" / "SKILL.md").read_text(encoding="utf-8")
        route_md = (REPO_ROOT / "skills" / "route" / "SKILL.md").read_text(encoding="utf-8")

        self.assertLessEqual(len(design_md.splitlines()), 150)
        self.assertLessEqual(len(audit_md.splitlines()), 120)
        self.assertLessEqual(len(route_md.splitlines()), 120)
        self.assertIn("Design Review", audit_md)
        self.assertIn("Do NOT Force All-Zero", audit_md)
        self.assertIn("--route-only", route_md)
        self.assertIn("--validate-only", design_md)


if __name__ == "__main__":
    unittest.main()
