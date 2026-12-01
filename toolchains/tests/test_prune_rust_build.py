# SPDX-License-Identifier: MPL-2.0
"""Unit tests for the rust:build target of toolchains/cst-toolchains: the
pruning of cargo's build folders (no root, no btrfs, no systemd needed).

HOME is a temporary folder with its own ~/.cargo/config.toml and
~/.cache/cargo-build; "now" is set through CST_TOOLCHAINS_NOW; systemctl is
replaced by a recorder. Nothing outside the temporary folder is touched.

Run from the repository root (-B: no __pycache__ in the repository):
    python3 -I -B -m unittest discover -s toolchains/tests -t . -v
"""

from __future__ import annotations

import ast
import contextlib
import fcntl
import io
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import Protocol, Self, override
from unittest import mock

# Run directly (python3 -I -B toolchains/tests/test_prune_rust_build.py): the checkout root holds the tests package.
_CHECKOUT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _CHECKOUT not in sys.path:
    sys.path.insert(0, _CHECKOUT)

from cst_core.adapters import SystemClockAdapter, SystemctlAdapter
from cst_core.adapters.zipapp import build_python_zipapp
from cst_core.domain.errors import Refused
from cst_core.ports import CommandResult, SystemctlHost
from toolchains import cli as tc_cli, wiring as tc_wiring
from toolchains.application import rust_build as tca_rust_build
from toolchains.domain import build as tcd_build
from toolchains.domain import common as tcd_common
from toolchains.domain import prune as tcd_prune
from toolchains.adapters import program as tc_program
from toolchains.adapters import home_files as tc_home_files
from toolchains.adapters import build_tree as tc_build_tree
from toolchains.adapters import processes as tc_processes
from toolchains.adapters import cargo as tc_cargo
from toolchains.adapters import sccache as tc_sccache
from toolchains.adapters import units as tc_units

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
TOOLCHAINS = os.path.dirname(HERE)
TOOL = os.path.join(TOOLCHAINS, "cst-toolchains")
REPO = os.path.dirname(TOOLCHAINS)
with open(TOOL, encoding="utf-8") as _fh:
    HELP = ast.get_docstring(ast.parse(_fh.read()), clean=False) or ""
H = 3600
NOW = 2_000_000_000.0  # fixed "now" (2033); every mtime is set relative to it


class FakeManagerRunner:
    """The runner of a test's user manager: cst_core's SystemctlAdapter (the user scope, as
    user_systemctl builds it, but local) runs systemctl --user ARGS through it, and FAKE answers each
    command line (("enable", "--now", UNIT), ...); every answer is a success with what it returned as
    output. Nothing reaches a real systemctl."""

    def __init__(self, fake: Callable[..., str]) -> None:
        self.fake = fake

    def run(self, argv: Sequence[str], **_: object) -> CommandResult:
        if tuple(argv[:2]) != ("systemctl", "--user"):
            raise AssertionError(f"not a call of the user manager: {argv}")
        return CommandResult(0, self.fake(*argv[2:]), "")


def fake_manager(fake: Callable[..., str]) -> SystemctlAdapter:
    """The user manager of a test (a SystemdPort): the real adapter over FakeManagerRunner."""
    return SystemctlAdapter(FakeManagerRunner(fake), user=True, on_host=SystemctlHost.LOCAL)


def quiet_signals(test: unittest.TestCase) -> None:
    """main() runs in-process here: SIGPIPE at its default would stay so for the rest of the test run."""
    p = mock.patch.object(tc_program, "restore_default_signals", return_value=None)
    p.start()
    test.addCleanup(p.stop)


class _SafeSccacheInstaller(tc_sccache.SccacheInstaller):
    """Real lookup against scratch home/PATH, never invokes real cargo install."""

    @override
    def install(self) -> tuple[bool, str]:
        existing = self.find_sccache()
        if existing is not None:
            return True, existing
        return False, "stubbed in unit tests"


class Base(unittest.TestCase):
    @override
    def setUp(self) -> None:
        quiet_signals(self)
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="cst-toolchains-test-"))
        self.home = os.path.join(self.tmp, "home")
        self.root = os.path.join(self.home, ".cache/cargo-build")
        os.makedirs(self.root)
        self.write_cargo_config(f'[build]\nbuild-dir = "{self.home}/.cache/cargo-build/{{workspace-path-hash}}"\n')
        self.env = {
            k: os.environ.get(k)
            for k in (
                "CST_TOOLCHAINS_NOW",
                "CST_TOOLCHAINS_HERE",
                "CARGO_HOME",
                "CST_TOOLCHAINS_SYSTEMCTL",
                "XDG_RUNTIME_DIR",
            )
        }
        os.environ["CST_TOOLCHAINS_NOW"] = str(NOW)
        os.environ["CST_TOOLCHAINS_HERE"] = "1"
        # Never the real user manager, also if a test misses the fake below.
        os.environ["CST_TOOLCHAINS_SYSTEMCTL"] = "/nonexistent/systemctl"
        os.environ.pop("CARGO_HOME", None)
        # status must never reach a real sccache server (their sockets live there).
        os.environ["XDG_RUNTIME_DIR"] = os.path.join(self.tmp, "no-runtime-dir")
        self.calls: list[tuple[str, ...]] = []
        self.manager_env = ""
        # No real cargo process of the user may change a test's result:
        # tests that need some set self.cargo_running.
        self.real_cargo_procs = tc_processes.cargo_procs
        self.cargo_running: list[tcd_build.CargoProc] = []
        self.limits = tcd_prune.Limits()
        # A build tree of the test's own for main (None: the one wiring builds).
        self.tree_for_main: tc_build_tree.CargoBuildTree | None = None

    @override
    def tearDown(self) -> None:
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp)

    def fake_systemctl(self, *args: str, check: bool = False, ok: Sequence[int] = (0,)) -> str:
        if args == ("show-environment",):  # read only: the user manager's environment
            return self.manager_env
        if args[:1] == ("is-active",):  # read only: what systemctl says of a timer that is not running
            return "inactive"
        self.calls.append(args)
        return ""

    # helpers
    def write_cargo_config(self, text: str) -> None:
        os.makedirs(os.path.join(self.home, ".cargo"), exist_ok=True)
        with open(os.path.join(self.home, ".cargo/config.toml"), "w") as f:
            f.write(text)

    def write_conf(self, text: str) -> None:
        """~/.config/cst/toolchains.conf; MAX_IDLE etc. get the RUST_BUILD_ prefix."""
        text = re.sub(r"(?m)^(MAX_IDLE|MAX_TOTAL|MIN_KEEP|ENABLED|ORPHANS|INCREMENTAL_IDLE)=", r"RUST_BUILD_\1=", text)
        path = os.path.join(self.home, ".config/cst/toolchains.conf")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def write_conf_raw(self, text: str) -> None:
        path = os.path.join(self.home, ".config/cst/toolchains.conf")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def folder(self, key: str, age_h: float, kib: int = 64, profile: str = "debug") -> str:
        """A cargo-like build folder whose newest mtime is AGE_H hours before NOW."""
        path = os.path.join(self.root, key)
        files = [
            os.path.join(path, "CACHEDIR.TAG"),
            os.path.join(path, profile, ".cargo-build-lock"),
            os.path.join(path, profile, "deps", "libfoo-0123.rlib"),
            os.path.join(path, profile, ".fingerprint", "foo-0123", "lib-foo"),
        ]
        for f in files:
            os.makedirs(os.path.dirname(f), exist_ok=True)
            with open(f, "wb") as fh:
                if f.endswith(".rlib"):
                    fh.write(os.urandom(kib * 1024))
        self.age(path, age_h)
        return path

    @staticmethod
    def age(path: str, age_h: float) -> None:
        t = NOW - age_h * H
        for d, dirs, files in os.walk(path):
            for n in files + dirs:
                os.utime(os.path.join(d, n), (t, t), follow_symlinks=False)
            os.utime(d, (t, t))

    def parts(self) -> tc_wiring.Parts:
        """The real adapters, but the user manager (fake_systemctl), the cargo
        processes (cargo_running), the limits and, when set, tree_for_main."""
        tree = self.tree_for_main
        return tc_wiring.Parts(
            limits=self.limits,
            units=lambda out: tc_units.UserUnits(out, lambda: fake_manager(self.fake_systemctl)),
            procs=lambda: list(self.cargo_running),
            tree=tree,
            sccache_installer=_SafeSccacheInstaller(self.home),
            journal=False,
        )

    def session(self) -> tc_wiring.Session:
        return tc_wiring.session(self.home, TOOL, self.parts())

    def tree(self) -> tc_build_tree.CargoBuildTree:
        """A build tree as main builds it (the cargo processes: cargo_running)."""
        return tc_build_tree.CargoBuildTree(
            self.home, "cst toolchains", self.limits, SystemClockAdapter(), procs=lambda: list(self.cargo_running)
        )

    def run_main(self, *args: str) -> tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = tc_cli.main([*args, "--home", self.home], HELP, TOOL, parts=self.parts())
        return rc, out.getvalue() + err.getvalue()

    def present(self, key: str) -> bool:
        return os.path.isdir(os.path.join(self.root, key))


class SettingsTest(Base):
    def test_durations(self) -> None:
        p = tcd_common.parse_duration
        self.assertEqual(p("48h"), 48 * H)
        self.assertEqual(p("2d"), 48 * H)
        self.assertEqual(p("90m"), 5400)
        self.assertEqual(p(" 1.5h "), 5400)
        self.assertEqual(p("1w"), 7 * 24 * H)
        for bad in ("48", "h", "-1h", "1y", "", "1 hours", "9" * 400 + "h"):
            with self.assertRaises(tcd_common.ConfigError, msg=bad):
                p(bad)
        # ASCII only: an Arabic-Indic "3h" was 3 hours, and "3" with a long s (U+017F) a KeyError.
        for bad in ("\N{ARABIC-INDIC DIGIT THREE}h", "3\N{LATIN SMALL LETTER LONG S}", "48h\N{NO-BREAK SPACE}"):
            with self.assertRaisesRegex(tcd_common.ConfigError, "is not a duration", msg=bad):
                p(bad)

    def test_off_and_yes_no_words_take_ascii_blanks_only(self) -> None:
        # A no-break space or an ideographic space around the word is part of it, as bash and systemd
        # read a word: "\N{NO-BREAK SPACE}off" is no off word (and no duration), "yes\N{IDEOGRAPHIC SPACE}"
        # no yes. ASCII blanks around it are still dropped.
        self.assertEqual(tcd_common.parse_off_or_duration(" off\t"), 0)
        self.assertEqual(tcd_common.parse_off_or_duration("NONE\r"), 0)
        self.assertTrue(tcd_common.parse_bool("YES\r"))
        self.assertFalse(tcd_common.parse_bool(" no\t"))
        with self.assertRaisesRegex(tcd_common.ConfigError, "is not a duration"):
            tcd_common.parse_off_or_duration("\N{NO-BREAK SPACE}off")
        with self.assertRaisesRegex(tcd_common.ConfigError, "is not a duration"):
            tcd_common.parse_off_or_duration("off\N{IDEOGRAPHIC SPACE}")
        for word in ("yes\N{IDEOGRAPHIC SPACE}", "\N{NO-BREAK SPACE}no"):
            with self.subTest(word=word), self.assertRaisesRegex(tcd_common.ConfigError, "is not yes or no"):
                tcd_common.parse_bool(word)
        # A separator U+001F before off is part of the word for a size as for a duration: one file no
        # longer takes "\x1foff" as no cap for RUST_BUILD_MAX_TOTAL and refuses it one line below.
        with self.assertRaisesRegex(tcd_common.ConfigError, "is not a size"):
            tcd_common.parse_size("\x1foff")
        with self.assertRaisesRegex(tcd_common.ConfigError, "is not a duration"):
            tcd_common.parse_off_or_duration("\x1foff")

    def test_sizes(self) -> None:
        p = tcd_common.parse_size
        self.assertEqual(p("150G"), 150 << 30)
        self.assertEqual(p("150GiB"), 150 << 30)
        self.assertEqual(p("150 gb"), 150 << 30)
        self.assertEqual(p("1.5T"), int(1.5 * (1 << 40)))
        self.assertEqual(p("512M"), 512 << 20)
        self.assertEqual(p("4K"), 4096)
        self.assertEqual(p("off"), 0)
        self.assertEqual(p("0"), 0)
        # The unit is required: a bare number is a likely typo for G, and as
        # bytes it would delete everything older than MIN_KEEP.
        for bad in ("lots", "G", "-1G", "10X", "150", "4096", "150b", "1.5"):
            with self.assertRaises(tcd_common.ConfigError, msg=bad):
                p(bad)
        # ASCII only: an Arabic-Indic "150G" was 150 GiB, and "1" with the Kelvin sign 1 KiB (lower() folds it).
        for bad in (
            "\N{ARABIC-INDIC DIGIT ONE}\N{ARABIC-INDIC DIGIT FIVE}\N{ARABIC-INDIC DIGIT ZERO}G",
            "1\N{KELVIN SIGN}",
        ):
            with self.assertRaisesRegex(tcd_common.ConfigError, "is not a size", msg=bad):
                p(bad)

    def test_conf_parsing(self) -> None:
        known = {"MAX_IDLE", "MAX_TOTAL", "MIN_KEEP"}
        raw = tcd_common.parse_conf(
            "# comment\n\nMAX_IDLE = \"24h\"   # a day\nMAX_TOTAL='200G'\n  MIN_KEEP=1h\n", known
        )
        self.assertEqual(raw, {"MAX_IDLE": "24h", "MAX_TOTAL": "200G", "MIN_KEEP": "1h"})
        with self.assertRaises(tcd_common.ConfigError):
            tcd_common.parse_conf("MAX_IDEL=24h\n", known)  # a typo is not ignored
        with self.assertRaises(tcd_common.ConfigError):
            tcd_common.parse_conf("just words\n", known)
        # cst_core's one reader: `export` is an assignment; a value bash would expand is an error.
        self.assertEqual(tcd_common.parse_conf("export MIN_KEEP=1h\n", known), {"MIN_KEEP": "1h"})
        with self.assertRaisesRegex(tcd_common.ConfigError, r"^line 2: MAX_IDLE=\$IDLE: \$"):
            tcd_common.parse_conf("MIN_KEEP=1h\nMAX_IDLE=$IDLE\nMAX_IDEL=1\n", known)

    def test_policy_defaults_and_limits(self) -> None:
        s = tc_home_files.load_settings(self.home, TOOL)
        rb = tca_rust_build.RustBuild.SPEC
        self.assertEqual(s.source_of(rb), "defaults")
        self.assertTrue(s.enabled["rust:build"])
        self.assertEqual(
            s.rust,
            tcd_build.RustPolicy(
                max_idle=72 * H, max_total=150 << 30, min_keep=2 * H, orphans=True, incremental_idle=6 * H
            ),
        )
        self.write_conf("MAX_TOTAL=off\nMAX_IDLE=3d\n")
        s = tc_home_files.load_settings(self.home, TOOL)
        pol = s.rust
        self.assertEqual((pol.max_total, pol.max_idle), (0, 72 * H))
        self.assertEqual(s.source_of(rb), "~/.config/cst/toolchains.conf")
        for text in (
            "MIN_KEEP=5m\n",
            "MAX_IDLE=1h\nMIN_KEEP=2h\n",
            "MAX_TOTAL=lots\n",
            "MAX_TOTAL=150\n",
            "ENABLED=maybe\n",
            "ORPHANS=maybe\n",
            "INCREMENTAL_IDLE=1h\n",
            "INCREMENTAL_IDLE=6\n",
            # A no-break space is part of the word, as bash and systemd read it: no off, no yes.
            "INCREMENTAL_IDLE=\N{NO-BREAK SPACE}off\n",
            "ORPHANS=yes\N{NO-BREAK SPACE}\n",
            "MAX_IDLE\N{NO-BREAK SPACE}= 3d\n",
        ):
            self.write_conf(text)
            with self.assertRaises(tcd_common.ConfigError, msg=text):
                tc_home_files.load_settings(self.home, TOOL)
        # A key without the prefix (the old cargo-gc.conf) and a key of a
        # target that is not implemented are unknown keys.
        for text in ("MAX_IDLE=72h\n", "RUBY_BUILD_MAX_IDLE=48h\n"):
            self.write_conf_raw(text)
            with self.assertRaisesRegex(tcd_common.ConfigError, "unknown setting", msg=text):
                tc_home_files.load_settings(self.home, TOOL)

    def test_bad_settings_delete_nothing(self) -> None:
        self.folder("aa/0123456789abcd", 100)
        self.write_conf("MAX_IDLE=1h\nMIN_KEEP=2h\n")
        rc, out = self.run_main("prune", "apply")
        self.assertEqual(rc, 1)
        self.assertIn("shorter than RUST_BUILD_MIN_KEEP", out)
        self.assertTrue(self.present("aa/0123456789abcd"))
        # An off word with a no-break space stops the run too (the reader used to trim it: the rule off).
        self.write_conf("INCREMENTAL_IDLE=\N{NO-BREAK SPACE}off\n")
        rc, out = self.run_main("prune", "apply")
        self.assertEqual(rc, 1)
        self.assertIn(
            "line 1: RUST_BUILD_INCREMENTAL_IDLE=\N{NO-BREAK SPACE}off: a no-break space (U+00A0) at the start "
            "of the value",
            out,
        )
        self.assertTrue(self.present("aa/0123456789abcd"))


class RootTest(Base):
    def test_cst_template(self) -> None:
        self.assertEqual(tc_build_tree.resolve_root(self.home, "cst toolchains"), self.root)

    def test_other_template_is_refused(self) -> None:
        for text in (
            f'[build]\nbuild-dir = "{self.home}/.cache/cargo-build"\n',
            f'[build]\nbuild-dir = "{self.home}/elsewhere/{{workspace-path-hash}}"\n',
            '[build]\ntarget-dir = "/tmp/t"\n',
            "",
            "[build\n",
        ):
            self.write_cargo_config(text)
            with self.assertRaises(Refused, msg=text):
                tc_build_tree.resolve_root(self.home, "cst toolchains")

    def test_other_template_deletes_nothing(self) -> None:
        self.folder("aa/0123456789abcd", 100)
        self.write_cargo_config('[build]\nbuild-dir = "{workspace-root}/target-build"\n')
        rc, out = self.run_main("prune", "apply")
        self.assertEqual(rc, 1)
        self.assertIn("not the one CST writes", out)
        self.assertTrue(self.present("aa/0123456789abcd"))

    def test_no_config(self) -> None:
        os.unlink(os.path.join(self.home, ".cargo/config.toml"))
        with self.assertRaises(Refused):
            tc_build_tree.resolve_root(self.home, "cst toolchains")

    def test_missing_root_is_nothing_to_do(self) -> None:
        shutil.rmtree(self.root)
        self.assertIsNone(tc_build_tree.resolve_root(self.home, "cst toolchains"))
        rc, out = self.run_main("prune", "apply")
        self.assertEqual(rc, 0)
        self.assertIn("nothing to do", out)

    def test_symlinked_root_is_refused(self) -> None:
        real = os.path.join(self.tmp, "real-root")
        os.rename(self.root, real)
        os.symlink(real, self.root)
        with self.assertRaises(Refused):
            tc_build_tree.resolve_root(self.home, "cst toolchains")
        # A symlink higher up (~/.cache) is refused too.
        os.unlink(self.root)
        cache = os.path.join(self.home, ".cache")
        os.rename(cache, os.path.join(self.tmp, "real-cache"))
        os.symlink(os.path.join(self.tmp, "real-cache"), cache)
        os.makedirs(os.path.join(self.tmp, "real-cache/cargo-build"), exist_ok=True)
        with self.assertRaises(Refused):
            tc_build_tree.resolve_root(self.home, "cst toolchains")


class ScanTest(Base):
    def test_name_filter_and_symlinks(self) -> None:
        self.folder("aa/0123456789abcd", 100)
        self.folder("AA/0123456789abcd", 100)  # uppercase: not cargo's
        self.folder("aa/0123456789abc", 100)  # 13 digits
        self.folder("aaa/0123456789abcd", 100)
        self.folder("zz/0123456789abcd", 100)
        os.makedirs(os.path.join(self.root, "notes"))
        with open(os.path.join(self.root, "README"), "w") as f:
            f.write("mine")
        outside = os.path.join(self.tmp, "precious")
        os.makedirs(outside)
        with open(os.path.join(outside, "data"), "w") as f:
            f.write("keep me")
        self.age(outside, 500)
        os.symlink(outside, os.path.join(self.root, "bb"))  # top-level link
        os.makedirs(os.path.join(self.root, "cc"))
        os.symlink(outside, os.path.join(self.root, "cc/0123456789abcd"))  # leaf link
        folders, _trash, others = tc_build_tree.scan(self.root, NOW)
        self.assertEqual([f.key for f in folders], ["aa/0123456789abcd"])
        why = dict(others)
        self.assertIn("symlink", why["bb"])
        self.assertIn("symlink", why["cc/0123456789abcd"])
        self.assertIn("hash", why["AA"])
        self.assertIn("hash", why["aa/0123456789abc"])
        self.assertIn("hash", why["README"])
        rc, out = self.run_main("prune", "apply")
        self.assertEqual(rc, 0)
        self.assertFalse(self.present("aa/0123456789abcd"))
        for kept in ("AA/0123456789abcd", "aa/0123456789abc", "aaa/0123456789abcd", "zz/0123456789abcd", "notes"):
            self.assertTrue(self.present(kept), kept)
        self.assertTrue(os.path.islink(os.path.join(self.root, "bb")))
        self.assertTrue(os.path.islink(os.path.join(self.root, "cc/0123456789abcd")))
        self.assertTrue(os.path.exists(os.path.join(outside, "data")))
        self.assertIn("left alone: bb", out)

    def test_activity_is_newest_mtime_anywhere(self) -> None:
        path = self.folder("aa/0123456789abcd", 100)
        deep = os.path.join(path, "debug/incremental/foo-1/s-abc/query-cache.bin")
        os.makedirs(os.path.dirname(deep))
        with open(deep, "w") as f:
            f.write("x")
        os.utime(deep, (NOW - 3 * H, NOW - 3 * H))
        for d in ("debug/incremental/foo-1/s-abc", "debug/incremental/foo-1", "debug/incremental"):
            os.utime(os.path.join(path, d), (NOW - 100 * H, NOW - 100 * H))
        f = tc_build_tree.scan(self.root, NOW)[0][0]
        self.assertAlmostEqual(f.activity, NOW - 3 * H, delta=1)

    def test_future_mtimes_are_ignored(self) -> None:
        path = self.folder("aa/0123456789abcd", 100)
        lock = os.path.join(path, "debug/.cargo-build-lock")
        os.utime(lock, (NOW + 1000 * H, NOW + 1000 * H))
        f = tc_build_tree.scan(self.root, NOW)[0][0]
        self.assertAlmostEqual(f.activity, NOW - 100 * H, delta=1)
        self.assertEqual(f.future, 1)

    def test_size_does_not_follow_symlinks(self) -> None:
        path = self.folder("aa/0123456789abcd", 100, kib=64)
        big = os.path.join(self.tmp, "big")
        with open(big, "wb") as f:
            f.write(os.urandom(4 << 20))
        os.symlink(big, os.path.join(path, "debug/link-to-big"))
        f = tc_build_tree.scan(self.root, NOW)[0][0]
        self.assertLess(f.size, 1 << 20)
        self.assertGreaterEqual(f.size, 64 * 1024)

    def test_lock_files(self) -> None:
        path = self.folder("aa/0123456789abcd", 1)
        self.folder("aa/0123456789abcd", 1, profile="release")
        os.makedirs(os.path.join(path, "x86_64-unknown-linux-gnu/debug"))
        open(os.path.join(path, "x86_64-unknown-linux-gnu/debug/.cargo-build-lock"), "w").close()
        open(os.path.join(path, "release/.cargo-lock"), "w").close()
        rel = [os.path.relpath(p, path) for p in tc_build_tree.lock_files(path)]
        self.assertEqual(
            rel,
            [
                "debug/.cargo-build-lock",
                "release/.cargo-build-lock",
                "release/.cargo-lock",
                "x86_64-unknown-linux-gnu/debug/.cargo-build-lock",
            ],
        )


class DecideTest(Base):
    def f(self, key: str, age_h: float, gib_: float) -> tcd_build.Folder:
        x = tcd_build.Folder(self.root, *key.split("/"))
        x.size = int(gib_ * (1 << 30))
        x.activity = NOW - age_h * H
        return x

    def pol(self, idle: int = 48, total: float = 150, keep: int = 2) -> tcd_build.RustPolicy:
        return tcd_build.RustPolicy(max_idle=idle * H, max_total=int(total * (1 << 30)), min_keep=keep * H)

    def actions(self, plan: Sequence[tuple[tcd_build.Folder, str, str]]) -> dict[str, str]:
        return {f.key: a for f, a, _ in plan}

    def test_idle(self) -> None:
        plan = tcd_build.decide(
            [self.f("aa/00000000000001", 49, 1), self.f("aa/00000000000002", 47, 1)], self.pol(), NOW, {}
        )
        self.assertEqual(self.actions(plan), {"aa/00000000000001": "delete", "aa/00000000000002": "keep"})

    def test_cap_least_recent_first(self) -> None:
        fs = [
            self.f("aa/00000000000001", 10, 50),
            self.f("aa/00000000000002", 30, 50),
            self.f("aa/00000000000003", 20, 50),
            self.f("aa/00000000000004", 5, 50),
        ]
        plan = tcd_build.decide(fs, self.pol(total=120), NOW, {})
        # 200 GiB, cap 120: the two least recently active go (30h, then 20h).
        self.assertEqual(
            self.actions(plan),
            {
                "aa/00000000000002": "delete",
                "aa/00000000000003": "delete",
                "aa/00000000000001": "keep",
                "aa/00000000000004": "keep",
            },
        )
        self.assertEqual(next(f.key for f, _, _ in plan), "aa/00000000000002")

    def test_cap_never_touches_min_keep(self) -> None:
        fs = [self.f("aa/00000000000001", 1, 100), self.f("aa/00000000000002", 0.5, 100)]
        plan = tcd_build.decide(fs, self.pol(total=50), NOW, {})
        self.assertEqual(set(self.actions(plan).values()), {"keep"})
        self.assertTrue(all("MIN_KEEP" in why for _, _, why in plan))

    def test_cap_off(self) -> None:
        fs = [self.f("aa/00000000000001", 10, 500)]
        self.assertEqual(self.actions(tcd_build.decide(fs, self.pol(total=0), NOW, {})), {"aa/00000000000001": "keep"})

    def test_in_use_and_problem_are_kept(self) -> None:
        a, b = self.f("aa/00000000000001", 100, 1), self.f("aa/00000000000002", 100, 1)
        b.problem = "1 entry on another filesystem"
        plan = tcd_build.decide([a, b], self.pol(), NOW, {"aa/00000000000001": [(42, "cargo")]})
        self.assertEqual(set(self.actions(plan).values()), {"keep"})
        why = {f.key: w for f, _, w in plan}
        self.assertIn("cargo (pid 42)", why["aa/00000000000001"])
        self.assertIn("another filesystem", why["aa/00000000000002"])

    def test_cap_skips_busy_and_takes_next(self) -> None:
        fs = [self.f("aa/00000000000001", 30, 100), self.f("aa/00000000000002", 20, 100)]
        plan = tcd_build.decide(fs, self.pol(total=150), NOW, {"aa/00000000000001": [(1, "rustc")]})
        self.assertEqual(self.actions(plan), {"aa/00000000000001": "keep", "aa/00000000000002": "delete"})


class ApplyTest(Base):
    def test_plan_deletes_nothing(self) -> None:
        self.folder("aa/0123456789abcd", 100)
        rc, out = self.run_main("prune", "plan")
        self.assertEqual(rc, 0)
        self.assertIn("apply would delete 1 folder(s)", out)
        self.assertTrue(self.present("aa/0123456789abcd"))

    def test_idle_and_parent_cleanup(self) -> None:
        self.folder("aa/0123456789abcd", 100)
        self.folder("bb/0123456789abcd", 1)
        rc, out = self.run_main("prune", "apply")
        self.assertEqual(rc, 0, out)
        self.assertFalse(os.path.exists(os.path.join(self.root, "aa")))  # empty XX removed too
        self.assertTrue(self.present("bb/0123456789abcd"))
        self.assertEqual(sorted(os.listdir(self.root)), ["bb"])  # no trash left
        self.assertIn("deleted aa/0123456789abcd", out)
        rc, out = self.run_main("status", "--brief")
        self.assertIn("deleted 1 folder(s)", out)

    def test_cap_and_min_keep_end_to_end(self) -> None:
        for key, age in (
            ("a1/00000000000001", 30),
            ("a2/00000000000002", 20),
            ("a3/00000000000003", 10),
            ("a4/00000000000004", 1),
        ):
            self.folder(key, age, kib=256)
        sizes = {f.key: f.size for f in tc_build_tree.scan(self.root, NOW)[0]}
        # Room for two folders: the two least recently active must go.
        cap = sizes["a3/00000000000003"] + sizes["a4/00000000000004"] + 1024
        self.write_conf(f"MAX_TOTAL={cap // 1024}K\nMAX_IDLE=48h\n")
        rc, out = self.run_main("prune", "apply")
        self.assertEqual(rc, 0, out)
        self.assertEqual([k for k in sizes if self.present(k)], ["a3/00000000000003", "a4/00000000000004"])
        # A cap below even the newest folder: the one inside MIN_KEEP stays.
        self.write_conf("MAX_TOTAL=1K\n")
        rc, out = self.run_main("prune", "apply")
        self.assertEqual([k for k in sizes if self.present(k)], ["a4/00000000000004"])
        self.assertIn("still above MAX_TOTAL", out)

    def test_held_cargo_lock_is_skipped(self) -> None:
        path = self.folder("aa/0123456789abcd", 100)
        self.folder("bb/0123456789abcd", 90)
        lock = os.path.join(path, "debug/.cargo-build-lock")
        # Another process holds it, as cargo does during a build.
        holder = subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-c",
                (
                    "import fcntl, sys, time\n"
                    "f = open(sys.argv[1])\n"
                    "fcntl.flock(f, fcntl.LOCK_EX)\n"
                    "print('held', flush=True)\n"
                    "time.sleep(60)\n"
                ),
                lock,
            ],
            stdout=subprocess.PIPE,
            text=True,
            cwd=self.tmp,
        )
        assert holder.stdout is not None
        try:
            self.assertEqual(holder.stdout.readline().strip(), "held")
            rc, out = self.run_main("prune", "apply")
        finally:
            holder.kill()
            holder.wait()
            holder.stdout.close()
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.present("aa/0123456789abcd"))
        self.assertFalse(self.present("bb/0123456789abcd"))
        self.assertIn("skipped aa/0123456789abcd", out)
        # The open file shows in /proc too, or the lock is seen: either way kept.
        self.assertTrue("cargo lock held" in out or "in use" in out, out)
        # Released: the next run deletes it.
        rc, out = self.run_main("prune", "apply")
        self.assertFalse(self.present("aa/0123456789abcd"))

    def test_lock_held_in_this_process_without_proc(self) -> None:
        """The flock alone (no /proc hit) keeps a folder."""
        path = self.folder("aa/0123456789abcd", 100)
        tree = self.tree()
        fd = os.open(os.path.join(path, "debug/.cargo-build-lock"), os.O_RDONLY)
        try:
            # flock locks belong to the open file: a second open in this
            # process conflicts like another process would.
            fcntl.flock(fd, fcntl.LOCK_SH)
            with mock.patch.object(tree, "open_by", lambda root: ({}, 0)):
                result, detail = tree.delete(self.root, tc_build_tree.scan(self.root, NOW)[0][0], NOW, {}, None, None)
        finally:
            os.close(fd)
        self.assertEqual(result, "busy")
        self.assertIn("debug/.cargo-build-lock", detail)
        self.assertTrue(self.present("aa/0123456789abcd"))

    def test_cwd_in_folder_is_in_use(self) -> None:
        path = self.folder("aa/0123456789abcd", 100)
        p = subprocess.Popen(["sleep", "60"], cwd=os.path.join(path, "debug"))
        try:
            users, _ = tc_processes.proc_users(self.root)
            self.assertIn("aa/0123456789abcd", users)
            self.assertEqual(users["aa/0123456789abcd"][0][1], "sleep")
            _rc, out = self.run_main("prune", "apply")
        finally:
            p.kill()
            p.wait()
        self.assertTrue(self.present("aa/0123456789abcd"))
        self.assertIn("in use", out)

    def test_leftover_trash_is_deleted(self) -> None:
        trash = os.path.join(self.root, tcd_build.TRASH_PREFIX + "aa0123456789abcd-1")
        other = os.path.join(self.root, tcd_build.TRASH_PREFIX + "mine")  # not our name format
        os.makedirs(os.path.join(trash, "debug"))
        os.makedirs(other)
        rc, out = self.run_main("prune", "apply")
        self.assertEqual(rc, 0, out)
        self.assertFalse(os.path.exists(trash))
        self.assertTrue(os.path.isdir(other))

    def test_prefixes(self) -> None:
        self.assertEqual(
            tcd_build.prefixes("/var/home/u/.cache/cargo-build"),
            ("/home/u/.cache/cargo-build", "/var/home/u/.cache/cargo-build"),
        )
        self.assertEqual(tcd_build.prefixes("/srv/x"), ("/srv/x",))


class TimerTest(Base):
    def unit(self, name: str) -> str:
        return os.path.join(self.home, ".config/systemd/user", name)

    def test_enable_disable(self) -> None:
        rc, out = self.run_main("auto", "on")
        self.assertEqual(rc, 0, out)
        prog = os.path.join(self.home, ".local/lib/cst/cst-toolchains")
        # The copy is the zipapp `install` builds from this checkout.
        with open(prog, "rb") as f:
            self.assertEqual(f.read(), build_python_zipapp(REPO, "toolchains/cst-toolchains"))
        self.assertTrue(os.access(prog, os.X_OK))
        for u in (tcd_common.SERVICE, tcd_common.TIMER):
            with open(self.unit(u)) as f:
                self.assertTrue(f.read().startswith(tcd_common.MARKER))
        with open(self.unit(tcd_common.SERVICE)) as f:
            self.assertIn("ExecStart=/usr/bin/python3 -I %h/.local/lib/cst/cst-toolchains prune apply", f.read())
        self.assertIn(("daemon-reload",), self.calls)
        self.assertIn(("enable", "--now", tcd_common.TIMER), self.calls)
        # Again: nothing rewritten, no reload.
        self.calls.clear()
        rc, out = self.run_main("auto", "on")
        self.assertNotIn(("daemon-reload",), self.calls)
        self.assertIn("unchanged", out)
        rc, out = self.run_main("auto", "off")
        self.assertEqual(rc, 0, out)
        self.assertIn(("disable", "--now", tcd_common.TIMER), self.calls)
        for p in (prog, self.unit(tcd_common.SERVICE), self.unit(tcd_common.TIMER)):
            self.assertFalse(os.path.exists(p), p)

    def test_enable_refuses_foreign_files(self) -> None:
        os.makedirs(os.path.dirname(self.unit(tcd_common.TIMER)))
        with open(self.unit(tcd_common.TIMER), "w") as f:
            f.write("[Timer]\nOnCalendar=daily\n")
        rc, out = self.run_main("auto", "on")
        self.assertEqual(rc, 1)
        self.assertIn("not written by CST", out)
        self.assertEqual(self.calls, [("show", "-p", "UnitPath", "--value")])
        rc, out = self.run_main("auto", "off")
        with open(self.unit(tcd_common.TIMER)) as f:
            self.assertIn("daily", f.read())  # left alone

    def test_enable_refuses_other_template(self) -> None:
        self.write_cargo_config('[build]\nbuild-dir = "/tmp/elsewhere"\n')
        self.write_conf_raw("PYTHON_UV_ENABLED=no\nGO_BUILD_ENABLED=no\n")  # rust:build alone: nothing left to run
        rc, _out = self.run_main("auto", "on")
        self.assertEqual(rc, 1)
        self.assertFalse(os.path.exists(self.unit(tcd_common.TIMER)))
        self.assertEqual(self.calls, [("show", "-p", "UnitPath", "--value")])


class _ScandirIter(Protocol):
    def __enter__(self) -> Iterator[os.DirEntry[str]]: ...
    def __exit__(self, *args: object) -> None: ...
    def __iter__(self) -> Iterator[os.DirEntry[str]]: ...


class ScanRobustTest(Base):
    def test_unreadable_top_folder_is_reported(self) -> None:
        self.folder("aa/0123456789abcd", 100)
        self.folder("bb/0123456789abcd", 100)
        bb = os.path.join(self.root, "bb")
        os.chmod(bb, 0)
        try:
            if os.access(bb, os.R_OK):
                self.skipTest("running with permission to read anything (root?)")
            folders, _, others = tc_build_tree.scan(self.root, NOW)
        finally:
            os.chmod(bb, 0o755)
        self.assertEqual([f.key for f in folders], ["aa/0123456789abcd"])
        self.assertIn("cannot read", dict(others)["bb"])

    def test_top_folder_removed_meanwhile(self) -> None:
        """A concurrent apply removes an emptied XX/ after scan listed the root."""
        self.folder("aa/0123456789abcd", 100)
        self.folder("bb/0123456789abcd", 100)
        real = os.scandir
        gone = os.path.join(self.root, "bb")

        def scandir(path: str = ".") -> _ScandirIter:
            if path == gone:
                raise FileNotFoundError(2, "No such file or directory", path)
            return real(path)

        with mock.patch.object(os, "scandir", scandir):
            folders, _, others = tc_build_tree.scan(self.root, NOW)
        self.assertEqual([f.key for f in folders], ["aa/0123456789abcd"])
        self.assertEqual(others, [])
        with mock.patch.object(os, "scandir", scandir):
            rc, out = self.run_main("prune", "plan")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("Traceback", out)


class CargoTieTest(Base):
    """cargo test holds no lock while the test programs run: a running cargo
    keeps the folder it builds in (found out with cargo metadata)."""

    def fake_cargo(self, body: str) -> str:
        """An executable named cargo in its own folder."""
        d = os.path.join(self.tmp, "bin")
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, "cargo")
        with open(path, "w") as f:
            f.write("#!/bin/sh\n" + body)
        os.chmod(path, 0o755)
        return path

    def proc(
        self,
        exe: str,
        cwd: str | None = None,
        args: list[str] | None = None,
        env: dict[str, str] | None = None,
        pid: str = "4242",
        comm: str = "cargo",
    ) -> tcd_build.CargoProc:
        cwd = cwd or self.tmp
        return tcd_build.CargoProc(pid, comm, cwd, exe, tuple(args or ["cargo", "test"]), env or {})

    def answering(self, build_dir: str) -> str:
        return self.fake_cargo(f"""test "$RUSTUP_AUTO_INSTALL" = 0 || exit 3
echo '{{"packages": [], "build_directory": "{build_dir}"}}'
""")

    def test_folder_of_running_cargo_test_is_kept(self) -> None:
        self.folder("aa/0123456789abcd", 100)
        self.folder("bb/0123456789abcd", 100)
        self.cargo_running = [self.proc(self.answering(os.path.join(self.root, "aa/0123456789abcd")))]
        rc, out = self.run_main("prune", "plan")
        self.assertIn("cargo (pid 4242)", out)
        self.assertIn("apply would delete 1 folder(s)", out)
        rc, out = self.run_main("prune", "apply")
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.present("aa/0123456789abcd"))
        self.assertFalse(self.present("bb/0123456789abcd"))
        self.assertIn("skipped aa/0123456789abcd: in use: cargo (pid 4242)", out)

    def test_cargo_starting_during_the_run_is_seen(self) -> None:
        """The check before each deletion asks again (not only at the start)."""
        self.folder("aa/0123456789abcd", 100)
        f = tc_build_tree.scan(self.root, NOW)[0][0]
        self.cargo_running = [self.proc(self.answering(f.path))]
        result, detail = self.tree().delete(self.root, f, NOW, {}, None, None)
        self.assertEqual(result, "busy")
        self.assertIn("cargo runs on it", detail)
        self.assertTrue(self.present("aa/0123456789abcd"))

    def test_other_build_dir_does_not_count(self) -> None:
        self.folder("aa/0123456789abcd", 100)
        self.cargo_running = [self.proc(self.answering(os.path.join(self.tmp, "elsewhere/aa/0123456789abcd")))]
        rc, out = self.run_main("prune", "apply")
        self.assertEqual(rc, 0, out)
        self.assertFalse(self.present("aa/0123456789abcd"))

    def test_unknown_build_folder_stops_deleting(self) -> None:
        self.folder("aa/0123456789abcd", 100)
        self.folder("bb/0123456789abcd", 90)
        bad = self.fake_cargo("echo 'error: could not find `Cargo.toml`' >&2\nexit 101\n")
        self.cargo_running = [self.proc(bad)]
        rc, out = self.run_main("prune", "plan")
        self.assertIn("its build folder is unknown", out)
        self.assertIn("Cargo.toml", out)
        rc, out = self.run_main("prune", "apply")
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.present("aa/0123456789abcd"))
        self.assertTrue(self.present("bb/0123456789abcd"))
        self.assertEqual(out.count("stopped before"), 1)
        # Its working folder gone: unknown too.
        self.cargo_running = [self.proc(self.answering("/x"), cwd="/nonexistent/ws (deleted)")]
        rc, out = self.run_main("prune", "apply")
        self.assertIn("not reachable", out)
        self.assertTrue(self.present("bb/0123456789abcd"))
        # It ended: the next run deletes.
        self.cargo_running = []
        rc, out = self.run_main("prune", "apply")
        self.assertFalse(self.present("aa/0123456789abcd"))

    def fake_proc(self, name: str, environ: bytes | None, cmdline: bytes = b"cargo\0test\0") -> str:
        """A /proc (self.tmp/NAME) of one cargo process (pid 4242) working in self.tmp; ENVIRON
        None: its environ cannot be opened. Returns the fake /proc folder."""
        proc = os.path.join(self.tmp, name)
        base = os.path.join(proc, "4242")
        os.makedirs(base)
        # The cargo of the process builds where its CARGO_BUILD_BUILD_DIR says; without it, elsewhere.
        exe = self.fake_cargo(
            'test "$RUSTUP_AUTO_INSTALL" = 0 || exit 3\n'
            'if [ -n "$CARGO_BUILD_BUILD_DIR" ]; then d="$CARGO_BUILD_BUILD_DIR/aa/0123456789abcd"; '
            f'else d="{self.tmp}/elsewhere/aa/0123456789abcd"; fi\n'
            'echo "{\\"packages\\": [], \\"build_directory\\": \\"$d\\"}"\n'
        )
        for entry, data in (("comm", b"cargo\n"), ("cmdline", cmdline), ("environ", environ)):
            if data is not None:
                with open(os.path.join(base, entry), "wb") as f:
                    f.write(data)
        os.symlink(self.tmp, os.path.join(base, "cwd"))
        os.symlink(exe, os.path.join(base, "exe"))
        return proc

    def test_cargo_whose_environment_reads_empty_keeps_its_folder(self) -> None:
        """A cargo whose /proc environ comes back empty (it is starting or ending) or cannot be
        read: asked with this program's environment instead of its own, cargo would name another
        folder (here: no CARGO_BUILD_BUILD_DIR, so elsewhere). Its folder is unknown: nothing is
        deleted while it runs."""
        own = f"CARGO_BUILD_BUILD_DIR={self.root}\0HOME={self.home}\0".encode()
        for i, (case, environ, cmdline) in enumerate(
            (
                ("read", own, b"cargo\0test\0"),
                ("empty", b"", b"cargo\0test\0"),
                ("unreadable", None, b"cargo\0test\0"),
                ("no command line", own, b""),
            )
        ):
            with self.subTest(case=case):
                if not self.present("aa/0123456789abcd"):
                    self.folder("aa/0123456789abcd", 100)
                proc = self.fake_proc(f"proc-{i}", environ, cmdline)
                with mock.patch.object(tc_processes, "PROC", proc):
                    self.cargo_running = tc_processes.cargo_procs()
                    rc, plan = self.run_main("prune", "plan")
                    rc, out = self.run_main("prune", "apply")
                self.assertEqual(rc, 0, out)
                if case != "read":  # plan says why nothing is deleted
                    self.assertIn("cargo (pid 4242)", plan)
                    self.assertIn("its build folder is unknown", plan)
                    self.assertIn("came back empty or could not be read", plan)
                self.assertTrue(self.present("aa/0123456789abcd"), out)
                if case == "read":
                    self.assertIn("in use: cargo (pid 4242)", out)
                else:
                    self.assertIn("cargo (pid 4242)", out)
                    self.assertIn("its build folder is unknown", out)
                    self.assertIn("could not be read", out)

    def test_users_are_checked_while_the_lock_is_held(self) -> None:
        path = self.folder("aa/0123456789abcd", 100)
        lock = os.path.join(path, "debug/.cargo-build-lock")
        seen: list[str] = []

        def check(
            root: str, cache: tcd_build.CargoCache
        ) -> tuple[dict[str, list[tuple[str, str]]], list[tuple[str, str, str | None, str]]]:
            fd = os.open(lock, os.O_RDONLY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                seen.append("free")
            except BlockingIOError:
                seen.append("held")
            finally:
                os.close(fd)
            return {}, []

        tree = self.tree()
        with mock.patch.object(tree, "cargo_runs", check):
            result, _ = tree.delete(self.root, tc_build_tree.scan(self.root, NOW)[0][0], NOW, {}, None, None)
        self.assertEqual(result, "deleted")
        self.assertEqual(seen, ["held"])

    def test_query_uses_the_process_settings(self) -> None:
        exe = self.fake_cargo("exit 0\n")
        ws = os.path.join(self.tmp, "ws")
        os.makedirs(ws)
        p = self.proc(
            exe,
            cwd=ws,
            args=["cargo", "+nightly", "test", "--manifest-path", "sub/Cargo.toml", "--", "--manifest-path=no"],
            env={"CARGO_BUILD_BUILD_DIR": "/b/{workspace-path-hash}"},
        )
        query = tc_cargo.cargo_query(p, self.home)
        assert not isinstance(query, str)
        cmd, env, cwd = list(query.cmd), query.env, query.cwd
        self.assertEqual(cmd[:3], [exe, "+nightly", "metadata"])
        self.assertIn("--offline", cmd)
        self.assertEqual(cmd[-2:], ["--manifest-path", os.path.join(ws, "sub/Cargo.toml")])
        self.assertEqual(cwd, ws)
        self.assertEqual(env["CARGO_BUILD_BUILD_DIR"], "/b/{workspace-path-hash}")
        self.assertEqual(env["RUSTUP_AUTO_INSTALL"], "0")
        self.assertEqual(
            tcd_build.manifest_arg(["cargo", "test", "--manifest-path=a/Cargo.toml"], "/w"), "/w/a/Cargo.toml"
        )
        # cargo-nextest is not a cargo: the user's cargo is asked.
        cargo_home_bin = os.path.join(self.home, ".cargo/bin")
        os.makedirs(cargo_home_bin)
        shutil.copy(exe, cargo_home_bin)
        p2 = self.proc("/usr/bin/cargo-nextest", cwd=ws, comm="cargo-nextest")
        query2 = tc_cargo.cargo_query(p2, self.home)
        assert not isinstance(query2, str)
        cmd2 = query2.cmd
        self.assertEqual(cmd2[0], os.path.join(cargo_home_bin, "cargo"))

    def test_cache_asks_once_per_project(self) -> None:
        log = os.path.join(self.tmp, "asked")
        exe = self.fake_cargo(f'echo x >> {log}\necho \'{{"build_directory": "{self.root}/aa/0123456789abcd"}}\'\n')
        self.cargo_running = [self.proc(exe, pid="1"), self.proc(exe, pid="2")]
        cache: tcd_build.CargoCache = {}
        found: dict[str, list[tuple[str, str]]] = {}
        unknown: list[tuple[str, str, str | None, str]] = []
        for _ in range(3):
            found, unknown = self.tree().cargo_runs(self.root, cache)
        self.assertEqual(unknown, [])
        self.assertEqual(found, {"aa/0123456789abcd": [("1", "cargo"), ("2", "cargo")]})
        with open(log) as f:
            self.assertEqual(len(f.readlines()), 1)

    def test_cargo_procs_reads_a_real_process(self) -> None:
        ws = os.path.join(self.tmp, "ws")
        os.makedirs(ws)
        # A script named cargo: its process is named cargo too. It writes a file once it runs, and
        # the test reads /proc only then: while the kernel is still in exec, environ can read empty.
        ready = os.path.join(self.tmp, "ready")
        exe = self.fake_cargo(f": > {shlex.quote(ready)}\nsleep 60\n")
        env = dict(os.environ, CARGO_BUILD_BUILD_DIR="/b/{workspace-path-hash}")
        p = subprocess.Popen([exe, "test", "--manifest-path=sub/Cargo.toml"], cwd=ws, env=env)
        try:
            deadline = time.monotonic() + 30
            while not os.path.exists(ready) and p.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            procs = [x for x in self.real_cargo_procs() if x.pid == str(p.pid)]
        finally:
            p.kill()
            p.wait()
        self.assertEqual(len(procs), 1)
        x = procs[0]
        self.assertEqual((x.comm, x.cwd), ("cargo", ws))
        self.assertEqual(x.env.get("CARGO_BUILD_BUILD_DIR"), "/b/{workspace-path-hash}")
        assert x.cwd is not None
        self.assertEqual(tcd_build.manifest_arg(x.args, x.cwd), os.path.join(ws, "sub/Cargo.toml"))

    @unittest.skipUnless(shutil.which("cargo"), "cargo not installed")
    def test_real_cargo_metadata(self) -> None:
        """The real cargo names the folder of a project (reads only)."""
        ws = os.path.join(self.tmp, "ws")
        os.makedirs(os.path.join(ws, "src"))
        with open(os.path.join(ws, "Cargo.toml"), "w") as f:
            f.write('[package]\nname = "ws"\nversion = "0.1.0"\nedition = "2021"\n')
        open(os.path.join(ws, "src/lib.rs"), "w").close()
        cargo_bin = shutil.which("cargo")
        assert cargo_bin is not None
        p = self.proc(cargo_bin, cwd=ws, env={"CARGO_BUILD_BUILD_DIR": self.root + "/{workspace-path-hash}"})
        q = tc_cargo.cargo_query(p, self.home)
        assert not isinstance(q, str)
        bd, why = tc_cargo.ask_cargo(q.cmd, q.env, q.cwd)
        if why is not None and ("toolchain" in why or "rustup" in why):
            self.skipTest(why)
        self.assertIsNone(why)
        assert bd is not None
        rel = os.path.relpath(bd, self.root)
        self.assertRegex(rel, r"\A[0-9a-f]{2}/[0-9a-f]{14}\Z")
        self.assertFalse(os.path.exists(bd))  # metadata created nothing
        self.assertEqual(sorted(os.listdir(ws)), ["Cargo.toml", "src"])

    def test_rebuild_meanwhile_is_noted(self) -> None:
        """A cargo that waited for the lock rebuilds into a new folder at the
        same path: deleted, with a note (not a failure)."""
        self.folder("aa/0123456789abcd", 100)
        f = tc_build_tree.scan(self.root, NOW)[0][0]
        real = tc_build_tree.remove_tree

        def remove_and_rebuild(path: str, timeout: float | None = None) -> tuple[bool, str]:
            os.makedirs(os.path.join(f.path, "debug"))
            return real(path, timeout)

        tree = self.tree()
        with mock.patch.object(tree, "remove", remove_and_rebuild):
            result, detail = tree.delete(self.root, f, NOW, {}, None, None)
        self.assertEqual(result, "deleted")
        self.assertIn("meanwhile", detail)


class TurnedOffTest(Base):
    def unit(self, name: str) -> str:
        return os.path.join(self.home, ".config/systemd/user", name)

    def test_disable_is_remembered_by_setup(self) -> None:
        off = os.path.join(self.home, ".config/cst/toolchains-auto.off")
        rc, out = self.run_main("auto", "on")
        self.assertEqual(rc, 0, out)
        rc, out = self.run_main("auto", "off")
        self.assertEqual(rc, 0, out)
        self.assertTrue(os.path.isfile(off))
        # What snapshots setup runs: stays off, says so, no systemctl.
        self.calls.clear()
        rc, out = self.run_main("auto", "on", "--unless-off")
        self.assertEqual(rc, 0, out)
        self.assertIn("left off", out)
        self.assertEqual(self.calls, [("show", "-p", "UnitPath", "--value")])
        self.assertFalse(os.path.exists(self.unit(tcd_common.TIMER)))
        rc, out = self.run_main("status", "--brief")
        self.assertIn("turned off by you", out)
        # Disabling again is fine.
        rc, out = self.run_main("auto", "off")
        self.assertEqual(rc, 0, out)
        # A manual enable turns it on and forgets the choice.
        rc, out = self.run_main("auto", "on")
        self.assertEqual(rc, 0, out)
        self.assertFalse(os.path.exists(off))
        self.assertTrue(os.path.exists(self.unit(tcd_common.TIMER)))
        self.calls.clear()
        rc, out = self.run_main("auto", "on", "--unless-off")
        self.assertEqual(rc, 0, out)
        self.assertIn(("enable", "--now", tcd_common.TIMER), self.calls)

    def test_unless_off_without_marker_enables(self) -> None:
        rc, out = self.run_main("auto", "on", "--unless-off")
        self.assertEqual(rc, 0, out)
        self.assertTrue(os.path.exists(self.unit(tcd_common.TIMER)))

    def test_flag_only_for_auto_on(self) -> None:
        rc, _out = self.run_main("prune", "apply", "--unless-off")
        self.assertEqual(rc, 2)


class _RaisingEntry:
    """A directory entry whose stat and is_dir raise ERROR (os.DirEntry cannot be built)."""

    def __init__(self, folder: str, name: str, error: OSError) -> None:
        self.name = name
        self.path = os.path.join(folder, name)
        self.error = error

    def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
        raise self.error

    def is_dir(self, *, follow_symlinks: bool = True) -> bool:
        raise self.error


class _Listing:
    """What a patched os.scandir hands out: the entries, in a with block or not."""

    def __init__(self, entries: Sequence[object]) -> None:
        self.entries = list(entries)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def __iter__(self) -> Iterator[object]:
        return iter(self.entries)


def patched_scandir(
    fail: Mapping[str, OSError] | None = None, extra: Mapping[str, Sequence[object]] | None = None
) -> contextlib.AbstractContextManager[object]:
    """os.scandir that raises FAIL[path] for those paths and lists EXTRA[path] after the real entries."""
    real = os.scandir
    failing = dict[str, OSError]() if fail is None else fail
    added = dict[str, Sequence[object]]() if extra is None else extra

    def scandir(path: str = ".") -> _Listing:
        if path in failing:
            raise failing[path]
        with real(path) as it:
            entries: list[object] = list(it)
        return _Listing([*entries, *added.get(path, ())])

    return mock.patch.object(os, "scandir", scandir)


def denied(path: str) -> PermissionError:
    return PermissionError(13, "Permission denied", path)


def vanished(path: str) -> FileNotFoundError:
    return FileNotFoundError(2, "No such file or directory", path)


class MeasureEdgeTest(Base):
    """measure and scan on the paths a race or an odd entry takes: each is skipped or reported."""

    def dev(self) -> int:
        return os.lstat(self.root).st_dev

    def test_a_folder_gone_before_measure_is_reported(self) -> None:
        f = tc_build_tree.measure(tcd_build.Folder(self.root, "zz", "00000000000000"), self.dev(), NOW)
        self.assertEqual(f.problem, "cannot read: No such file or directory")
        self.assertEqual((f.size, f.entries), (0, 0))

    def test_the_folders_own_future_mtime_is_not_its_activity(self) -> None:
        path = self.folder("aa/0123456789abcd", 100)
        os.utime(path, (NOW + 10 * H, NOW + 10 * H))
        f = tc_build_tree.measure(tcd_build.Folder(self.root, "aa", "0123456789abcd"), self.dev(), NOW)
        self.assertEqual(f.activity, NOW - 100 * H)
        self.assertEqual(f.future, 0)

    def test_a_sub_folder_gone_is_skipped_and_an_unreadable_one_reported(self) -> None:
        path = self.folder("aa/0123456789abcd", 100)
        deps = os.path.join(path, "debug", "deps")
        fp = os.path.join(path, "debug", ".fingerprint")
        with patched_scandir(fail={deps: vanished(deps)}):
            f = tc_build_tree.measure(tcd_build.Folder(self.root, "aa", "0123456789abcd"), self.dev(), NOW)
        self.assertEqual(f.problem, "")
        with patched_scandir(fail={fp: denied(fp)}):
            f = tc_build_tree.measure(tcd_build.Folder(self.root, "aa", "0123456789abcd"), self.dev(), NOW)
        self.assertEqual(f.problem, f"cannot read {fp}: Permission denied")

    def test_an_entry_whose_stat_fails_is_skipped_or_reported(self) -> None:
        path = self.folder("aa/0123456789abcd", 100)
        whole = tc_build_tree.measure(tcd_build.Folder(self.root, "aa", "0123456789abcd"), self.dev(), NOW)
        gone = _RaisingEntry(path, "gone", vanished(os.path.join(path, "gone")))
        with patched_scandir(extra={path: [gone]}):
            f = tc_build_tree.measure(tcd_build.Folder(self.root, "aa", "0123456789abcd"), self.dev(), NOW)
        self.assertEqual((f.problem, f.entries, f.size), ("", whole.entries, whole.size))
        locked = _RaisingEntry(path, "locked", denied(os.path.join(path, "locked")))
        with patched_scandir(extra={path: [locked]}):
            f = tc_build_tree.measure(tcd_build.Folder(self.root, "aa", "0123456789abcd"), self.dev(), NOW)
        self.assertEqual(f.problem, f"cannot read {locked.path}: Permission denied")
        self.assertEqual(f.entries, whole.entries)

    def test_entries_on_another_filesystem_are_counted_and_reported(self) -> None:
        self.folder("aa/0123456789abcd", 100)
        f = tc_build_tree.measure(tcd_build.Folder(self.root, "aa", "0123456789abcd"), self.dev() + 1, NOW)
        self.assertEqual(f.foreign, 2)  # CACHEDIR.TAG and debug/, which is not entered
        self.assertEqual(f.problem, f"{f.foreign} entr(y/ies) on another filesystem")

    def test_a_hardlinked_file_is_counted_once(self) -> None:
        path = self.folder("aa/0123456789abcd", 100, kib=64)
        before = tc_build_tree.measure(tcd_build.Folder(self.root, "aa", "0123456789abcd"), self.dev(), NOW)
        rlib = os.path.join(path, "debug", "deps", "libfoo-0123.rlib")
        os.link(rlib, os.path.join(path, "debug", "deps", "libfoo-copy.rlib"))
        self.age(path, 100)
        after = tc_build_tree.measure(tcd_build.Folder(self.root, "aa", "0123456789abcd"), self.dev(), NOW)
        self.assertEqual(after.entries, before.entries + 1)
        self.assertLess(after.size - before.size, 64 * 1024)

    def test_scan_of_a_root_gone_meanwhile_is_empty(self) -> None:
        self.folder("aa/0123456789abcd", 100)
        with patched_scandir(fail={self.root: vanished(self.root)}):
            self.assertEqual(tc_build_tree.scan(self.root, NOW), ([], [], []))

    def test_scan_leaves_out_a_top_or_a_leaf_whose_stat_fails(self) -> None:
        self.folder("aa/0123456789abcd", 100)
        aa = os.path.join(self.root, "aa")
        top = _RaisingEntry(self.root, "bb", denied(os.path.join(self.root, "bb")))
        leaf = _RaisingEntry(aa, "00000000000000", vanished(os.path.join(aa, "00000000000000")))
        with patched_scandir(extra={self.root: [top], aa: [leaf]}):
            folders, trash, others = tc_build_tree.scan(self.root, NOW)
        self.assertEqual([f.key for f in folders], ["aa/0123456789abcd"])
        self.assertEqual((trash, others), ([], []))

    def test_a_trash_name_that_is_a_file_is_left_alone(self) -> None:
        name = tcd_build.TRASH_PREFIX + "0123456789abcdef-1"
        with open(os.path.join(self.root, name), "w") as f:
            f.write("x")
        folders, trash, others = tc_build_tree.scan(self.root, NOW)
        self.assertEqual((folders, trash), ([], []))
        self.assertEqual(others, [(name, "not a folder on this filesystem")])


class WalkDirsEdgeTest(Base):
    def test_a_deadline_already_past_is_incomplete(self) -> None:
        with self.assertRaisesRegex(tcd_build.Incomplete, "the search of workspaces took longer than"):
            list(tc_cargo.walk_dirs(self.home, 3, time.monotonic() - 1))

    def test_an_unreadable_folder_is_skipped(self) -> None:
        for rel in ("a/x", "b/y"):
            os.makedirs(os.path.join(self.tmp, "w", rel))
        top = os.path.join(self.tmp, "w")
        a = os.path.join(top, "a")
        with patched_scandir(fail={a: denied(a)}):
            got = [os.path.relpath(d, top) for d, _ in tc_cargo.walk_dirs(top, 3, time.monotonic() + 60)]
        self.assertEqual(got, [".", "b", "b/y"])

    def test_depth_and_stop_end_the_descent_but_the_folder_is_still_yielded(self) -> None:
        top = os.path.join(self.tmp, "w")
        os.makedirs(os.path.join(top, "a", "x"))
        self.assertEqual([d for d, _ in tc_cargo.walk_dirs(top, 0, time.monotonic() + 60)], [top])
        got = [d for d, _ in tc_cargo.walk_dirs(top, 3, time.monotonic() + 60, stop=lambda d, _n: d != top)]
        self.assertEqual(got, [top, os.path.join(top, "a")])

    def test_an_entry_whose_type_cannot_be_read_is_not_entered(self) -> None:
        top = os.path.join(self.tmp, "w")
        os.makedirs(os.path.join(top, "a"))
        odd = _RaisingEntry(top, "odd", denied(os.path.join(top, "odd")))
        with patched_scandir(extra={top: [odd]}):
            got = [(d, sorted(n)) for d, n in tc_cargo.walk_dirs(top, 3, time.monotonic() + 60)]
        self.assertEqual(got, [(top, ["a", "odd"]), (os.path.join(top, "a"), [])])


class CargoAnswersTest(Base):
    """What cargo_users and claimed_folders make of cargo's answers."""

    def test_the_same_process_twice_is_listed_once(self) -> None:
        bd = os.path.join(self.root, "aa", "0123456789abcd")
        q = tcd_build.CargoQuery(((), self.tmp, ()), ("cargo", "metadata"), {}, self.tmp)
        procs = [tcd_build.CargoProc("4242", "cargo", self.tmp), tcd_build.CargoProc("4242", "cargo", self.tmp)]
        with (
            mock.patch.object(tc_cargo, "cargo_query", return_value=q),
            mock.patch.object(tc_cargo, "ask_cargo", return_value=(bd, None)) as ask,
        ):
            found, unknown = tc_cargo.cargo_users(self.root, self.home, {}, procs)
        self.assertEqual(found, {"aa/0123456789abcd": [("4242", "cargo")]})
        self.assertEqual(unknown, [])
        self.assertEqual(ask.call_count, 1)  # the second answer came from the cache

    def test_no_cargo_program_makes_the_search_incomplete(self) -> None:
        with (
            mock.patch.object(tc_cargo, "find_worktrees", return_value=[self.tmp]),
            mock.patch.object(tc_cargo, "user_cargo", return_value=""),
        ):
            ws = tc_cargo.claimed_folders(self.root, self.home, self.limits)
        self.assertEqual(ws.incomplete, "no cargo program found to ask")
        self.assertEqual(ws.claimed, {})

    def test_claims_of_scripted_metadata(self) -> None:
        wt = os.path.join(self.tmp, "wt")
        top, a, b = (os.path.join(wt, *p, "Cargo.toml") for p in ((), ("a",), ("b",)))
        bd = os.path.join(self.root, "aa", "0123456789abcd", "x")
        answers: dict[str, tc_cargo.CargoMetadata] = {
            # A package without a manifest_path covers nothing more: a/ is asked too.
            top: {"packages": [{"name": "x"}, 5], "workspace_root": wt, "build_directory": bd},
            # The same workspace again: shown once.
            a: {"packages": [], "workspace_root": wt, "build_directory": bd},
            # A build folder outside the root claims nothing.
            b: {"build_directory": "/elsewhere/aa/0123456789abcd"},
        }
        asked: list[str] = []

        def metadata(
            cargo: str, m: str, env: Mapping[str, str], deadline: float, cmd_timeout: float
        ) -> tuple[tc_cargo.CargoMetadata | None, str | None]:
            asked.append(m)
            return answers[m], None

        with (
            mock.patch.object(tc_cargo, "find_worktrees", return_value=[wt]),
            mock.patch.object(tc_cargo, "find_manifests", return_value=([b, a, top], [], [])),
            mock.patch.object(tc_cargo, "user_cargo", return_value="/nonexistent/cargo"),
            mock.patch.object(tc_cargo, "workspace_metadata", metadata),
        ):
            ws = tc_cargo.claimed_folders(self.root, self.home, self.limits)
        self.assertEqual(ws.incomplete, "")
        self.assertEqual(asked, [top, a, b])
        self.assertEqual((ws.asked, ws.manifests, ws.failures), (3, 3, []))
        self.assertEqual(ws.claimed, {"aa/0123456789abcd": [wt]})

    def test_output_that_is_not_cargo_metadata(self) -> None:
        for stdout in ("not json", "[1]"):
            with (
                self.subTest(stdout=stdout),
                mock.patch.object(tc_cargo.RUNNER, "run", return_value=CommandResult(0, stdout, "")),
            ):
                self.assertEqual(
                    tc_cargo.ask_cargo(["cargo"], {}, self.tmp), (None, "cargo metadata: unexpected output")
                )
            answer = subprocess.CompletedProcess(["cargo"], 0, stdout, "")
            with self.subTest(stdout=stdout), mock.patch.object(tc_cargo, "run_idle", return_value=answer):
                self.assertEqual(
                    tc_cargo.workspace_metadata(
                        "cargo", os.path.join(self.tmp, "Cargo.toml"), {}, time.monotonic() + 60, 5
                    ),
                    (None, "cargo metadata: unexpected output"),
                )


class ProcUsersEdgeTest(Base):
    """proc_users over a /proc of the test's own."""

    def fake_proc(self, pid: str, comm: str, links: Mapping[str, str]) -> str:
        base = os.path.join(self.tmp, "proc", pid)
        os.makedirs(os.path.join(base, "fd"))
        with open(os.path.join(base, "comm"), "w") as f:
            f.write(comm + "\n")
        for rel, target in links.items():
            os.symlink(target, os.path.join(base, rel))
        return base

    def proc_users(self) -> tuple[dict[str, list[tuple[str, str]]], int]:
        with mock.patch.object(tc_processes, "PROC", os.path.join(self.tmp, "proc")):
            return tc_processes.proc_users(self.root)

    def test_a_process_seen_twice_in_one_folder_is_listed_once(self) -> None:
        path = self.folder("aa/0123456789abcd", 100)
        self.fake_proc("999991", "sleep", {"cwd": os.path.join(path, "debug"), "fd/3": os.path.join(path, "x")})
        self.assertEqual(self.proc_users(), ({"aa/0123456789abcd": [("999991", "sleep")]}, 0))

    def test_an_unreadable_rust_tool_is_counted_and_skipped(self) -> None:
        path = self.folder("aa/0123456789abcd", 100)
        rustc = self.fake_proc("999991", "rustc", {"cwd": path, "exe": os.path.join(path, "x")})
        other = self.fake_proc("999992", "sleep", {"cwd": path, "exe": os.path.join(path, "x")})
        locked = {os.path.join(rustc, "cwd"), os.path.join(other, "cwd")}
        real = os.readlink

        def readlink(path: str) -> str:
            if path in locked:
                raise denied(path)
            return real(path)

        with mock.patch.object(os, "readlink", readlink):
            self.assertEqual(self.proc_users(), ({}, 1))


class ApplyStepsTest(Base):
    """prune apply over a build tree whose steps answer as a test says."""

    def use_tree(self) -> tc_build_tree.CargoBuildTree:
        tree = self.tree()
        self.tree_for_main = tree
        return tree

    def test_unreadable_processes_are_noted(self) -> None:
        tree = self.use_tree()
        with mock.patch.object(tree, "open_by", return_value=({}, 1)):
            rc, out = self.run_main("prune", "apply", "rust:build")
        self.assertEqual(rc, 0, out)
        self.assertIn(
            "rust:build: 1 Rust tool process(es) of yours could not be inspected; cargo's lock is still checked", out
        )

    def test_a_leftover_in_use_is_kept(self) -> None:
        name = tcd_build.TRASH_PREFIX + "aa0123456789abcd-1"
        os.makedirs(os.path.join(self.root, name, "debug"))
        tree = self.use_tree()
        with mock.patch.object(tree, "open_by", return_value=({name: [("77", "sleep")]}, 0)):
            rc, out = self.run_main("prune", "apply", "rust:build")
        self.assertEqual(rc, 0, out)
        self.assertIn(f"rust:build: leftover {name} in use (sleep (pid 77)): kept for now", out)
        self.assertTrue(os.path.isdir(os.path.join(self.root, name)))

    def test_a_leftover_that_cannot_be_deleted_makes_the_run_exit_1(self) -> None:
        # The line said "could not delete leftover" at the error priority and the run exited 0: the
        # timer's service looked fine while the leftover stayed, unlike any other deletion that fails.
        name = tcd_build.TRASH_PREFIX + "aa0123456789abcd-1"
        os.makedirs(os.path.join(self.root, name, "debug"))
        self.folder("bb/0123456789abcd", 1)  # kept: the run has nothing else to do
        tree = self.use_tree()
        with mock.patch.object(tree, "remove", return_value=(False, "Permission denied")):
            rc, out = self.run_main("prune", "apply", "rust:build")
        self.assertEqual(rc, 1, out)
        self.assertIn(f"rust:build: could not delete leftover {name}: Permission denied", out)
        self.assertIn("rust:build: done: deleted 0 folder(s)", out)
        self.assertTrue(os.path.isdir(os.path.join(self.root, name)))
        rc_again, out_again = self.run_main("prune", "apply", "rust:build")
        self.assertEqual(rc_again, 0, out_again)
        self.assertIn(f"rust:build: deleted leftover {name}", out_again)

    def test_a_leftover_is_not_started_with_the_time_budget_nearly_used_up(self) -> None:
        # The leftover's rm started with any time left (python:uv runs first), the budget stopped it
        # and the run exited 1; a folder's rm is not started with less than RM_MARGIN left.
        name = tcd_build.TRASH_PREFIX + "aa0123456789abcd-1"
        os.makedirs(os.path.join(self.root, name, "debug"))
        self.limits = tcd_prune.Limits(run_budget=0)
        tree = self.use_tree()
        with mock.patch.object(tree, "remove", return_value=(False, "stopped after 1s")) as remove:
            rc, out = self.run_main("prune", "apply", "rust:build")
        self.assertEqual(rc, 0, out)
        self.assertEqual(remove.call_count, 0)
        self.assertIn(
            f"rust:build: leftover {name} kept: the run's time budget (0h) is nearly used up; the next run deletes it",
            out,
        )
        self.assertTrue(os.path.isdir(os.path.join(self.root, name)))
        self.limits = tcd_prune.Limits()
        rc_again, out_again = self.run_main("prune", "apply", "rust:build")
        self.assertEqual(rc_again, 0, out_again)
        self.assertIn(f"rust:build: deleted leftover {name}", out_again)

    def test_a_leftover_that_cannot_be_deleted_counts_as_failed_in_status(self) -> None:
        # The run exited 1, but its saved summary said "failed": 0, so status showed the last run as
        # fine while the timer's service had failed.
        name = tcd_build.TRASH_PREFIX + "aa0123456789abcd-1"
        os.makedirs(os.path.join(self.root, name, "debug"))
        self.folder("bb/0123456789abcd", 1)  # kept: the run has nothing else to do
        tree = self.use_tree()
        with mock.patch.object(tree, "remove", return_value=(False, "Permission denied")):
            rc, out = self.run_main("prune", "apply", "rust:build")
        self.assertEqual(rc, 1, out)
        saved = tc_home_files.read_state(self.home, "rust:build")
        self.assertIsNotNone(saved)
        self.assertEqual((saved or {}).get("failed"), 1)
        _, st = self.run_main("status")
        self.assertRegex(st, r"deleted 0 folder\(s\) \([^)]*\), 1 failed; left")

    def test_a_folder_that_keeps_changing_is_left_busy(self) -> None:
        self.folder("aa/0123456789abcd", 100)
        tree = self.use_tree()
        with mock.patch.object(tree, "delete", return_value=("changed", "measured again: x")) as delete:
            rc, out = self.run_main("prune", "apply", "rust:build")
        self.assertEqual(rc, 0, out)
        self.assertEqual(delete.call_count, 3)
        self.assertEqual(out.count("rust:build: not deleted: aa/0123456789abcd: measured again: x"), 3)
        self.assertIn("rust:build: skipped aa/0123456789abcd: measured again: x", out)
        self.assertIn("deleted 0 folder(s)", out)
        self.assertIn("; 1 busy", out)
        self.assertTrue(self.present("aa/0123456789abcd"))

    def test_a_delete_with_a_detail_notes_it(self) -> None:
        self.folder("aa/0123456789abcd", 100)
        tree = self.use_tree()
        real = tree.delete
        with mock.patch.object(tree, "delete", side_effect=lambda *args: (real(*args)[0], "a detail")):
            rc, out = self.run_main("prune", "apply", "rust:build")
        self.assertEqual(rc, 0, out)
        self.assertIn("rust:build: deleted aa/0123456789abcd", out)
        self.assertIn("rust:build: note: aa/0123456789abcd: a detail", out)

    def test_a_failed_delete_fails_the_run(self) -> None:
        self.folder("aa/0123456789abcd", 100)
        tree = self.use_tree()
        with mock.patch.object(tree, "delete", return_value=("failed", "boom")) as delete:
            rc, out = self.run_main("prune", "apply", "rust:build")
        self.assertEqual(rc, 1, out)
        self.assertEqual(delete.call_count, 1)
        self.assertIn("rust:build: could not delete aa/0123456789abcd: boom", out)
        self.assertTrue(self.present("aa/0123456789abcd"))

    def test_a_failed_delete_whose_folder_is_gone_leaves_the_plan(self) -> None:
        for key, age in (("a1/00000000000001", 20), ("a2/00000000000002", 10)):
            self.folder(key, age, kib=96)
        sizes = {f.key: f.size for f in tc_build_tree.scan(self.root, NOW)[0]}
        # Room for a2 alone: once a1 is gone the cap needs nothing more. Were a1 still
        # counted (kept as busy), the cap would take a2 too.
        self.write_conf(f"MAX_TOTAL={(sizes['a2/00000000000002'] + 1024) // 1024}K\nINCREMENTAL_IDLE=off\n")
        tree = self.use_tree()
        tried: list[str] = []

        def delete(root: str, f: tcd_build.Folder, *args: object) -> tuple[str, str]:
            tried.append(f.key)
            shutil.rmtree(f.path)
            return "failed", "boom"

        with mock.patch.object(tree, "delete", delete):
            rc, out = self.run_main("prune", "apply", "rust:build")
        self.assertEqual(rc, 1, out)
        self.assertEqual(tried, ["a1/00000000000001"])
        self.assertTrue(self.present("a2/00000000000002"))


if __name__ == "__main__":
    unittest.main()
