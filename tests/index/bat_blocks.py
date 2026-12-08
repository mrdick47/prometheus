"""Static check for cmd.exe parenthesized blocks in .bat files.

cmd parses a whole ``( ... )`` block before running it. Inside a block, an unescaped
``)`` in echoed text ends the block early, and ``& | < >`` act as command separators or
redirections unless escaped with ``^`` (or quoted). This scanner tracks block depth line by
line and reports those problems.
"""
from __future__ import annotations

import re

_ECHO = re.compile(r"^@?echo(?=$|[\s.:/\\(])", re.I)
_REM = re.compile(r"^(@?rem(\s|$)|::)", re.I)


def scan_bat(text: str) -> list[str]:
    """Return a list of problems (``line N: ...``). Empty list = OK."""
    problems: list[str] = []
    depth = 0
    for no, raw in enumerate(text.replace("\r\n", "\n").split("\n"), 1):
        line = raw.strip()
        if not line:
            continue
        if _REM.match(line):
            # a rem inside a block: its ) still closes the block
            if depth > 0:
                for ch, esc in _chars(line):
                    if ch in "()" and not esc:
                        problems.append(f"line {no}: unescaped {ch!r} in rem inside a block")
            continue
        # walk the line, splitting into statements
        stmt = ""
        i = 0
        in_quote = False
        chars = list(line)
        while i < len(chars):
            ch = chars[i]
            if ch == "^" and not in_quote and i + 1 < len(chars):
                stmt += ch + chars[i + 1]
                i += 2
                continue
            if ch == '"':
                in_quote = not in_quote
                stmt += ch
                i += 1
                continue
            if not in_quote and ch in "()" and _ECHO.match(stmt.strip()) and depth > 0:
                # echo text inside a block is checked once, at the end of the statement
                # (_check_statement); cmd reads an unescaped ) there as the end of the block
                stmt += ch
                i += 1
                continue
            if not in_quote and ch in "()":
                # the for-set parentheses: for %%A in (...) -- not a block
                if ch == "(" and _is_for_set(stmt):
                    j = _match_paren(chars, i)
                    stmt += "".join(chars[i:j + 1])
                    i = j + 1
                    continue
                _check_statement(stmt, depth, no, problems)
                if ch == "(":
                    depth += 1
                else:
                    if depth == 0:
                        problems.append(f"line {no}: ')' closes a block that was never opened")
                    depth = max(depth - 1, 0)
                stmt = ""
                i += 1
                continue
            if not in_quote and ch in "&|" and depth > 0 and _ECHO.match(stmt.strip()):
                problems.append(f"line {no}: unescaped {ch!r} in echo text inside a block: "
                                f"{stmt.strip()}")
            if not in_quote and ch in "&|":
                _check_statement(stmt, depth, no, problems)
                stmt = ""
                i += 1
                if i < len(chars) and chars[i] == ch:
                    i += 1
                continue
            stmt += ch
            i += 1
        _check_statement(stmt, depth, no, problems)
    if depth != 0:
        problems.append(f"unclosed block at end of file (depth {depth})")
    return problems


def _chars(s: str):
    i = 0
    in_quote = False
    while i < len(s):
        ch = s[i]
        if ch == "^" and not in_quote and i + 1 < len(s):
            yield s[i + 1], True
            i += 2
            continue
        if ch == '"':
            in_quote = not in_quote
            yield ch, False
            i += 1
            continue
        yield ch, in_quote
        i += 1


def _is_for_set(stmt: str) -> bool:
    return bool(re.search(r"\bin\s*$", stmt, re.I)) and bool(re.match(r"^\s*@?for\b", stmt, re.I))


def _match_paren(chars: list[str], start: int) -> int:
    d = 0
    i = start
    in_quote = False
    while i < len(chars):
        ch = chars[i]
        if ch == "^" and not in_quote:
            i += 2
            continue
        if ch == '"':
            in_quote = not in_quote
        elif not in_quote and ch == "(":
            d += 1
        elif not in_quote and ch == ")":
            d -= 1
            if d == 0:
                return i
        i += 1
    return len(chars) - 1


def _check_statement(stmt: str, depth: int, no: int, problems: list[str]) -> None:
    s = stmt.strip()
    if depth == 0 or not s:
        return
    m = _ECHO.match(s)
    if not m:
        return
    payload = s[m.end():]
    if payload.startswith("."):
        payload = payload[1:]
    for ch, safe in _chars(payload):
        if safe:
            continue
        if ch in "()&|<>":
            problems.append(f"line {no}: unescaped {ch!r} in echo text inside a block: {s}")
