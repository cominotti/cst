# SPDX-License-Identifier: MPL-2.0
"""The services area of `cst doctor`: failed and crash-looping system and user units."""

from collections.abc import Iterator, Sequence
import re
import shlex
from typing import Final

from cst_core.domain.text import first_line, group
from cst_core.domain.values import DAY, parse_whole_number
from doctor.application.shared import check
from doctor.domain import INFO, OK, TRANSIENT, WARN, HostPath, Result, UnitScope, host_join, unit_results
from doctor.ports import CheckFn, DoctorHostPort

# This area's checks, in the order the report prints them (doctor/application/registry.py puts the areas in order).
CHECKS: list[tuple[str, CheckFn]] = []

UNIT_PROBLEM_STATES: Final = "failed,auto-restart,auto-restart-queued"
RESTARTING_SUBSTATES: Final[frozenset[str]] = frozenset({"auto-restart", "auto-restart-queued"})
_SYSTEMCTL_SUBSTATE_COL: Final = 3
# SD_MESSAGE_JOURNAL_DROPPED emitted by systemd-journald when a unit hits RateLimitBurst=.
JOURNAL_DROP_MESSAGE_ID: Final = "a596d6fe7bfa4994828e72309e95d61e"
JOURNAL_ROTATION_WARN_THRESHOLD: Final = 4
JOURNAL_LOG_DIR: Final = HostPath("/var/log/journal")
_MAX_SHOWN_SOURCES: Final = 3
_SUPPRESSED_RE: Final = re.compile(r"^Suppressed (\d+) messages? from (\S.*)$")


def parse_problem_units(out: str) -> tuple[list[str], list[str]]:
    """Parse `systemctl list-units --state=failed,auto-restart,auto-restart-queued` into `(failed, restarting)`."""
    failed: list[str] = []
    restarting: list[str] = []
    for line in out.splitlines():
        fields = line.split()
        if not fields:
            continue
        unit = fields[0].lstrip("●*")
        if not unit:
            continue
        sub = fields[_SYSTEMCTL_SUBSTATE_COL] if len(fields) > _SYSTEMCTL_SUBSTATE_COL else ""
        if sub in RESTARTING_SUBSTATES:
            if unit not in restarting and unit not in failed:
                restarting.append(unit)
        elif unit not in failed:
            failed.append(unit)
            if unit in restarting:
                restarting.remove(unit)
    return failed, restarting


def restarting_unit_results(
    scope: UnitScope, restarting: Sequence[str], failed: Sequence[str] = ()
) -> Iterator[Result]:
    """Yield WARN/INFO results for units stuck in `auto-restart` without a misleading `reset-failed` fix."""
    journal = "journalctl --user" if scope == UnitScope.USER else "journalctl"
    real = [u for u in restarting if u not in failed and not TRANSIENT.match(u)]
    transient = [u for u in restarting if u not in failed and TRANSIENT.match(u)]
    if real:
        logs = " ".join(f"-u {shlex.quote(u)}" for u in real)
        yield Result(
            WARN,
            f"{scope} units restarting (crash loop?): {', '.join(real)}. Read why: {journal} -b {logs}",
        )
    if transient:
        yield Result(
            INFO,
            f"{scope}: {len(transient)} transient unit(s) restarting (systemd-run, low priority): {', '.join(transient)}",
        )


def problem_units(host: DoctorHostPort, user: bool) -> tuple[list[str] | None, list[str], str]:
    """Return `(failed, restarting, err)` from `systemctl list-units --state=...`."""
    cmd = (
        ["systemctl"]
        + (["--user"] if user else [])
        + ["list-units", f"--state={UNIT_PROBLEM_STATES}", "--no-legend", "--plain", "--full", "--no-pager"]
    )
    rc, out, err = host.run(cmd, timeout=30)
    if rc != 0:
        return None, [], first_line(err) or f"exit {rc}"
    failed, restarting = parse_problem_units(out)
    return failed, restarting, ""


def _scope_results(scope: UnitScope, failed: list[str], restarting: list[str]) -> Iterator[Result]:
    if failed or not restarting:
        yield from unit_results(scope, failed)
    yield from restarting_unit_results(scope, restarting, failed)


@check(CHECKS, "services")
def check_system_units(host: DoctorHostPort) -> Iterator[Result]:
    failed, restarting, err = problem_units(host, user=False)
    if failed is None:
        yield Result(WARN, f"system units: not checked (systemctl: {err})")
        return
    yield from _scope_results(UnitScope.SYSTEM, failed, restarting)


@check(CHECKS, "services")
def check_user_units(host: DoctorHostPort) -> Iterator[Result]:
    if host.uid == 0:
        yield Result(INFO, "user units: skipped (running as root; run it as your user)")
        return
    failed, restarting, err = problem_units(host, user=True)
    if failed is None:
        yield Result(WARN, f"user units: not checked (systemctl --user: {err})")
        return
    yield from _scope_results(UnitScope.USER, failed, restarting)


def parse_journal_suppressions(out: str) -> dict[str, int]:
    """Parse `Suppressed N messages from <unit|cgroup>` lines into `{source_name: total_suppressed}`."""
    counts: dict[str, int] = {}
    for raw in out.splitlines():
        m = _SUPPRESSED_RE.match(raw.strip())
        if m is None:
            continue
        n = parse_whole_number(group(m, 1))
        if n is None or n <= 0:
            continue
        source = group(m, 2).strip().rstrip("/")
        if "/" in source:
            source = source.rsplit("/", 1)[-1]
        if not source:
            source = "/"
        counts[source] = counts.get(source, 0) + n
    return counts


def _dir_rotations(host: DoctorHostPort, sub: HostPath, cutoff: float) -> tuple[bool, int]:
    try:
        names = host.listdir(host.path(sub))
    except OSError:
        return False, 0
    has_store = False
    rotations = 0
    for name in names:
        if not name.endswith(".journal"):
            continue
        has_store = True
        if "@" not in name:
            continue
        try:
            st = host.stat(host.path(host_join(sub, name)))
        except OSError:
            continue
        if st.st_mtime >= cutoff:
            rotations += 1
    return has_store, rotations


def _recent_journal_rotations(host: DoctorHostPort) -> tuple[bool, int]:
    """Return `(has_persistent_store, rotated_files_in_last_24h)` under `/var/log/journal`."""
    try:
        machine_dirs = sorted(host.listdir(host.path(JOURNAL_LOG_DIR)))
    except OSError:
        return False, 0
    cutoff = host.now - DAY
    has_store = False
    rotations = 0
    for entry in machine_dirs:
        sub_store, sub_rots = _dir_rotations(host, host_join(JOURNAL_LOG_DIR, entry), cutoff)
        has_store = has_store or sub_store
        rotations += sub_rots
    return has_store, rotations


@check(CHECKS, "services")
def check_journal_flood(host: DoctorHostPort) -> Iterator[Result]:
    """Warn on systemd-journald rate-limit suppressions or excessive journal rotations in the last 24h."""
    rc, out, _err = host.run(
        [
            "journalctl",
            "--since",
            "24 hours ago",
            f"MESSAGE_ID={JOURNAL_DROP_MESSAGE_ID}",
            "--no-pager",
            "-o",
            "cat",
        ],
        timeout=15,
        locale_c=True,
    )
    suppressed = parse_journal_suppressions(out) if rc == 0 else {}
    has_store, rotations = _recent_journal_rotations(host)
    if rc != 0:
        yield Result(WARN, f"journal volume: could not query journald rate-limit suppressions (journalctl exited {rc})")
    elif suppressed:
        total = sum(suppressed.values())
        ranked = sorted(suppressed.items(), key=lambda kv: (-kv[1], kv[0]))[:_MAX_SHOWN_SOURCES]
        sources = ", ".join(f"{name} ({count:,})" for name, count in ranked)
        yield Result(
            WARN,
            f"journal flood: systemd-journald suppressed {total:,} message(s) in the last 24h "
            f"({sources}); inspect with journalctl --since '24 hours ago'",
        )
    if rotations >= JOURNAL_ROTATION_WARN_THRESHOLD:
        yield Result(
            WARN,
            f"journal volume: {rotations} archived journal file(s) rotated in the last 24h under "
            f"{JOURNAL_LOG_DIR}; inspect noisy units with journalctl --since '24 hours ago'",
        )
    if rc == 0 and not suppressed and rotations < JOURNAL_ROTATION_WARN_THRESHOLD and has_store:
        yield Result(OK, "journal volume: no rate-limit suppressions or excessive rotations in the last 24h")
