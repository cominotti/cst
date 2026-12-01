# SPDX-License-Identifier: MPL-2.0
"""Application helpers for `GOTMPDIR` in `~/.config/go/env` (`cst toolchains config`)."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

from toolchains.domain.common import NAME, tilde
from toolchains.domain.config import CANNOT_READ, ConfigLine, ConfigMark, ConfigView
from toolchains.domain.go_env import DEFAULT_GO_GOTMPDIR, GO_ENV_REL, go_tmpdir_state

if TYPE_CHECKING:
    from toolchains.domain.go_env import GoEnvState
    from toolchains.domain.prune import Settings
    from toolchains.ports import HomeFilesPort, RunOutputPort


def _wanted_gotmpdir(settings: Settings) -> str:
    val = settings.options.get("GO_GOTMPDIR", DEFAULT_GO_GOTMPDIR)
    return val if isinstance(val, str) else DEFAULT_GO_GOTMPDIR


def _configured_go_env_line(prog: str, shown: str, st: GoEnvState, verb: ConfigView, wanted: str) -> ConfigLine:
    value = st["value"]
    if wanted:
        if st["matches_want"]:
            return (ConfigMark.OK, shown, f"GOTMPDIR={wanted} (short-lived Go temps stay in tmpfs)")
        if value is not None:
            return (ConfigMark.KEEP, shown, f"GOTMPDIR={value} is yours: left as it is")
        hint = "" if verb == ConfigView.PLAN else f" (missing: {prog} config apply)"
        return (ConfigMark.WRITE, shown, f"GOTMPDIR={wanted}{hint}")
    if st["remove"]:
        hint = "" if verb == ConfigView.PLAN else f" (off: {prog} config apply)"
        return (ConfigMark.REMOVE, shown, f"remove CST's GOTMPDIR={DEFAULT_GO_GOTMPDIR} (GO_GOTMPDIR=off){hint}")
    if value is not None:
        return (ConfigMark.KEEP, shown, f"GOTMPDIR={value} is yours: left as it is")
    return (ConfigMark.OFF, shown, "GO_GOTMPDIR=off (GOTMPDIR unset)")


def go_env_lines(
    home: str,
    prog: str,
    files: HomeFilesPort,
    verb: ConfigView,
    settings: Settings | None,
) -> list[ConfigLine]:
    """Return plan or status ConfigLine(s) for `GOTMPDIR` in `~/.config/go/env`."""
    path = os.path.join(home, GO_ENV_REL)
    shown = tilde(path, home)
    if settings is None:
        return [(ConfigMark.UNKNOWN, shown, "settings could not be read: left as it is")]
    wanted = _wanted_gotmpdir(settings)
    st = go_tmpdir_state(path, files.read_settings(path), wanted)
    if st["error"]:
        msg = CANNOT_READ if st["error"] == CANNOT_READ else f"GOTMPDIR: the file {st['error']}"
        return [(ConfigMark.UNKNOWN, shown, msg)]
    return [_configured_go_env_line(prog, shown, st, verb, wanted)]


def _rewrite_go_env(files: HomeFilesPort, out: RunOutputPort, path: str, text: str, ok_msg: str) -> int:
    rw = files.rewrite(path, text)
    if rw.error:
        out.say(f"{NAME}: cannot write {path}: {rw.error}: left as it is", 3, err=True)
        return 1
    out.say(ok_msg)
    return 0


def go_env_apply(
    home: str,
    files: HomeFilesPort,
    out: RunOutputPort,
    settings: Settings | None,
) -> int:
    """Apply `GO_GOTMPDIR` to `~/.config/go/env` safely without overwriting user values."""
    if settings is None:
        return 0
    wanted = _wanted_gotmpdir(settings)
    path = os.path.join(home, GO_ENV_REL)
    st = go_tmpdir_state(path, files.read_settings(path), wanted)
    if st["error"]:
        msg = (
            f"{NAME}: cannot read {path}: left as it is"
            if st["error"] == CANNOT_READ
            else f"{NAME}: {path} {st['error']}: left as it is"
        )
        out.say(msg, 3, err=True)
        return 1
    if wanted:
        if st["matches_want"]:
            note = f"GOTMPDIR={wanted} already set"
        elif st["value"] is not None:
            note = f"GOTMPDIR={st['value']} is yours: left as it is"
        else:
            return _rewrite_go_env(files, out, path, st["add"], f"written:   {path} (GOTMPDIR={wanted})")
        out.say(f"kept:      {path} ({note})")
        return 0
    if st["remove"]:
        return _rewrite_go_env(files, out, path, st["remove"], f"removed:   {path} (GOTMPDIR={DEFAULT_GO_GOTMPDIR})")
    note = f"GOTMPDIR={st['value']} is yours: left as it is" if st["value"] is not None else "GO_GOTMPDIR=off"
    out.say(f"kept:      {path} ({note})")
    return 0
