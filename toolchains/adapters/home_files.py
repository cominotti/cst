# SPDX-License-Identifier: MPL-2.0
"""The files CST writes in the home folder: auto on's copies and units and the
sccache wrapper (through the installer and its record), the settings files
it appends to or rewrites, the run summaries of the targets and the run lock.
"""

from __future__ import annotations

import contextlib
import fcntl
import functools
import json
import os
import stat
import tomllib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from cst_core.ports import InstallRecordPort
    from toolchains.ports import RunOutputPort

from cst_core.adapters.files import (
    LocalFileSystemAdapter,
    open_regular_bytes,
    open_regular_text,
    owned_file_state_at,
    read_bytes,
    read_text,
    unit_file_state_at,
    write_atomic,
)
from cst_core.adapters.install import JsonInstallRecord, program_installer
from cst_core.adapters.runtime import install_payload
from cst_core.application.install import InstallService, Placement, record_file
from cst_core.application.user_units import RecordedUnitCopies
from cst_core.domain.errors import Refused
from cst_core.domain.shapes import json_object, parse_json, parse_toml
from cst_core.domain.files import OwnedState, UnitFileState, WholeFileState
from cst_core.domain.install import INSTALL_MANIFEST, Component, GeneratedKind, Owner, expand_dest, manifest_by_src
from cst_core.domain.units import user_unit_dir
from cst_core.ports import WriteFailed
from toolchains.adapters.program import program_folder
from toolchains.adapters.sccache import clear_sccache_failed_markers
from toolchains.adapters.tmpfs import is_active_tmpfs_mount
from toolchains.domain.auto import AUTO_UNITS, OFF_TEXT, OlderUnitAction, render_timer
from toolchains.domain.common import (
    CONF_REL,
    ConfigError,
    DEFAULTS_NAME,
    DEFAULTS_REL,
    MARKER,
    OFF_REL,
    OLD_CONF_REL,
    OLD_DATA,
    OLD_FILES,
    OLD_MARKER,
    OLD_UNITS,
    PROG_REL,
    SERVICE,
    STATE_DIR_REL,
    TIMER,
    UNIT_DIR_REL,
)
from toolchains.domain.build import TMPFS_ROOT_REL, expected_templates
from toolchains.domain.config import (
    CARGO_CFG_REL,
    WRAPPER_NAME,
    SettingsRewrite,
    WrapperValues,
    render_wrapper,
    wrapper_path,
)
from toolchains.domain.config_init import UserConfKind
from toolchains.domain.prune import RunRecord, SavedRun, Settings, checked_settings, is_saved_run, parse_defaults


# The component of auto on's files (copies and units); the sccache wrapper's is SCCACHE_COMPONENT.
AUTO_COMPONENT = manifest_by_src()["toolchains/cst-toolchains"].component


SCCACHE_ENTRY = manifest_by_src()["toolchains/rustc-wrapper"]
SCCACHE_COMPONENT = SCCACHE_ENTRY.component


# The puts below write a file in the home unless it is current (the caller checked conflicts and
# masks first) and list it in home's install record.


def put_auto_copy(home: str, rel: str, data: bytes, installer: InstallService) -> bool:
    """One of auto on's copies, ~/rel (its manifest entry gives mode, source and component); True when written."""
    e = next(e for e in INSTALL_MANIFEST if e.dest == "~/" + rel)
    path = expand_dest(e.dest, home)
    place = Placement.of(e, path=path, dest=path, record=record_file(Owner.USER, home))
    return installer.put(place, data, as_root=False)


def put_auto_unit(home: str, unit_dir: str, name: str, text: str, installer: InstallService) -> bool:
    """One of auto on's user units (generated text) in unit_dir; True when written."""
    path = os.path.join(unit_dir, name)
    place = Placement(
        path=path,
        dest=path,
        record=record_file(Owner.USER, home),
        component=AUTO_COMPONENT,
        src=None,
        kind=GeneratedKind.TEXT,
        owner=Owner.USER,
        mode=0o644,
    )
    return installer.put(place, text.encode(), as_root=False)


def forget_auto_files(home: str, unit_dir: str, installer: InstallService, extra: Sequence[str] = ()) -> None:
    """auto off removed its files: the copies, current units, and extra copies leave home's install record."""
    copies = [expand_dest(e.dest, home) for e in INSTALL_MANIFEST if e.component == AUTO_COMPONENT]
    forget_home_files(home, [*copies, *(os.path.join(unit_dir, n) for n in (SERVICE, TIMER)), *extra], installer)


def put_wrapper(home: str, path: str, text: str, values: Mapping[str, str], installer: InstallService) -> bool:
    """The sccache wrapper (rustc-wrapper with the settings written in) through the installer, listed with
    those values, its component marked done; True when written."""
    place = Placement.of(SCCACHE_ENTRY, path=path, dest=path, record=record_file(Owner.USER, home), values=values)
    written = installer.put(place, text.encode(), as_root=False)
    record_done(home, SCCACHE_COMPONENT, installer)
    return written


def record_done(home: str, component: str, installer: InstallService) -> None:
    """component's command finished: home's install record says it is complete."""
    installer.mark(record_file(Owner.USER, home), component)


def forget_home_files(home: str, paths: Sequence[str], installer: InstallService) -> None:
    """These files of home were removed: its install record no longer lists them."""
    installer.forget(record_file(Owner.USER, home), paths)


def defaults_path(entry_file: str) -> str:
    """toolchains.conf next to the running program: toolchains/toolchains.conf in
    CST, ~/.local/lib/cst/toolchains.conf for the timer's copy."""
    return os.path.join(program_folder(entry_file), DEFAULTS_NAME)


def load_settings(home: str, entry_file: str) -> Settings:
    """The checked settings of every target: the defaults, then the user's file.
    Raises ConfigError on any bad line or value (nothing runs then)."""
    path = defaults_path(entry_file)
    try:
        with open(path, encoding="utf-8") as f:
            text: str | None = f.read()
    except FileNotFoundError:
        text = None
    defaults = parse_defaults(path, text)
    try:
        with open(os.path.join(home, CONF_REL), encoding="utf-8") as f:
            user_text = f.read()
    except FileNotFoundError:
        user_text = ""
    return checked_settings(home, defaults, user_text)


def state_path(home: str, tid: str) -> str:
    return os.path.join(home, STATE_DIR_REL, f"toolchains-{tid.replace(':', '-')}.json")


def write_state(home: str, tid: str, data: RunRecord, out: RunOutputPort) -> None:
    path = state_path(home, tid)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        # 0600: what the temporary file it used to rename into place had.
        write_atomic(path, json.dumps(data), mode=0o600, durable=False, relabel=False)
    except OSError as e:
        out.say(f"{tid}: could not save the run summary: {e}", 4)


def read_state(home: str, tid: str) -> SavedRun | None:
    try:
        with open(state_path(home, tid)) as f:
            data = parse_json(f.read())
            return data if is_saved_run(data) else None
    except OSError, ValueError:
        return None


class RunSummaries:
    """RunStatePort: ~/.local/state/cst/toolchains-<target>.json, one summary per target
    (a JSON object; the installed copy of an older CST reads and writes the same files)."""

    def __init__(self, home: str, out: RunOutputPort) -> None:
        self.home = home
        self.out = out

    def read(self, tid: str) -> SavedRun | None:
        return read_state(self.home, tid)

    def write(self, tid: str, record: RunRecord) -> None:
        write_state(self.home, tid, record, self.out)

    def forget(self, tid: str) -> None:
        with contextlib.suppress(OSError):
            os.unlink(state_path(self.home, tid))


class ToolchainsLock:
    """One run at a time (the timer and a manual apply, auto on/off): an
    exclusive flock on ~/.local/state/cst/toolchains.lock (0600) in HOME; OUT says when
    another run holds it."""

    def __init__(self, home: str, out: RunOutputPort) -> None:
        self.home = home
        self.out = out

    def run(self, fn: Callable[[], int], *, busy_refused: bool = False) -> int:
        """FN() under the lock. When another run holds the lock: nothing done, exit 0 (a
        prune that finds another prune running), or Refused with busy_refused (auto
        on/off: what was asked did not happen)."""
        path = os.path.join(self.home, STATE_DIR_REL, "toolchains.lock")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                if busy_refused:
                    raise Refused(
                        "another run is in progress (the hourly prune, or another auto on/off): nothing done; "
                        f"run this again once it has finished (journalctl --user -u {SERVICE} shows the prune)"
                    ) from None
                self.out.say("another run is in progress: nothing done", 5)
                return 0
            return fn()
        finally:
            os.close(fd)


def file_state(path: str, wanted: str | bytes | None, marker: str = MARKER) -> WholeFileState:
    """ok | change (ours: it holds MARKER, and differs) | conflict (not ours) | missing.

    Every file here is in the user's home: a symbolic link is judged by what
    it points to (cst_core.domain.install.link_read_through), and a write
    replaces the link itself."""
    want = wanted.encode() if isinstance(wanted, str) else wanted
    return owned_file_state_at(path, want, lambda data: marker.encode() in data, owner=Owner.USER)


def timer_unit_state(path: str, wanted: str) -> UnitFileState:
    """file_state of a unit file `auto on` writes: also "masked" when
    `systemctl --user mask` left a link to /dev/null there (see
    cst_core.adapters.files.unit_file_state_at)."""
    return unit_file_state_at(path, wanted.encode(), lambda data: MARKER.encode() in data, owner=Owner.USER)


def turned_off(home: str) -> bool:
    return os.path.lexists(os.path.join(home, OFF_REL))


def read_cfg(path: str) -> str | None:
    """Text of a config file; '' when missing; None when it cannot be read (including non-regular files)."""
    try:
        with open_regular_bytes(path) as f:
            return f.read().decode("utf-8", "replace")
    except FileNotFoundError:
        return ""
    except OSError:
        return None


def write_cfg(path: str, text: str) -> SettingsRewrite:
    """Replace a config file's text (atomic, same mode). On an error, whether the new text is in place
    all the same: write_atomic renames the new file into place before it syncs the folder, and only
    that sync can fail after the rename (the file is read back to tell)."""
    real = os.path.realpath(path)
    try:
        mode = stat.S_IMODE(os.stat(real).st_mode)
    except OSError:
        mode = 0o644
    try:
        write_atomic(real, text, mode=mode)
    except OSError as e:
        return SettingsRewrite(str(e.strerror or e), replaced=read_cfg(real) == text)
    return SettingsRewrite()


def append_text(path: str, text: str) -> str:
    """Append TEXT to PATH (made if missing); a file not ending in a newline
    gets one first. Returns '' or the error."""
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "ab") as f:
            # A file not ending in a newline would glue the comment onto its last line.
            if f.tell() > 0:
                with open(path, "rb") as r:
                    r.seek(-1, os.SEEK_END)
                    if r.read(1) != b"\n":
                        f.write(b"\n")
            f.write(text.encode("utf-8"))
    except OSError as e:
        return str(e.strerror or e)
    return ""


def copies(entry_file: str) -> dict[str, bytes]:
    """{installed path (relative to home): bytes}: this program as `install`
    writes it (a zipapp) and its defaults, as the timer runs them."""
    defaults = read_bytes(defaults_path(entry_file))
    if defaults is None:
        raise ConfigError(f"the defaults file {defaults_path(entry_file)} is missing")
    return {PROG_REL: install_payload("toolchains/cst-toolchains", entry_file), DEFAULTS_REL: defaults}


def unit_states(home: str, entry_file: str, unit_dir: str | None = None) -> dict[str, UnitFileState]:
    udir = os.path.join(home, UNIT_DIR_REL) if unit_dir is None else unit_dir
    out: dict[str, UnitFileState] = {
        rel: file_state(os.path.join(home, rel), text) for rel, text in copies(entry_file).items()
    }
    for name, render in AUTO_UNITS.items():
        out[name] = timer_unit_state(os.path.join(udir, name), render())
    return out


def stale_files(home: str, unit_dir: str | None = None) -> list[tuple[str, bool]]:
    """[(path, ours)] of what `cst btrfs cargo-gc enable|disable` left
    (the first version of this cleanup)."""
    udir = os.path.join(home, UNIT_DIR_REL) if unit_dir is None else unit_dir
    out: list[tuple[str, bool]] = []
    for path in [os.path.join(udir, u) for u in OLD_UNITS] + [os.path.join(home, rel) for rel in OLD_FILES]:
        st = file_state(path, None, OLD_MARKER)
        if st != OwnedState.MISSING:
            out.append((path, st == OwnedState.CHANGE))
    for rel in OLD_DATA:
        path = os.path.join(home, rel)
        if os.path.lexists(path):
            out.append((path, not os.path.islink(path)))
    return out


def cargo_build_dir_is_csts(home: str) -> bool:
    try:
        with open(os.path.join(home, CARGO_CFG_REL), "rb") as f:
            data = parse_toml(f.read())
        build = data.get("build") if json_object(data) else None  # tomllib gives a table
    except OSError, tomllib.TOMLDecodeError:
        return False
    return json_object(build) and build.get("build-dir") in expected_templates(home)


def wrapper_text(values: WrapperValues, entry_file: str) -> str | None:
    """The wrapper as installed (the settings written in), or None when its
    source is not next to this program (the timer's copy has none)."""
    text = read_text(os.path.join(program_folder(entry_file), WRAPPER_NAME))
    return None if text is None else render_wrapper(text, values)


def wrapper_state(home: str, text: str) -> WholeFileState:
    """ok | change | missing | conflict (not CST's; a symlink counts by what it points to)."""
    path = wrapper_path(home)
    st = file_state(path, text)
    if st == OwnedState.OK:
        try:
            if stat.S_IMODE(os.stat(path).st_mode) != 0o755:
                st = OwnedState.CHANGE
        except OSError:
            st = OwnedState.CHANGE
    return st


class HomeFiles:
    """HomeFilesPort: the files CST keeps in HOME for the running program (ENTRY_FILE: its
    entry point; its copies and defaults are read next to it)."""

    def __init__(
        self,
        home: str,
        entry_file: str,
        *,
        unit_path: Callable[[], str | None] = lambda: None,
        records: InstallRecordPort | None = None,
    ) -> None:
        self.home = home
        self.entry_file = entry_file
        self._unit_path = unit_path
        self._records = JsonInstallRecord() if records is None else records

    @functools.cached_property
    def installer(self) -> InstallService:
        """The installer's use case for the files toolchains writes in the home (its copies, its units,
        the sccache wrapper): written only when they changed, listed in the user's install record. One
        per command, made at its first write (status and the plans write nothing and read no .git)."""
        return program_installer(self.entry_file)

    def unit_dir(self) -> str:
        """Where the user manager reads its own units (user_unit_dir)."""
        return user_unit_dir(self._unit_path(), self.home)

    def wants_link(self) -> str:
        """The enable link for TIMER under unit_dir."""
        return os.path.join(self.unit_dir(), "timers.target.wants", TIMER)

    def older_auto_units(self) -> list[tuple[str, OlderUnitAction, str | None]]:
        """Recorded service/timer copies elsewhere than unit_dir when UnitPath names the folder."""
        udir = self.unit_dir()
        answer = self._unit_path()
        out: list[tuple[str, OlderUnitAction, str | None]] = []
        for name in (SERVICE, TIMER):
            cur = os.path.join(udir, name)
            copies = RecordedUnitCopies(self._records, self.home, Component.TOOLCHAINS_AUTO, name)
            out.extend(_classify_older_unit(name, p, cur) for p in copies.older(cur, answer))
        return out

    def auto_copies(self) -> dict[str, bytes]:
        return copies(self.entry_file)

    def auto_states(self) -> dict[str, UnitFileState]:
        return unit_states(self.home, self.entry_file, self.unit_dir())

    def timer_missing(self) -> bool:
        return file_state(os.path.join(self.unit_dir(), TIMER), render_timer()) == OwnedState.MISSING

    def stale_files(self) -> list[tuple[str, bool]]:
        return stale_files(self.home, self.unit_dir())

    def put_auto_copy(self, rel: str, data: bytes) -> bool:
        return put_auto_copy(self.home, rel, data, self.installer)

    def put_auto_unit(self, name: str, text: str) -> bool:
        return put_auto_unit(self.home, self.unit_dir(), name, text, self.installer)

    def auto_done(self) -> None:
        record_done(self.home, AUTO_COMPONENT, self.installer)

    def forget_auto_files(self, extra: Sequence[str] = ()) -> None:
        forget_auto_files(self.home, self.unit_dir(), self.installer, extra)

    def forget_unit_paths(self, paths: Sequence[str]) -> None:
        if paths:
            forget_home_files(self.home, paths, self.installer)

    def turned_off(self) -> bool:
        return turned_off(self.home)

    def mark_off(self) -> None:
        write_atomic(os.path.join(self.home, OFF_REL), OFF_TEXT, mode=0o644)

    def remove(self, path: str) -> None:
        os.unlink(path)

    def present(self, path: str) -> bool:
        return os.path.lexists(path)

    def remove_if_present(self, path: str) -> bool:
        return LocalFileSystemAdapter().remove_file(path)

    def dangling_link(self, path: str) -> bool:
        return os.path.islink(path) and not os.path.exists(path)

    def remove_if_empty(self, path: str) -> None:
        with contextlib.suppress(OSError):
            os.rmdir(path)

    def old_conf_present(self) -> bool:
        return os.path.lexists(os.path.join(self.home, OLD_CONF_REL))

    def read_settings(self, path: str) -> str | None:
        return read_cfg(path)

    def append(self, path: str, text: str) -> str:
        return append_text(path, text)

    def rewrite(self, path: str, text: str) -> SettingsRewrite:
        return write_cfg(path, text)

    def build_dir_is_csts(self) -> bool:
        return cargo_build_dir_is_csts(self.home)

    def wrapper_text(self, values: WrapperValues) -> str | None:
        return wrapper_text(values, self.entry_file)

    def wrapper_state(self, text: str) -> WholeFileState:
        return wrapper_state(self.home, text)

    def put_wrapper(self, text: str, values: Mapping[str, str]) -> bool:
        return put_wrapper(self.home, wrapper_path(self.home), text, values, self.installer)

    def clear_sccache_failed_markers(self) -> None:
        clear_sccache_failed_markers(self.home)

    def tmpfs_mounted(self) -> bool:
        target = os.path.join(os.path.realpath(self.home), TMPFS_ROOT_REL)
        return is_active_tmpfs_mount(target, require_uid=os.getuid()) is not None

    def defaults_conf(self) -> tuple[str, str | None]:
        path = defaults_path(self.entry_file)
        try:
            with open_regular_text(path, errors="strict") as f:
                return path, f.read()
        except FileNotFoundError:
            return path, None
        except (OSError, UnicodeDecodeError) as e:
            msg = e.strerror if isinstance(e, OSError) and e.strerror is not None else str(e)
            raise ConfigError(f"cannot read defaults {path}: {msg}") from None

    def read_installed_wrapper(self) -> str | None:
        return LocalFileSystemAdapter().read_text(wrapper_path(self.home), regular_only=True)

    def user_conf_state(self) -> tuple[UserConfKind, str]:
        path = os.path.join(self.home, CONF_REL)
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return UserConfKind.MISSING, ""
        except OSError as e:
            return UserConfKind.UNREADABLE, e.strerror or str(e)
        if stat.S_ISLNK(st.st_mode):
            return UserConfKind.SYMLINK, ""
        if not stat.S_ISREG(st.st_mode):
            return UserConfKind.OTHER, ""
        return _read_regular_user_conf(path)

    def write_user_conf(self, text: str) -> None:
        path = os.path.join(self.home, CONF_REL)
        try:
            write_atomic(path, text, mode=0o644, relabel=False)
        except OSError as e:
            raise WriteFailed(path, e.strerror or str(e)) from None


def _read_regular_user_conf(path: str) -> tuple[UserConfKind, str]:
    """Read UTF-8 text from regular file PATH without blocking on non-regular files."""
    try:
        with open_regular_text(path, errors="strict") as f:
            return UserConfKind.REGULAR, f.read()
    except OSError as e:
        return UserConfKind.UNREADABLE, e.strerror or str(e)
    except UnicodeDecodeError as e:
        return UserConfKind.UNREADABLE, f"not valid UTF-8 ({e})"


def _timer_wants_link(path: str) -> str | None:
    cand = os.path.join(os.path.dirname(path), "timers.target.wants", TIMER)
    if os.path.islink(cand) and (os.path.realpath(cand) == os.path.realpath(path) or not os.path.exists(cand)):
        return cand
    return None


def _classify_older_unit(name: str, path: str, current: str) -> tuple[str, OlderUnitAction, str | None]:
    if os.path.lexists(path) and os.path.realpath(path) == os.path.realpath(current):
        return path, OlderUnitAction.FORGET, None
    if not os.path.lexists(path) or file_state(path, None, MARKER) in (OwnedState.OK, OwnedState.CHANGE):
        return path, OlderUnitAction.REMOVE, _timer_wants_link(path) if name == TIMER else None
    return path, OlderUnitAction.FOREIGN, None
