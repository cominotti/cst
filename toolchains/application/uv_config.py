# SPDX-License-Identifier: MPL-2.0
"""Application helpers for uv's `link-mode = "clone"` in `~/.config/uv/uv.toml`."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

from toolchains.domain.common import NAME
from toolchains.domain.config import (
    CANNOT_READ,
    UV_CFG_REL,
    UV_HAS_LINK_MODE,
    UV_HAS_TABLE,
    UV_TEXT,
    ConfigLine,
    ConfigMark,
    ConfigView,
    ToolSettingState,
)

if TYPE_CHECKING:
    from toolchains.ports import HomeFilesPort, RunOutputPort


def uv_state(home: str, files: HomeFilesPort) -> tuple[str, ToolSettingState]:
    """Inspect `~/.config/uv/uv.toml` for `link-mode`."""
    path = os.path.join(home, UV_CFG_REL)
    text = files.read_settings(path)
    if text is None:
        return path, ToolSettingState.UNREADABLE
    if UV_HAS_LINK_MODE.search(text):
        return path, ToolSettingState.SET
    if UV_HAS_TABLE.search(text):
        return path, ToolSettingState.BY_HAND
    return path, ToolSettingState.WRITE


def uv_line(st: ToolSettingState, shown: str, verb: ConfigView, prog: str) -> ConfigLine:
    """Return the plan/status ConfigLine for uv's `link-mode`."""
    match st:
        case ToolSettingState.SET:
            return (ConfigMark.OK, shown, "link-mode already set")
        case ToolSettingState.BY_HAND:
            return (ConfigMark.BY_HAND, shown, 'has tables: add link-mode = "clone" at its top yourself')
        case ToolSettingState.WRITE:
            return (
                ConfigMark.WRITE,
                shown,
                'link-mode = "clone" (hardlinks cannot cross subvolumes)'
                + ("" if verb == ConfigView.PLAN else f" (missing: {prog} config apply)"),
            )
        case _:
            return (ConfigMark.UNKNOWN, shown, CANNOT_READ)


def uv_apply(files: HomeFilesPort, out: RunOutputPort, path: str, st: ToolSettingState) -> int:
    """Apply `link-mode = "clone"` to `~/.config/uv/uv.toml` safely."""
    if st == ToolSettingState.UNREADABLE:
        out.say(f"{NAME}: cannot read {path}: left as it is", 3, err=True)
        return 1
    if st == ToolSettingState.SET:
        out.say(f"kept:      {path} (link-mode already set)")
        return 0
    if st == ToolSettingState.BY_HAND:
        out.say(f'NOTE: {path} has tables: add link-mode = "clone" at its top by hand', 5, err=True)
        return 0
    err = files.append(path, UV_TEXT)
    if err:
        out.say(f"{NAME}: cannot write {path}: {err}: left as it is", 3, err=True)
        return 1
    out.say(f"written:   {path}")
    return 0
