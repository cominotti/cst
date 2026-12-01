# SPDX-License-Identifier: MPL-2.0
"""Unit tests for the `go:build` prune target and `GoCacheAdapter`."""

from __future__ import annotations

import json
import os
import sys
import unittest
from typing import override
from unittest import mock

_CHECKOUT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _CHECKOUT not in sys.path:
    sys.path.insert(0, _CHECKOUT)

from cst_core.domain.errors import Refused
from toolchains.adapters import go_cache as tc_go_cache
from toolchains.adapters import home_files as tc_home_files
from toolchains.domain import common as tcd_common
from toolchains.domain import go_build as tcd_go
from toolchains.tests.test_prune_rust_build import NOW, TOOL, Base

sys.dont_write_bytecode = True


class GoBuildPolicyTest(unittest.TestCase):
    def test_defaults_and_validation(self) -> None:
        pol = tcd_go.GoPolicy.parse({"MAX_IDLE": "72h", "MAX_TOTAL": "64G", "MIN_KEEP": "2h"}, "GO_BUILD")
        self.assertEqual(pol.max_idle, 72 * 3600)
        self.assertEqual(pol.max_total, 64 * (1 << 30))
        self.assertEqual(pol.min_keep, 2 * 3600)
        self.assertEqual(pol.text(), "MAX_IDLE 72h, MAX_TOTAL 64.0 GiB, MIN_KEEP 2h")

        for vals, needle in (
            ({"MAX_IDLE": "72h", "MAX_TOTAL": "64G", "MIN_KEEP": "10m"}, "below the floor"),
            ({"MAX_IDLE": "1h", "MAX_TOTAL": "64G", "MIN_KEEP": "2h"}, "shorter than"),
            ({"MAX_IDLE": "72h", "MAX_TOTAL": "64", "MIN_KEEP": "2h"}, "not a size"),
        ):
            with self.assertRaisesRegex(tcd_common.ConfigError, needle):
                tcd_go.GoPolicy.parse(vals, "GO_BUILD")

    def test_pure_planner_protects_min_keep_drops_idle_then_lru_over_cap(self) -> None:
        pol = tcd_go.GoPolicy(max_idle=72 * 3600, max_total=200, min_keep=2 * 3600)
        entries = [
            tcd_go.GoCacheEntry("00/active", "/c/00/active", 150, NOW - 1800),  # within MIN_KEEP -> protected
            tcd_go.GoCacheEntry("01/stale", "/c/01/stale", 100, NOW - 80 * 3600),  # > MAX_IDLE -> deleted
            tcd_go.GoCacheEntry("02/older", "/c/02/older", 80, NOW - 20 * 3600),  # evicted by MAX_TOTAL
            tcd_go.GoCacheEntry("03/newer", "/c/03/newer", 40, NOW - 5 * 3600),  # fits under cap with active
        ]
        plan = tcd_go.plan_go_prune(entries, pol, NOW)
        actions = {e.rel: act for e, act, _ in plan.decisions}
        self.assertEqual(
            actions,
            {
                "00/active": tcd_go.GoEntryAction.KEEP,
                "01/stale": tcd_go.GoEntryAction.DELETE,
                "02/older": tcd_go.GoEntryAction.DELETE,
                "03/newer": tcd_go.GoEntryAction.KEEP,
            },
        )
        self.assertEqual(plan.idle_deletes, (1, 100))
        self.assertEqual(plan.cap_deletes, (1, 80))
        self.assertEqual((plan.kept_entries, plan.kept_bytes), (2, 190))

    def test_max_total_zero_disables_size_eviction(self) -> None:
        pol = tcd_go.GoPolicy(max_idle=72 * 3600, max_total=0, min_keep=2 * 3600)
        entries = [
            tcd_go.GoCacheEntry("00/a", "/c/00/a", 500, NOW - 10 * 3600),
            tcd_go.GoCacheEntry("01/b", "/c/01/b", 500, NOW - 20 * 3600),
        ]
        plan = tcd_go.plan_go_prune(entries, pol, NOW)
        self.assertEqual((plan.cap_deletes[0], plan.kept_entries), (0, 2))


class GoBuildPruneTest(Base):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.cache = os.path.join(self.home, ".cache/go-build")
        self._gocache_patch = mock.patch.dict(os.environ, {}, clear=False)
        self._gocache_patch.start()
        self.addCleanup(self._gocache_patch.stop)
        os.environ.pop("GOCACHE", None)

    def _entry(self, rel: str, age_hours: float, size_bytes: int = 8192) -> str:
        path = os.path.join(self.cache, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(b"x" * size_bytes)
        mtime = NOW - age_hours * 3600
        os.utime(path, (mtime, mtime))
        return path

    def test_plan_apply_idempotent_and_protects_go_metadata_files(self) -> None:
        readme = self._entry("README", 200, 32)
        trim = self._entry("trim.txt", 200, 32)
        fresh = self._entry("0a/0a11-d", 1, 4096)
        within_idle = self._entry("0b/0b22-d", 10, 4096)
        future = self._entry("0f/0f44-future", -5, 4096)
        stale = self._entry("0c/0c33-d", 80, 4096)

        rc, plan_out = self.run_main("prune", "plan", "go:build")
        self.assertEqual(rc, 0, plan_out)
        self.assertIn("idle (> 72h): 1 entry(ies)", plan_out)
        self.assertTrue(os.path.exists(stale))

        rc, apply_out = self.run_main("prune", "apply", "go:build")
        self.assertEqual(rc, 0, apply_out)
        self.assertIn("deleted 1 entry(ies)", apply_out)
        self.assertFalse(os.path.exists(stale))
        self.assertTrue(os.path.exists(fresh))
        self.assertTrue(os.path.exists(within_idle))
        self.assertTrue(os.path.exists(future))
        self.assertTrue(os.path.exists(readme))
        self.assertTrue(os.path.exists(trim))

        state_file = os.path.join(self.home, ".local/state/cst/toolchains-go-build.json")
        with open(state_file, encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertEqual(saved["deleted"], 1)
        self.assertEqual(saved["entries"], 3)

        rc, st_out = self.run_main("status")
        self.assertEqual(rc, 0, st_out)
        self.assertIn("== go:build:", st_out)
        self.assertIn("deleted 1 entry(ies)", st_out)
        self.assertIn("newest: 0m ago", st_out)

        rc, second = self.run_main("prune", "apply", "go:build")
        self.assertEqual(rc, 0, second)
        self.assertIn("deleted 0 entry(ies)", second)

    def test_recheck_skips_entry_touched_before_unlink(self) -> None:
        stale = self._entry("0c/0c99-raced", 80, 4096)
        with mock.patch.object(tc_go_cache.GoCacheAdapter, "mtime", return_value=NOW - 60):
            rc, out = self.run_main("prune", "apply", "go:build")
        self.assertEqual(rc, 0, out)
        self.assertTrue(os.path.exists(stale))
        self.assertIn("not deleted: 0c/0c99-raced: measured again: active within MIN_KEEP", out)

    def test_size_cap_eviction_and_gocache_off_and_symlink_refusal(self) -> None:
        self._entry("aa/old-entry", 20, 64 * 1024)
        self._entry("bb/new-entry", 5, 64 * 1024)
        self._entry("cc/min-keep", 0.5, 64 * 1024)
        conf_path = os.path.join(self.home, ".config/cst/toolchains.conf")
        os.makedirs(os.path.dirname(conf_path), exist_ok=True)
        with open(conf_path, "w", encoding="utf-8") as fh:
            fh.write("GO_BUILD_MAX_TOTAL=140K\n")

        rc, out = self.run_main("prune", "apply", "go:build")
        self.assertEqual(rc, 0, out)
        self.assertFalse(os.path.exists(os.path.join(self.cache, "aa/old-entry")))
        self.assertTrue(os.path.exists(os.path.join(self.cache, "bb/new-entry")))
        self.assertTrue(os.path.exists(os.path.join(self.cache, "cc/min-keep")))

        with mock.patch.dict(os.environ, {"GOCACHE": "off"}):
            self.assertIsNone(tc_go_cache.resolve_go_root(self.home))
            rc, off_out = self.run_main("prune", "plan", "go:build")
            self.assertEqual(rc, 0, off_out)
            self.assertIn("does not exist (or GOCACHE=off)", off_out)

        link_cache = os.path.join(self.tmp, "link-cache")
        os.symlink(self.cache, link_cache)
        with mock.patch.dict(os.environ, {"GOCACHE": link_cache}), self.assertRaisesRegex(Refused, "is a symlink"):
            tc_go_cache.resolve_go_root(self.home)

    def test_settings_load_has_go_defaults(self) -> None:
        settings = tc_home_files.load_settings(self.home, TOOL)
        self.assertTrue(settings.enabled["go:build"])
        self.assertEqual(settings.go.max_idle, 72 * 3600)
        self.assertEqual(settings.go.max_total, 64 * (1 << 30))
        self.assertEqual(settings.go.min_keep, 2 * 3600)
