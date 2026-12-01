# SPDX-License-Identifier: MPL-2.0
"""Rules for `go:build`, no I/O: Go's build cache policy, entry model, and prune planner."""

from __future__ import annotations

import dataclasses
import re
from enum import StrEnum
from typing import TYPE_CHECKING, Final

from cst_core.domain.values import MINUTE
from toolchains.domain.common import ago, gib, parse_cache_bounds, span

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

GO_CACHE_REL: Final = ".cache/go-build"
GOCACHE_OFF: Final = "off"
GO_MIN_KEEP_FLOOR: Final = 15 * MINUTE
GO_FUTURE_SLACK: Final = 300
GO_SHARD_DIR: Final = re.compile(r"^[0-9a-f]{2}\Z")
GO_PROTECTED_NAMES: Final = frozenset({"README", "trim.txt"})


class GoEntryAction(StrEnum):
    """Planned action for one cached file in Go's build cache."""

    KEEP = "keep"
    DELETE = "delete"


@dataclasses.dataclass(frozen=True, slots=True)
class GoPolicy:
    """go:build's checked settings in seconds and bytes: MAX_IDLE, MAX_TOTAL (0: no cap), MIN_KEEP."""

    max_idle: int
    max_total: int
    min_keep: int

    @staticmethod
    def parse(vals: Mapping[str, str], prefix: str) -> GoPolicy:
        """Build GoPolicy from `{SETTING: raw}`; raise ConfigError on invalid or contradictory values."""
        max_idle, max_total, min_keep = parse_cache_bounds(vals, prefix, GO_MIN_KEEP_FLOOR)
        return GoPolicy(max_idle=max_idle, max_total=max_total, min_keep=min_keep)

    def text(self) -> str:
        cap = gib(self.max_total) if self.max_total else "off"
        return f"MAX_IDLE {span(self.max_idle)}, MAX_TOTAL {cap}, MIN_KEEP {span(self.min_keep)}"


@dataclasses.dataclass(frozen=True, slots=True)
class GoCacheEntry:
    """One immutable content-addressed file inside a `00`..`ff` shard of GOCACHE."""

    rel: str
    path: str
    size: int
    mtime: float


@dataclasses.dataclass(frozen=True, slots=True)
class GoPrunePlan:
    """Pure plan over a GOCACHE scan."""

    decisions: list[tuple[GoCacheEntry, GoEntryAction, str]]
    total_bytes: int
    kept_bytes: int
    kept_entries: int
    idle_deletes: tuple[int, int]
    cap_deletes: tuple[int, int]


def plan_go_prune(entries: Sequence[GoCacheEntry], pol: GoPolicy, now: float) -> GoPrunePlan:
    """Plan deletions for Go's build cache: protect MIN_KEEP, drop > MAX_IDLE, then LRU over MAX_TOTAL."""
    total_bytes = sum(e.size for e in entries)
    initial: list[tuple[GoCacheEntry, GoEntryAction, str]] = []
    evictable: list[int] = []
    remaining_bytes = 0
    idle_delete_count = 0
    idle_delete_bytes = 0

    for entry in entries:
        idle = max(0.0, now - entry.mtime)
        if idle < pol.min_keep:
            initial.append((entry, GoEntryAction.KEEP, f"active {ago(idle)} ago (within MIN_KEEP)"))
            remaining_bytes += entry.size
        elif idle > pol.max_idle:
            initial.append((entry, GoEntryAction.DELETE, f"idle {ago(idle)} > MAX_IDLE"))
            idle_delete_count += 1
            idle_delete_bytes += entry.size
        else:
            evictable.append(len(initial))
            initial.append((entry, GoEntryAction.KEEP, "within MAX_IDLE"))
            remaining_bytes += entry.size

    cap_delete_count = 0
    cap_delete_bytes = 0
    if pol.max_total > 0 and remaining_bytes > pol.max_total:
        evictable.sort(key=lambda idx: (initial[idx][0].mtime, initial[idx][0].rel))
        for idx in evictable:
            if remaining_bytes <= pol.max_total:
                break
            entry = initial[idx][0]
            why = f"over MAX_TOTAL ({gib(remaining_bytes)} > {gib(pol.max_total)}), least recently active"
            initial[idx] = (entry, GoEntryAction.DELETE, why)
            remaining_bytes -= entry.size
            cap_delete_count += 1
            cap_delete_bytes += entry.size

    kept_entries = sum(1 for _, act, _ in initial if act == GoEntryAction.KEEP)
    return GoPrunePlan(
        decisions=initial,
        total_bytes=total_bytes,
        kept_bytes=remaining_bytes,
        kept_entries=kept_entries,
        idle_deletes=(idle_delete_count, idle_delete_bytes),
        cap_deletes=(cap_delete_count, cap_delete_bytes),
    )
