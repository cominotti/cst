# SPDX-License-Identifier: MPL-2.0
"""Go's build cache (`GOCACHE`) adapter: resolve root, scan `00`..`ff` shards, and remove files."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

from toolchains.adapters.build_tree import check_cache_dir
from toolchains.domain.go_build import (
    GO_CACHE_REL,
    GO_FUTURE_SLACK,
    GO_PROTECTED_NAMES,
    GO_SHARD_DIR,
    GOCACHE_OFF,
    GoCacheEntry,
)

if TYPE_CHECKING:
    from collections.abc import Mapping


def resolve_go_root(home: str, *, env: Mapping[str, str] | None = None) -> str | None:
    """Resolve GOCACHE (absolute `$GOCACHE` or `~/.cache/go-build`); None if `off` or absent."""
    source = os.environ if env is None else env
    raw = source.get("GOCACHE", "")
    if raw == GOCACHE_OFF:
        return None
    root = os.path.normpath(raw) if raw and os.path.isabs(raw) else os.path.join(home, GO_CACHE_REL)
    return check_cache_dir(root)


class GoCacheAdapter:
    """GoCachePort over the real filesystem."""

    def __init__(self, home: str) -> None:
        self.home = home

    def root(self) -> str | None:
        return resolve_go_root(self.home)

    def scan(self, root: str, now: float) -> list[GoCacheEntry]:
        """Collect cached files inside `00`..`ff` shards without following symlinks or crossing devices."""
        entries: list[GoCacheEntry] = []
        try:
            root_dev = os.lstat(root).st_dev
            with os.scandir(root) as top_it:
                for shard in top_it:
                    if GO_SHARD_DIR.match(shard.name) and _same_dev_stat(shard, root_dev, want_dir=True) is not None:
                        entries.extend(_scan_shard(shard.path, shard.name, root_dev, now))
        except OSError:
            return entries
        return entries

    def mtime(self, path: str) -> float | None:
        try:
            return os.lstat(path).st_mtime
        except OSError:
            return None

    def remove_file(self, path: str) -> tuple[bool, str]:
        try:
            os.unlink(path)
        except FileNotFoundError:
            return True, ""
        except OSError as e:
            return False, e.strerror or str(e)
        return True, ""


def _same_dev_stat(entry: os.DirEntry[str], root_dev: int, *, want_dir: bool) -> os.stat_result | None:
    try:
        matches = entry.is_dir(follow_symlinks=False) if want_dir else entry.is_file(follow_symlinks=False)
        if not matches:
            return None
        st = entry.stat(follow_symlinks=False)
    except OSError:
        return None
    return st if st.st_dev == root_dev else None


def _scan_shard(shard_path: str, shard_name: str, root_dev: int, now: float) -> list[GoCacheEntry]:
    out: list[GoCacheEntry] = []
    try:
        with os.scandir(shard_path) as it:
            for item in it:
                if item.name in GO_PROTECTED_NAMES:
                    continue
                st = _same_dev_stat(item, root_dev, want_dir=False)
                if st is None:
                    continue
                mtime = st.st_mtime if st.st_mtime <= now + GO_FUTURE_SLACK else now
                out.append(
                    GoCacheEntry(
                        rel=f"{shard_name}/{item.name}",
                        path=item.path,
                        size=st.st_blocks * 512,
                        mtime=mtime,
                    )
                )
    except OSError:
        return out
    return out
