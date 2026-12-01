# SPDX-License-Identifier: MPL-2.0
"""Unit tests for the newer rules of toolchains/cst-toolchains, all in
scratch homes with fake programs (no real cache, cargo config or rustup
folder is touched):

- rust:build orphans: build folders that no workspace under ~/Workspace
  claims any more (real git in scratch repositories, a fake cargo that
  answers `cargo metadata`), and the fail-safe when the search is incomplete;
- rust:build incremental pruning: only <profile>/incremental of idle folders;
- python:uv: `uv cache prune` through a fake uv;
- the rust toolchains report of `status` (nothing is removed);
- the opt-in lean debug info of `config`;
- the opt-in sccache item of `config` and `status` (the rustc-wrapper key in
  [build], the wrapper file, the per-server statistics) and the wrapper
  script itself (toolchains/rustc-wrapper) with a fake sccache and fake
  compilers.

Run from the repository root (-B: no __pycache__ in the repository):
    python3 -I -B -m unittest discover -s toolchains/tests -t . -v
"""

from __future__ import annotations

import contextlib
import dataclasses
import errno
import fcntl
import hashlib
import io
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from collections.abc import Callable, Sequence
from typing import Any, override
from unittest import mock

sys.dont_write_bytecode = True

from cst_core.domain.errors import Usage
from cst_core.domain.text import cgroup_v2_path
from toolchains.domain import build as tcd_build
from toolchains.domain import common as tcd_common
from toolchains.domain import config as tcd_config
from toolchains.domain import uv as tcd_uv
from toolchains.adapters import uv as tc_uv
from toolchains.adapters import cargo as tc_cargo
from toolchains.adapters import sccache as tc_sccache
from toolchains.domain import prune as tcd_prune
from toolchains.adapters import build_tree as tc_build_tree
from toolchains import wiring as tc_wiring
from toolchains.adapters import home_files as tc_home_files
from toolchains.adapters import processes as tc_processes
from cst_core.ports import CommandResult
from toolchains.application import prune as tca_prune
from toolchains.application import python_uv as tca_python_uv
from toolchains.adapters import rustup as tc_rustup
from toolchains.tests.test_prune_rust_build import NOW, TOOL, Base, H

FAKE_CARGO = r"""#!/bin/sh
# A fake cargo: `metadata ... --manifest-path M` answers with a build folder
# derived from M's folder (sha256, 2 + 14 hex digits, like cargo's layout).
echo "$*" >>"$FAKE_CARGO_LOG"
m=""; prev=""
for a in "$@"; do [ "$prev" = "--manifest-path" ] && m="$a"; prev="$a"; done
d=$(dirname "$m")
case "$d" in
    *fail*) echo "error: failed to parse manifest at $m" >&2; exit 101 ;;
    *fuzz*) printf "error: current package believes it's in a workspace when it's not:\nAlternatively, add an empty [workspace] table\n" >&2; exit 101 ;;
    *slow*) sleep 5 ;;
esac
h=$(printf %s "$d" | sha256sum | cut -c1-16)
pk="{\"manifest_path\": \"$m\"}"
if [ -f "$d/members" ]; then
    while read -r x; do pk="$pk, {\"manifest_path\": \"$d/$x/Cargo.toml\"}"; done <"$d/members"
fi
printf '{"packages": [%s], "workspace_root": "%s", "build_directory": "%s/%s/%s"}\n' \
    "$pk" "$d" "$FAKE_ROOT" "$(echo "$h" | cut -c1-2)" "$(echo "$h" | cut -c3-16)"
"""

GIT_ENV = {
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
}


def key_of(folder: str) -> str:
    h = hashlib.sha256(folder.encode()).hexdigest()[:16]
    return f"{h[:2]}/{h[2:]}"


class RulesBase(Base):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.ws = os.path.join(self.home, "Workspace")
        self.cargo_log = os.path.join(self.tmp, "cargo.log")
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        env = dict(
            GIT_ENV,
            FAKE_ROOT=self.root,
            FAKE_CARGO_LOG=self.cargo_log,
            PATH=self.bin + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
        )
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop("RUSTUP_HOME", None)
        os.environ.pop("UV_CACHE_DIR", None)
        cargo_bin = os.path.join(self.home, ".cargo/bin")
        os.makedirs(cargo_bin, exist_ok=True)
        self.exe(os.path.join(cargo_bin, "cargo"), FAKE_CARGO)

    @staticmethod
    def exe(path: str, text: str) -> str:
        with open(path, "w") as f:
            f.write(text)
        os.chmod(path, 0o755)
        return path

    def git(self, *args: str, cwd: str | None = None) -> None:
        subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)

    def repo(self, rel: str, crates: Sequence[str] = ("",)) -> str:
        """A git repository under ~/Workspace with one commit and a
        Cargo.toml in each of CRATES (relative folders)."""
        path = os.path.join(self.ws, rel)
        os.makedirs(path)
        for c in crates:
            os.makedirs(os.path.join(path, c), exist_ok=True)
            with open(os.path.join(path, c, "Cargo.toml"), "w") as f:
                f.write('[package]\nname = "x"\nversion = "0.1.0"\n')
        self.git("init", "-q", path)
        self.git("add", "-A", cwd=path)
        self.git("commit", "-q", "-m", "init", cwd=path)
        return path

    def worktree(self, repo: str, path: str) -> str:
        self.git("worktree", "add", "-q", "--detach", path, cwd=repo)
        return path

    def asked(self) -> list[str]:
        try:
            with open(self.cargo_log) as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []


class OrphanTest(RulesBase):
    def test_orphans_are_deleted_claimed_kept(self) -> None:
        main = self.repo("proj")
        wt = self.worktree(main, os.path.join(self.ws, "proj-wt"))
        # A linked worktree inside target/: never walked, but git names it.
        nested = self.worktree(main, os.path.join(main, "target/proof/wt"))
        for d in (main, wt, nested):
            self.folder(key_of(d), 10)
        self.folder("ee/0123456789abcd", 10)  # nobody's
        self.folder("ef/0123456789abcd", 1)  # nobody's, but within MIN_KEEP
        rc, out = self.run_main("prune", "plan")
        self.assertEqual(rc, 0, out)
        self.assertIn("3 folder(s) claimed by a workspace, 2 not claimed", out)
        self.assertRegex(out, r"delete .*ee/0123456789abcd orphan: no workspace claims it")
        self.assertRegex(out, r"keep .*ef/0123456789abcd active .* \(within MIN_KEEP\)")
        self.assertTrue(all("--offline --no-deps" in a for a in self.asked()))
        rc, out = self.run_main("prune", "apply")
        self.assertEqual(rc, 0, out)
        self.assertFalse(self.present("ee/0123456789abcd"))
        for k in (key_of(main), key_of(wt), key_of(nested), "ef/0123456789abcd"):
            self.assertTrue(self.present(k), k)
        # The worktree is removed: its folder is an orphan from now on.
        self.git("worktree", "remove", "--force", wt, cwd=main)
        rc, out = self.run_main("prune", "apply")
        self.assertFalse(self.present(key_of(wt)))
        self.assertTrue(self.present(key_of(nested)))

    def test_scratchpad_standalone_repo_is_claimed(self) -> None:
        main = self.repo("proj")
        scratch_repo = os.path.join(self.home, "Scratchpad", "mutants-clone")
        os.makedirs(scratch_repo)
        with open(os.path.join(scratch_repo, "Cargo.toml"), "w", encoding="utf-8") as fh:
            fh.write('[package]\nname = "scratch-x"\nversion = "0.1.0"\n')
        self.git("init", "-q", scratch_repo)
        self.git("add", "-A", cwd=scratch_repo)
        self.git("commit", "-q", "-m", "init", cwd=scratch_repo)
        self.folder(key_of(main), 10)
        self.folder(key_of(scratch_repo), 10)
        self.folder("ee/0123456789abcd", 10)
        rc, out = self.run_main("prune", "apply")
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.present(key_of(main)))
        self.assertTrue(self.present(key_of(scratch_repo)))
        self.assertFalse(self.present("ee/0123456789abcd"))

    def test_members_are_covered_and_caches_skipped(self) -> None:
        main = self.repo("ws", crates=("", "crates/a", "crates/b", "fuzz", "vendor-home/registry/src/x"))
        with open(os.path.join(main, "members"), "w") as f:
            f.write("crates/a\ncrates/b\n")
        open(os.path.join(main, "vendor-home/registry/CACHEDIR.TAG"), "w").close()
        self.folder(key_of(main), 10)
        self.folder("ee/0123456789abcd", 10)
        rc, out = self.run_main("prune", "plan")
        self.assertEqual(rc, 0, out)
        asked = "\n".join(self.asked())
        self.assertNotIn("crates/a", asked)  # answered by the workspace root
        self.assertNotIn("vendor-home", asked)  # a cache folder: not searched
        self.assertIn("fuzz", asked)  # asked, builds nothing: not a failure
        self.assertIn("1 folder(s) claimed by a workspace, 1 not claimed", out)
        self.assertNotIn("NOT looked for", out)

    def assert_no_orphans(self, out: str, why: str) -> None:
        self.assertIn("orphans: NOT looked for in this run", out)
        self.assertIn(why, out)
        self.assertNotIn("orphan: no workspace claims it", out)

    def test_failed_metadata_means_no_orphans(self) -> None:
        main = self.repo("proj", crates=("", "tools/fail"))
        self.folder(key_of(main), 10)
        self.folder("ee/0123456789abcd", 10)
        rc, out = self.run_main("prune", "plan")
        self.assert_no_orphans(out, "failed to parse manifest")
        rc, out = self.run_main("prune", "apply")
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.present("ee/0123456789abcd"))
        self.assertIn("NOT looked for", out)

    def test_timeout_means_no_orphans(self) -> None:
        main = self.repo("slow")
        self.folder(key_of(main), 10)
        self.folder("ee/0123456789abcd", 10)
        self.limits = tcd_prune.Limits(cmd_timeout=1)
        rc, out = self.run_main("prune", "apply")
        self.assertEqual(rc, 0, out)
        self.assertIn("took longer than", out)
        self.assertTrue(self.present("ee/0123456789abcd"))

    def test_repository_that_git_cannot_list_means_no_orphans(self) -> None:
        main = self.repo("proj")
        os.makedirs(os.path.join(self.ws, "broken/.git"))  # an empty .git folder
        self.folder(key_of(main), 10)
        self.folder("ee/0123456789abcd", 10)
        _rc, out = self.run_main("prune", "apply")
        self.assertIn("git worktree list", out)
        self.assertTrue(self.present("ee/0123456789abcd"))

    def test_no_workspace_or_no_claim_means_no_orphans(self) -> None:
        self.folder("ee/0123456789abcd", 10)
        _rc, out = self.run_main("prune", "plan")
        self.assert_no_orphans(out, "~/Workspace not found")
        os.makedirs(self.ws)
        _rc, out = self.run_main("prune", "plan")
        self.assert_no_orphans(out, "no workspace claims any folder")
        _rc, _out = self.run_main("prune", "apply")
        self.assertTrue(self.present("ee/0123456789abcd"))

    def test_rule_can_be_turned_off(self) -> None:
        main = self.repo("proj")
        self.folder(key_of(main), 10)
        self.folder("ee/0123456789abcd", 10)
        self.write_conf("ORPHANS=no\n")
        rc, out = self.run_main("prune", "apply")
        self.assertEqual(rc, 0, out)
        self.assertIn("orphans: the rule is off", out)
        self.assertTrue(self.present("ee/0123456789abcd"))
        self.assertEqual(self.asked(), [])

    def test_in_use_orphan_is_kept(self) -> None:
        main = self.repo("proj")
        self.folder(key_of(main), 10)
        self.folder("ee/0123456789abcd", 10)
        plan = tcd_build.decide(
            tc_build_tree.scan(self.root, NOW)[0],
            tc_home_files.load_settings(self.home, TOOL).rust,
            NOW,
            {"ee/0123456789abcd": [(7, "rustc")]},
            {key_of(main): [main]},
        )
        self.assertEqual({f.key: a for f, a, _ in plan}["ee/0123456789abcd"], "keep")

    @unittest.skipUnless(shutil.which("cargo") and shutil.which("rustup"), "cargo not installed")
    def test_real_cargo_names_the_same_folder(self) -> None:
        """The real cargo (read only) answers with a folder in the root."""
        real = os.path.expanduser("~/.rustup")
        os.environ["RUSTUP_HOME"] = real  # read only: the installed toolchains
        os.unlink(os.path.join(self.home, ".cargo/bin/cargo"))
        main = self.repo("real")
        os.makedirs(os.path.join(main, "src"))
        open(os.path.join(main, "src/lib.rs"), "w").close()
        ws = tc_cargo.claimed_folders(self.root, self.home, self.limits)
        if ws.incomplete and ("toolchain" in ws.incomplete or "rustup" in ws.incomplete):
            self.skipTest(ws.incomplete)
        self.assertEqual(ws.incomplete, "")
        self.assertEqual(len(ws.claimed), 1)
        self.assertRegex(next(iter(ws.claimed)), r"\A[0-9a-f]{2}/[0-9a-f]{14}\Z")
        self.assertEqual(os.listdir(self.root), [])  # metadata created nothing


class IncrementalTest(RulesBase):
    def build_folder(self, key: str, age_h: float) -> str:
        path = self.folder(key, age_h)
        for rel in (
            "debug/incremental/foo-1/s-abc/dep-graph.bin",
            "x86_64-unknown-linux-gnu/debug/incremental/bar-2/s-def/query-cache.bin",
            "x86_64-unknown-linux-gnu/debug/deps/libbar.rlib",
        ):
            p = os.path.join(path, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(os.urandom(32 * 1024))
        self.age(path, age_h)
        return path

    def test_measure_finds_incremental(self) -> None:
        self.build_folder("aa/0123456789abcd", 10)
        f = tc_build_tree.scan(self.root, NOW)[0][0]
        self.assertEqual(
            sorted(os.path.relpath(d.path, f.path) for d in f.inc),
            ["debug/incremental", "x86_64-unknown-linux-gnu/debug/incremental"],
        )
        self.assertGreaterEqual(f.inc_size, 64 * 1024)
        self.assertLess(f.inc_size, f.size)

    def test_idle_folder_loses_only_incremental(self) -> None:
        path = self.build_folder("aa/0123456789abcd", 10)
        self.build_folder("bb/0123456789abcd", 3)  # used 3h ago: untouched
        before = tc_build_tree.scan(self.root, NOW)[0]
        activity = {f.key: f.activity for f in before}
        rc, out = self.run_main("prune", "plan")
        self.assertRegex(out, r"trim .*aa/0123456789abcd incremental of an idle folder \(idle 10.0h; frees")
        self.assertIn("and the incremental folders of 1 more", out)
        self.assertTrue(os.path.isdir(os.path.join(path, "debug/incremental")))
        rc, out = self.run_main("prune", "apply")
        self.assertEqual(rc, 0, out)
        self.assertIn("deleted the incremental folders of aa/0123456789abcd", out)
        self.assertFalse(os.path.exists(os.path.join(path, "debug/incremental")))
        self.assertFalse(os.path.exists(os.path.join(path, "x86_64-unknown-linux-gnu/debug/incremental")))
        self.assertTrue(os.path.isfile(os.path.join(path, "debug/deps/libfoo-0123.rlib")))
        self.assertTrue(os.path.isfile(os.path.join(path, "x86_64-unknown-linux-gnu/debug/deps/libbar.rlib")))
        self.assertTrue(os.path.isdir(os.path.join(self.root, "bb/0123456789abcd/debug/incremental")))
        after = {f.key: f for f in tc_build_tree.scan(self.root, NOW)[0]}
        # The folder's last activity did not move: MAX_IDLE still counts from the last build.
        self.assertEqual(after["aa/0123456789abcd"].activity, activity["aa/0123456789abcd"])
        self.assertEqual(after["aa/0123456789abcd"].inc, [])
        self.assertEqual([n for n in os.listdir(self.root) if n.startswith(".")], [])  # no trash left
        rc, out = self.run_main("status", "--brief")
        self.assertIn("incremental of 1 folder(s)", out)

    def test_off_and_locked(self) -> None:
        path = self.build_folder("aa/0123456789abcd", 10)
        self.write_conf("INCREMENTAL_IDLE=off\n")
        rc, out = self.run_main("prune", "apply")
        self.assertTrue(os.path.isdir(os.path.join(path, "debug/incremental")))
        self.write_conf("INCREMENTAL_IDLE=6h\n")
        fd = os.open(os.path.join(path, "debug/.cargo-build-lock"), os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            rc, out = self.run_main("prune", "apply")
        finally:
            os.close(fd)
        self.assertEqual(rc, 0, out)
        self.assertIn("skipped aa/0123456789abcd: cargo lock held", out)
        self.assertTrue(os.path.isdir(os.path.join(path, "debug/incremental")))

    def test_leftover_of_a_trim_is_deleted(self) -> None:
        name = ".cst-toolchains-trash-aa0123456789abcd-inc0-123"
        self.assertTrue(tcd_build.TRASH_NAME.match(name))
        os.makedirs(os.path.join(self.root, name, "s-x"))
        _rc, out = self.run_main("prune", "apply")
        self.assertIn(f"deleted leftover {name}", out)
        self.assertFalse(os.path.exists(os.path.join(self.root, name)))

    def test_cap_counts_the_trim(self) -> None:
        f = tcd_build.Folder(self.root, "aa", "00000000000001")
        f.size, f.activity, f.inc = 100 << 30, NOW - 10 * H, [tcd_build.IncrementalDir("x", 60 << 30)]
        g = tcd_build.Folder(self.root, "aa", "00000000000002")
        g.size, g.activity = 30 << 30, NOW - 20 * H
        pol = tcd_build.RustPolicy(max_idle=48 * H, max_total=80 << 30, min_keep=2 * H, incremental_idle=6 * H)
        # 130 GiB, trim frees 60: 70 <= 80, nothing else needed.
        acts = {x.key: a for x, a, _ in tcd_build.decide([f, g], pol, NOW, {})}
        self.assertEqual(acts, {"aa/00000000000001": "trim", "aa/00000000000002": "keep"})
        pol = dataclasses.replace(pol, max_total=20 << 30)
        acts = {x.key: a for x, a, _ in tcd_build.decide([f, g], pol, NOW, {})}
        self.assertEqual(acts, {"aa/00000000000001": "delete", "aa/00000000000002": "delete"})


class UvBase(RulesBase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.cache = os.path.join(self.home, ".cache/uv")
        self.uv_log = os.path.join(self.tmp, "uv.log")
        os.environ["FAKE_UV_LOG"] = self.uv_log
        self.fake_uv()

    def fake_uv(
        self,
        prune: str = 'echo "Removed 3 files (1.5MiB)"',
        help_extra: str = "",
        dry: str = 'echo "Would remove 2 files (1.0MiB)"',
    ) -> None:
        self.exe(
            os.path.join(self.bin, "uv"),
            f"""#!/bin/sh
echo "$* | $UV_LOCK_TIMEOUT" >>"$FAKE_UV_LOG"
case "$*" in
    --version) echo "uv 0.0.0-test" ;;
    "cache prune --help") echo "Usage: uv cache prune [OPTIONS]"; echo "      --force"; echo "{help_extra}" ;;
    "cache prune --dry-run"*) {dry} ;;
    "cache prune"*) {prune} ;;
esac
""",
        )

    def uv_calls(self) -> list[str]:
        try:
            with open(self.uv_log) as f:
                return [c for c in f.read().splitlines() if "--help" not in c and "--version" not in c]
        except FileNotFoundError:
            return []


class UvTest(UvBase):
    def test_missing_cache_is_nothing_to_do(self) -> None:
        rc, out = self.run_main("prune", "apply", "python:uv")
        self.assertEqual(rc, 0, out)
        self.assertIn("does not exist: nothing to do", out)
        self.assertEqual(self.uv_calls(), [])

    def test_prune_runs_on_this_cache_once_per_interval(self) -> None:
        os.makedirs(self.cache)
        rc, out = self.run_main("prune", "plan", "python:uv")
        self.assertEqual(rc, 0, out)
        self.assertIn("this uv has no --dry-run", out)
        self.assertEqual(self.uv_calls(), [])
        rc, out = self.run_main("prune", "apply")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.uv_calls(), [f"cache prune --cache-dir {self.cache} --no-progress | 60"])
        self.assertIn("python:uv: uv: Removed 3 files (1.5MiB)", out)
        rc, out = self.run_main("status", "--brief")
        self.assertIn("python:uv: last prune: ", out)
        self.assertIn("removed 3 file(s) (2 MiB)", out)
        # The timer again within INTERVAL: not due. Named: runs.
        rc, out = self.run_main("prune", "apply")
        self.assertIn("not due", out)
        self.assertEqual(len(self.uv_calls()), 1)
        rc, out = self.run_main("prune", "apply", "python:uv")
        self.assertEqual(len(self.uv_calls()), 2)

    def test_dry_run_when_uv_has_one(self) -> None:
        os.makedirs(self.cache)
        self.fake_uv(help_extra="      --dry-run")
        rc, out = self.run_main("prune", "plan", "python")
        self.assertEqual(rc, 0, out)
        self.assertIn("uv: Would remove 2 files", out)
        self.assertNotIn("failed", out)
        self.assertTrue(self.uv_calls()[0].startswith("cache prune --dry-run"))

    def test_a_failed_dry_run_is_marked_failed(self) -> None:
        os.makedirs(self.cache)
        self.fake_uv(help_extra="      --dry-run", dry='echo "error: cache is corrupt" >&2; exit 2')
        rc, out = self.run_main("prune", "plan", "python:uv")
        self.assertEqual(rc, 1, out)
        self.assertIn("  uv: error: cache is corrupt\n  uv cache prune --dry-run failed (exit 2)\n", out)
        self.assertIn("(plan: nothing deleted)", out)
        # A uv that cannot start or does not end is a failure too.
        for exc in (PermissionError(13, "Permission denied"), subprocess.TimeoutExpired(["uv"], 60)):

            def run(_args: Sequence[str], exc: Exception = exc) -> subprocess.CompletedProcess[str]:
                raise exc

            lines, ok = tc_uv.uv_prune_preview(run, self.cache)
            self.assertFalse(ok)
            self.assertEqual(lines, [f"uv cache prune --dry-run failed: {exc}"])

    def test_a_dry_run_that_waits_for_another_uv_is_no_failure(self) -> None:
        os.makedirs(self.cache)
        wait = 'echo "error: Timeout (5s) when waiting for lock on `/c/.lock` at `/c`, is another uv process running?" >&2; exit 2'
        self.fake_uv(help_extra="      --dry-run", dry=wait)
        rc, out = self.run_main("prune", "plan", "python:uv")
        self.assertEqual(rc, 0, out)
        self.assertIn("waited for the cache lock (another uv runs): no preview this time", out)
        self.assertNotIn("dry-run failed", out)

    def test_held_lock_skips(self) -> None:
        os.makedirs(self.cache)
        lock = os.path.join(self.cache, ".lock")
        open(lock, "w").close()
        fd = os.open(lock, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH)  # what every running uv command holds
            rc, out = self.run_main("prune", "apply", "python:uv")
            _rc2, out2 = self.run_main("prune", "plan", "python:uv")
        finally:
            os.close(fd)
        self.assertEqual(rc, 0, out)
        self.assertIn("a uv command is using the cache", out)
        self.assertIn("apply would skip it", out2)
        self.assertEqual(self.uv_calls(), [])

    def test_failures(self) -> None:
        os.makedirs(self.cache)
        # uv 0.12's own words when UV_LOCK_TIMEOUT runs out: a skip, retried next run.
        self.fake_uv(
            prune="echo 'Cache is currently in-use, waiting for other uv processes to finish'; "
            "echo 'error: Timeout (60s) when waiting for lock on `/c` at `/c/.lock`, is another "
            "uv process running? You can set `UV_LOCK_TIMEOUT` to increase the timeout.' >&2; exit 2"
        )
        rc, out = self.run_main("prune", "apply", "python:uv")
        self.assertEqual(rc, 0, out)
        self.assertIn("uv waited 60s for its cache lock", out)
        self.assertIsNone(tc_home_files.read_state(self.home, "python:uv"))
        self.fake_uv(prune="echo 'error: something else' >&2; exit 2")
        rc, out = self.run_main("prune", "apply", "python:uv")
        self.assertEqual(rc, 1, out)
        self.assertIn("uv cache prune failed: error: something else", out)
        # An error that names the lock but is not the timeout (a root-owned
        # cache after `sudo uv`) is a failure, not a lock wait.
        for err in (
            "error: failed to open file `/c/.lock`: Permission denied (os error 13)",
            "error: Could not acquire lock: Read-only file system (os error 30)",
            "error: the cache is in use by root",
        ):
            self.fake_uv(prune=f"echo '{err}' >&2; exit 2")
            rc, out = self.run_main("prune", "apply", "python:uv")
            self.assertEqual(rc, 1, (err, out))
            self.assertIn(f"uv cache prune failed: {err}", out)
            self.assertNotIn("waited", out)

    def test_no_uv_is_refused(self) -> None:
        os.makedirs(self.cache)
        with mock.patch.dict(os.environ, {"PATH": self.tmp}):
            rc, out = self.run_main("prune", "apply", "python:uv")
            self.assertEqual(rc, 1, out)
            self.assertIn("uv not found on PATH", out)
            rc, out = self.run_main("status")
            self.assertIn("not found on PATH (prune refuses)", out)


class UvBudgetTest(UvBase):
    """The run's time budget (RUN_BUDGET): bounded targets first, and
    nothing started that cannot end before it."""

    def test_uv_runs_before_rust_build(self) -> None:
        os.makedirs(self.cache)
        rc, out = self.run_main("prune", "apply")
        self.assertEqual(rc, 0, out)
        self.assertLess(out.index("python:uv:"), out.index("rust:build:"))
        rc, out = self.run_main("prune", "plan")
        self.assertLess(out.index("== rust:build"), out.index("== python:uv"))  # plan keeps the order

    def test_used_up_budget_starts_nothing(self) -> None:
        os.makedirs(self.cache)
        self.folder("aa/0123456789abcd", 100)  # MAX_IDLE: would be deleted
        self.limits = tcd_prune.Limits(run_budget=0)
        rc, out = self.run_main("prune", "apply")
        self.assertEqual(rc, 0, out)
        self.assertIn("python:uv: skipped: the run's time budget", out)
        self.assertIn("rust:build: stopped before aa/0123456789abcd: the run's time budget", out)
        self.assertIn("stopped at the time budget", out)
        self.assertTrue(self.present("aa/0123456789abcd"))
        self.assertEqual(self.uv_calls(), [])
        self.assertIsNone(tc_home_files.read_state(self.home, "python:uv"))  # tried again next run

    def test_uv_timeout_follows_the_budget(self) -> None:
        os.makedirs(self.cache)
        seen: list[float] = []
        s = self.session()
        t = tca_python_uv.PythonUv(self.home, NOW, tcd_uv.UvPolicy(interval=0), s.machine, s.limits)
        t.deadline = time.monotonic() + 200

        def prune(uv: str, cache: str, timeout: float) -> CommandResult:
            seen.append(timeout)
            return CommandResult(0, "", "")

        with mock.patch.object(s.machine.uv, "prune", prune):
            self.assertEqual(t.apply(), 0)
        self.assertEqual(len(seen), 1)
        self.assertLessEqual(seen[0], 200)
        self.assertGreater(seen[0], 150)

    def test_rm_is_stopped_at_the_deadline(self) -> None:
        d = os.path.join(self.tmp, "big")
        os.makedirs(d)
        with mock.patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("rm", 1)):
            ok, msg = tc_build_tree.remove_tree(d, 1)
        self.assertFalse(ok)
        self.assertIn("next run deletes the rest", msg)


class ManagerPathTest(UvBase):
    """auto on checks python:uv with the PATH the timer runs with (the user
    manager's), not with this command's (root's, from snapshots setup)."""

    def test_uv_on_the_managers_path_only(self) -> None:
        self.write_cargo_config('[build]\nbuild-dir = "/tmp/elsewhere"\n')  # rust:build refuses
        self.manager_env = f"LANG=C\nPATH={self.bin}:/usr/bin\n"
        with mock.patch.dict(os.environ, {"PATH": self.tmp}):
            rc, out = self.run_main("auto", "on")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("python:uv", out)
        self.assertIn("rust:build: build-dir", out)
        self.assertIn("each timer run tries it and reports it as refused", out)
        self.assertNotIn("the timer skips it", out)

    def test_uv_missing_on_the_managers_path(self) -> None:
        # A manager PATH of the test's own: an empty folder. /usr/bin:/bin
        # would find a uv installed there (Fedora packages one).
        empty = os.path.join(self.tmp, "manager-bin")
        os.makedirs(empty)
        self.manager_env = f"PATH={empty}\n"
        rc, out = self.run_main("auto", "on")  # uv is on this command's PATH (self.bin)
        self.assertEqual(rc, 0, out)
        self.assertIn("python:uv: uv not found on PATH", out)
        self.assertIn("looked for in the PATH of your user manager, which the timer uses", out)

    def test_unreadable_manager_path_says_so(self) -> None:
        self.write_cargo_config('[build]\nbuild-dir = "/tmp/elsewhere"\n')
        self.manager_env = ""
        rc, out = self.run_main("auto", "on")
        self.assertEqual(rc, 0, out)
        self.assertIn("rust:build: build-dir", out)
        self.assertIn("which could not be read", out)
        with mock.patch.dict(os.environ, {"PATH": self.tmp}):
            self.write_conf_raw("RUST_BUILD_ENABLED=no\nGO_BUILD_ENABLED=no\n")
            rc, out = self.run_main("auto", "on")
        self.assertEqual(rc, 1, out)
        self.assertIn("uv not found on PATH", out)

    def test_quoted_value_is_not_parsed(self) -> None:
        units = self.session().units
        self.manager_env = "PATH=$'/a\\nb'\n"
        self.assertIsNone(units.manager_path())
        self.manager_env = "PATH=/x:/y\n"
        self.assertEqual(units.manager_path(), "/x:/y")


class RecheckTest(RulesBase):
    """The plan uses the activity measured when the run started; a build can
    write to a folder (and end) before apply gets to it. Each folder is
    measured again while its locks are held, right before it is renamed."""

    build_folder = IncrementalTest.build_folder

    def touch_after_scan(self, rel: str, age_h: float) -> None:
        """Write REL (in the root) AGE_H hours before NOW, after apply has
        scanned and planned (at its first look at the processes)."""
        real = tc_processes.proc_users
        done: list[int] = []

        def hooked(root: str) -> tuple[dict[str, list[tuple[str, str]]], int]:
            if not done:
                done.append(1)
                p = os.path.join(self.root, rel)
                os.makedirs(os.path.dirname(p), exist_ok=True)
                with open(p, "wb") as f:
                    f.write(b"x" * 4096)
                os.utime(p, (NOW - age_h * H, NOW - age_h * H))
            return real(root)

        tree = self.tree()
        p = mock.patch.object(tree, "open_by", hooked)
        p.start()
        self.addCleanup(p.stop)
        self.tree_for_main = tree

    def test_built_after_the_scan_is_kept(self) -> None:
        self.folder("aa/0123456789abcd", 100)  # MAX_IDLE: planned for deletion
        self.touch_after_scan("aa/0123456789abcd/debug/deps/libnew.rlib", 0.1)
        rc, out = self.run_main("prune", "apply")
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.present("aa/0123456789abcd"), out)
        self.assertIn("not deleted: aa/0123456789abcd: measured again: active 6m ago (within MIN_KEEP)", out)
        self.assertIn("deleted 0 folder(s)", out)
        self.assertEqual([n for n in os.listdir(self.root) if n.startswith(".")], [])

    def test_still_idle_after_the_scan_is_deleted(self) -> None:
        self.folder("aa/0123456789abcd", 100)
        self.touch_after_scan("aa/0123456789abcd/debug/deps/libnew.rlib", 80)  # still > MAX_IDLE
        rc, out = self.run_main("prune", "apply")
        self.assertEqual(rc, 0, out)
        self.assertFalse(self.present("aa/0123456789abcd"), out)
        self.assertIn("deleted aa/0123456789abcd", out)

    def test_trim_rechecked(self) -> None:
        path = self.build_folder("aa/0123456789abcd", 10)  # INCREMENTAL_IDLE: planned trim
        self.touch_after_scan("aa/0123456789abcd/debug/incremental/foo-1/s-new/dep-graph.bin", 0.5)
        rc, out = self.run_main("prune", "apply")
        self.assertEqual(rc, 0, out)
        self.assertIn("not trimmed: aa/0123456789abcd: measured again", out)
        self.assertTrue(os.path.isdir(os.path.join(path, "debug/incremental")))
        self.assertTrue(os.path.isdir(os.path.join(path, "x86_64-unknown-linux-gnu/debug/incremental")))

    def test_trim_uses_the_fresh_incremental_list(self) -> None:
        path = self.build_folder("aa/0123456789abcd", 10)
        # A new incremental folder (another profile) that is itself old: the
        # folder is still idle; the trim takes it too.
        self.touch_after_scan("aa/0123456789abcd/release/incremental/x/s/q.bin", 9)
        rc, out = self.run_main("prune", "apply")
        self.assertEqual(rc, 0, out)
        for rel in ("debug/incremental", "release/incremental", "x86_64-unknown-linux-gnu/debug/incremental"):
            self.assertFalse(os.path.exists(os.path.join(path, rel)), rel)
        self.assertTrue(os.path.isfile(os.path.join(path, "debug/deps/libfoo-0123.rlib")))

    def test_cap_takes_the_next_after_a_recheck(self) -> None:
        self.write_conf("MAX_TOTAL=100K\nINCREMENTAL_IDLE=off\n")
        self.folder("aa/00000000000001", 20, kib=96)  # least recently active: the cap's first pick
        self.folder("aa/00000000000002", 10, kib=96)
        self.touch_after_scan("aa/00000000000001/debug/deps/libnew.rlib", 0.2)
        rc, out = self.run_main("prune", "apply")
        self.assertEqual(rc, 0, out)
        self.assertIn("not deleted: aa/00000000000001: measured again", out)
        self.assertTrue(self.present("aa/00000000000001"))
        self.assertFalse(self.present("aa/00000000000002"), out)

    def test_delete_folder_honours_a_failed_recheck(self) -> None:
        self.folder("aa/0123456789abcd", 100)
        f = tc_build_tree.scan(self.root, NOW)[0][0]
        result, detail = self.tree().delete(self.root, f, NOW, {}, lambda: "measured again: x", None)
        self.assertEqual((result, detail), ("changed", "measured again: x"))
        self.assertTrue(self.present("aa/0123456789abcd"))


class ToolchainReportTest(RulesBase):
    def test_report(self) -> None:
        rh = os.path.join(self.tmp, "rustup")
        os.environ["RUSTUP_HOME"] = rh
        host = "x86_64-unknown-linux-gnu"
        for n in ("1.95.0", "1.98.1", "nightly-2026-06-01", "nightly", "stable"):
            p = os.path.join(rh, "toolchains", f"{n}-{host}", "bin")
            os.makedirs(p)
            with open(os.path.join(p, "rustc"), "wb") as f:
                f.write(b"x" * 4096)
        with open(os.path.join(rh, "settings.toml"), "w") as f:
            f.write(f'version = "12"\ndefault_toolchain = "stable-{host}"\n\n[overrides]\n')
        a = self.repo("a")
        with open(os.path.join(a, "rust-toolchain.toml"), "w") as f:
            f.write('[toolchain]\nchannel = "1.98.1"\ncomponents = ["clippy"]\n')
        b = self.repo("b")
        with open(os.path.join(b, "rust-toolchain"), "w") as f:
            f.write("nightly-2026-06-01\n")
        c = self.repo("c")
        with open(os.path.join(c, "rust-toolchain.toml"), "w") as f:
            f.write('[toolchain]\nchannel = "1.80.0"\n')
        lines = "\n".join(tc_rustup.toolchain_lines(self.home, self.limits))
        self.assertIn("default:  stable", lines)
        self.assertRegex(lines, r"1\.98\.1 +pinned by ~/Workspace/a/rust-toolchain.toml")
        self.assertRegex(lines, r"nightly-2026-06-01 +pinned by ~/Workspace/b/rust-toolchain")
        self.assertRegex(lines, r"stable +the default")
        self.assertIn("rustup toolchain uninstall 1.95.0 nightly\n", lines + "\n")
        self.assertIn("pinned but not installed (the next build there downloads it): 1.80.0", lines)
        self.assertEqual(len(os.listdir(os.path.join(rh, "toolchains"))), 5)  # nothing removed
        _rc, out = self.run_main("status")
        self.assertIn("== rust toolchains (a report: CST never removes one)", out)

    def test_damaged_rustup_settings_read_as_none(self) -> None:
        # settings.toml that is not TOML, or holds other types: no default from it (rustup is asked;
        # here there is none), no overrides.
        rh = os.path.join(self.tmp, "rustup")
        os.environ["RUSTUP_HOME"] = rh
        os.makedirs(os.path.join(rh, "toolchains", "stable-x86_64-unknown-linux-gnu"))
        for text in ("default_toolchain = [", "default_toolchain = 5\noverrides = 3\n", 'overrides = {"/a" = 1}\n'):
            with self.subTest(text=text), mock.patch.object(shutil, "which", return_value=None):
                with open(os.path.join(rh, "settings.toml"), "w") as f:
                    f.write(text)
                self.assertEqual(tc_rustup.rustup_default(self.home, rh), "")
                lines = "\n".join(tc_rustup.toolchain_lines(self.home, self.limits))
                self.assertIn("default:  unknown", lines)
                self.assertNotIn("rustup override for", lines)

    def test_a_run_summary_that_is_not_an_object_reads_as_none(self) -> None:
        path = tc_home_files.state_path(self.home, "python:uv")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        for text in ("not json", "[1]", '"x"', "null", ""):
            with self.subTest(text=text):
                with open(path, "w") as f:
                    f.write(text)
                self.assertIsNone(tc_home_files.read_state(self.home, "python:uv"))
        with open(path, "w") as f:
            f.write('{"deleted": 2}')
        self.assertEqual(tc_home_files.read_state(self.home, "python:uv"), {"deleted": 2})  # keys not checked

    def test_named_in_build_files_is_not_offered(self) -> None:
        rh = os.path.join(self.tmp, "rustup")
        os.environ["RUSTUP_HOME"] = rh
        host = "x86_64-unknown-linux-gnu"
        for n in ("1.95.0", "1.98.0", "1.99.1", "nightly-2026-06-01", "nightly-2026-08-21", "nightly", "stable"):
            os.makedirs(os.path.join(rh, "toolchains", f"{n}-{host}", "bin"))
        with open(os.path.join(rh, "settings.toml"), "w") as f:
            f.write(f'default_toolchain = "stable-{host}"\n')
        a = self.repo("lush")
        with open(os.path.join(a, "Makefile"), "w") as f:
            f.write("GTK_LUSH_PUBLIC_API_TOOLCHAIN ?= nightly-2026-06-01\nCARGO_FUZZ ?= cargo +nightly fuzz\n")
        os.makedirs(os.path.join(a, ".github/workflows"))
        with open(os.path.join(a, ".github/workflows/ci.yml"), "w") as f:
            f.write("jobs:\n  msrv:\n    steps:\n      - uses: dtolnay/rust-toolchain@1.98.0\n")
        os.makedirs(os.path.join(a, "scripts"))
        with open(os.path.join(a, "scripts/bench.sh"), "w") as f:
            f.write("RUSTUP_TOOLCHAIN=1.99.1 cargo bench   # not 1.95.0.1, not 21.95.0\n")
        lines = "\n".join(tc_rustup.toolchain_lines(self.home, self.limits))
        self.assertRegex(lines, r"nightly-2026-06-01 +named in ~/Workspace/lush/Makefile")
        self.assertRegex(lines, r"nightly +named in ~/Workspace/lush/Makefile \(not offered for removal\)")
        self.assertRegex(lines, r"1\.98\.0 +named in ~/Workspace/lush/.github/workflows/ci.yml")
        self.assertRegex(lines, r"1\.99\.1 +named in ~/Workspace/lush/scripts/bench.sh")
        self.assertRegex(lines, r"1\.95\.0 +not pinned or named")
        self.assertIn("rustup toolchain uninstall 1.95.0 nightly-2026-08-21\n", lines + "\n")
        # The warning comes before the command, not after it.
        self.assertLess(lines.index("NOT CHECKED"), lines.index("rustup toolchain uninstall"))

    def test_too_many_files_is_incomplete(self) -> None:
        d = os.path.join(self.tmp, "f")
        os.makedirs(d)
        files: list[str] = []
        for i in range(3):
            files.append(os.path.join(d, f"{i}.sh"))
            with open(files[-1], "w") as f:
                f.write("cargo +nightly build\n" if i == 2 else "true\n")
        self.assertEqual(
            tc_rustup.named_in(files, ["nightly"], self.limits.tool_files_max), ({"nightly": files[2]}, True)
        )
        self.assertEqual(tc_rustup.named_in(files, ["nightly"], 2), ({}, False))

    def test_incomplete_search_offers_no_command(self) -> None:
        rh = os.path.join(self.tmp, "rustup")
        os.environ["RUSTUP_HOME"] = rh
        os.makedirs(os.path.join(rh, "toolchains", "1.95.0-x86_64-unknown-linux-gnu"))
        lines = "\n".join(tc_rustup.toolchain_lines(self.home, self.limits))  # no ~/Workspace: incomplete
        self.assertIn("no removal command, because the search was incomplete", lines)
        self.assertNotIn("rustup toolchain uninstall", lines)

    def test_toolchain_pattern(self) -> None:
        p = tcd_build.toolchain_pattern
        for name, text in (
            ("nightly", "cargo +nightly fuzz"),
            ("nightly", "toolchain: nightly\n"),
            ("nightly-2026-06-01", "TC ?= nightly-2026-06-01"),
            ("1.98.0", "@1.98.0\n"),
            ("1.98.0", "cargo +1.98.0-x86_64-unknown-linux-gnu build"),
        ):
            self.assertTrue(p(name).search(text.encode()), (name, text))
        for name, text in (
            ("nightly", "nightly-2026-06-01"),
            ("1.98.0", "1.98.0.1"),
            ("1.98.0", "21.98.0"),
            ("nightly", "nightlyx"),
            ("stable", "unstable"),
        ):
            self.assertFalse(p(name).search(text.encode()), (name, text))

    def test_pinned_channel(self) -> None:
        d = os.path.join(self.tmp, "p")
        os.makedirs(d)
        cases = {
            "rust-toolchain.toml": ('[toolchain]\nchannel = "1.99.1"\n', "1.99.1"),
            "rust-toolchain": ("stable\n", "stable"),
        }
        for name, (text, want) in cases.items():
            with open(os.path.join(d, name), "w") as f:
                f.write(text)
            self.assertEqual(tc_rustup.pinned_channel(os.path.join(d, name)), want)
        with open(os.path.join(d, "rust-toolchain.toml"), "w") as f:
            f.write("not = [toml\n")
        self.assertEqual(tc_rustup.pinned_channel(os.path.join(d, "rust-toolchain.toml")), "")


class LeanDebugInfoTest(RulesBase):
    def cfg(self) -> str:
        with open(os.path.join(self.home, ".cargo/config.toml")) as f:
            return f.read()

    def test_off_by_default(self) -> None:
        before = self.cfg()
        _rc, out = self.run_main("config", "plan")
        self.assertIn("lean debug info: off (opt-in", out)
        self.assertIn("compile everything once", out)
        rc, out = self.run_main("config", "apply")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.cfg(), before)

    def test_setting_writes_once_and_flag_wins(self) -> None:
        self.write_conf_raw("RUST_LEAN_DEBUGINFO=yes\n")
        before = self.cfg()
        _rc, _out = self.run_main("config", "apply", "--no-lean-debuginfo")
        self.assertEqual(self.cfg(), before)
        _rc, out = self.run_main("config", "plan")
        self.assertIn("write", out)
        self.assertIn('[profile.dev] debug = "line-tables-only"', out)
        rc, out = self.run_main("config", "apply")
        self.assertEqual(rc, 0, out)
        text = self.cfg()
        self.assertTrue(text.startswith(before))
        self.assertIn("# Added by toolchains-setup.sh (CST) for RUST_LEAN_DEBUGINFO=yes", text)
        data = tomllib.loads(text)
        self.assertEqual(data["profile"]["dev"]["debug"], "line-tables-only")
        self.assertEqual(data["profile"]["dev"]["split-debuginfo"], "unpacked")
        self.assertIs(data["profile"]["dev"]["package"]["*"]["debug"], False)
        self.assertEqual(tc_build_tree.resolve_root(self.home, "cst toolchains"), self.root)  # build-dir still read
        _rc, out = self.run_main("config", "apply")
        self.assertIn("lean debug info already set", out)
        self.assertEqual(self.cfg(), text)
        # Turned off again: nothing is removed, and status says so.
        self.write_conf_raw("RUST_LEAN_DEBUGINFO=no\n")
        _rc, out = self.run_main("config", "plan")
        self.assertIn("lean debug info is set", out)

    def test_flag_alone_turns_it_on(self) -> None:
        rc, out = self.run_main("config", "apply", "--lean-debuginfo")
        self.assertEqual(rc, 0, out)
        self.assertIn("compiles everything once", out)
        data = tomllib.loads(self.cfg())
        self.assertEqual(data["profile"]["dev"]["debug"], "line-tables-only")
        self.assertEqual(data["profile"]["dev"]["split-debuginfo"], "unpacked")

    def test_users_key_is_never_overwritten(self) -> None:
        with open(os.path.join(self.home, ".cargo/config.toml"), "a") as f:
            f.write('\n[profile.dev]\ndebug = true\nsplit-debuginfo = "packed"\n')
        rc, out = self.run_main("config", "apply", "--lean-debuginfo")
        self.assertEqual(rc, 0, out)
        self.assertIn("[profile.dev] debug = true is yours: left as it is", out)
        self.assertIn('[profile.dev] split-debuginfo = "packed" is yours: left as it is', out)
        data = tomllib.loads(self.cfg())
        self.assertIs(data["profile"]["dev"]["debug"], True)
        self.assertEqual(data["profile"]["dev"]["split-debuginfo"], "packed")
        self.assertIs(data["profile"]["dev"]["package"]["*"]["debug"], False)  # the other key: added

    def test_upgrade_from_previous_cst_inserts_split_debuginfo(self) -> None:
        with open(os.path.join(self.home, ".cargo/config.toml"), "a") as f:
            f.write(
                "\n# Added by toolchains-setup.sh (CST) for RUST_LEAN_DEBUGINFO=yes\n"
                '[profile.dev]\ndebug = "line-tables-only"\n\n[profile.dev.package."*"]\ndebug = false\n'
            )
        before = self.cfg()
        _rc, out = self.run_main("config", "plan", "--lean-debuginfo")
        self.assertIn('[profile.dev] split-debuginfo = "unpacked"', out)
        self.assertNotIn("package", out.split("split-debuginfo", 1)[1].splitlines()[0])
        self.assertEqual(self.cfg(), before)
        rc, out = self.run_main("config", "apply", "--lean-debuginfo")
        self.assertEqual(rc, 0, out)
        after = self.cfg()
        self.assertEqual(after.count("[profile.dev]"), 1)
        data = tomllib.loads(after)
        self.assertEqual(data["profile"]["dev"]["debug"], "line-tables-only")
        self.assertEqual(data["profile"]["dev"]["split-debuginfo"], "unpacked")
        self.assertTrue(data["profile"]["dev"]["package"]["*"]["debug"] is False)
        _rc, out = self.run_main("config", "apply", "--lean-debuginfo")
        self.assertIn("lean debug info already set", out)
        self.assertEqual(self.cfg(), after)

    def test_existing_table_inserts_missing_keys_cleanly(self) -> None:
        with open(os.path.join(self.home, ".cargo/config.toml"), "a") as f:
            f.write('\n[profile.dev]\nopt-level = 1\n\n[profile.dev.package."*"]\nopt-level = 2\n')
        rc, out = self.run_main("config", "apply", "--lean-debuginfo")
        self.assertEqual(rc, 0, out)
        self.assertIn("written:", out)
        data = tomllib.loads(self.cfg())
        self.assertEqual(data["profile"]["dev"]["opt-level"], 1)
        self.assertEqual(data["profile"]["dev"]["debug"], "line-tables-only")
        self.assertEqual(data["profile"]["dev"]["split-debuginfo"], "unpacked")
        self.assertEqual(data["profile"]["dev"]["package"]["*"]["opt-level"], 2)
        self.assertTrue(data["profile"]["dev"]["package"]["*"]["debug"] is False)

    def test_dotted_profile_tables_need_a_hand(self) -> None:
        for bad_cfg in ("profile = 1\n\n", "[profile]\ndev = { opt-level = 1 }\n\n"):
            with self.subTest(bad_cfg=bad_cfg):
                self.write_cargo_config(
                    f'{bad_cfg}[build]\nbuild-dir = "{self.home}/.cache/cargo-build/{{workspace-path-hash}}"\n'
                )
                before = self.cfg()
                _rc, out = self.run_main("config", "plan", "--lean-debuginfo")
                self.assertIn("BY HAND", out)
                rc, out = self.run_main("config", "apply", "--lean-debuginfo")
                self.assertEqual(rc, 0, out)
                self.assertIn("add by hand", out)
                self.assertEqual(self.cfg(), before)

    def test_parse_args(self) -> None:
        p = tcd_common.parse_args
        self.assertIs(p(["config", "apply", "--lean-debuginfo"])["lean"], True)
        self.assertIs(p(["config", "plan", "--no-lean-debuginfo"])["lean"], False)
        self.assertIsNone(p(["config", "plan"])["lean"])
        for bad in (["config", "apply", "--lean"], ["config", "apply", "--lean-debuginfo", "--no-lean-debuginfo"]):
            with self.assertRaises(Usage, msg=bad):
                p(bad)

    def test_snapshots_setup_never_turns_it_on(self) -> None:
        self.write_conf_raw("RUST_LEAN_DEBUGINFO=yes\n")
        os.unlink(os.path.join(self.home, ".cargo/config.toml"))
        repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        script = (
            'set -Eeuo pipefail; SRC="$1"; H="$2"; PROG="$3"; . "${SRC}/setup-snapshots.bash"; target_user=u\n'
            'cst_as_user() { shift; env -u XDG_RUNTIME_DIR -u DBUS_SESSION_BUS_ADDRESS "$@"; }\n'
            'snap_home() { echo "$H"; }\n'
            "snap_chrome() { :; }\n"
            "snap_toolchains_config_preview\n"
            "snap_user_configs\n"
        )
        env = dict(os.environ, CST_TOOLCHAINS_SYSTEMCTL=os.path.join(self.bin, "systemctl"))
        self.exe(env["CST_TOOLCHAINS_SYSTEMCTL"], "#!/bin/sh\nexit 0\n")
        r = subprocess.run(
            ["bash", "-c", script, "_", os.path.join(repo, "btrfs"), self.home, "cst btrfs"],
            check=False,
            capture_output=True,
            text=True,
            env=env,
            stdin=subprocess.DEVNULL,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("lean debug info: off", r.stdout)
        self.assertNotIn("profile", self.cfg())
        self.assertIn("sccache: off", r.stdout)  # nor sccache (RUST_SCCACHE=no)
        self.assertNotIn("rustc-wrapper", self.cfg())
        self.assertIn("build-dir", self.cfg())


if __name__ == "__main__":
    unittest.main()


class SccacheConfigTest(RulesBase):
    """The opt-in sccache item of `config`: the rustc-wrapper key in [build]
    and the wrapper file."""

    @override
    def setUp(self) -> None:
        super().setUp()
        self.cfg_path = os.path.join(self.home, ".cargo/config.toml")
        self.wrapper = os.path.join(self.home, ".local/libexec/cst/rustc-wrapper")

    def cfg(self) -> str:
        with open(self.cfg_path) as f:
            return f.read()

    def data(self) -> dict[str, Any]:
        return tomllib.loads(self.cfg())

    def wrapper_value(self) -> str | None:
        value = (self.data().get("build") or {}).get("rustc-wrapper")
        assert value is None or isinstance(value, str), value
        return value

    def test_off_by_default_and_plain_apply_changes_nothing(self) -> None:
        before = self.cfg()
        _rc, out = self.run_main("config", "plan")
        self.assertIn("sccache: off (opt-in", out)
        rc, out = self.run_main("config", "apply")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.cfg(), before)
        self.assertFalse(os.path.lexists(self.wrapper))

    def test_flag_inserts_into_the_existing_build_table(self) -> None:
        self.exe(os.path.join(self.home, ".cargo/bin/sccache"), "#!/bin/sh\nexit 0\n")
        self.write_cargo_config(
            "# mine\n[build]\n"
            f'build-dir = "{self.home}/.cache/cargo-build/{{workspace-path-hash}}"\n\n'
            "[profile.dev]\ndebug = 1\n"
        )
        before = tomllib.loads(self.cfg())
        _rc, out = self.run_main("config", "plan", "--sccache")
        self.assertIn('[build] rustc-wrapper = "~/.local/libexec/cst/rustc-wrapper"', out)
        self.assertIn("Apply with: cst toolchains config apply --sccache", out)
        rc, out = self.run_main("config", "apply", "--sccache")
        self.assertEqual(rc, 0, out)
        text = self.cfg()
        self.assertEqual(text.count("[build]"), 1)
        self.assertIn("# Added by toolchains-setup.sh (CST) for RUST_SCCACHE=yes", text)
        data = tomllib.loads(text)
        self.assertEqual(data["build"]["rustc-wrapper"], self.wrapper)
        del data["build"]["rustc-wrapper"]
        self.assertEqual(data, before)
        # Right after build-dir, inside [build].
        lines = text.splitlines()
        self.assertTrue(lines[lines.index("[build]") + 3].startswith("rustc-wrapper = "), text)
        self.assertEqual(tc_build_tree.resolve_root(self.home, "cst toolchains"), self.root)
        st = os.stat(self.wrapper)
        self.assertEqual(stat_mode(st), 0o755)
        with open(self.wrapper) as f:
            self.assertIn("cache_size=25G # cst:", f.read())
        # Idempotent.
        _rc, out = self.run_main("config", "apply", "--sccache")
        self.assertIn("rustc-wrapper already set", out)
        self.assertIn("(sccache wrapper)", out)
        self.assertEqual(self.cfg(), text)
        _rc, out = self.run_main("config", "plan", "--sccache")
        self.assertIn("sccache: rustc-wrapper set (--sccache)", out)
        self.assertNotIn("Apply with", out)

    def test_a_failed_rewrite_says_whether_the_new_text_is_in_place(self) -> None:
        # write_atomic renames the new file into place and only then syncs its folder, and that sync can
        # fail (EIO): the file then holds the new text. Before, apply said "left as it is" both times.
        real_write = tc_home_files.write_atomic
        eio = OSError(errno.EIO, os.strerror(errno.EIO))

        def replaced_then_eio(path: str, data: str, *, mode: int) -> None:
            real_write(path, data, mode=mode)
            if os.path.basename(path) == "config.toml":
                raise eio

        def eio_before(path: str, data: str, *, mode: int) -> None:
            if os.path.basename(path) == "config.toml":
                raise eio
            real_write(path, data, mode=mode)

        for args in (("--sccache",), ("--no-sccache",)):
            for fake, replaced in ((replaced_then_eio, True), (eio_before, False)):
                with self.subTest(args=args, replaced=replaced):
                    self.write_cargo_config("[net]\noffline = true\n")
                    if args == ("--no-sccache",):
                        rc, out = self.run_main("config", "apply", "--sccache")
                        self.assertEqual(rc, 0, out)
                    else:
                        self.run_main("config", "apply")  # build-dir first: the rewrite is then the one write
                    before = self.cfg()
                    with mock.patch.object(tc_home_files, "write_atomic", fake):
                        rc, out = self.run_main("config", "apply", *args)
                    self.assertEqual(rc, 1, out)
                    self.assertNotIn("Traceback", out)
                    if replaced:
                        self.assertIn(
                            f"cst-toolchains: {self.cfg_path}: written, but its folder could not be synced"
                            " (Input/output error): the change may not survive a power loss",
                            out,
                        )
                        self.assertNotIn("left as it is", out)
                        self.assertNotEqual(self.cfg(), before)
                    else:
                        self.assertIn(
                            f"cst-toolchains: cannot write {self.cfg_path}: Input/output error: left as it is", out
                        )
                        self.assertEqual(self.cfg(), before)

    def test_header_with_a_comment_and_no_keys(self) -> None:
        self.write_cargo_config("[build] # empty for now\n\n[net]\noffline = true\n")
        rc, out = self.run_main("config", "apply", "--sccache")
        self.assertEqual(rc, 0, out)
        data = self.data()
        self.assertEqual(data["build"], {"rustc-wrapper": self.wrapper})
        self.assertIs(data["net"]["offline"], True)

    def test_no_build_table_and_no_file(self) -> None:
        self.write_cargo_config("[net]\noffline = true")  # no final newline
        rc, out = self.run_main("config", "apply", "--sccache", "--lean-debuginfo")
        self.assertEqual(rc, 0, out)
        data = self.data()
        self.assertEqual(data["build"]["rustc-wrapper"], self.wrapper)
        self.assertIs(data["net"]["offline"], True)
        os.unlink(self.cfg_path)
        rc, out = self.run_main("config", "apply", "--sccache")
        self.assertEqual(rc, 0, out)
        data = self.data()
        self.assertEqual(data["build"]["rustc-wrapper"], self.wrapper)
        self.assertIn("build-dir", data["build"])  # CST's build-dir came first

    def test_dotted_keys_need_a_hand(self) -> None:
        self.write_cargo_config("build.jobs = 4\n")
        before = self.cfg()
        _rc, out = self.run_main("config", "plan", "--sccache")
        self.assertIn("BY HAND", out)
        rc, out = self.run_main("config", "apply", "--sccache")
        self.assertEqual(rc, 0, out)
        self.assertIn("put this into [build] by hand", out)
        self.assertEqual(self.cfg(), before)

    def test_foreign_wrapper_is_refused(self) -> None:
        self.write_cargo_config('[build]\nrustc-wrapper = "/usr/bin/sccache"\n')
        before = self.cfg()
        _rc, out = self.run_main("config", "plan", "--sccache")
        self.assertIn('rustc-wrapper = "/usr/bin/sccache" is yours', out)
        rc, out = self.run_main("config", "apply", "--sccache")
        self.assertEqual(rc, 0, out)
        self.assertIn("is yours: left as it is", out)
        self.assertEqual(self.cfg(), before)
        self.assertFalse(os.path.lexists(self.wrapper))
        _rc, _out = self.run_main("config", "apply", "--no-sccache")
        self.assertEqual(self.cfg(), before)  # never removed either

    def test_setting_turns_it_on_no_keeps_it_flag_removes_it(self) -> None:
        before = self.cfg()
        self.write_conf_raw("RUST_SCCACHE=yes\nRUST_SCCACHE_CACHE_SIZE=40GiB\n")
        rc, out = self.run_main("config", "apply")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.wrapper_value(), self.wrapper)
        with open(self.wrapper) as f:
            self.assertIn("cache_size=40G # cst:", f.read())
        # Back to no: the line stays, status says "on", the wrapper is kept current.
        self.write_conf_raw("RUST_SCCACHE=no\nRUST_SCCACHE_CACHE_SIZE=10G\n")
        _rc, out = self.run_main("config", "plan")
        self.assertIn("sccache is on", out)
        self.assertIn("config apply --no-sccache does", out)
        self.assertIn("outdated", out)
        _rc, _out = self.run_main("config", "apply")
        self.assertEqual(self.wrapper_value(), self.wrapper)
        with open(self.wrapper) as f:
            self.assertIn("cache_size=10G # cst:", f.read())
        os.unlink(self.wrapper)  # a missing wrapper is put back
        _rc, _out = self.run_main("config", "apply")
        self.assertTrue(os.path.isfile(self.wrapper))
        _rc, out = self.run_main("status")
        self.assertIn("sccache is on", out)
        # Removed only with the flag; the wrapper file stays (harmless).
        _rc, out = self.run_main("config", "plan", "--no-sccache")
        self.assertIn("remove", out)
        self.assertIn("Apply with: cst toolchains config apply --no-sccache", out)
        rc, out = self.run_main("config", "apply", "--no-sccache")
        self.assertEqual(rc, 0, out)
        self.assertIn("removed:", out)
        self.assertEqual(self.cfg(), before)
        self.assertTrue(os.path.isfile(self.wrapper))
        _rc, _out = self.run_main("config", "apply", "--no-sccache")
        self.assertEqual(self.cfg(), before)

    def test_config_apply_clears_stale_sccache_failed_markers_only_when_wrapper_rewritten(self) -> None:
        run = os.path.join(self.tmp, "run")
        cache_run = os.path.join(self.home, ".cache/sccache/run")
        os.makedirs(run)
        os.makedirs(cache_run)
        os.environ["XDG_RUNTIME_DIR"] = run

        xdg_failed = os.path.join(run, "cst-sccache-hypatia-f45.sock.failed")
        cache_failed = os.path.join(cache_run, "cst-sccache-host.sock.failed")
        unrelated = os.path.join(run, "other.failed")
        link_target = os.path.join(self.tmp, "link-target")
        symlink_failed = os.path.join(run, "cst-sccache-link.sock.failed")
        for p, text in (
            (xdg_failed, "1000\n"),
            (cache_failed, "1000\n"),
            (unrelated, "keep\n"),
            (link_target, "keep-target\n"),
        ):
            with open(p, "w") as f:
                f.write(text)
        os.symlink(link_target, symlink_failed)

        # First apply writes the wrapper -> stale regular cst-sccache-*.sock.failed files are cleared.
        rc, out = self.run_main("config", "apply", "--sccache")
        self.assertEqual(rc, 0, out)
        self.assertFalse(os.path.lexists(xdg_failed))
        self.assertFalse(os.path.lexists(cache_failed))
        self.assertTrue(os.path.isfile(unrelated))
        self.assertTrue(os.path.islink(symlink_failed))
        self.assertTrue(os.path.isfile(link_target))

        # Second idempotent apply leaves the wrapper unchanged -> a genuine .failed marker stays.
        with open(xdg_failed, "w") as f:
            f.write("2000\n")
        rc, out = self.run_main("config", "apply", "--sccache")
        self.assertEqual(rc, 0, out)
        self.assertTrue(os.path.isfile(xdg_failed))

    def test_removal_of_csts_own_build_table(self) -> None:
        # Only the sccache step (config apply would add build-dir's [build] first).
        self.write_cargo_config("[net]\noffline = true\n")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(tc_wiring.tool_config(self.session()).sccache_apply(None, True), 0)
        self.assertIn("\n\n# Added by toolchains-setup.sh (CST) for RUST_SCCACHE=yes", self.cfg())
        self.assertEqual(self.data()["build"], {"rustc-wrapper": self.wrapper})
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(tc_wiring.tool_config(self.session()).sccache_apply(None, False), 0)
        self.assertEqual(self.cfg(), "[net]\noffline = true\n")

    def test_removal_of_csts_own_build_table_beside_a_subtable(self) -> None:
        # Only a [build.x] subtable: CST appends its own [build]; removal
        # takes the whole block back, the subtable stays.
        original = "[build.foo]\nbar = 1\n"
        self.write_cargo_config(original)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(tc_wiring.tool_config(self.session()).sccache_apply(None, True), 0)
        self.assertEqual(self.data()["build"], {"foo": {"bar": 1}, "rustc-wrapper": self.wrapper})
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(tc_wiring.tool_config(self.session()).sccache_apply(None, False), 0)
        self.assertEqual(self.cfg(), original)
        self.assertNotIn("Added by", self.cfg())

    def test_removal_keeps_a_build_table_with_other_keys(self) -> None:
        self.write_cargo_config("[build]\njobs = 2\n")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(tc_wiring.tool_config(self.session()).sccache_apply(None, True), 0)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(tc_wiring.tool_config(self.session()).sccache_apply(None, False), 0)
        self.assertEqual(self.cfg(), "[build]\njobs = 2\n")

    def test_removal_leaves_a_changed_line_alone(self) -> None:
        # Our value, but not CST's line (the user wrote it as a dotted key).
        self.write_cargo_config(
            f'build.build-dir = "{self.home}/.cache/cargo-build/{{workspace-path-hash}}"\n'
            f'build.rustc-wrapper = "{self.wrapper}"\n'
        )
        before = self.cfg()
        _rc, out = self.run_main("config", "plan", "--no-sccache")
        self.assertIn("BY HAND", out)
        rc, out = self.run_main("config", "apply", "--no-sccache")
        self.assertEqual(rc, 0, out)
        self.assertIn("delete it yourself", out)
        self.assertEqual(self.cfg(), before)

    def test_foreign_wrapper_file_blocks_the_line(self) -> None:
        os.makedirs(os.path.dirname(self.wrapper))
        with open(self.wrapper, "w") as f:
            f.write('#!/bin/sh\nexec "$@"\n')
        before = self.cfg()
        rc, out = self.run_main("config", "apply", "--sccache")
        self.assertEqual(rc, 1, out)
        self.assertIn("not CST's file", out)
        self.assertEqual(self.cfg(), before)

    def test_missing_wrapper_source_blocks_the_line(self) -> None:
        p = mock.patch.object(tc_home_files, "wrapper_text", return_value=None)
        p.start()
        self.addCleanup(p.stop)
        before = self.cfg()
        rc, _out = self.run_main("config", "apply", "--sccache")
        self.assertEqual(rc, 1, _out)
        self.assertEqual(self.cfg(), before)

    def test_wrapper_source_without_a_setting_line_is_not_installed(self) -> None:
        # Each setting must have its line in the source; a source without one
        # counts as missing, so no wrapper (and no rustc-wrapper line) is written.
        real_read, source = tc_home_files.read_text, tc_home_files.read_text(WRAPPER)
        assert source is not None
        for line in (r"cache_size=\S+ # cst: RUST_SCCACHE_CACHE_SIZE", r"workspace=\S+ # cst: RUST_SCCACHE_WORKSPACE"):
            broken, n = re.subn(rf"(?m)^{line}.*\n", "", source)
            self.assertEqual(n, 1, line)
            p = mock.patch.object(
                tc_home_files,
                "read_text",
                lambda path, text=broken: (
                    text if os.path.realpath(path) == os.path.realpath(WRAPPER) else real_read(path)
                ),
            )
            p.start()
            self.addCleanup(p.stop)
            self.assertIsNone(tc_home_files.wrapper_text(tcd_config.WrapperValues(), TOOL), line)
            before = self.cfg()
            rc, _out = self.run_main("config", "apply", "--sccache")
            self.assertEqual(rc, 1, _out)
            self.assertEqual(self.cfg(), before)
            self.assertFalse(os.path.lexists(self.wrapper), line)

    def wrapper_file(self) -> str:
        with open(self.wrapper) as f:
            return f.read()

    def test_workspace_setting_is_written_into_the_wrapper(self) -> None:
        # Default (RUST_SCCACHE_WORKSPACE=no): local crates skip sccache.
        self.exe(os.path.join(self.home, ".cargo/bin/sccache"), "#!/bin/sh\nexit 0\n")
        self.write_conf_raw("RUST_SCCACHE=yes\n")
        _rc, out = self.run_main("config", "plan")
        self.assertIn("sccache wrapper (missing; cache size 25G; local crates straight to rustc)", out)
        self.assertFalse(os.path.lexists(self.wrapper))  # plan changes nothing
        rc, out = self.run_main("config", "apply")
        self.assertEqual(rc, 0, out)
        self.assertIn("(sccache wrapper, cache size 25G; local crates straight to rustc)", out)
        text = self.wrapper_file()
        self.assertIn("\nworkspace=no # cst: RUST_SCCACHE_WORKSPACE", text)
        self.assertNotIn("\nworkspace=yes # cst:", text)
        self.assertIn("\ncache_size=25G # cst:", text)
        self.assertEqual(stat_mode(os.stat(self.wrapper)), 0o755)
        cfg = self.cfg()
        _rc, out = self.run_main("config", "plan")
        self.assertIn("sccache wrapper up to date (cache size 25G; local crates straight to rustc)", out)
        self.assertNotIn("Apply with", out)
        # A second apply changes nothing.
        rc, out = self.run_main("config", "apply")
        self.assertEqual(rc, 0, out)
        self.assertIn(f"kept:      {self.wrapper} (sccache wrapper)", out)
        self.assertEqual((self.wrapper_file(), self.cfg()), (text, cfg))
        # Opt back in with RUST_SCCACHE_WORKSPACE=yes: plan shows outdated; apply rewrites it.
        self.write_conf_raw("RUST_SCCACHE=yes\nRUST_SCCACHE_WORKSPACE=yes\n")
        _rc, out = self.run_main("config", "plan")
        self.assertIn("sccache wrapper (outdated; cache size 25G)", out)
        self.assertIn("Apply with: cst toolchains config apply", out)
        self.assertEqual((self.wrapper_file(), self.cfg()), (text, cfg))
        rc, _out = self.run_main("config", "apply")
        self.assertEqual(rc, 0, _out)
        self.assertIn("\nworkspace=yes # cst: RUST_SCCACHE_WORKSPACE", self.wrapper_file())
        self.assertEqual(self.cfg(), cfg)
        # --no-sccache works as before: the line goes, the wrapper file stays.
        rc, _out = self.run_main("config", "apply", "--no-sccache")
        self.assertEqual(rc, 0, _out)
        self.assertIsNone(self.wrapper_value())
        self.assertTrue(os.path.isfile(self.wrapper))

    def test_workspace_setting_is_checked(self) -> None:
        self.write_conf_raw("RUST_SCCACHE=yes\nRUST_SCCACHE_WORKSPACE=maybe\n")
        _rc, out = self.run_main("status")
        self.assertIn(
            "BAD SETTINGS: ~/.config/cst/toolchains.conf: RUST_SCCACHE_WORKSPACE: 'maybe' is not yes or no", out
        )
        _rc, _out = self.run_main("config", "apply")
        self.assertFalse(os.path.lexists(self.wrapper))  # bad settings: sccache treated as off

    def test_upgrade_from_a_wrapper_without_the_workspace_setting(self) -> None:
        # Settings written before the key existed: the default (no) applies.
        self.write_conf_raw("RUST_SCCACHE=yes\n")
        rc, out = self.run_main("config", "apply")
        self.assertEqual(rc, 0, out)
        new = self.wrapper_file()
        self.assertIn("\nworkspace=no # cst: RUST_SCCACHE_WORKSPACE", new)
        # The wrapper the previous version installed had no workspace line.
        old, n = re.subn(r"(?m)^workspace=.*# cst: RUST_SCCACHE_WORKSPACE .*\n", "", new)
        self.assertEqual(n, 1)
        with open(self.wrapper, "w") as f:
            f.write(old)
        cfg = self.cfg()
        _rc, out = self.run_main("config", "plan")
        self.assertIn("sccache wrapper (outdated; cache size 25G; local crates straight to rustc)", out)
        self.assertEqual(self.wrapper_file(), old)  # plan changes nothing
        rc, out = self.run_main("config", "apply")
        self.assertEqual(rc, 0, out)
        self.assertIn(
            f"written:   {self.wrapper} (sccache wrapper, cache size 25G; local crates straight to rustc)", out
        )
        self.assertEqual(self.wrapper_file(), new)
        self.assertEqual(self.cfg(), cfg)
        _rc, out = self.run_main("status")
        self.assertIn("sccache wrapper up to date (cache size 25G; local crates straight to rustc)", out)

    def test_sizes(self) -> None:
        p = tcd_common.parse_sccache_size
        self.assertEqual(p("25G"), "25G")
        self.assertEqual(p("25GiB"), "25G")
        self.assertEqual(p("1.5G"), "1536M")
        self.assertEqual(p("2T"), "2T")
        self.assertEqual(p("100K"), "100K")
        # An Arabic-Indic "40G" was written into the wrapper as 40G; it is a bad setting now.
        arabic_40g = "\N{ARABIC-INDIC DIGIT FOUR}\N{ARABIC-INDIC DIGIT ZERO}G"
        for bad in ("0", "off", "25", arabic_40g):
            with self.assertRaises(tcd_common.ConfigError, msg=bad):
                p(bad)
        self.write_conf_raw("RUST_SCCACHE_CACHE_SIZE=0\n")
        _rc, _out = self.run_main("config", "plan", "--sccache")
        self.assertIn("BAD SETTINGS", self.run_main("status")[1])
        # As with any bad settings file, apply notes it and writes the defaults (25G), never 40G.
        self.write_conf_raw(f"RUST_SCCACHE=yes\nRUST_SCCACHE_CACHE_SIZE={arabic_40g}\n")
        _rc, out = self.run_main("config", "apply", "--sccache")
        self.assertIn("BAD SETTINGS", out)
        self.assertIn("RUST_SCCACHE_CACHE_SIZE", out)
        self.assertIn("(sccache wrapper, cache size 25G; local crates straight to rustc)", out)
        self.assertNotIn("40G", self.wrapper_file())
        self.assertIn("BAD SETTINGS", self.run_main("status")[1])

    def test_parse_args(self) -> None:
        p = tcd_common.parse_args
        self.assertIs(p(["config", "apply", "--sccache"])["sccache"], True)
        self.assertIs(p(["config", "plan", "--no-sccache", "--lean-debuginfo"])["sccache"], False)
        self.assertIsNone(p(["config", "plan"])["sccache"])
        for bad in (["config", "apply", "--sccache", "--no-sccache"], ["config", "apply", "--sccache=yes"]):
            with self.assertRaises(Usage, msg=bad):
                p(bad)

    def test_status_lines(self) -> None:
        # Only the test's fakes on PATH: status needs no system program, and a
        # sccache in /usr/bin (a toolbox has one) would answer.
        os.environ["PATH"] = self.bin
        self.assertIsNone(shutil.which("sccache"))
        _rc, out = self.run_main("status")
        self.assertIn("sccache: off (opt-in", out)
        self.assertIn("sccache cache: ~/.cache/sccache not there yet", out)
        os.makedirs(os.path.join(self.home, ".cache/sccache/a"))
        with open(os.path.join(self.home, ".cache/sccache/a/x"), "wb") as f:
            f.write(b"x" * (3 << 20))
        _rc, out = self.run_main("status")
        self.assertIn("sccache cache: ~/.cache/sccache 3 MiB", out)
        self.assertNotIn("sccache server", out)  # no sccache on PATH, no socket
        self.assertNotIn("no server running", out)

    def test_status_finds_sccache_in_cargo_bin(self) -> None:
        os.environ["PATH"] = self.bin  # no sccache on PATH: only ~/.cargo/bin can have it
        self.assertIsNone(shutil.which("sccache"))
        self.exe(os.path.join(self.home, ".cargo/bin/sccache"), "#!/bin/sh\nexit 0\n")
        _rc, out = self.run_main("status")
        self.assertIn("sccache: no server running", out)

    def listening_server(self, env_id: str) -> str:
        """A socket that answers, in a runtime folder of its own, as the
        server of ENV_ID listens on it (this test process is its peer)."""
        run = tempfile.mkdtemp(prefix="cs")
        self.addCleanup(shutil.rmtree, run)
        sock_path = os.path.join(run, f"cst-sccache-{env_id}.sock")
        if len(sock_path) > 100:
            self.skipTest("temporary folder too long for a unix socket")
        os.environ["XDG_RUNTIME_DIR"] = run
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(sock_path)
        srv.listen(64)  # never accepted: each status run leaves its connects in the backlog
        self.addCleanup(srv.close)
        return sock_path

    def test_status_asks_each_running_server(self) -> None:
        sock_path = self.listening_server("devbox")
        run = os.path.dirname(sock_path)
        # A stale socket of another environment: nobody listens, not asked.
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(os.path.join(run, "cst-sccache-host.sock"))
        stale.close()
        log = os.path.join(self.tmp, "sccache.log")
        self.exe(
            os.path.join(self.bin, "sccache"),
            f'#!/bin/sh\necho "$SCCACHE_SERVER_UDS ${{TMPDIR-unset}} $*" >>"{log}"\n'
            'printf "Compile requests                    12\\nCache hits                           7\\n'
            "Cache hits (Rust)                    7\\nCache misses                         5\\n"
            'Cache size                       1 GiB\\nMax cache size                  25 GiB\\n"\n',
        )
        # In case a sccache version starts a server for --show-stats when the
        # server stopped right after the socket check (0.17.0 does not), it
        # must not get the caller's TMPDIR.
        os.environ["TMPDIR"] = os.path.join(self.tmp, "private-tmp")
        rc, out = self.run_main("status")
        self.assertEqual(rc, 0, out)
        self.assertIn(
            "sccache server devbox: compile requests 12, cache hits 7, cache misses 5, "
            "cache size 1 GiB, max cache size 25 GiB",
            out,
        )
        self.assertNotIn("server host", out)
        with open(log) as f:
            self.assertEqual(f.read(), f"{sock_path} /tmp --show-stats\n")

    def test_status_shows_where_each_server_runs(self) -> None:
        # The real lookup: the peer of the socket is this test process, read
        # through SO_PEERCRED and its real /proc/<pid>/cgroup. Also without
        # sccache on the host's PATH (it lives in the toolbox).
        sock_path = self.listening_server("devbox")
        run = os.path.dirname(sock_path)
        with open("/proc/self/cgroup") as f:
            leaf = f.read().strip().rsplit("/", 1)[-1]
        os.environ["PATH"] = self.bin
        self.assertIsNone(shutil.which("sccache"))
        rc, out = self.run_main("status")
        self.assertEqual(rc, 0, out)
        self.assertIn("sccache servers running: 1 (no sccache on the host's PATH to ask them)", out)
        place = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("sccache server devbox: ")]
        self.assertEqual(len(place), 1, out)
        self.assertIn("runs in ", place[0])
        self.assertIn(leaf, place[0])

        def status_line(cgroup: str) -> str:
            with mock.patch.object(tc_sccache, "server_cgroup", return_value=cgroup):
                _rc, text = self.run_main("status")
            lines = [ln.strip() for ln in text.splitlines() if ln.strip().startswith("sccache server devbox: ")]
            self.assertEqual(len(lines), 1, text)
            return lines[0]

        manager = "0::/user.slice/user-1000.slice/user@1000.service/"
        capped = manager + "user.slice/lushtext-cap-1.scope\n"
        # A server the wrapper's fallback started: no user manager socket next
        # to the socket, so the wrapper never uses a scope here. Why, no WARN.
        private = os.path.join(run, "systemd", "private")
        self.assertEqual(
            status_line(capped),
            "sccache server devbox: runs in user.slice/lushtext-cap-1.scope (the wrapper could not use a scope "
            f"here: no user manager socket at {private})",
        )
        # From here on, the PATH of the peer (this test process) is not the subject.
        programs = mock.patch.object(tc_sccache, "missing_programs", return_value=())
        programs.start()
        self.addCleanup(programs.stop)
        os.makedirs(os.path.dirname(private))
        bus = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        bus.bind(private)
        self.addCleanup(bus.close)
        # With the manager's socket: the wrapper could have used the scope.
        self.assertEqual(
            status_line(capped),
            "sccache server devbox: WARN: runs in user.slice/lushtext-cap-1.scope, not in cst-sccache-devbox.scope: "
            "it and every compile through it share that cgroup's limits until it stops (the wrapper of "
            "`cst toolchains config apply` starts the next one in its scope where systemd-run and flock are "
            f"installed; to stop this one, wherever sccache is installed: SCCACHE_SERVER_UDS={sock_path} "
            "sccache --stop-server)",
        )
        # The wrapper had no systemd-run on the PATH the server started with.
        with mock.patch.object(tc_sccache, "missing_programs", return_value=("systemd-run",)):
            self.assertEqual(
                status_line(capped),
                "sccache server devbox: runs in user.slice/lushtext-cap-1.scope (the wrapper could not use a scope "
                "here: no systemd-run on the PATH it started with)",
            )
        # Its last start failed (the wrapper's marker): no stop command.
        with open(sock_path + ".failed", "w") as f:
            f.write("1234\n")
        self.assertEqual(
            status_line(capped),
            "sccache server devbox: WARN: runs in user.slice/lushtext-cap-1.scope, not in cst-sccache-devbox.scope: "
            "it and every compile through it share that cgroup's limits until it stops (the wrapper's last start "
            f"of its scope failed, see {sock_path}.failed; it tries again 10 minutes after that)",
        )
        # In its own scope: the line of before, whatever the marker says.
        self.assertEqual(
            status_line(manager + "user.slice/cst-sccache-devbox.scope\n"),
            "sccache server devbox: in its own scope (user.slice/cst-sccache-devbox.scope)",
        )

    def test_scope_facts(self) -> None:
        home = os.path.join(self.tmp, "h")
        run = os.path.join(home, ".cache", "sccache", "run")
        os.makedirs(run)
        sock = os.path.join(run, "cst-sccache-host.sock")
        self.assertEqual(
            tc_sccache.scope_facts(sock, home, None),
            tcd_config.ScopeFacts(run_dir_fallback=True, manager_socket=os.path.join(run, "systemd", "private")),
        )
        # A plain file where the manager's socket would be is not one; an
        # empty marker is a start that worked.
        xdg = os.path.join(self.tmp, "x")
        os.makedirs(os.path.join(xdg, "systemd"))
        with open(os.path.join(xdg, "systemd", "private"), "w"):
            pass
        sock = os.path.join(xdg, "cst-sccache-host.sock")
        with open(sock + ".failed", "w"):
            pass
        self.assertEqual(
            tc_sccache.scope_facts(sock, home, None),
            tcd_config.ScopeFacts(manager_socket=os.path.join(xdg, "systemd", "private")),
        )

    def test_missing_programs(self) -> None:
        # A fake /proc: the server's environment and its own root.
        proc = os.path.join(self.tmp, "proc")
        root = os.path.join(proc, "42", "root")
        os.makedirs(os.path.join(root, "usr", "bin"))
        os.makedirs(os.path.join(root, "rel"))
        environ = os.path.join(proc, "42", "environ")
        with open(environ, "wb") as f:
            f.write(b"HOME=/h\0PATH=/usr/bin:/opt/b:rel\0LANG=C\0")
        self.assertEqual(tc_sccache.missing_programs(42, proc), ("systemd-run", "flock"))
        self.exe(os.path.join(root, "usr", "bin", "systemd-run"), "")
        # A PATH entry that is not absolute is not searched.
        self.exe(os.path.join(root, "rel", "flock"), "")
        self.assertEqual(tc_sccache.missing_programs(42, proc), ("flock",))
        # A link counts as there, even one whose target resolves elsewhere
        # (an absolute target would resolve in this process's root).
        os.makedirs(os.path.join(root, "opt", "b"))
        os.symlink("/nonexistent/flock", os.path.join(root, "opt", "b", "flock"))
        self.assertEqual(tc_sccache.missing_programs(42, proc), ())
        # Nothing readable, no PATH, no root (another user namespace): no claim.
        os.remove(os.path.join(root, "usr", "bin", "systemd-run"))
        self.assertEqual(tc_sccache.missing_programs(42, proc), ("systemd-run",))
        self.assertEqual(tc_sccache.missing_programs(None, proc), ())
        self.assertEqual(tc_sccache.missing_programs(7, proc), ())
        with open(environ, "wb") as f:
            f.write(b"HOME=/h\0")
        self.assertEqual(tc_sccache.missing_programs(42, proc), ())
        with open(environ, "wb") as f:
            f.write(b"PATH=/usr/bin\0")
        shutil.rmtree(root)
        self.assertEqual(tc_sccache.missing_programs(42, proc), ())

    def test_server_cgroup_keeps_a_carriage_return_of_the_real_file(self) -> None:
        # Read through cst_core's read_text from a real file: in universal-newlines mode a "\r" in
        # a cgroup's name became a newline, cgroup_v2_path cut the path there and status said
        # the server was outside its scope.
        proc = os.path.join(self.tmp, "proc")
        os.makedirs(os.path.join(proc, "42"))
        text = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/a\rb.slice/cst-sccache-host.scope\n"
        with open(os.path.join(proc, "42", "cgroup"), "wb") as f:
            f.write(text.encode())
        with mock.patch.object(tc_sccache, "PROC", proc):
            got = tc_sccache.server_cgroup(42)
            self.assertIsNone(tc_sccache.server_cgroup(None))
            self.assertIsNone(tc_sccache.server_cgroup(7))  # no such process
        self.assertEqual(got, text)
        self.assertEqual(
            tcd_config.server_place("host", got, "/run/user/1000/cst-sccache-host.sock"),
            "sccache server host: in its own scope (app.slice/a\rb.slice/cst-sccache-host.scope)",
        )

    def test_server_place(self) -> None:
        sock = "/run/user/1000/cst-sccache-h.sock"
        place = tcd_config.server_place
        facts = tcd_config.ScopeFacts
        capped = "0::/user.slice/user-1000.slice/user@1000.service/user.slice/user-x.slice/x-cap-1.scope\n"
        warn = (
            "sccache server h: WARN: runs in user.slice/user-x.slice/x-cap-1.scope, not in cst-sccache-h.scope: "
            "it and every compile through it share that cgroup's limits until it stops ("
        )
        self.assertEqual(
            place("h", "1:name=systemd:/\n" + capped, sock),
            warn + "the wrapper of `cst toolchains config apply` starts the next one in its scope where "
            "systemd-run and flock are installed; to stop this one, wherever sccache is installed: "
            f"SCCACHE_SERVER_UDS={sock} sccache --stop-server)",
        )
        self.assertEqual(
            place("h", capped, sock, facts(start_failed=True)),
            warn + f"the wrapper's last start of its scope failed, see {sock}.failed; it tries again 10 minutes "
            "after that)",
        )
        # A path the shell would split is quoted in the commands to copy.
        odd = "/home/a b/.cache/sccache/run/cst-sccache-h.sock"
        self.assertIn(
            "SCCACHE_SERVER_UDS='/home/a b/.cache/sccache/run/cst-sccache-h.sock' sccache", place("h", capped, odd)
        )
        self.assertIn(
            "see '/home/a b/.cache/sccache/run/cst-sccache-h.sock.failed';",
            place("h", capped, odd, facts(start_failed=True)),
        )
        host = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/cst-sccache-host.scope"
        self.assertEqual(
            place("host", host, sock), "sccache server host: in its own scope (app.slice/cst-sccache-host.scope)"
        )
        # In its own scope the facts change nothing.
        self.assertEqual(
            place("host", host, sock, facts(run_dir_fallback=True, manager_socket="/x", start_failed=True)),
            "sccache server host: in its own scope (app.slice/cst-sccache-host.scope)",
        )
        host_new = "0::/user.slice/user-1000.slice/user@1000.service/sccache.slice/cst-sccache-host.scope"
        self.assertEqual(
            place("host", host_new, sock),
            "sccache server host: in its own scope (sccache.slice/cst-sccache-host.scope)",
        )
        # The scope of another environment is not its own.
        self.assertIn(
            "WARN: runs in app.slice/cst-sccache-host.scope, not in cst-sccache-h.scope", place("h", host, sock)
        )
        # Where the wrapper cannot use a scope: why, no WARN, no stop command.
        why = (
            "sccache server h: runs in user.slice/user-x.slice/x-cap-1.scope (the wrapper could not use a scope here: "
        )
        self.assertEqual(
            place("h", capped, sock, facts(manager_socket="/run/user/1000/systemd/private")),
            why + "no user manager socket at /run/user/1000/systemd/private)",
        )
        self.assertEqual(
            place("h", capped, sock, facts(missing_programs=("systemd-run", "flock"), start_failed=True)),
            why + "no systemd-run and no flock on the PATH it started with)",
        )
        self.assertEqual(
            place("h", capped, sock, facts(manager_socket="/x", missing_programs=("flock",))),
            why + "no user manager socket at /x)",
        )
        self.assertEqual(
            place("h", capped, sock, facts(run_dir_fallback=True, manager_socket="/x", start_failed=True)),
            why + "no usable $XDG_RUNTIME_DIR, so its socket is in ~/.cache/sccache/run)",
        )
        for outside in ("0::/system.slice/x.service", "0::/user.slice/user-1000.slice/session-3.scope"):
            self.assertEqual(
                place("h", outside, sock, facts(start_failed=True)),
                f"sccache server h: runs in {outside[3:]} (the wrapper could not use a scope here: the compile "
                "that started it ran outside the user manager (an ssh session, docker exec))",
            )
        for unknown in (None, "", "1:name=systemd:/\n"):
            self.assertEqual(
                place("h", unknown, sock), "sccache server h: cgroup unknown (its process could not be read)"
            )


def stat_mode(st: os.stat_result) -> int:
    return stat.S_IMODE(st.st_mode)


WRAPPER = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "rustc-wrapper")


class RustcWrapperTest(unittest.TestCase):
    """toolchains/rustc-wrapper with a fake sccache and fake compilers on a
    clean environment (no SCCACHE_*, CARGO_INCREMENTAL or XDG_RUNTIME_DIR
    inherited)."""

    @override
    def setUp(self) -> None:
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="cst-wrapper-test-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.bin = os.path.join(self.tmp, "bin")
        self.tools = os.path.join(self.tmp, "tools")
        self.home = os.path.join(self.tmp, "home")
        self.run_dir = os.path.join(self.tmp, "run")
        for d in (self.bin, self.tools, self.home, self.run_dir):
            os.makedirs(d)
        self.log = os.path.join(self.tmp, "log")
        # Each fake prints who ran and the variables that matter.
        report = (
            'printf "%s|uds=%s|dir=%s|size=%s|io=%s|inc=%s|binc=%s|allow=%s|tmp=%s|args=%s\\n" "{who}" '
            '"${{SCCACHE_SERVER_UDS-}}" "${{SCCACHE_DIR-}}" "${{SCCACHE_CACHE_SIZE-}}" '
            '"${{SCCACHE_IGNORE_SERVER_IO_ERROR-}}" "${{CARGO_INCREMENTAL-unset}}" '
            '"${{CARGO_BUILD_INCREMENTAL-unset}}" "${{SCCACHE_ALLOW_INCREMENTAL-unset}}" "${{TMPDIR-unset}}" '
            '"$*" >>"{log}"\n'
        )
        for name in ("rustc", "kani-compiler", "clippy-driver"):
            self.fake(os.path.join(self.tools, name), report.format(who=name, log=self.log))
        self.sccache = os.path.join(self.bin, "sccache")
        self.fake(self.sccache, report.format(who="sccache", log=self.log) + 'exec "$@"\n')
        self.containerenv = os.path.join(self.tmp, "containerenv")
        # Only test-owned programs on PATH (a real sccache must never be found):
        # the ones the wrapper and the fakes run are linked in.
        self.sys = os.path.join(self.tmp, "sys")
        os.makedirs(self.sys)
        self.link_tools("mkdir", "chmod", "rm", "readlink", "sleep")
        self.sh = shutil.which("sh")
        self.script = WRAPPER
        # The cgroup the wrapper reads and the cgroup tree it checks: test files
        # (missing here: no user manager, so no server start of its own).
        self.proc_cgroup = os.path.join(self.tmp, "proc-self-cgroup")
        self.cgroup_fs = os.path.join(self.tmp, "cgroup-fs")
        # The seconds since boot the wrapper reads (missing here; user_manager writes it).
        self.uptime = os.path.join(self.tmp, "proc-uptime")

    def written(self, workspace: str) -> None:
        """Run a copy of the wrapper with RUST_SCCACHE_WORKSPACE=WORKSPACE written
        in, as `config apply` writes it."""
        with open(WRAPPER) as f:
            text, n = re.subn(
                r"(?m)^workspace=(?:yes|no)(?= # cst: RUST_SCCACHE_WORKSPACE )", f"workspace={workspace}", f.read()
            )
        self.assertEqual(n, 1, "the wrapper has no workspace line for config apply")
        self.script = os.path.join(self.tmp, "rustc-wrapper")
        with open(self.script, "w") as f:
            f.write(text)

    def link_tools(self, *names: str) -> None:
        """Link these programs of the machine into the test's own PATH folder."""
        for tool in names:
            resolved = shutil.which(tool)
            assert resolved is not None, f"{tool} is needed for these tests"
            os.symlink(resolved, os.path.join(self.sys, tool))

    @staticmethod
    def fake(path: str, body: str) -> None:
        with open(path, "w") as f:
            f.write("#!/bin/sh\n" + body)
        os.chmod(path, 0o755)

    def wrapper_env(self, **env: str | None) -> dict[str, str]:
        """The wrapper's clean environment; a None value leaves that variable out."""
        base: dict[str, str | None] = {
            "PATH": f"{self.bin}:{self.sys}",
            "HOME": self.home,
            "XDG_RUNTIME_DIR": self.run_dir,
            "CST_SCCACHE_CONTAINERENV": self.containerenv,
            "CST_SCCACHE_PROC_CGROUP": self.proc_cgroup,
            "CST_SCCACHE_CGROUP_FS": self.cgroup_fs,
            "CST_SCCACHE_PROC_UPTIME": self.uptime,
        }
        base.update(env)
        return {k: v for k, v in base.items() if v is not None}

    def calls(self) -> list[dict[str, str]]:
        """The fakes' log lines (who|key=value|...), oldest first."""
        with open(self.log) as f:
            return [
                dict(kv.split("=", 1) for kv in ln.split("|")[1:]) | {"who": ln.split("|")[0]}
                for ln in f.read().splitlines()
            ]

    def run_wrapper(self, *args: str, **env: str | None) -> list[dict[str, str]]:
        assert self.sh is not None
        open(self.log, "w").close()
        r = subprocess.run(
            [self.sh, self.script, *args],
            check=False,
            env=self.wrapper_env(**env),
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        return self.calls()

    def rustc(self) -> str:
        return os.path.join(self.tools, "rustc")

    def test_rustc_goes_through_sccache_with_defaults(self) -> None:
        # Dependencies (--cap-lints) go through sccache with default workspace=no; local crates run directly.
        calls = self.run_wrapper(self.rustc(), "--crate-name", "x", "--cap-lints", "allow", "src/lib.rs")
        self.assertEqual([c["who"] for c in calls], ["sccache", "rustc"])
        c = calls[0]
        self.assertEqual(c["args"], f"{self.rustc()} --crate-name x --cap-lints allow src/lib.rs")
        self.assertEqual(c["uds"], os.path.join(self.run_dir, "cst-sccache-host.sock"))
        self.assertEqual(c["dir"], os.path.join(self.home, ".cache/sccache"))
        self.assertEqual(c["size"], "25G")
        self.assertEqual(c["io"], "1")
        self.assertEqual(c["allow"], "unset")
        # Local crate without --cap-lints runs rustc directly by default unless CST_SCCACHE_WORKSPACE=1.
        self.assertEqual(
            [x["who"] for x in self.run_wrapper(self.rustc(), "--crate-name", "x", "src/lib.rs")], ["rustc"]
        )
        self.assertEqual(
            [
                x["who"]
                for x in self.run_wrapper(self.rustc(), "--crate-name", "x", "src/lib.rs", CST_SCCACHE_WORKSPACE="1")
            ],
            ["sccache", "rustc"],
        )

    def test_bare_rustc_name_counts(self) -> None:
        calls = self.run_wrapper("rustc", "--cap-lints", "allow", "-vV", PATH=f"{self.bin}:{self.tools}:{self.sys}")
        self.assertEqual([c["who"] for c in calls], ["sccache", "rustc"])

    def test_other_compilers_pass_straight_through(self) -> None:
        for name in ("kani-compiler", "clippy-driver"):
            calls = self.run_wrapper(os.path.join(self.tools, name), self.rustc(), "--crate-name", "x")
            self.assertEqual([c["who"] for c in calls], [name], name)
            self.assertEqual(calls[0]["uds"], "", name)  # nothing set for them

    def test_escape_hatch_and_missing_sccache(self) -> None:
        calls = self.run_wrapper(self.rustc(), "a", CST_SCCACHE="0")
        self.assertEqual([c["who"] for c in calls], ["rustc"])
        os.unlink(self.sccache)
        calls = self.run_wrapper(self.rustc(), "--cap-lints", "allow", "a")
        self.assertEqual([c["who"] for c in calls], ["rustc"])
        self.assertEqual(calls[0]["uds"], "")

    def test_cargo_bin_fallback_without_path_entry(self) -> None:
        os.unlink(self.sccache)
        cargo_bin = os.path.join(self.home, ".cargo", "bin", "sccache")
        os.makedirs(os.path.dirname(cargo_bin), exist_ok=True)
        self.fake(cargo_bin, f'echo "sccache_fallback|dir=$SCCACHE_DIR" >>"{self.log}"\nexec "$@"')
        calls = self.run_wrapper(self.rustc(), "--cap-lints", "allow", "a")
        self.assertEqual([c["who"] for c in calls], ["sccache_fallback", "rustc"])

    def test_incremental(self) -> None:
        # An incremental compile: sccache cannot cache it, straight to rustc.
        for args in (["-C", "incremental=/t/inc"], ["-Cincremental=/t/inc"]):
            calls = self.run_wrapper(self.rustc(), *args)
            self.assertEqual([c["who"] for c in calls], ["rustc"], args)
        # CARGO_INCREMENTAL=1: allowed, and dropped for sccache (up to 0.19 it refuses otherwise).
        for var in ("CARGO_INCREMENTAL", "CARGO_BUILD_INCREMENTAL"):
            calls = self.run_wrapper(self.rustc(), "--crate-name", "dep", "--cap-lints", "allow", **{var: "1"})
            self.assertEqual([c["who"] for c in calls], ["sccache", "rustc"], var)
            self.assertEqual(calls[0]["allow"], "1")
            self.assertEqual(calls[0]["inc"], "unset")
            self.assertEqual(calls[0]["binc"], "unset")
        calls = self.run_wrapper(self.rustc(), "--cap-lints", "allow", "x", CARGO_INCREMENTAL="0")
        self.assertEqual(calls[0]["allow"], "unset")
        self.assertEqual(calls[0]["inc"], "0")

    def test_server_per_environment(self) -> None:
        with open(self.containerenv, "w") as f:
            f.write('engine="podman-6.1.3"\nname="hypatia-f45"\nid="abc"\n')
        calls = self.run_wrapper(self.rustc(), "--cap-lints", "allow", "x")
        self.assertEqual(calls[0]["uds"], os.path.join(self.run_dir, "cst-sccache-hypatia-f45.sock"))
        with open(self.containerenv, "w") as f:
            f.write('name="we ird/../x"\n')
        calls = self.run_wrapper(self.rustc(), "--cap-lints", "allow", "x")
        self.assertEqual(calls[0]["uds"], os.path.join(self.run_dir, "cst-sccache-container.sock"))
        # Yours win: an address already set is kept (a port too).
        calls = self.run_wrapper(
            self.rustc(),
            "--cap-lints",
            "allow",
            "x",
            SCCACHE_SERVER_UDS="/x.sock",
            SCCACHE_DIR="/c",
            SCCACHE_CACHE_SIZE="1G",
            SCCACHE_IGNORE_SERVER_IO_ERROR="0",
        )
        self.assertEqual(
            (calls[0]["uds"], calls[0]["dir"], calls[0]["size"], calls[0]["io"]), ("/x.sock", "/c", "1G", "0")
        )
        calls = self.run_wrapper(self.rustc(), "--cap-lints", "allow", "x", SCCACHE_SERVER_PORT="4300")
        self.assertEqual(calls[0]["uds"], "")

    def test_no_runtime_dir_falls_back_under_the_cache(self) -> None:
        calls = self.run_wrapper(self.rustc(), "--cap-lints", "allow", "x", XDG_RUNTIME_DIR=None)
        run = os.path.join(self.home, ".cache/sccache/run")
        self.assertEqual(calls[0]["uds"], os.path.join(run, "cst-sccache-host.sock"))
        self.assertEqual(stat_mode(os.stat(run)), 0o700)

    def test_sccache_runs_with_tmp_as_tmpdir(self) -> None:
        # A server the client starts keeps the client's TMPDIR: a caller's
        # private one (deleted later, or too long for a socket path) must not
        # reach it. rustc, run with the client's environment, gets /tmp too.
        private = os.path.join(self.tmp, "scope-tmp")
        for caller in (private, "/" + "x" * 120, None):
            calls = self.run_wrapper(self.rustc(), "--crate-name", "dep", "--cap-lints", "allow", TMPDIR=caller)
            self.assertEqual([c["who"] for c in calls], ["sccache", "rustc"], caller)
            self.assertEqual([c["tmp"] for c in calls], ["/tmp", "/tmp"], caller)
        # The defaults that only fill in what is unset still do (TMPDIR is the one
        # exception), and a server address of your own does not change it.
        calls = self.run_wrapper(
            self.rustc(), "--cap-lints", "allow", "x", TMPDIR=private, SCCACHE_DIR="/c", SCCACHE_SERVER_UDS="/x.sock"
        )
        self.assertEqual((calls[0]["tmp"], calls[0]["dir"], calls[0]["uds"]), ("/tmp", "/c", "/x.sock"))
        calls = self.run_wrapper(self.rustc(), "--cap-lints", "allow", "x", TMPDIR=private, SCCACHE_SERVER_PORT="4300")
        self.assertEqual((calls[0]["who"], calls[0]["tmp"]), ("sccache", "/tmp"))

    def test_direct_compiles_keep_the_callers_tmpdir(self) -> None:
        private = os.path.join(self.tmp, "scope-tmp")
        not_a_dir = os.path.join(self.tmp, "a-file")
        open(not_a_dir, "w").close()
        rustc = self.rustc()
        cases: list[tuple[str, list[str], dict[str, str | None], str]] = [
            ("CST_SCCACHE=0", [rustc, "x"], {"CST_SCCACHE": "0"}, "rustc"),
            ("incremental", [rustc, "-C", "incremental=/t/inc"], {}, "rustc"),
            ("local crate, one-build 0", [rustc, *self.LOCAL], {"CST_SCCACHE_WORKSPACE": "0"}, "rustc"),
            ("another compiler", [os.path.join(self.tools, "clippy-driver"), rustc, "x"], {}, "clippy-driver"),
            # No XDG_RUNTIME_DIR, and the socket folder under SCCACHE_DIR cannot be made.
            ("no socket folder", [rustc, "x"], {"XDG_RUNTIME_DIR": None, "SCCACHE_DIR": not_a_dir}, "rustc"),
        ]
        for label, args, env, who in cases:
            for caller, seen in ((private, private), (None, "unset")):
                calls = self.run_wrapper(*args, TMPDIR=caller, **env)
                self.assertEqual([(c["who"], c["tmp"]) for c in calls], [(who, seen)], (label, caller))
        # The written RUST_SCCACHE_WORKSPACE=no: a local crate runs directly too.
        self.written("no")
        calls = self.run_wrapper(rustc, *self.LOCAL, TMPDIR=private)
        self.assertEqual([(c["who"], c["tmp"]) for c in calls], [("rustc", private)])
        # No sccache on the PATH, and no HOME: straight to rustc.
        calls = self.run_wrapper(rustc, "x", TMPDIR=private, HOME=None)
        self.assertEqual([(c["who"], c["tmp"]) for c in calls], [("rustc", private)])
        os.unlink(self.sccache)
        calls = self.run_wrapper(rustc, "x", TMPDIR=private)
        self.assertEqual([(c["who"], c["tmp"]) for c in calls], [("rustc", private)])

    LOCAL = ("--crate-name", "app", "--crate-type", "lib", "src/lib.rs")
    DEPENDENCIES = (["--cap-lints", "allow"], ["--cap-lints", "warn"], ["--cap-lints=allow"])

    def who(self, *args: str, **env: str | None) -> list[str]:
        return [c["who"] for c in self.run_wrapper(*args, **env)]

    def test_workspace_no_runs_local_crates_directly(self) -> None:
        # Cargo passes --cap-lints only to dependencies (registry, git,
        # vendored; `warn` under -vv): those still go through sccache.
        self.written("no")
        self.assertEqual(self.who(self.rustc(), *self.LOCAL), ["rustc"])
        for dep in self.DEPENDENCIES:
            calls = self.run_wrapper(self.rustc(), "--crate-name", "dep", *dep, "src/lib.rs")
            self.assertEqual([c["who"] for c in calls], ["sccache", "rustc"], dep)
            self.assertEqual(calls[0]["args"], " ".join([self.rustc(), "--crate-name", "dep", *dep, "src/lib.rs"]))
        # CST_SCCACHE=0 still skips sccache for everything.
        self.assertEqual(self.who(self.rustc(), "--cap-lints", "allow", CST_SCCACHE="0"), ["rustc"])

    def test_workspace_yes_sends_local_crates_through(self) -> None:
        self.written("yes")
        self.assertEqual(self.who(self.rustc(), *self.LOCAL), ["sccache", "rustc"])

    def test_one_build_overrides_the_written_setting(self) -> None:
        # The written yes, CST_SCCACHE_WORKSPACE=0: local crates straight to rustc.
        self.assertEqual(self.who(self.rustc(), *self.LOCAL, CST_SCCACHE_WORKSPACE="0"), ["rustc"])
        for dep in self.DEPENDENCIES:
            self.assertEqual(self.who(self.rustc(), *dep, CST_SCCACHE_WORKSPACE="0"), ["sccache", "rustc"], dep)
        # The written no, CST_SCCACHE_WORKSPACE=1: through sccache again.
        self.written("no")
        self.assertEqual(self.who(self.rustc(), *self.LOCAL, CST_SCCACHE_WORKSPACE="1"), ["sccache", "rustc"])
        # Only 0 and 1 count; any other value leaves the written setting.
        self.assertEqual(self.who(self.rustc(), *self.LOCAL, CST_SCCACHE_WORKSPACE="yes"), ["rustc"])
        self.assertEqual(self.who(self.rustc(), *self.LOCAL, CST_SCCACHE_WORKSPACE=""), ["rustc"])

    def test_passthrough_stays_with_the_knob(self) -> None:
        # The stable interface: a first argument not named rustc runs directly,
        # whatever the setting (a RUSTC_WORKSPACE_WRAPPER used as a passthrough).
        passthrough = os.path.join(self.tools, "rustc-passthrough.sh")
        self.fake(passthrough, f'echo "passthrough|args=$*" >>"{self.log}"\nexec "$@"\n')
        combos: tuple[tuple[str, dict[str, str]], ...] = (
            ("yes", {}),
            ("no", {}),
            ("no", {"CST_SCCACHE_WORKSPACE": "1"}),
        )
        for setting, env in combos:
            self.written(setting)
            for extra in ([], ["--cap-lints", "allow"]):
                self.assertEqual(
                    self.who(passthrough, self.rustc(), *self.LOCAL, *extra, **env),
                    ["passthrough", "rustc"],
                    (setting, env, extra),
                )
                self.assertEqual(
                    self.who(os.path.join(self.tools, "clippy-driver"), self.rustc(), *extra, **env),
                    ["clippy-driver"],
                    (setting, env, extra),
                )

    # The server in a scope of its own: a compile inside a lushtext-style capped
    # scope in a toolbox, under the user manager of uid 1000.
    MANAGER = "/user.slice/user-1000.slice/user@1000.service"
    CAPPED = MANAGER + "/user.slice/user-lushtext.slice/user-lushtext-heavy.slice/lushtext-cap-7.scope"

    def user_manager(
        self,
        cgroup: str = CAPPED,
        *,
        systemd_run: bool = True,
        flock: bool = True,
        flock_log: bool = False,
        manager_socket: bool = True,
        start_fails: bool = False,
        start_delay: str = "0",
        start_exit: int = 0,
    ) -> None:
        """A user manager above the compile: /proc/self/cgroup, the manager's
        folder in the cgroup tree, the manager's socket (what systemd-run
        --user connects to), a fake systemd-run that makes
        the scope's folder and runs the command (as the real one: the folder
        exists before the server listens), the real flock, and a fake sccache
        whose --start-server logs how it was started, locks <socket>.lock
        with flock(2) as sccache >= 0.18 does, waits START_DELAY, then leaves
        its socket."""
        with open(self.proc_cgroup, "w") as f:
            f.write(f"1:name=systemd:/x\n0::{cgroup}\n")
        self.manager_dir = self.cgroup_fs + self.MANAGER
        os.makedirs(self.manager_dir, exist_ok=True)
        if manager_socket:
            os.makedirs(os.path.join(self.run_dir, "systemd"), exist_ok=True)
            os.mknod(os.path.join(self.run_dir, "systemd", "private"), stat.S_IFSOCK | 0o600)
        if flock:
            self.link_tools("flock")
        if flock_log:
            real = shutil.which("flock")
            assert real is not None
            self.fake(
                os.path.join(self.bin, "flock"), f'printf "flock|args=%s\\n" "$*" >>"{self.log}"\nexec {real} "$@"\n'
            )
        self.set_uptime("1000.25")
        if systemd_run:
            self.fake(
                os.path.join(self.bin, "systemd-run"),
                f'printf "systemd-run|args=%s\\n" "$*" >>"{self.log}"\n'
                + ("exit 1\n" if start_fails else "")
                + "unit= slice=\n"
                + "while [ $# -gt 0 ]; do\n"
                + '    case "$1" in --unit=*) unit=${1#--unit=} ;; --slice=*) slice=${1#--slice=} ;; --*) ;; *) break ;; esac\n'
                + "    shift\n"
                + "done\n"
                + f'mkdir -p "{self.manager_dir}/$slice/$unit"\n'
                + 'exec "$@"\n',
            )
        # A compile with no socket: the real client would start a server here,
        # in the compile's own cgroup (auto=yes).
        compile_report = (
            'auto=no; [ -z "${SCCACHE_SERVER_UDS:-}" ] || [ -e "$SCCACHE_SERVER_UDS" ] || auto=yes\n'
            'printf "sccache|uds=%s|tmp=%s|auto=%s|args=%s\\n" "${SCCACHE_SERVER_UDS-}" "${TMPDIR-unset}" "$auto" "$*" '
            f'>>"{self.log}"\n'
        )
        start_py = os.path.join(self.tmp, "fake-start.py")
        with open(start_py, "w") as f:
            f.write(
                "import fcntl, os, stat, sys, time\n"
                'with open(sys.argv[1] + ".lock", "a+") as lockf:\n'
                "    try:\n"
                "        fcntl.flock(lockf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                "    except BlockingIOError:\n"
                "        sys.exit(42)\n"
                f"    time.sleep({start_delay})\n"
                "    os.mknod(sys.argv[1], stat.S_IFSOCK | 0o600)\n"
            )
        self.fake(
            self.sccache,
            'if [ "${1:-}" = --start-server ]; then\n'
            "    fd9=no; [ -e /proc/$$/fd/9 ] && fd9=yes\n"
            '    sock=absent; [ -e "$SCCACHE_SERVER_UDS" ] && sock=present\n'
            '    printf "start|uds=%s|tmp=%s|fd9=%s|in=%s|out=%s|err=%s|sock=%s\\n" "$SCCACHE_SERVER_UDS" '
            '"${TMPDIR-unset}" "$fd9" "$(readlink /proc/$$/fd/0)" "$(readlink /proc/$$/fd/1)" '
            f'"$(readlink /proc/$$/fd/2)" "$sock" >>"{self.log}"\n'
            f'    {sys.executable} -I -B "{start_py}" "$SCCACHE_SERVER_UDS" || {{\n'
            "        rc=$?\n"
            f'        [ "$rc" -eq 42 ] && printf "start-lock-busy|uds=%s\\n" "$SCCACHE_SERVER_UDS" >>"{self.log}"\n'
            "        exit 2\n"
            "    }\n"
            '    echo "sccache: Starting the server..."; echo "sccache: Listening" >&2\n'
            f"    exit {start_exit}\n"
            "fi\n" + compile_report + 'exec "$@"\n',
        )
        with open(self.containerenv, "w") as f:
            f.write('name="hypatia-f45"\n')
        self.written("yes")

    def set_uptime(self, seconds: str) -> None:
        with open(self.uptime, "w") as f:
            f.write(f"{seconds} 4000.50\n")

    def sock(self) -> str:
        return os.path.join(self.run_dir, "cst-sccache-hypatia-f45.sock")

    def scope_dir(self, slice_name: str = "user.slice", env_id: str = "hypatia-f45") -> str:
        return os.path.join(self.manager_dir, slice_name, f"cst-sccache-{env_id}.scope")

    def test_cold_start_puts_the_server_in_its_own_scope(self) -> None:
        # The first compile, in a capped scope: the wrapper starts the server in
        # cst-sccache-<toolbox>.scope in the inner user.slice, silently, with
        # TMPDIR=/tmp, without the lock's descriptor; then the compile goes on.
        self.user_manager()
        sock = os.path.join(self.run_dir, "cst-sccache-hypatia-f45.sock")
        calls = self.run_wrapper(self.rustc(), "--crate-name", "dep", TMPDIR=os.path.join(self.tmp, "scope-tmp"))
        self.assertEqual([c["who"] for c in calls], ["systemd-run", "start", "sccache", "rustc"])
        self.assertEqual(
            calls[0]["args"],
            "--user --scope --quiet --collect --unit=cst-sccache-hypatia-f45.scope --slice=user.slice "
            "--description=CST: the shared sccache server (hypatia-f45) sccache --start-server",
        )
        start = calls[1]
        self.assertEqual(
            (start["uds"], start["tmp"], start["fd9"], start["sock"]), (sock, "/tmp", "no", "absent"), start
        )
        self.assertEqual((start["in"], start["out"], start["err"]), ("/dev/null",) * 3, start)
        sccache = calls[2]
        self.assertEqual((sccache["uds"], sccache["tmp"], sccache["auto"]), (sock, "/tmp", "no"), sccache)
        self.assertTrue(os.path.isdir(self.scope_dir()))
        self.assertTrue(stat.S_ISSOCK(os.stat(sock).st_mode))
        self.assertTrue(os.path.exists(sock + ".cst.lock"))
        self.assertTrue(os.path.exists(sock + ".lock"))

    def test_warm_compile_starts_nothing(self) -> None:
        self.user_manager()
        self.run_wrapper(self.rustc(), "x")
        for _ in range(2):
            calls = self.run_wrapper(self.rustc(), "x")
            self.assertEqual([c["who"] for c in calls], ["sccache", "rustc"])

    def test_the_wrapper_and_cgroup_v2_path_read_the_same_line(self) -> None:
        # status (server_place, through cst_core's cgroup_v2_path) reads back where the wrapper put
        # the server, so both take the same line of /proc/PID/cgroup: the first "0::/" one.
        sock = os.path.join(self.run_dir, "cst-sccache-hypatia-f45.sock")
        cases = [
            (f"0::{self.CAPPED}\n", self.CAPPED),
            (f"0::\n0::{self.CAPPED}\n", self.CAPPED),  # an empty 0:: line first: skipped
            (f"0::x{self.CAPPED}\n", None),  # no "/" after "0::": no path, no scope
        ]
        self.user_manager()
        for text, path in cases:
            with self.subTest(text=text):
                with open(self.proc_cgroup, "w") as f:
                    f.write(text)
                for leftover in (sock, sock + ".cst.lock", sock + ".lock"):
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(leftover)
                shutil.rmtree(self.scope_dir(), ignore_errors=True)
                calls = self.run_wrapper(self.rustc(), "x")
                in_scope = [c["who"] for c in calls][:1] == ["systemd-run"]
                self.assertEqual(in_scope, path is not None, calls)
                self.assertEqual(cgroup_v2_path(text), path)

    def test_host_server_goes_to_sccache_slice(self) -> None:
        self.user_manager(self.MANAGER + "/app.slice/app-gnome-terminal-1.scope")
        os.unlink(self.containerenv)
        calls = self.run_wrapper(self.rustc(), "x")
        self.assertEqual([c["who"] for c in calls], ["systemd-run", "start", "sccache", "rustc"])
        self.assertIn("--unit=cst-sccache-host.scope --slice=sccache.slice ", calls[0]["args"])
        self.assertTrue(os.path.isdir(self.scope_dir("sccache.slice", "host")))
        self.assertFalse(os.path.exists(self.scope_dir("app.slice", "host")))

    def test_host_upgrade_reuses_live_app_slice_server_until_it_stops(self) -> None:
        # Upgrade from an earlier wrapper that started cst-sccache-host.scope in app.slice:
        # compiles reuse that live server (builtins only) until it stops, then move to sccache.slice.
        self.user_manager(self.MANAGER + "/app.slice/app-gnome-terminal-1.scope", flock_log=True)
        os.unlink(self.containerenv)
        old_scope = self.scope_dir("app.slice", "host")
        os.makedirs(old_scope)
        host_sock = os.path.join(self.run_dir, "cst-sccache-host.sock")
        srv = socket.socket(socket.AF_UNIX)
        self.addCleanup(srv.close)
        srv.bind(host_sock)
        srv.listen(1)

        calls = self.run_wrapper(self.rustc(), "x")
        self.assertEqual([c["who"] for c in calls], ["sccache", "rustc"], calls)
        self.assertFalse(os.path.exists(host_sock + ".failed"))
        self.assertTrue(stat.S_ISSOCK(os.stat(host_sock).st_mode))
        self.assertFalse(os.path.exists(self.scope_dir("sccache.slice", "host")))

        prlimit = shutil.which("prlimit")
        assert prlimit is not None
        assert self.sh is not None
        open(self.log, "w").close()
        r = subprocess.run(
            [prlimit, "--nproc=0", self.sh, self.script, self.rustc(), "x"],
            check=False,
            env=self.wrapper_env(),
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=60,
        )
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertEqual([c["who"] for c in self.calls()], ["sccache", "rustc"])

        shutil.rmtree(old_scope)
        srv.close()
        calls = self.run_wrapper(self.rustc(), "x")
        self.assertEqual([c["who"] for c in calls], ["flock", "systemd-run", "start", "sccache", "rustc"])
        self.assertIn("--unit=cst-sccache-host.scope --slice=sccache.slice ", calls[1]["args"])
        self.assertTrue(os.path.isdir(self.scope_dir("sccache.slice", "host")))

    def test_host_blocked_app_slice_without_socket_falls_back_and_backs_off(self) -> None:
        # An old app.slice scope without the server's socket is not a live server: systemd refuses
        # the duplicate unit name, the wrapper writes the backoff marker and falls back cleanly.
        self.user_manager(self.MANAGER + "/app.slice/app-gnome-terminal-1.scope", start_fails=True, flock_log=True)
        os.unlink(self.containerenv)
        os.makedirs(self.scope_dir("app.slice", "host"))
        host_sock = os.path.join(self.run_dir, "cst-sccache-host.sock")

        calls = self.run_wrapper(self.rustc(), "x")
        self.assertEqual([c["who"] for c in calls], ["flock", "systemd-run", "sccache", "rustc"], calls)
        self.assertIn("--unit=cst-sccache-host.scope --slice=sccache.slice ", calls[1]["args"])
        with open(host_sock + ".failed") as f:
            self.assertEqual(f.read(), "1000\n")

    def test_a_scope_or_a_socket_alone_starts_a_server(self) -> None:
        # A socket left by a server that stopped (or by a server an older
        # wrapper started, in another cgroup), with no scope: start one, after
        # removing that socket. A scope without its socket: a start is under
        # way or failed; start again (the lock makes it one).
        self.user_manager()
        sock = os.path.join(self.run_dir, "cst-sccache-hypatia-f45.sock")
        os.mknod(sock, stat.S_IFSOCK | 0o600)
        calls = self.run_wrapper(self.rustc(), "x")
        self.assertEqual([c["who"] for c in calls], ["systemd-run", "start", "sccache", "rustc"])
        self.assertEqual(calls[1]["sock"], "absent")
        os.unlink(sock)
        calls = self.run_wrapper(self.rustc(), "x")
        self.assertEqual([c["who"] for c in calls], ["systemd-run", "start", "sccache", "rustc"])

    def test_a_failed_start_backs_off_for_ten_minutes(self) -> None:
        # systemd-run refused (a unit of that name already there, the manager
        # said no): the client is run as before and starts a server in the
        # compile's cgroup. For 10 minutes no compile tries again: no flock, no
        # systemd-run, and the socket of that server stays.
        self.user_manager(start_fails=True, flock_log=True)
        sock = self.sock()
        self.assertEqual(self.who(self.rustc(), "x"), ["flock", "systemd-run", "sccache", "rustc"])
        with open(sock + ".failed") as f:
            self.assertEqual(f.read(), "1000\n")
        os.mknod(sock, stat.S_IFSOCK | 0o600)  # the server the client started
        self.set_uptime("1599.99")
        self.assertEqual(self.who(self.rustc(), "x"), ["sccache", "rustc"])
        self.assertTrue(stat.S_ISSOCK(os.stat(sock).st_mode))
        self.set_uptime("1600.00")
        self.assertEqual(self.who(self.rustc(), "x"), ["flock", "systemd-run", "sccache", "rustc"])
        with open(sock + ".failed") as f:
            self.assertEqual(f.read(), "1600\n")

    def test_a_start_that_works_clears_the_marker(self) -> None:
        self.user_manager()
        with open(self.sock() + ".failed", "w") as f:
            f.write("1000\n")
        self.set_uptime("1700")
        self.assertEqual(self.who(self.rustc(), "x"), ["systemd-run", "start", "sccache", "rustc"])
        with open(self.sock() + ".failed") as f:
            self.assertEqual(f.read(), "")

    def test_a_marker_or_a_clock_it_cannot_read_holds_nothing_back(self) -> None:
        # A marker from before a reboot (later than now), one that is not a
        # number (never evaluated: no command in it runs) or has a leading zero
        # (an error in $((...)) would end the wrapper), no clock to read, or
        # one that is not a number: the start is tried.
        pwned = os.path.join(self.tmp, "pwned")
        cases: list[tuple[str, str | None, str | None]] = [
            ("from before a reboot", "5000\n", "1000.25"),
            ("not a number", "12x\n", "1000.25"),
            ("a leading zero (not octal)", "0998\n", "1000.25"),
            ("a clock with a leading zero", "1000\n", "01000.25"),
            ("a command", f"a[$(touch {pwned})]\n", "1000.25"),
            ("no clock", "1000\n", None),
            ("a clock that is not a number", "1000\n", "up"),
        ]
        for label, marker, uptime in cases:
            with self.subTest(label):
                self.setUp()  # a fresh folder of its own (setUp removes it at the end)
                self.user_manager(start_fails=True)
                assert marker is not None
                with open(self.sock() + ".failed", "w") as f:
                    f.write(marker)
                if uptime is None:
                    os.unlink(self.uptime)
                else:
                    self.set_uptime(uptime)
                self.assertEqual(self.who(self.rustc(), "x"), ["systemd-run", "sccache", "rustc"], label)
        self.assertFalse(os.path.exists(pwned))

    def run_parallel(self, n: int) -> None:
        """Run N wrappers at once (cargo's parallel rustc), each to exit 0; the log starts empty."""
        assert self.sh is not None
        env = self.wrapper_env()
        open(self.log, "w").close()
        procs = [
            subprocess.Popen(
                [self.sh, self.script, self.rustc(), "--crate-name", f"c{i}"],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
            for i in range(n)
        ]
        for p in procs:
            _, err = p.communicate(timeout=60)
            self.assertEqual(p.returncode, 0, err)

    def test_parallel_compiles_try_a_failing_start_once(self) -> None:
        # The compiles that waited for the lock of a failed start do not try
        # again: one systemd-run for 8 parallel compiles.
        self.user_manager(start_fails=True)
        self.run_parallel(8)
        who = [c["who"] for c in self.calls()]
        self.assertEqual((who.count("systemd-run"), who.count("sccache"), who.count("rustc")), (1, 8, 8), who)

    def test_a_lock_that_cannot_be_opened_is_silent(self) -> None:
        # The shell's "cannot create" message would land among the compiler's
        # messages in cargo's output.
        self.user_manager()
        os.mkdir(self.sock() + ".cst.lock")
        assert self.sh is not None
        open(self.log, "w").close()
        r = subprocess.run(
            [self.sh, self.script, self.rustc(), "x"],
            check=False,
            env=self.wrapper_env(),
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertEqual([c["who"] for c in self.calls()], ["sccache", "rustc"])

    def test_start_server_nonzero_exit_records_failed_even_if_scope_and_socket_exist(self) -> None:
        self.user_manager(start_exit=2)
        calls = self.run_wrapper(self.rustc(), "x")
        self.assertEqual([c["who"] for c in calls], ["systemd-run", "start", "sccache", "rustc"], calls)
        with open(self.sock() + ".failed") as f:
            self.assertEqual(f.read(), "1000\n")

    def test_warm_and_backing_off_compiles_fork_nothing(self) -> None:
        # With no process allowed to start (RLIMIT_NPROC 0), the wrapper must
        # still get to the compile: a warm compile and one in the 10 minutes
        # after a failed start run builtins only (an exec is not a fork).
        prlimit = shutil.which("prlimit")
        assert prlimit is not None, "util-linux prlimit is needed for this test"
        assert self.sh is not None
        control = subprocess.run(
            [prlimit, "--nproc=0", sys.executable, "-I", "-c", "import os; os.fork()"],
            check=False,
            capture_output=True,
            stdin=subprocess.DEVNULL,
        )
        self.assertNotEqual(control.returncode, 0, "the limit does not stop a fork here (root?)")
        self.user_manager()
        self.run_wrapper(self.rustc(), "x")  # the cold start
        for state in ("warm", "backing off"):
            if state == "backing off":
                shutil.rmtree(self.scope_dir())
                with open(self.sock() + ".failed", "w") as f:
                    f.write("990\n")
            open(self.log, "w").close()
            r = subprocess.run(
                [prlimit, "--nproc=0", self.sh, self.script, self.rustc(), "x"],
                check=False,
                env=self.wrapper_env(),
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=60,
            )
            self.assertEqual((r.returncode, r.stderr), (0, ""), state)
            self.assertEqual([c["who"] for c in self.calls()], ["sccache", "rustc"], state)

    def test_without_what_a_scope_needs_the_client_starts_the_server(self) -> None:
        # Today's path, with nothing run before sccache: no user manager above
        # the compile (an ssh session, docker exec, a system service), a
        # manager folder not in the cgroup tree, no manager socket, no systemd-run or
        # flock, or a server address of the caller's own.
        um = self.user_manager

        def no_cgroup_file() -> None:
            um()
            os.unlink(self.proc_cgroup)

        def no_manager_folder() -> None:
            um()
            shutil.rmtree(self.cgroup_fs)

        cases: list[tuple[str, Callable[[], None], dict[str, str | None]]] = [
            ("root cgroup", lambda: um("/"), {}),
            ("ssh session", lambda: um("/user.slice/user-1000.slice/session-3.scope"), {}),
            ("system service", lambda: um("/system.slice/sshd.service"), {}),
            ("no uid", lambda: um("/user.slice/user@.service/app.slice/x.scope"), {}),
            ("bad uid", lambda: um("/user.slice/user@10a.service/app.slice/x.scope"), {}),
            ("no manager socket", lambda: um(manager_socket=False), {}),
            ("no systemd-run", lambda: um(systemd_run=False), {}),
            ("no flock", lambda: um(flock=False), {}),
            ("own socket", um, {"SCCACHE_SERVER_UDS": "/nonexistent/own.sock"}),
            ("own port", um, {"SCCACHE_SERVER_PORT": "4300"}),
            ("no runtime dir", um, {"XDG_RUNTIME_DIR": None}),
            ("no cgroup file", no_cgroup_file, {}),
            ("manager folder not in the cgroup tree", no_manager_folder, {}),
        ]
        for label, setup, env in cases:
            with self.subTest(label):
                self.setUp()  # a fresh folder of its own (setUp removes it at the end)
                setup()
                calls = self.run_wrapper(self.rustc(), "x", **env)
                self.assertEqual([c["who"] for c in calls], ["sccache", "rustc"], label)

    def test_parallel_cold_compiles_start_one_server(self) -> None:
        # cargo starts many rustc at once. The start takes a while after the
        # scope's folder exists (start_delay): without the lock, or with the
        # folder alone as the test, each would start its own server.
        self.user_manager(start_delay="0.5")
        self.run_parallel(8)
        calls = self.calls()
        who = [c["who"] for c in calls]
        self.assertEqual((who.count("systemd-run"), who.count("start")), (1, 1), who)
        self.assertEqual((who.count("sccache"), who.count("rustc")), (8, 8), who)
        # And no compile found the server missing (it would start one in its own cgroup).
        self.assertEqual([c for c in calls if c["who"] == "sccache" and c["auto"] != "no"], [])

    def test_shell_lint(self) -> None:
        r = subprocess.run(["sh", "-n", WRAPPER], check=False, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 0, r.stderr)
        if shutil.which("shellcheck") is not None:
            r = subprocess.run(["shellcheck", "-S", "warning", WRAPPER], check=False, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout)


class ToolchainReportEdgeTest(RulesBase):
    """The rows and closing notes of the toolchains report in the cases the others do not reach."""

    HOST = "x86_64-unknown-linux-gnu"

    def toolchains(self, *names: str, settings: str = "") -> None:
        rh = os.path.join(self.tmp, "rustup")
        os.environ["RUSTUP_HOME"] = rh
        for n in names:
            os.makedirs(os.path.join(rh, "toolchains", f"{n}-{self.HOST}", "bin"))
        with open(os.path.join(rh, "settings.toml"), "w") as f:
            f.write(f'default_toolchain = "stable-{self.HOST}"\n' + settings)

    def report(self, limits: tcd_prune.Limits | None = None) -> str:
        return "\n".join(tc_rustup.toolchain_lines(self.home, limits or self.limits))

    def test_a_pin_file_without_a_channel_pins_nothing(self) -> None:
        self.toolchains("stable", "1.95.0")
        a = self.repo("a")
        with open(os.path.join(a, "rust-toolchain.toml"), "w") as f:
            f.write('[toolchain]\ncomponents = ["clippy"]\n')
        lines = self.report()
        self.assertRegex(lines, r"1\.95\.0 +not pinned or named under ~/Workspace")
        self.assertNotIn("pinned but not installed", lines)

    def test_a_rustup_override_pins_its_toolchain(self) -> None:
        self.toolchains("stable", "1.95.0", settings=f'[overrides]\n"/srv/a" = "1.95.0-{self.HOST}"\n')
        self.repo("a")
        lines = self.report()
        self.assertRegex(lines, r"1\.95\.0 +pinned by rustup override for /srv/a")
        self.assertNotIn("rustup toolchain uninstall", lines)

    def test_more_build_files_than_the_limit_offers_no_command(self) -> None:
        self.toolchains("stable", "1.95.0")
        a = self.repo("a")
        for n in ("a.sh", "b.sh"):
            with open(os.path.join(a, n), "w") as f:
                f.write("true\n")
        lines = self.report(tcd_prune.Limits(tool_files_max=1))
        self.assertIn(
            "not pinned, not the default and not named in the files read: 1.95.0; no removal command, "
            "because the search was incomplete",
            lines,
        )
        self.assertNotIn("rustup toolchain uninstall", lines)
        self.assertNotIn("the search for rust-toolchain files was incomplete", lines)

    def test_nothing_unused_gives_no_removal_lines(self) -> None:
        self.toolchains("stable", "1.95.0")
        a = self.repo("a")
        with open(os.path.join(a, "rust-toolchain"), "w") as f:
            f.write("1.95.0\n")
        lines = self.report()
        self.assertRegex(lines, r"1\.95\.0 +pinned by ~/Workspace/a/rust-toolchain")
        self.assertTrue(lines.endswith("rustup overrides)"), lines)


class ConfigStateEdgeTest(unittest.TestCase):
    """lean_state and sccache_state of a file that cannot be read or parsed, and the edits they refuse."""

    WANT = "/h/.local/libexec/cst/rustc-wrapper"

    def test_lean_state_of_an_unreadable_or_invalid_file(self) -> None:
        st = tcd_config.lean_state("/h/c.toml", None)
        self.assertEqual((st["error"], st["add"], st["rewrite"]), ("cannot be read", [], ""))
        st = tcd_config.lean_state("/h/c.toml", "[build\n")
        self.assertTrue(st["error"].startswith("is not valid TOML ("), st["error"])
        self.assertEqual((st["add"], st["rewrite"]), ([], ""))

    def test_sccache_state_of_an_unreadable_invalid_or_odd_file(self) -> None:
        empty = {"value": None, "ours": False, "add": "", "remove": ""}
        st = tcd_config.sccache_state("/h/c.toml", None, self.WANT)
        self.assertEqual(st, {"path": "/h/c.toml", "error": "cannot be read", **empty})
        st = tcd_config.sccache_state("/h/c.toml", "[build\n", self.WANT)
        self.assertTrue(st["error"].startswith("is not valid TOML ("), st["error"])
        self.assertEqual((st["value"], st["ours"], st["add"], st["remove"]), (None, False, "", ""))
        st = tcd_config.sccache_state("/h/c.toml", "build = 1\n", self.WANT)
        self.assertEqual(st, {"path": "/h/c.toml", "error": "", **empty})

    def test_two_build_header_lines_give_no_safe_add(self) -> None:
        text = 's = """\n[build]\n"""\n[build]\njobs = 1\n'
        st = tcd_config.sccache_state("/h/c.toml", text, self.WANT)
        self.assertEqual((st["error"], st["value"], st["add"]), ("", None, ""))

    def test_csts_block_after_a_line_that_is_not_blank(self) -> None:
        text = f'[alias]\nb = "build"\n{tcd_config.SCCACHE_HEAD}\n[build]\nrustc-wrapper = "{self.WANT}"\n'
        st = tcd_config.sccache_state("/h/c.toml", text, self.WANT)
        self.assertTrue(st["ours"])
        self.assertEqual(st["remove"], '[alias]\nb = "build"\n')

    def test_a_remove_that_would_change_another_value_is_refused(self) -> None:
        text = f'build.rustc-wrapper = "{self.WANT}"\nnote = """\nrustc-wrapper = "{self.WANT}"\n"""\n'
        st = tcd_config.sccache_state("/h/c.toml", text, self.WANT)
        self.assertTrue(st["ours"])
        self.assertEqual(st["remove"], "")


class ConfigLinesEdgeTest(RulesBase):
    def test_configs_that_cannot_be_read(self) -> None:
        cargo = os.path.join(self.home, ".cargo/config.toml")
        uv = os.path.join(self.home, ".config/uv/uv.toml")
        os.remove(cargo)
        os.makedirs(cargo)
        os.makedirs(uv)
        lines = tc_wiring.tool_config(self.session()).lines(tcd_config.ConfigView.PLAN)
        self.assertIn((tcd_config.ConfigMark.UNKNOWN, "~/.cargo/config.toml", "cannot be read"), lines)
        self.assertIn((tcd_config.ConfigMark.UNKNOWN, "~/.config/uv/uv.toml", "cannot be read"), lines)
        self.assertIn(
            (tcd_config.ConfigMark.UNKNOWN, "~/.cargo/config.toml", "sccache: the file cannot be read"), lines
        )

    def test_no_sccache_when_csts_line_cannot_be_removed_safely(self) -> None:
        want = tcd_config.wrapper_path(self.home)
        self.write_cargo_config(f'build.rustc-wrapper = "{want}"\nnote = """\nrustc-wrapper = "{want}"\n"""\n')
        rc, out = self.run_main("config", "plan", "--no-sccache")
        self.assertEqual(rc, 0, out)
        self.assertIn("CST cannot remove its rustc-wrapper line safely: delete it yourself", out)

    def test_no_sccache_keeps_a_wrapper_that_is_not_csts(self) -> None:
        self.write_cargo_config('[build]\nrustc-wrapper = "/usr/bin/sccache"\n')
        lines = tc_wiring.tool_config(self.session()).lines(tcd_config.ConfigView.PLAN, sccache=False)
        keep = [n for m, _, n in lines if m == tcd_config.ConfigMark.KEEP and n.startswith("sccache (")]
        self.assertEqual(len(keep), 1, lines)
        self.assertTrue(keep[0].endswith('): rustc-wrapper = "/usr/bin/sccache" is yours: left as it is'), keep)


class TrimStepTest(RulesBase):
    build_folder = IncrementalTest.build_folder

    def test_a_failed_trim_fails_the_run(self) -> None:
        self.build_folder("aa/0123456789abcd", 10)
        tree = self.tree()
        self.tree_for_main = tree
        with mock.patch.object(tree, "trim", return_value=("failed", "boom")) as trim:
            rc, out = self.run_main("prune", "apply", "rust:build")
        self.assertEqual(rc, 1, out)
        self.assertEqual(trim.call_count, 1)
        self.assertIn("rust:build: could not delete the incremental folders of aa/0123456789abcd: boom", out)


class ManagerPathOnceTest(RulesBase):
    def test_the_managers_path_is_asked_once_even_when_unreadable(self) -> None:
        s = self.session()

        def target(settings: tcd_prune.Settings, tid: str) -> tca_prune.Target:
            t = tc_wiring.target(s, settings, tid)
            t.SPEC = dataclasses.replace(t.SPEC, uses_path=True)  # every target looks for a program
            return t

        timer = dataclasses.replace(tc_wiring.auto_timer(s), target=target)
        self.manager_env = ""  # the user manager's PATH cannot be read: None
        out = io.StringIO()
        with (
            mock.patch.object(s.units, "manager_path", wraps=s.units.manager_path) as manager_path,
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(out),
        ):
            rc = timer.on()
        self.assertEqual(rc, 0, out.getvalue())
        self.assertEqual(manager_path.call_count, 1)


class SccacheInstallerTest(RulesBase):
    """Fail-open sccache installation during `config apply`, and plan/status reporting."""

    @override
    def setUp(self) -> None:
        super().setUp()
        fake_cargo = os.path.join(self.home, ".cargo", "bin", "cargo")
        if os.path.lexists(fake_cargo):
            os.unlink(fake_cargo)

    @override
    def parts(self) -> tc_wiring.Parts:
        return dataclasses.replace(super().parts(), sccache_installer=tc_sccache.SccacheInstaller(self.home))

    def cfg_text(self) -> str:
        with open(os.path.join(self.home, ".cargo/config.toml")) as f:
            return f.read()

    def test_prefers_cargo_binstall_and_falls_back_to_cargo_install(self) -> None:
        os.environ["PATH"] = self.bin
        binstall = os.path.join(self.bin, "cargo-binstall")
        cargo = os.path.join(self.bin, "cargo")
        record = os.path.join(self.tmp, "installer.log")
        target = os.path.join(self.home, ".cargo", "bin", "sccache")
        self.exe(
            binstall,
            "#!/usr/bin/python3 -IB\nimport os, sys\n"
            f"with open({record!r}, 'a') as f: f.write('binstall:' + ' '.join(sys.argv[1:]) + '\\n')\n"
            f"os.makedirs({os.path.dirname(target)!r}, exist_ok=True)\n"
            f"with open({target!r}, 'w') as f: f.write('#!/bin/sh\\nexit 0\\n')\n"
            f"os.chmod({target!r}, 0o755)\n",
        )
        self.exe(
            cargo,
            f"#!/usr/bin/python3 -IB\nimport sys\nwith open({record!r}, 'a') as f: f.write('cargo:' + ' '.join(sys.argv[1:]) + '\\n')\n",
        )

        _rc, plan = self.run_main("config", "plan", "--sccache")
        self.assertIn("sccache binary missing: apply tries cargo-binstall --no-confirm sccache", plan)
        self.assertFalse(os.path.exists(record))

        with mock.patch.dict(os.environ, {"RUSTC_WRAPPER": "/bad/wrapper", "CARGO_BUILD_RUSTC_WRAPPER": "/bad/w2"}):
            rc, out = self.run_main("config", "apply", "--sccache")
        self.assertEqual(rc, 0, out)
        self.assertIn("installed: sccache", out)
        self.assertIn("cargo-binstall", out)
        with open(record) as f:
            self.assertEqual(f.read().strip(), "binstall:--no-confirm sccache")
        self.assertTrue(os.access(target, os.X_OK))

        # Remove sccache and make cargo-binstall fail: falls back to cargo install --locked with /tmp target dir.
        os.unlink(target)
        os.unlink(record)
        self.exe(
            binstall,
            "#!/usr/bin/python3 -IB\nimport sys\n"
            f"with open({record!r}, 'a') as f: f.write('binstall:' + ' '.join(sys.argv[1:]) + '\\n')\n"
            "sys.stderr.write('binstall failed\\n'); sys.exit(1)\n",
        )
        self.exe(
            cargo,
            "#!/usr/bin/python3 -IB\nimport os, sys\n"
            f"with open({record!r}, 'a') as f:\n"
            "    f.write('cargo:' + ' '.join(sys.argv[1:]) + '\\n')\n"
            "    f.write(f\"target={os.environ.get('CARGO_TARGET_DIR')} "
            "wrapper={os.environ.get('RUSTC_WRAPPER', 'unset')} "
            "bwrap={os.environ.get('CARGO_BUILD_RUSTC_WRAPPER', 'unset')}\\n\")\n"
            f"os.makedirs({os.path.dirname(target)!r}, exist_ok=True)\n"
            f"with open({target!r}, 'w') as f: f.write('#!/bin/sh\\nexit 0\\n')\n"
            f"os.chmod({target!r}, 0o755)\n",
        )
        with mock.patch.dict(os.environ, {"RUSTC_WRAPPER": "/bad/wrapper", "CARGO_BUILD_RUSTC_WRAPPER": "/bad/w2"}):
            rc, out = self.run_main("config", "apply", "--sccache")
        self.assertEqual(rc, 0, out)
        self.assertIn("via cargo install --locked", out)
        with open(record) as f:
            lines = f.read().splitlines()
        self.assertEqual(lines[0], "binstall:--no-confirm sccache")
        self.assertEqual(lines[1], "cargo:install sccache --locked")
        self.assertIn("target=/tmp/cst-sccache-build-", lines[2])
        self.assertIn("wrapper=unset bwrap=unset", lines[2])

    def test_fails_open_when_cargo_missing_or_offline(self) -> None:
        os.environ["PATH"] = self.bin
        _rc, plan = self.run_main("config", "plan", "--sccache")
        self.assertIn("sccache binary missing and cargo not found", plan)

        rc, out = self.run_main("config", "apply", "--sccache")
        self.assertEqual(rc, 0, out)
        self.assertIn("NOTE: sccache: could not install sccache (cargo not found on PATH or ~/.cargo/bin)", out)
        self.assertIn("rustc-wrapper =", self.cfg_text())

        # Offline refuses to install but still keeps config apply rc=0.
        self.exe(os.path.join(self.bin, "cargo"), "#!/usr/bin/python3 -IB\nimport sys; sys.exit(99)\n")
        with mock.patch.dict(os.environ, {"CARGO_NET_OFFLINE": "true"}):
            rc, out = self.run_main("config", "apply", "--sccache")
        self.assertEqual(rc, 0, out)
        self.assertIn("CARGO_NET_OFFLINE is set", out)


class RustIncrementalTest(RulesBase):
    """RUST_INCREMENTAL=auto|off setting and safe round-trip in ~/.cargo/config.toml."""

    def cfg(self) -> str:
        with open(os.path.join(self.home, ".cargo/config.toml")) as f:
            return f.read()

    def test_auto_default_off_apply_and_round_trip(self) -> None:
        before = self.cfg()
        rc, out = self.run_main("config", "plan")
        self.assertEqual(rc, 0, out)
        self.assertIn("incremental builds: cargo default (RUST_INCREMENTAL=auto;", out)
        rc, out = self.run_main("config", "apply")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.cfg(), before)

        # Invalid value stops with BAD SETTINGS.
        self.write_conf_raw("RUST_INCREMENTAL=maybe\n")
        _rc, st_out = self.run_main("status")
        self.assertIn(
            "BAD SETTINGS: ~/.config/cst/toolchains.conf: RUST_INCREMENTAL: 'maybe' is not auto or off", st_out
        )

        # Turn off globally.
        self.write_conf_raw("RUST_INCREMENTAL=off\n")
        _rc, plan = self.run_main("config", "plan")
        self.assertIn("[build] incremental = false", plan)
        self.assertEqual(self.cfg(), before)
        rc, out = self.run_main("config", "apply")
        self.assertEqual(rc, 0, out)
        applied = self.cfg()
        self.assertIn("# Added by toolchains-setup.sh (CST) for RUST_INCREMENTAL=off", applied)
        self.assertTrue(tomllib.loads(applied)["build"]["incremental"] is False)
        # Idempotent 2nd apply.
        rc, out = self.run_main("config", "apply")
        self.assertEqual(rc, 0, out)
        self.assertIn("incremental = false already set", out)
        self.assertEqual(self.cfg(), applied)

        # Back to auto: plan shows remove; apply restores exact original config.
        self.write_conf_raw("RUST_INCREMENTAL=auto\n")
        _rc, plan = self.run_main("config", "plan")
        self.assertIn("remove", plan)
        self.assertIn("CST's [build] incremental = false line", plan)
        self.assertEqual(self.cfg(), applied)
        rc, out = self.run_main("config", "apply")
        self.assertEqual(rc, 0, out)
        self.assertIn("removed:", out)
        self.assertEqual(self.cfg(), before)

    def test_user_incremental_setting_never_overwritten_or_removed(self) -> None:
        with open(os.path.join(self.home, ".cargo/config.toml"), "a") as f:
            f.write("incremental = true\n")
        before = self.cfg()
        self.write_conf_raw("RUST_INCREMENTAL=off\n")
        rc, out = self.run_main("config", "apply")
        self.assertEqual(rc, 0, out)
        self.assertIn("incremental = true is yours: left as it is", out)
        self.assertEqual(self.cfg(), before)

        # Hand-written incremental = false (without CST comment) is left alone on auto.
        self.write_cargo_config("[build]\nincremental = false\n")
        before_false = self.cfg()
        self.write_conf_raw("RUST_INCREMENTAL=auto\n")
        rc, out = self.run_main("config", "apply")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.cfg(), before_false)

    def test_appended_build_table_round_trip(self) -> None:
        original = "[net]\noffline = true\n"
        self.write_cargo_config(original)
        self.write_conf_raw("RUST_INCREMENTAL=off\n")
        s_off = self.session()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(tc_wiring.tool_config(s_off).incremental_apply(tc_wiring.settings(s_off)), 0)
        self.assertIn("# Added by toolchains-setup.sh (CST) for RUST_INCREMENTAL=off", self.cfg())
        self.assertTrue(tomllib.loads(self.cfg())["build"]["incremental"] is False)

        # Switching back to auto cleanly removes CST's whole appended [build] block.
        self.write_conf_raw("RUST_INCREMENTAL=auto\n")
        s_auto = self.session()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(tc_wiring.tool_config(s_auto).incremental_apply(tc_wiring.settings(s_auto)), 0)
        self.assertEqual(self.cfg(), original)


class HakariAdvisoryTest(RulesBase):
    """Read-only cargo-hakari advisory in `status` for large workspaces."""

    def _make_workspace(self, rel: str, members: int, *, hakari: bool = False) -> str:
        ws_dir = self.repo(rel)
        for i in range(members):
            crate = os.path.join(ws_dir, "crates", f"c{i}")
            os.makedirs(os.path.join(crate, "src"), exist_ok=True)
            with open(os.path.join(crate, "Cargo.toml"), "w") as f:
                f.write(f'[package]\nname = "c{i}"\nversion = "0.1.0"\n')
            with open(os.path.join(crate, "src/lib.rs"), "w") as f:
                f.write("")
        manifest = os.path.join(ws_dir, "Cargo.toml")
        with open(manifest, "w") as f:
            f.write('[workspace]\nmembers = ["crates/*"]\n')
        if hakari:
            os.makedirs(os.path.join(ws_dir, ".config"), exist_ok=True)
            with open(os.path.join(ws_dir, ".config/hakari.toml"), "w") as f:
                f.write("")
        return ws_dir

    def test_reports_large_workspace_without_hakari_once_across_worktrees(self) -> None:
        big = self._make_workspace("big-repo", 8)
        self._make_workspace("already-unified", 10, hakari=True)
        self._make_workspace("small-repo", 4)
        # Add a linked worktree of big-repo: must be deduplicated cleanly.
        wt = os.path.join(self.tmp, "big-wt")
        git = shutil.which("git")
        assert git is not None
        r = subprocess.run([git, "-C", big, "add", "-A"], check=False, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = subprocess.run([git, "-C", big, "commit", "-q", "-m", "init"], check=False, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = subprocess.run(
            [git, "-C", big, "worktree", "add", "-q", "-b", "wt1", wt], check=False, capture_output=True, text=True
        )
        self.assertEqual(r.returncode, 0, r.stderr)

        with open(os.path.join(big, "Cargo.toml")) as f:
            before_manifest = f.read()
        rc, out = self.run_main("status")
        self.assertEqual(rc, 0, out)
        self.assertIn("== workspace feature unification (advisory: CST never edits your repos)", out)
        self.assertIn("~/Workspace/big-repo (8 crates; no .config/hakari.toml)", out)
        self.assertEqual(out.count("big-repo"), 1)
        self.assertNotIn("already-unified", out)
        self.assertNotIn("small-repo", out)
        with open(os.path.join(big, "Cargo.toml")) as f:
            self.assertEqual(f.read(), before_manifest)
