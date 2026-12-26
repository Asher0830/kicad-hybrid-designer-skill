"""Keep implementation functions within the project's AST size limit."""
import ast
from pathlib import Path
import unittest


class TestFunctionLengths(unittest.TestCase):
    def test_runtime_functions_at_most_120_lines(self):
        repo = Path(__file__).resolve().parents[1]
        oversized = []
        for path in sorted((repo / "scripts").rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    size = node.end_lineno - node.lineno + 1
                    if size > 120:
                        oversized.append(f"{path.relative_to(repo)}:{node.lineno} {node.name} ({size})")
        self.assertFalse(oversized, "\n".join(oversized))
