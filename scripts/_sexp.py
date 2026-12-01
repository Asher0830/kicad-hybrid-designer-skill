#!/usr/bin/env python3
"""Shared KiCad S-expression AST parser, serializer, and tree helpers (stdlib only)."""

from __future__ import annotations

import importlib
import math
import sys
from typing import Any

# Bidirectional sys.modules aliasing so `import _sexp` (scripts/ on sys.path)
# and `import scripts._sexp` (repo root on sys.path) always share the exact
# same module object and QuotedStr class regardless of import order.
_THIS_MOD = sys.modules[__name__]
if __name__ == "scripts._sexp":
    sys.modules.setdefault("_sexp", _THIS_MOD)
elif __name__ == "_sexp":
    if "scripts" not in sys.modules:
        try:
            importlib.import_module("scripts")
        except ImportError:
            pass
    if "scripts" in sys.modules and not hasattr(sys.modules["scripts"], "_sexp"):
        setattr(sys.modules["scripts"], "_sexp", _THIS_MOD)
    sys.modules.setdefault("scripts._sexp", _THIS_MOD)

__all__ = [
    "QuotedStr",
    "parse_sexp",
    "parse_sexp_all",
    "dump_sexp",
    "format_sexp",
    "dump_sexp_all",
    "find_sub",
    "find_all_sub",
    "parse_xy",
    "is_gnd_name",
    "resolve_net_name",
]

_ESCAPES = {
    "n": "\n",
    "r": "\r",
    "t": "\t",
    '"': '"',
    "\\": "\\",
}

_NEEDS_QUOTE_CHARS = set('()"#;\\')


class QuotedStr(str):
    """str subclass marking atoms that were double-quoted in source S-expressions."""

    def __repr__(self) -> str:
        return f"QuotedStr({super().__repr__()})"


def parse_sexp_all(text: str) -> list[list]:
    """Parse all top-level KiCad S-expression forms into nested Python lists."""
    if text.startswith("\ufeff"):
        text = text.lstrip("\ufeff")

    stack: list[list] = [[]]
    i = 0
    n = len(text)

    while i < n:
        c = text[i]
        if c in " \t\r\n":
            i += 1
        elif c in ";#":
            nl = text.find("\n", i)
            if nl == -1:
                break
            i = nl + 1
        elif c == "(":
            new_list: list = []
            stack[-1].append(new_list)
            stack.append(new_list)
            i += 1
        elif c == ")":
            if len(stack) <= 1:
                raise ValueError(f"Unbalanced parentheses: unexpected ')' at index {i}")
            stack.pop()
            i += 1
        elif c == '"':
            j = i + 1
            buf: list[str] = []
            closed = False
            while j < n:
                ch = text[j]
                if ch == "\\":
                    if j + 1 >= n:
                        raise ValueError(f"Unterminated quoted string starting at index {i}")
                    esc = text[j + 1]
                    buf.append(_ESCAPES.get(esc, esc))
                    j += 2
                elif ch == '"':
                    closed = True
                    j += 1
                    break
                else:
                    buf.append(ch)
                    j += 1
            if not closed:
                raise ValueError(f"Unterminated quoted string starting at index {i}")
            stack[-1].append(QuotedStr("".join(buf)))
            i = j
        else:
            j = i
            while j < n and text[j] not in " \t\r\n()\";#":
                j += 1
            stack[-1].append(text[i:j])
            i = j

    if len(stack) != 1:
        raise ValueError("Unbalanced parentheses: unclosed '(' before end of input")

    return stack[0]


def parse_sexp(text: str) -> list:
    """Parse the first top-level S-expression form; return [] on empty/comment-only input."""
    forms = parse_sexp_all(text)
    return forms[0] if forms else []


def _escape_and_quote(s: str) -> str:
    escaped = (
        s.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def _format_atom(atom: Any) -> str:
    if isinstance(atom, QuotedStr):
        return _escape_and_quote(str(atom))
    if isinstance(atom, bool):
        return "true" if atom else "false"
    if isinstance(atom, int):
        return str(atom)
    if isinstance(atom, float):
        if not math.isfinite(atom):
            raise ValueError(f"Non-finite float in S-expression: {atom!r}")
        if atom == 0.0:
            return "0"
        formatted = f"{atom:.10f}".rstrip("0").rstrip(".")
        return "0" if formatted in ("", "-0") else formatted

    s = str(atom)
    if s == "" or any(ch.isspace() or ch in _NEEDS_QUOTE_CHARS for ch in s):
        return _escape_and_quote(s)
    return s


def dump_sexp(node: Any, indent: int = 0) -> str:
    """Serialize an S-expression AST back into KiCad UTF-8 S-expression text."""
    pad = "  " * indent
    if not isinstance(node, list):
        return f"{pad}{_format_atom(node)}"
    if not node:
        return f"{pad}()"
    if not any(isinstance(child, list) for child in node):
        inner = " ".join(_format_atom(child) for child in node)
        return f"{pad}({inner})"

    leading: list[str] = []
    idx = 0
    while idx < len(node) and not isinstance(node[idx], list):
        leading.append(_format_atom(node[idx]))
        idx += 1

    header = f"{pad}({' '.join(leading)}" if leading else f"{pad}("
    lines = [header]
    child_pad = "  " * (indent + 1)
    for child in node[idx:]:
        if isinstance(child, list):
            lines.append(dump_sexp(child, indent + 1))
        else:
            lines.append(f"{child_pad}{_format_atom(child)}")
    lines.append(f"{pad})")
    return "\n".join(lines)


format_sexp = dump_sexp


def dump_sexp_all(forms: list[list]) -> str:
    """Serialize multiple top-level S-expression forms separated by blank lines."""
    if not forms:
        return ""
    return "\n\n".join(dump_sexp(form) for form in forms)


def find_sub(node: list, tag: str) -> list | None:
    """Return the first direct child list whose tag equals `tag`, else None."""
    if not isinstance(node, list):
        return None
    for item in node:
        if isinstance(item, list) and item and item[0] == tag:
            return item
    return None


def find_all_sub(node: list, tag: str) -> list[list]:
    """Return all direct child lists whose tag equals `tag` (non-recursive)."""
    if not isinstance(node, list):
        return []
    return [item for item in node if isinstance(item, list) and item and item[0] == tag]


def parse_xy(sub: list | None) -> tuple[float, float] | None:
    """Extract `(x, y)` float coordinates from an S-expression node like `(at x y ...)`."""
    if not isinstance(sub, (list, tuple)) or len(sub) < 3:
        return None
    if isinstance(sub[1], bool) or isinstance(sub[2], bool):
        return None
    try:
        return float(sub[1]), float(sub[2])
    except (TypeError, ValueError):
        return None


def is_gnd_name(name: str) -> bool:
    """Return True if `name` represents a ground net (supports hierarchical `/Power/AGND`)."""
    if not name:
        return False
    base = str(name).upper().rsplit("/", 1)[-1]
    return (
        base == "GND"
        or base.startswith("GND")
        or base.endswith("GND")
        or base in ("VSS", "AVSS", "DVSS", "PVSS", "AGND", "DGND", "PGND", "SGND")
    )


def resolve_net_name(raw: str, nets: dict[int, str]) -> str:
    """Resolve a net index string (e.g. '1') via `nets` mapping, or return raw string."""
    if raw is None:
        return ""
    raw_str = str(raw)
    try:
        idx = int(raw_str)
        return str(nets.get(idx, raw_str))
    except (TypeError, ValueError):
        return raw_str
