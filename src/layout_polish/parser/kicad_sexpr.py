"""Minimal read-only S-expression reader for KiCad `.kicad_pcb` files.

Stdlib only. KiCad board files are one big S-expression
(`(kicad_pcb (version ...) (layers ...) (segment ...) ...)`); this module
turns the text into nested Python lists so `kicad_pcb.py` can extract the
copper constructs it understands.

Atoms stay raw strings -- numbers are converted at the extraction site,
so a malformed number fails loudly there instead of silently here.
Quoted strings support the `\"` and `\\` escapes KiCad writes; `;`
comments (not used by pcbnew, but legal S-expression) run to end of line.

Deliberate limits (counted, never silently dropped -- see
`kicad_pcb.KicadParseReport`):
- no reader macros, no dotted pairs: the KiCad format uses neither;
- unbalanced input raises `KicadSexprError` with a byte offset.
"""

from __future__ import annotations


class KicadSexprError(ValueError):
    """Unbalanced or malformed S-expression input."""


def tokenize(text: str) -> list[tuple[str, int]]:
    """Split S-expression text into `(kind, value, offset)` tokens.

    Kinds: `"("`, `")"`, `"atom"`, `"string"`. Offsets are byte offsets
    into `text` (for error messages only).
    """
    tokens: list[tuple[str, int]] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in " \t\r\n":
            i += 1
        elif ch == ";":
            while i < n and text[i] != "\n":
                i += 1
        elif ch == "(":
            tokens.append(("(", "(", i))
            i += 1
        elif ch == ")":
            tokens.append((")", ")", i))
            i += 1
        elif ch == '"':
            start = i
            i += 1
            buf: list[str] = []
            while True:
                if i >= n:
                    raise KicadSexprError(
                        f"unterminated string starting at offset {start}"
                    )
                c = text[i]
                if c == "\\" and i + 1 < n and text[i + 1] in '"\\':
                    buf.append(text[i + 1])
                    i += 2
                elif c == '"':
                    i += 1
                    break
                else:
                    buf.append(c)
                    i += 1
            tokens.append(("string", "".join(buf), start))
        else:
            start = i
            while i < n and text[i] not in " \t\r\n();\"":
                i += 1
            tokens.append(("atom", text[start:i], start))
    return tokens


def parse(text: str) -> list:
    """Parse S-expression text into nested lists (atoms are raw strings)."""
    tokens = tokenize(text)
    stack: list[list] = []
    root: list | None = None
    for kind, value, offset in tokens:
        if kind == "(":
            stack.append([])
        elif kind == ")":
            if not stack:
                raise KicadSexprError(f"unmatched ')' at offset {offset}")
            node = stack.pop()
            if stack:
                stack[-1].append(node)
            else:
                if root is not None:
                    raise KicadSexprError(
                        f"second top-level form at offset {offset}"
                    )
                root = node
        else:
            if not stack:
                raise KicadSexprError(f"atom outside any list at offset {offset}")
            stack[-1].append(value)
    if stack:
        raise KicadSexprError("unbalanced input: unclosed '(' at end of file")
    if root is None:
        raise KicadSexprError("empty input: no top-level form")
    return root


def head(node: object) -> str | None:
    """Head symbol of a list node (`(segment ...)` -> `"segment"`)."""
    if isinstance(node, list) and node and isinstance(node[0], str):
        return node[0]
    return None


def children(node: list, name: str) -> list[list]:
    """Direct child lists of `node` whose head is `name`, in file order."""
    return [c for c in node[1:] if isinstance(c, list) and head(c) == name]


def first_child(node: list, name: str) -> list | None:
    """First direct child list of `node` whose head is `name`, or None."""
    for c in node[1:]:
        if isinstance(c, list) and head(c) == name:
            return c
    return None


def child_atoms(node: list, name: str) -> list[str]:
    """Atom values of the first `(name a b ...)` child, excluding the head."""
    child = first_child(node, name)
    if child is None:
        return []
    return [a for a in child[1:] if isinstance(a, str)]
