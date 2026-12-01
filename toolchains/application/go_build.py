# SPDX-License-Identifier: MPL-2.0
"""`go:build`: prune Go's build cache (`GOCACHE`) by idle age and size cap while protecting `MIN_KEEP`."""

from __future__ import annotations

import os

from cst_core.domain.errors import Refused
from toolchains.application.prune import BaseTarget
from toolchains.domain.common import ago, gib, span, tilde
from toolchains.domain.go_build import (
    GO_CACHE_REL,
    GoCacheEntry,
    GoEntryAction,
    GoPolicy,
    plan_go_prune,
)
from toolchains.domain.prune import GO_BUILD


class GoBuild(BaseTarget[GoPolicy]):
    """go:build: Go's build cache (`GOCACHE`)."""

    SPEC = GO_BUILD

    def location(self) -> str:
        try:
            root = self.machine.go.root()
        except Refused:
            root = None
        return root if root is not None else os.path.join(self.home, GO_CACHE_REL)

    def check(self) -> None:
        self.machine.go.root()

    def _report_plan(self, root: str, pol: GoPolicy) -> None:
        out = self.machine.out
        entries = self.machine.go.scan(root, self.now)
        p = plan_go_prune(entries, pol, self.now)
        out.say(f"  root: {tilde(root, self.home)} (Go build cache)")
        out.say(f"  total: {gib(p.total_bytes)} in {len(entries)} entry(ies) (sizes as du shows them)")
        idle_count, idle_bytes = p.idle_deletes
        cap_count, cap_bytes = p.cap_deletes
        drop_count = idle_count + cap_count
        if drop_count == 0:
            out.say("  nothing to delete under current policy")
            return
        if idle_count:
            out.say(f"  idle (> {span(pol.max_idle)}): {idle_count} entry(ies) ({gib(idle_bytes)})")
        if cap_count:
            out.say(f"  over MAX_TOTAL ({gib(pol.max_total)}): {cap_count} entry(ies) ({gib(cap_bytes)})")
        drop_bytes = idle_bytes + cap_bytes
        out.say(
            f"  would free: {gib(drop_bytes)} across {drop_count} entry(ies); "
            f"would leave {gib(p.kept_bytes)} in {p.kept_entries} entry(ies)"
        )

    def plan(self) -> int:
        out = self.machine.out
        pol = self.required_policy()
        root = self.machine.go.root()
        if root is None:
            out.say(f"  {tilde(self.location(), self.home)} does not exist (or GOCACHE=off): nothing to do")
        else:
            self._report_plan(root, pol)
        return 0

    def _delete_planned(self, entries: list[GoCacheEntry], pol: GoPolicy) -> tuple[int, int, int, bool]:
        p = plan_go_prune(entries, pol, self.now)
        deleted = freed = failed = 0
        stopped = False
        cutoff = self.now - pol.min_keep
        for entry, action, _why in p.decisions:
            if action != GoEntryAction.DELETE:
                continue
            left = self.time_left()
            if left is not None and left <= 0:
                self.tsay(
                    f"stopped: the run's time budget ({span(self.limits.run_budget)}) is used up; "
                    "the next run finishes the rest",
                    5,
                )
                stopped = True
                break
            fresh = self.machine.go.mtime(entry.path)
            if fresh is not None and (fresh > cutoff or fresh > self.now + pol.min_keep):
                self.tsay(f"not deleted: {entry.rel}: measured again: active within MIN_KEEP")
                continue
            ok, err = self.machine.go.remove_file(entry.path)
            if ok:
                deleted += 1
                freed += entry.size
            else:
                failed += 1
                self.tsay(f"could not delete {entry.rel}: {err}", 3)
        return deleted, freed, failed, stopped

    def apply(self) -> int:
        pol = self.required_policy()
        root = self.machine.go.root()
        if root is None:
            self.tsay(f"{tilde(self.location(), self.home)} does not exist (or GOCACHE=off): nothing to do")
            return 0
        entries = self.machine.go.scan(root, self.now)
        total_bytes = sum(e.size for e in entries)
        deleted, freed, failed, stopped = self._delete_planned(entries, pol)
        remaining_bytes = max(0, total_bytes - freed)
        remaining_entries = max(0, len(entries) - deleted)
        self.tsay(
            f"deleted {deleted} entry(ies) ({gib(freed)}); left {gib(remaining_bytes)} in {remaining_entries} entry(ies)"
            + (" (stopped early by time budget)" if stopped else "")
        )
        self.machine.state.write(
            self.SPEC.id,
            {
                "time": self.now,
                "deleted": deleted,
                "freed": freed,
                "total": remaining_bytes,
                "entries": remaining_entries,
                "failed": failed,
            },
        )
        return 1 if failed else 0

    def status_lines(self) -> list[str]:
        try:
            root = self.machine.go.root()
        except Refused as e:
            return [f"error:    {e}"]
        if root is None:
            return [f"size:     {tilde(self.location(), self.home)} does not exist (or GOCACHE=off)"]
        entries = self.machine.go.scan(root, self.now)
        total = sum(e.size for e in entries)
        lines = [f"size:     {gib(total)} in {len(entries)} entry(ies) (as du shows it)"]
        if entries:
            oldest = min(e.mtime for e in entries)
            newest = max(e.mtime for e in entries)
            lines.append(f"oldest:   {ago(self.now - oldest)} ago; newest: {ago(self.now - newest)} ago")
        return lines
