# SPDX-License-Identifier: MPL-2.0
"""The composition root of cst-toolchains: what it reads of its environment (the
program's name in hints, the journal's stream, the fixed "now" of tests, the stop
of the re-run on the host, a test's systemctl stub), who runs it, its output mode,
its re-run on the host from a toolbox, and the session every command runs with: the
home, the adapters, and the targets and use cases built over them. The only module of
the package besides the adapters that imports an adapter.

toolchains/cli/ parses argv, asks this module for the session and runs one command.
"""

from __future__ import annotations

import dataclasses
import os
import sys
from typing import TYPE_CHECKING

from cst_core.adapters import SystemClockAdapter
from cst_core.adapters.runner import on_host_argv
from cst_core.adapters.runtime import program_argv
from cst_core.domain.errors import Refused, Usage
from cst_core.ports import WriteFailed
from toolchains.adapters.build_tree import CargoBuildTree
from toolchains.adapters.go_cache import GoCacheAdapter
from toolchains.adapters.home_files import HomeFiles, RunSummaries, ToolchainsLock, load_settings
from toolchains.adapters.processes import cargo_procs
from toolchains.adapters.program import (
    RunOutput,
    home_folder,
    in_container,
    journal_stdout,
    output_mode,
    real_user_is_root,
)
from toolchains.adapters.rustup import InstalledTools
from toolchains.adapters.sccache import SccacheInstaller
from toolchains.adapters.tmpfs import TmpfsHost
from toolchains.adapters.units import UserUnits, user_systemctl
from toolchains.adapters.uv import UvTool
from toolchains.application.auto import AutoTimer
from toolchains.application.config import ToolConfig
from toolchains.application.config_init import ToolConfigInit
from toolchains.application.go_build import GoBuild
from toolchains.application.status import ToolchainsStatus
from toolchains.application.prune import TargetPorts
from toolchains.application.python_uv import PythonUv
from toolchains.application.rust_build import RustBuild
from toolchains.application.tmpfs import TmpfsManager
from toolchains.domain.common import NAME, USAGE, ConfigError, ToolchainsAction
from toolchains.domain.prune import GO_BUILD, PYTHON_UV, RUST_BUILD, Limits
from toolchains.domain.tmpfs import TmpfsAction

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from toolchains.application.prune import Target
    from toolchains.domain.build import CargoProc
    from toolchains.domain.common import ParsedArgs, ToolchainsCommand
    from toolchains.domain.prune import Settings
    from toolchains.ports import (
        BuildTreePort,
        GoCachePort,
        HomeFilesPort,
        RunOutputPort,
        SccacheInstallerPort,
        TmpfsHostPort,
        UserUnitsPort,
        UvPort,
    )


@dataclasses.dataclass(frozen=True)
class Session:
    """What every command runs with: the home it works on, the run's "now", how
    hints name the program, the running program's entry point (its files are next
    to it), the run's bounds, and the adapters (the run lock among them)."""

    home: str
    now: float
    prog: str
    entry_file: str
    limits: Limits
    out: RunOutputPort
    units: UserUnitsPort
    lock: ToolchainsLock
    files: HomeFilesPort
    machine: TargetPorts
    sccache_installer: SccacheInstallerPort


@dataclasses.dataclass(frozen=True)
class Parts:
    """What a test gives instead of the real thing (None: the real one)."""

    limits: Limits | None = None
    units: Callable[[RunOutputPort], UserUnitsPort] | None = None
    procs: Callable[[], list[CargoProc]] | None = None
    tree: BuildTreePort | None = None
    uv: UvPort | None = None
    go: GoCachePort | None = None
    sccache_installer: SccacheInstallerPort | None = None
    tmpfs: TmpfsHostPort | None = None
    journal: bool | None = None


def prog_name() -> str:
    """How hints name the frontend ("cst toolchains" through cst)."""
    return os.environ.get("CST_PROG") or "cst toolchains"


def systemctl_program() -> str | None:
    """The stub a test runs instead of systemctl (CST_TOOLCHAINS_SYSTEMCTL), or None: the real one."""
    return os.environ.get("CST_TOOLCHAINS_SYSTEMCTL") or None


def set_output_mode(cmd: ToolchainsCommand, action: ToolchainsAction | None, *, plan: bool = False) -> None:
    """SIGPIPE at its default for a command that only reads (see adapters.program.output_mode)."""
    output_mode(cmd, action, plan=plan)


def run_by_root() -> bool:
    """The real user is root (the program refuses: it works on a user's home)."""
    return real_user_is_root()


def reexec_on_host(argv: Sequence[str], entry_file: str) -> int | None:
    """From a toolbox the processes of other containers cannot be inspected:
    the same program runs on the host (same home path), replacing this one.
    None when it runs here (on the host, or CST_TOOLCHAINS_HERE set); 1 when
    the host cannot be reached (said on stderr)."""
    if not in_container() or os.environ.get("CST_TOOLCHAINS_HERE", ""):
        return None
    try:
        spawn = on_host_argv([*program_argv(entry_file), *argv], {"CST_PROG": prog_name()})
        os.execvp(spawn[0], spawn)
    except OSError as e:
        print(f"{NAME}: cannot run on the host (flatpak-spawn: {e.strerror}); run it on the host", file=sys.stderr)
    return 1


def session(home_arg: str | None, entry_file: str, parts: Parts | None = None) -> Session:
    """The session of one command: --home (None: the user's), the adapters (PARTS: a test's)."""
    p = Parts() if parts is None else parts
    clock = SystemClockAdapter()
    home = home_folder(home_arg)
    now = float(os.environ.get("CST_TOOLCHAINS_NOW") or clock.now())
    prog = prog_name()
    journal = journal_stdout(os.environ.get("JOURNAL_STREAM", "")) if p.journal is None else p.journal
    out = RunOutput(home, journal=journal)
    limits = Limits() if p.limits is None else p.limits
    procs = cargo_procs if p.procs is None else p.procs
    tree = p.tree if p.tree is not None else CargoBuildTree(home, prog, limits, clock, procs=procs)
    uv = UvTool(home) if p.uv is None else p.uv
    go = GoCacheAdapter(home) if p.go is None else p.go
    machine = TargetPorts(tree, uv, go, RunSummaries(home, out), out, clock)
    units = UserUnits(out, lambda: user_systemctl(systemctl_program())) if p.units is None else p.units(out)
    lock = ToolchainsLock(home, out)
    sccache_installer = p.sccache_installer if p.sccache_installer is not None else SccacheInstaller(home)
    return Session(
        home,
        now,
        prog,
        entry_file,
        limits,
        out,
        units,
        lock,
        HomeFiles(home, entry_file, unit_path=units.unit_path),
        machine,
        sccache_installer,
    )


def settings(s: Session) -> Settings:
    """The checked settings (ConfigError on any bad line or value)."""
    return load_settings(s.home, s.entry_file)


def target(s: Session, checked: Settings | None, tid: str) -> Target:
    """A new target TID (its clock starts now) with its policy from CHECKED
    (None: bad settings; only location, check and status_lines work then).
    KeyError for an id of no target here (a target in SPECS that nothing builds)."""
    if tid == RUST_BUILD.id:
        rb = RustBuild(s.home, s.now, checked.rust if checked else None, s.machine, s.limits)
        if checked:
            rb.user_keys = checked.user_keys
        return rb
    if tid == PYTHON_UV.id:
        return PythonUv(s.home, s.now, checked.uv if checked else None, s.machine, s.limits)
    if tid == GO_BUILD.id:
        return GoBuild(s.home, s.now, checked.go if checked else None, s.machine, s.limits)
    raise KeyError(tid)


def run_tmpfs(args: ParsedArgs, entry_file: str, parts: Parts | None = None) -> int:
    """Run `cst toolchains tmpfs ...` with system mount host adapter."""
    p = Parts() if parts is None else parts
    journal = journal_stdout(os.environ.get("JOURNAL_STREAM", "")) if p.journal is None else p.journal
    out = RunOutput("/", journal=journal)
    host = p.tmpfs if p.tmpfs is not None else TmpfsHost(entry_file)
    act = args["action"]
    assert act is not None
    try:
        try:
            return TmpfsManager(host, out, prog_name()).run(TmpfsAction(act), user=args["user"], size_text=args["size"])
        except ConfigError as e:
            raise Usage(f"tmpfs {act}: {e}") from None
    except Usage as e:
        print(f"{NAME}: {e}\n{USAGE}", file=sys.stderr)
        return 2
    except (Refused, WriteFailed) as e:
        out.say(f"{NAME}: {e}", 3, err=True)
        return 1


def auto_timer(s: Session) -> AutoTimer:
    """auto on and auto off over the session's adapters."""
    return AutoTimer(
        s.home,
        s.prog,
        s.files,
        s.units,
        s.machine.state,
        s.out,
        lambda: settings(s),
        lambda checked, tid: target(s, checked, tid),
    )


def tool_config(s: Session) -> ToolConfig:
    """config plan and apply over the session's adapters."""
    return ToolConfig(s.home, s.prog, s.files, s.out, lambda: settings(s), s.sccache_installer)


def tool_config_init(s: Session) -> ToolConfigInit:
    """config init over the session's adapters."""
    return ToolConfigInit(s.home, s.prog, s.files, s.out)


def run_config(s: Session, target: ParsedArgs | ToolchainsAction) -> int:
    """Dispatch `config plan|apply` or `config init` from parsed CLI args or a `ToolchainsAction`."""
    if isinstance(target, ToolchainsAction):
        return tool_config(s).run(target)
    if target["action"] == ToolchainsAction.INIT:
        return tool_config_init(s).run(plan=target["plan"], force=target["force"])
    assert target["action"] is not None
    return tool_config(s).run(target["action"], target["lean"], target["sccache"])


def toolchains_status(s: Session) -> ToolchainsStatus:
    """status over the session's adapters."""
    return ToolchainsStatus(
        s.home,
        s.prog,
        s.out,
        s.files,
        s.machine.state,
        InstalledTools(s.home, s.limits),
        auto_timer(s),
        tool_config(s),
        lambda: settings(s),
        lambda checked, tid: target(s, checked, tid),
    )
