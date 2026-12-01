# SPDX-License-Identifier: MPL-2.0
"""Pure inspection and rewrite rules for Go's `GOTMPDIR` in `~/.config/go/env`."""

from __future__ import annotations

from collections.abc import Sequence
import os
from typing import Final, TypedDict

from cst_core.domain.text import strip_ascii_blanks
from toolchains.domain.config import CANNOT_READ

GO_ENV_REL: Final = ".config/go/env"
DEFAULT_GO_GOTMPDIR: Final = f"{os.sep}tmp"


class GoEnvState(TypedDict):
    """Inspection of `GOTMPDIR` in `~/.config/go/env`."""

    path: str
    error: str
    value: str | None
    matches_want: bool
    add: str
    remove: str


def _split_lf_lines(text: str) -> list[str]:
    """Split TEXT strictly at '\\n' keeping line endings (unlike str.splitlines())."""
    if not text:
        return []
    chunks = text.split("\n")
    return [f"{ln}\n" for ln in chunks[:-1]] + ([chunks[-1]] if chunks[-1] else [])


def _find_gotmpdir_hits(lines: Sequence[str]) -> list[tuple[int, str]]:
    hits: list[tuple[int, str]] = []
    for idx, raw in enumerate(lines):
        stripped = raw.rstrip("\r\n")
        clean = strip_ascii_blanks(stripped)
        if not clean or clean.startswith("#") or "=" not in stripped:
            continue
        key, _, val = stripped.partition("=")
        if strip_ascii_blanks(key) == "GOTMPDIR":
            hits.append((idx, val))
    return hits


def go_tmpdir_state(path: str, text: str | None, wanted: str) -> GoEnvState:
    """Inspect `GOTMPDIR` in `text` (from `~/.config/go/env`) against `wanted` ('' when off)."""
    st: GoEnvState = {
        "path": path,
        "error": "",
        "value": None,
        "matches_want": False,
        "add": "",
        "remove": "",
    }
    if text is None:
        st["error"] = CANNOT_READ
        return st

    lines = _split_lf_lines(text)
    hits = _find_gotmpdir_hits(lines)

    if len(hits) > 1:
        st["error"] = "has multiple GOTMPDIR lines"
        return st

    if not hits:
        if wanted:
            sep = "\n" if text and not text.endswith("\n") else ""
            st["add"] = f"{text}{sep}GOTMPDIR={wanted}\n"
        return st

    idx, value = hits[0]
    st["value"] = value
    if wanted:
        st["matches_want"] = value == wanted
    elif value == DEFAULT_GO_GOTMPDIR:
        st["remove"] = "".join(ln for i, ln in enumerate(lines) if i != idx)
    return st
