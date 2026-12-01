# SPDX-License-Identifier: MPL-2.0
"""Unit tests for btrfs/btrfs-bulk (no root, no btrfs needed).

HOME is a temporary folder; subvolumes, NOCOW flags, the busy check and
flatpak are fakes (the real ones need btrfs, root and the host). The rest is
the real code: classification, the copy (cp), the switch, the journal and
the recovery of interrupted runs.

Run from the repository root (-B: no __pycache__ in the repository):
    python3 -I -B -m unittest discover -s btrfs/tests -v
or directly:
    python3 -I -B btrfs/tests/test_btrfs_bulk.py
"""

from __future__ import annotations

import contextlib
import errno
import io
import json
import os
import pwd
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable, Mapping, Sequence
from typing import Any, TypeIs, cast, override
from unittest import mock

# Run directly (python3 -I -B btrfs/tests/test_btrfs_bulk.py): the checkout root holds the tests package.
_CHECKOUT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _CHECKOUT not in sys.path:
    sys.path.insert(0, _CHECKOUT)

from btrfs.bulk import cli as bulk_cli, domain as bulk_domain
from btrfs.bulk.adapters import child as bulk_child, machine as bulk_machine, user as bulk_user
from btrfs.bulk.adapters.machine import HomeTree, Primitives
from btrfs.bulk.adapters.user import UserFiles, as_user
from btrfs.bulk.application import commands as bulk_commands, items as bulk_items
from btrfs.bulk.domain import BadSettings, BulkPaths, ItemJournal, NoUser
from btrfs.bulk.domain.steam import SteamJournal, SteamPart
from btrfs.bulk.adapters.host import Host, snapshot_env
from btrfs.bulk.wiring import Wiring
from btrfs.tests.bulk_fakes import TOOL, BulkHome
from cst_core.adapters.runner import SubprocessCommandRunner
from cst_core.domain.shapes import json_object
from cst_core.domain.values import Json
from tests.probes import assert_replaced_durably, python_program, recorded_fsyncs

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))


def kind_of(path: str) -> str:
    """absent, link or there."""
    return "link" if os.path.islink(path) else "there" if os.path.exists(path) else "absent"


# The exact bytes of state files the writers produce (tests/fixtures/state-formats).
STATE_FIXTURES = os.path.join(os.path.dirname(os.path.dirname(HERE)), "tests", "fixtures", "state-formats")


def loose(value: object) -> dict[str, Any]:
    """A parsed VDF tree or block (or a journal), for a test to poke at freely."""
    if not isinstance(value, dict) or not all(isinstance(k, str) for k in value):
        raise AssertionError(f"not a block: {value!r}")
    return {k: v for k, v in value.items() if isinstance(k, str)}


class Crash(BaseException):
    """Simulated kill/power loss: not caught by the tool's error handling."""


class BulkBase(unittest.TestCase):
    """Scratch home and fakes (shared with test_btrfs_steam.py); no tests here.
    The scratch home is a BulkHome (btrfs/tests/bulk_fakes.py): the program put
    together as main() does (Wiring), over a scratch home and scratch paths;
    the fakes replace only the primitives that need btrfs, root or the host
    (the methods of Primitives, the busy check and the conversion of
    btrfs-snapshot): every step built on them is the real code. Its names are
    the TestCase's too."""

    def fake(self, owner: object, name: str, value: object) -> None:
        """owner.name is value until the test ends."""
        patcher = mock.patch.object(owner, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    @override
    def setUp(self) -> None:
        self.fx = fx = BulkHome()
        # The tests' own fakes (registered later) are undone first, then the home goes.
        self.addCleanup(fx.close)
        self.tmp, self.home, self.paths, self.alerts = fx.tmp, fx.home, fx.paths, fx.alerts
        self.machine, self.wiring, self.host, self.state = fx.machine, fx.wiring, fx.host, fx.state
        self.ctx, self.user, self.bulk = fx.ctx, fx.user, fx.bulk
        self.subvols, self.nocow, self.flatpaks, self.convert_calls = (
            fx.subvols,
            fx.nocow,
            fx.flatpaks,
            fx.convert_calls,
        )

    @property
    def out(self) -> str:
        """What the last apply printed."""
        return self.fx.out

    @out.setter
    def out(self, value: str) -> None:
        self.fx.out = value

    @property
    def busy(self) -> set[str]:
        """The paths the fake busy check reports in use."""
        return self.fx.busy

    @busy.setter
    def busy(self, value: set[str]) -> None:
        self.fx.busy = value

    def journal(self, ident: str) -> dict[str, Any]:
        return self.fx.journal(ident)

    def write_journal(self, ident: str, j: dict[str, Any]) -> None:
        self.fx.write_journal(ident, j)

    def root_wiring(self) -> Wiring:
        return self.fx.root_wiring()

    # ---- helpers ----
    def H(self, rel: str) -> str:
        return self.fx.home_path(rel)

    def B(self, rel: str = "") -> str:
        return self.fx.bulk_path(rel)

    def write(self, rel: str, data: str = "x") -> str:
        return self.fx.write(rel, data)

    def read(self, rel: str) -> str:
        return self.fx.read(rel)

    def purge_tree(self, path: str) -> None:
        self.fx.purge_tree(path)

    def apply(self) -> tuple[list[str], list[str]]:
        return self.fx.apply()

    def report(self, mode: str = "status") -> tuple[int, str]:
        return self.fx.report(mode)

    def tree(self) -> list[tuple[str, str, str | bytes | int]]:
        return self.fx.tree()

    def assertLink(self, rel: str, target: str) -> None:
        p = self.H(rel)
        self.assertTrue(os.path.islink(p), f"{rel} is not a symlink")
        self.assertEqual(os.readlink(p), self.B(target))

    def journals(self) -> list[str]:
        return self.fx.journals()


class BulkTest(BulkBase):
    def test_btrfs_snapshot_is_found_from_the_running_entry(self) -> None:
        # main() names the entry point; from a checkout, btrfs-snapshot is the one next to it.
        snapshot = os.path.join(os.path.dirname(TOOL), "btrfs-snapshot")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(bulk_cli.main(["btrfs-bulk", "bogus"], entry_file=TOOL), 2)
        self.assertEqual(Wiring.from_environment(TOOL).snapshot_program(), snapshot)
        self.assertEqual(Wiring(TOOL, root=False, paths=self.paths).snapshot_program(), snapshot)
        # BTRFS_BULK_SNAPSHOT (the snapshot override, not as root) wins.
        with mock.patch.dict(os.environ, {"BTRFS_BULK_SNAPSHOT": "/elsewhere/btrfs-snapshot"}):
            self.assertEqual(Wiring.from_environment(TOOL).snapshot_program(), "/elsewhere/btrfs-snapshot")
        self.assertEqual(
            Wiring(TOOL, root=False, paths=self.paths, snapshot="/elsewhere/btrfs-snapshot").snapshot_program(),
            "/elsewhere/btrfs-snapshot",
        )
        # Never a guess: without an entry point it refuses.
        with self.assertRaises(RuntimeError):
            Wiring("", root=False, paths=self.paths).snapshot_program()

    def test_fresh_home_creates_layout_and_is_idempotent(self) -> None:
        os.makedirs(self.H("Downloads"))
        deferred, problems = self.apply()
        self.assertEqual((deferred, problems), ([], []))
        self.assertTrue(self.machine.is_subvol(self.B()))
        with open(self.B("CACHEDIR.TAG")) as f:
            self.assertTrue(f.read().startswith("Signature: 8a477f597d28d172789f06886806bc55\n"))
        for d in (
            "apps",
            "apps/jetbrains",
            "models",
            "toolchains/android/sdk",
            "emulators/android/avd",
            "iso",
            "steam",
            "toolchains/jvm/m2/repository",
            "toolchains/go/pkg/mod",
            "toolchains/rust/rustup/toolchains",
            "toolchains/rust/rustup/tmp",
            "toolchains/rust/rustup/downloads",
            "toolchains/rust/cargo/registry",
            "toolchains/rust/cargo/git",
            "toolchains/jvm/gradle/caches",
            "toolchains/jvm/gradle/wrapper",
            "toolchains/node/npm/_cacache",
        ):
            self.assertTrue(os.path.isdir(self.B(d)), d)
        # Parent there -> link; parent absent (tool not installed) -> folder only.
        self.assertLink("Programs", "apps")
        self.assertLink("Downloads/iso", "iso")
        self.assertFalse(os.path.lexists(self.H(".m2")))
        self.assertFalse(os.path.lexists(self.H(".android")))
        self.assertFalse(os.path.lexists(self.H(".npm")))
        # emulators/ and everything below it are +C; nothing else in ~/Bulk is.
        for d in ("emulators", "emulators/android", "emulators/android/avd"):
            self.assertTrue(self.machine.is_nocow(self.B(d)), d)
        for d in ("", "toolchains", "toolchains/android", "toolchains/android/sdk", "apps", "models"):
            self.assertFalse(self.machine.is_nocow(self.B(d)), d)
        self.assertFalse(os.path.lexists(self.B("android")))
        before = self.tree()
        self.assertEqual(self.apply(), ([], []))
        self.assertEqual(self.tree(), before, "second apply changed something")
        self.assertNotIn("done:", self.out)
        left, text = self.report()
        self.assertEqual(left, 0, text)

    def test_tool_installed_later_gets_its_link_on_rerun(self) -> None:
        self.apply()
        self.assertFalse(os.path.lexists(self.H(".cargo/registry")))
        self.write(".cargo/config.toml", "[build]\n")
        self.write(".cargo/registry/index/a", "crate")
        self.apply()
        self.assertLink(".cargo/registry", "toolchains/rust/cargo/registry")
        self.assertEqual(self.read(".cargo/config.toml"), "[build]\n")  # config stays
        self.assertEqual(self.read(".cargo/registry/index/a"), "crate")  # through the link

    def test_moves_data_and_keeps_config(self) -> None:
        self.write("Programs/App/app.bin", "binary")
        self.write(".local/share/JetBrains/Toolbox/apps/idea/bin/idea.sh", "#!/bin/sh")
        self.write(".local/share/JetBrains/Toolbox/.settings.json", "{}")
        self.write(".m2/repository/org/x.jar", "jar")
        self.write(".m2/settings.xml", "<settings/>")
        self.write("go/pkg/mod/example.com/m@v1/go.mod", "module m")
        self.write("go/bin/tool", "bin")
        # Go makes its module cache read-only.
        for root, _dirs, files in os.walk(self.H("go/pkg/mod"), topdown=False):
            for f in files:
                os.chmod(os.path.join(root, f), 0o444)
            os.chmod(root, 0o555)
        self.write(".rustup/toolchains/stable/bin/rustc", "rustc")
        self.write(".rustup/settings.toml", "default")
        os.makedirs(self.H(".rustup/tmp"))
        self.write(".android/avd/pixel.avd/userdata.img", "disk" * 100)
        self.write(".android/avd/pixel.ini", "path")
        self.write(".var/app/ai.lmstudio.lm-studio/.lmstudio/models/m.gguf", "weights")
        self.write(".var/app/ai.lmstudio.lm-studio/.lmstudio/conversations/c.json", "chat")
        self.write(".npm/_cacache/index-v5/aa/bb", "index")
        self.write(".npm/_logs/debug.log", "log")
        self.write(".npm/_npx/1/package.json", "{}")
        self.flatpaks["ai.lmstudio.lm-studio"] = set()
        self.assertEqual(self.apply(), ([], []))
        self.assertLink("Programs", "apps")
        self.assertLink(".local/share/JetBrains/Toolbox/apps", "apps/jetbrains")
        self.assertLink(".m2/repository", "toolchains/jvm/m2/repository")
        self.assertLink("go/pkg/mod", "toolchains/go/pkg/mod")
        self.assertLink(".rustup/toolchains", "toolchains/rust/rustup/toolchains")
        # rustup renames from tmp into the toolchain: same subvolume.
        self.assertLink(".rustup/tmp", "toolchains/rust/rustup/tmp")
        self.assertLink(".rustup/downloads", "toolchains/rust/rustup/downloads")
        self.assertLink(".android/avd", "emulators/android/avd")
        self.assertLink(".var/app/ai.lmstudio.lm-studio/.lmstudio/models", "models")
        self.assertLink(".npm/_cacache", "toolchains/node/npm/_cacache")
        self.assertEqual(self.read(".npm/_cacache/index-v5/aa/bb"), "index")
        self.assertEqual(self.read("Programs/App/app.bin"), "binary")
        self.assertEqual(self.read(".local/share/JetBrains/Toolbox/apps/idea/bin/idea.sh"), "#!/bin/sh")
        self.assertEqual(self.read("go/pkg/mod/example.com/m@v1/go.mod"), "module m")
        self.assertEqual(self.read(".android/avd/pixel.avd/userdata.img"), "disk" * 100)
        # What stays in /home.
        for rel in (
            ".m2/settings.xml",
            "go/bin/tool",
            ".rustup/settings.toml",
            ".npm/_logs/debug.log",
            ".npm/_npx/1/package.json",
            ".local/share/JetBrains/Toolbox/.settings.json",
            ".var/app/ai.lmstudio.lm-studio/.lmstudio/conversations/c.json",
        ):
            self.assertFalse(os.path.islink(self.H(rel)), rel)
            self.assertTrue(os.path.isfile(self.H(rel)), rel)
        # AVD: every file inherited +C (a real copy); old trees are gone.
        files, dirs_cow = self.bulk.tree.cow_data(self.B("emulators/android/avd"))
        self.assertEqual((files, dirs_cow), (0, False))
        leftovers = [n for r, d, f in os.walk(self.home) for n in d + f if ".bulk-" in n]
        self.assertEqual(leftovers, [])
        self.assertEqual(self.journals(), [])
        self.assertEqual(self.flatpaks["ai.lmstudio.lm-studio"], {self.B("models")})
        before = self.tree()
        self.assertEqual(self.apply(), ([], []))
        self.assertEqual(self.tree(), before)

    def test_unexpected_states_are_reported_and_untouched(self) -> None:
        os.makedirs(self.H("elsewhere"))
        os.symlink(self.H("elsewhere"), self.H("Programs"))  # link to somewhere else
        self.write("Android/Sdk", "a file")  # file where a folder belongs
        os.makedirs(self.H("real-cargo/registry"))
        os.symlink(self.H("real-cargo"), self.H(".cargo"))  # parent is a symlink
        self.write("Downloads/iso/a.iso", "iso")  # data on both sides
        self.apply()
        self.write("Bulk/iso/b.iso", "other")
        os.unlink(self.H("Downloads/iso"))
        shutil.rmtree(self.H("Bulk/iso"))
        self.write("Downloads/iso/a.iso", "iso")
        self.write("Bulk/iso/b.iso", "other")
        before = {p: v for p, *v in self.tree() if "/Bulk/" not in p or "/Bulk/iso" in p}
        deferred, problems = self.apply()
        self.assertEqual(deferred, [])
        self.assertEqual(sorted(problems), sorted(["android-sdk", "cargo-registry", "cargo-git", "iso", "apps"]))
        after = {p: v for p, *v in self.tree() if "/Bulk/" not in p or "/Bulk/iso" in p}
        self.assertEqual(after, before)
        self.assertIn("NEEDS A LOOK", self.out)
        # Items depending on a problem item wait, and are not touched either.
        self.assertIn("waits:", self.out)
        _, text = self.report()
        self.assertIn("symlink to", text)
        self.assertIn("a file, not a folder", text)
        self.assertIn("data in both", text)

    def test_bulk_is_a_file_stops_everything(self) -> None:
        self.write("Bulk", "oops")
        self.write("Programs/a", "a")
        before = self.tree()
        self.assertEqual(self.apply(), ([], ["bulk"]))
        self.assertEqual(self.tree(), before)

    def test_plain_bulk_folder_is_converted_first_or_deferred(self) -> None:
        os.makedirs(self.B())
        self.write("Programs/a", "a")
        deferred, _ = self.apply()
        self.assertEqual(self.convert_calls, [self.B()])
        self.assertEqual(deferred, ["bulk"])
        with open(self.paths.flag) as f:
            self.assertEqual(f.read(), "bulk\n")
        self.assertTrue(os.path.isdir(self.H("Programs")) and not os.path.islink(self.H("Programs")))

    def test_busy_item_waits_for_boot_then_moves(self) -> None:
        self.write("Programs/a", "a")
        self.write(".local/share/JetBrains/Toolbox/apps/idea/x", "x")
        self.write(".m2/repository/x.jar", "jar")
        self.busy = {self.H("Programs/a")}
        deferred, problems = self.apply()
        self.assertEqual((deferred, problems), (["apps", "jetbrains"], []))
        with open(self.paths.flag) as f:
            self.assertEqual(f.read().split(), ["apps", "jetbrains"])
        self.assertFalse(os.path.islink(self.H("Programs")))
        self.assertFalse(os.path.islink(self.H(".local/share/JetBrains/Toolbox/apps")))
        self.assertLink(".m2/repository", "toolchains/jvm/m2/repository")  # others go on
        self.assertFalse(os.path.exists(self.B("apps.bulk-new")))
        _, text = self.report()
        self.assertIn("waits for the next boot", text)
        # At boot nothing is busy.
        self.busy = set()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = bulk_commands.boot(self.bulk)
        self.assertEqual(rc, 0, out.getvalue())
        self.assertFalse(os.path.exists(self.paths.flag))
        self.assertLink("Programs", "apps")
        self.assertLink(".local/share/JetBrains/Toolbox/apps", "apps/jetbrains")
        self.assertEqual(self.read(".local/share/JetBrains/Toolbox/apps/idea/x"), "x")

    def test_boot_gives_up_after_two_attempts(self) -> None:
        self.write("Programs/a", "a")
        self.busy = {self.H("Programs")}
        self.apply()
        sent: list[str] = []
        self.fake(self.host, "alert", lambda title, body: sent.append(title))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(bulk_commands.boot(self.bulk), 3)  # still busy: waits again
            self.assertEqual(bulk_commands.boot(self.bulk), 3)
            self.assertTrue(os.path.exists(self.paths.flag))
            self.assertEqual(bulk_commands.boot(self.bulk), 1)  # gave up
        self.assertFalse(os.path.exists(self.paths.flag))
        self.assertEqual(len(sent), 1)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(bulk_commands.boot(self.bulk), 0)  # no flag: nothing to do

    @unittest.skipIf(os.geteuid() == 0, "as root the current user is root, which user_ctx refuses")
    def test_root_reads_bulk_user_with_the_one_settings_reader(self) -> None:
        # A hand-rolled reader took "BULK_USER=" lines only, quotes stripped by hand; a
        # value bash would expand ended in a KeyError traceback from pwd as root.
        me = pwd.getpwuid(os.getuid()).pw_name
        root = self.root_wiring()
        for text in (f"BULK_USER={me}\n", f"# CST\nBULK_USER='{me}'\n", f"BULK_USER = {me}  # who\n"):
            with self.subTest(text=text):
                with open(self.paths.conf, "w") as f:
                    f.write(text)
                self.assertEqual(root.user_ctx([]).home, os.path.realpath(pwd.getpwnam(me).pw_dir))
        with open(self.paths.conf, "w") as f:
            f.write("# CST\nBULK_USER=$USER\n")
        with self.assertRaises(BadSettings) as cm:
            root.user_ctx([])
        self.assertIn(f"{self.paths.conf} line 2: BULK_USER=$USER: $", str(cm.exception))
        os.remove(self.paths.conf)
        with self.assertRaisesRegex(NoUser, "needs --user NAME"):
            root.user_ctx([])
        # main(): the message on stderr and exit 1, as a SystemExit with it gave.
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(bulk_cli.main(["btrfs-bulk", "status"], TOOL, wiring=root), 1)
        self.assertEqual(err.getvalue(), "btrfs-bulk: needs --user NAME (not root)\n")

    @unittest.skipIf(os.geteuid() == 0, "as root the current user is root, which user_ctx refuses")
    def test_root_reads_an_empty_bulk_user_as_no_user(self) -> None:
        # An empty BULK_USER must not reach the account lookup: pwd.getpwnam("") raises KeyError.
        root = self.root_wiring()
        for text in ("BULK_USER=\n", "# CST\nBULK_USER=''\n"):
            with self.subTest(text=text):
                with open(self.paths.conf, "w") as f:
                    f.write(text)
                with self.assertRaisesRegex(NoUser, "needs --user NAME"):
                    root.user_ctx([])
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self.assertEqual(bulk_cli.main(["btrfs-bulk", "status"], TOOL, wiring=root), 1)
                self.assertEqual(err.getvalue(), "btrfs-bulk: needs --user NAME (not root)\n")

    def test_root_refuses_a_user_no_account_has(self) -> None:
        # pwd's KeyError went up uncaught: a traceback by hand, and at boot the catch-all's exit 70
        # with no alert, every boot (the account was deleted after bulk.conf named it).
        gone = "cst-test-no-such-account"
        with self.assertRaises(KeyError):
            pwd.getpwnam(gone)
        root = self.root_wiring()
        with open(self.paths.conf, "w") as f:
            f.write(f"BULK_USER={gone}\n")
        with open(self.paths.flag, "w") as f:
            f.write("apps\n")
        lines = f"{self.paths.conf}: BULK_USER={gone}: no such account"
        with self.assertRaises(BadSettings) as cm:
            root.user_ctx([])
        self.assertEqual(cm.exception.lines, lines)
        sent: list[tuple[str, str]] = []
        self.fake(self.host, "alert", lambda title, body: sent.append((title, body)))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(bulk_cli.main(["btrfs-bulk", "status"], TOOL, wiring=root), 1)
        self.assertEqual(
            err.getvalue(),
            f"btrfs-bulk: {lines}\nFix the line (cst btrfs install writes the file) or pass --user NAME.\n",
        )
        self.assertEqual(sent, [])
        # At boot: the refusal (78, which fails the unit) and its alert, the items waiting.
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(bulk_cli.main(["btrfs-bulk", "boot"], TOOL, wiring=root), 78)
        self.assertNotIn("Traceback", err.getvalue())
        self.assertEqual([title for title, _ in sent], ["~/Bulk: nothing moved at boot"])
        self.assertIn(lines, sent[0][1])
        self.assertTrue(os.path.exists(self.paths.flag))
        # --user NAME: no file to fix, exit 1; keep and unkeep then name no home, as without --user.
        with self.assertRaisesRegex(NoUser, f"^btrfs-bulk: --user {gone}: no such account$"):
            root.user_ctx(["--user", gone])
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(bulk_cli.main(["btrfs-bulk", "plan", "--user", gone], TOOL, wiring=root), 1)
        self.assertEqual(err.getvalue(), f"btrfs-bulk: --user {gone}: no such account\n")
        self.assertIsNone(root.keep_ctx(["--user", gone]))

    def test_a_bad_bulk_conf_line_at_boot_exits_non_zero_and_alerts(self) -> None:
        # The boot service runs `btrfs-bulk boot` before any login. The refusal to guess whose home
        # it moves only reached the boot console and the journal, every boot, unseen.
        with open(os.path.join(os.path.dirname(HERE), "units", "btrfs-bulk-boot.service")) as f:
            self.assertIn("ExecStart=/usr/local/sbin/btrfs-bulk boot\n", f.read())
        root = self.root_wiring()
        with open(self.paths.conf, "w") as f:
            f.write("# CST\nBULK_USER=$USER\n")
        with open(self.paths.flag, "w") as f:
            f.write("apps\n")
        sent: list[tuple[str, str]] = []
        self.fake(self.host, "alert", lambda title, body: sent.append((title, body)))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(bulk_cli.main(["btrfs-bulk", "boot"], TOOL, wiring=root), 78)
        # The text on stderr; exit 78, which fails the unit (exit 1 counts as success there).
        self.assertIn(f"{self.paths.conf} line 2: BULK_USER=$USER: $", err.getvalue())
        self.assertTrue(err.getvalue().endswith("or pass --user NAME.\n"), err.getvalue())
        self.assertEqual(len(sent), 1, sent)
        title, body = sent[0]
        self.assertEqual(title, "~/Bulk: nothing moved at boot")
        self.assertIn(f"{self.paths.conf} line 2: BULK_USER=$USER: $", body)
        self.assertIn("journalctl -u btrfs-bulk-boot", body)
        self.assertTrue(os.path.exists(self.paths.flag), "the items wait for the next boot, once the line is fixed")
        # Run by hand, the message is on the terminal: no alert.
        sent.clear()
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(bulk_cli.main(["btrfs-bulk", "plan"], TOOL, wiring=root), 1)
        self.assertEqual(sent, [])

    def test_no_user_at_boot_fails_the_unit_without_an_alert(self) -> None:
        # No bulk.conf as root: the boot step cannot tell whose home it is. It exited 1, which
        # btrfs-bulk-boot.service counts as success, so the refusal was seen nowhere.
        root = self.root_wiring()
        with open(self.paths.flag, "w") as f:
            f.write("apps\n")
        sent: list[str] = []
        self.fake(self.host, "alert", lambda title, body: sent.append(title))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(bulk_cli.main(["btrfs-bulk", "boot"], TOOL, wiring=root), 78)
        self.assertEqual(err.getvalue(), "btrfs-bulk: needs --user NAME (not root)\n")
        self.assertEqual(sent, [])
        self.assertTrue(os.path.exists(self.paths.flag), "the items wait for the next boot")
        # Run by hand: exit 1, as before.
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(bulk_cli.main(["btrfs-bulk", "status"], TOOL, wiring=root), 1)

    def test_the_boot_unit_fails_on_the_boot_refusal_and_succeeds_on_needs_a_look(self) -> None:
        # The code's exit statuses and the unit's SuccessExitStatus= cannot drift apart.
        with open(os.path.join(os.path.dirname(HERE), "units", "btrfs-bulk-boot.service")) as f:
            [line] = [x for x in f.read().splitlines() if x.startswith("SuccessExitStatus=")]
        success = set(line.removeprefix("SuccessExitStatus=").split())
        self.assertEqual(success, {"1", "3", "4"})
        self.assertNotIn(str(bulk_domain.BOOT_REFUSED_EXIT), success)
        self.assertNotIn(str(bulk_domain.BOOT_CRASHED_EXIT), success)

    def test_an_unexpected_error_at_boot_is_logged_with_its_traceback_and_fails_the_unit(self) -> None:
        # An uncaught exception exited 1, which btrfs-bulk-boot.service counts as success.
        with open(self.paths.flag, "w") as f:
            f.write("apps\n")
        sent: list[str] = []
        self.fake(self.host, "alert", lambda title, body: sent.append(title))

        def boom(*_a: object) -> object:
            raise RuntimeError("boom")

        for where in ("bulk", "apply"):
            with self.subTest(where=where):
                owners = [self.wiring] if where == "bulk" else [bulk_commands, bulk_cli]
                with contextlib.ExitStack() as patches:
                    for owner in owners:
                        patches.enter_context(mock.patch.object(owner, where, boom))
                    err = io.StringIO()
                    with (
                        contextlib.redirect_stderr(err),
                        contextlib.redirect_stdout(io.StringIO()),
                        self.assertRaises(SystemExit) as cm,
                    ):
                        bulk_cli.main(["btrfs-bulk", "boot"], TOOL, wiring=self.wiring)
                    self.assertEqual(cm.exception.code, 70)
                    text = err.getvalue()
                    self.assertTrue(
                        text.startswith("btrfs-bulk boot: unexpected error, nothing more is done this boot\n"), text
                    )
                    self.assertIn("Traceback (most recent call last):", text)
                    self.assertTrue(text.endswith("RuntimeError: boom\n"), text)
                    self.assertEqual(sent, [])
                    self.assertTrue(os.path.exists(self.paths.flag), "the items wait for the next boot")
                    # Only boot catches: run by hand, the error propagates as before.
                    with contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(RuntimeError, "boom"):
                        bulk_cli.main(["btrfs-bulk", "plan" if where == "bulk" else "apply"], TOOL, wiring=self.wiring)

    def test_an_alert_that_fails_at_boot_is_an_unexpected_error_too(self) -> None:
        # An exception of the refusal's alert escaped boot_run (a sibling handler does not catch it):
        # Python exited 1, which btrfs-bulk-boot.service counts as success.
        root = self.root_wiring()
        with open(self.paths.conf, "w") as f:
            f.write("BULK_USER=$USER\n")
        with open(self.paths.flag, "w") as f:
            f.write("apps\n")

        def broken(_title: str, _body: str) -> None:
            raise OSError(5, "Input/output error")

        self.fake(self.host, "alert", broken)
        err = io.StringIO()
        with (
            contextlib.redirect_stderr(err),
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaises(SystemExit) as cm,
        ):
            bulk_cli.main(["btrfs-bulk", "boot"], TOOL, wiring=root)
        self.assertEqual(cm.exception.code, 70)
        text = err.getvalue()
        refusal, rest = text.split("\nbtrfs-bulk boot: unexpected error, nothing more is done this boot\n", 1)
        # The refusal's message comes first: it is in the journal whatever the alert does.
        self.assertIn(f"{self.paths.conf} line 1: BULK_USER=$USER: $", refusal)
        self.assertIn("Traceback (most recent call last):", rest)
        self.assertTrue(text.endswith("OSError: [Errno 5] Input/output error\n"), text)
        self.assertTrue(os.path.exists(self.paths.flag), "the items wait for the next boot")

    def test_the_boot_refusal_reaches_cst_doctor_without_btrfs_notify(self) -> None:
        # btrfs-notify missing (cst btrfs uninstall left snapshots in place, say): the alert of the
        # refusal went nowhere. Now it is kept in the pending alerts folder that cst doctor reads.
        root = self.root_wiring()
        with open(self.paths.conf, "w") as f:
            f.write("BULK_USER=$USER\n")
        out = io.StringIO()
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(out):
            self.assertEqual(bulk_cli.main(["btrfs-bulk", "boot"], TOOL, wiring=root), 78)
        [name] = os.listdir(self.alerts)
        kept = os.path.join(self.alerts, name)
        with open(kept) as f:
            text = f.read()
        self.assertIn("\nurgency=critical\napp=btrfs-bulk\n", text)
        self.assertIn("\ntitle=~/Bulk: nothing moved at boot\n\n", text)
        self.assertIn(f"{self.paths.conf} line 1: BULK_USER=$USER", text)
        self.assertIn(
            f"<3>btrfs-bulk: alert not delivered ({self.paths.notify} is not installed): "
            f"~/Bulk: nothing moved at boot; kept in {kept} (cst doctor shows it)\n",
            out.getvalue(),
        )

    def test_boot_counter_is_durable_before_the_moves_start(self) -> None:
        # The counter was written with open("w") and no fsync before the moves; a hang
        # or hard reset before the next btrfs commit lost it, and the give-up never tripped.
        self.write("Programs/a", "a")
        self.busy = {self.H("Programs")}
        self.apply()
        events: list[str] = []
        real_fsync = os.fsync

        def fsync(fd: int) -> None:
            events.append(f"fsync {os.readlink(f'/proc/self/fd/{fd}')}")
            real_fsync(fd)

        def moves(ctx: object) -> tuple[list[str], list[str]]:
            events.append("apply")
            return ["apps"], []

        self.fake(bulk_commands, "apply", moves)
        with mock.patch.object(os, "fsync", fsync), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(bulk_commands.boot(self.bulk), 3)
        counter = os.path.join(self.paths.state, "boot-attempts")
        with open(counter) as f:
            self.assertEqual(f.read(), "1")
        before = events[: events.index("apply")]
        self.assertTrue(any(e.startswith(f"fsync {self.paths.state}/.boot-attempts.") for e in before), events)
        self.assertIn(f"fsync {self.paths.state}", before)  # the rename's folder entry
        self.assertEqual(os.stat(counter).st_mode & 0o777, 0o644)

    def test_apply_that_cannot_reset_the_boot_count_moves_nothing(self) -> None:
        # The count a boot left could not be removed: apply went on (a traceback before, or the moves
        # beside an old count, which would make the next boot give up early on this request's items).
        self.write("Programs/a", "a")
        denied = PermissionError(errno.EACCES, "Permission denied")
        err, out = io.StringIO(), io.StringIO()
        with (
            mock.patch("cst_core.adapters.files.CounterFile.forget", side_effect=denied),
            contextlib.redirect_stderr(err),
            contextlib.redirect_stdout(out),
        ):
            rc = bulk_cli.main(["btrfs-bulk", "apply"], TOOL, wiring=self.wiring)
        self.assertEqual(rc, 1)
        self.assertEqual(
            err.getvalue(),
            "btrfs-bulk: cannot reset the count of boot attempts: [Errno 13] Permission denied; nothing was moved\n",
        )
        self.assertEqual(out.getvalue(), "")
        self.assertFalse(os.path.islink(self.H("Programs")))
        self.assertEqual(self.read("Programs/a"), "a")
        self.assertEqual(self.journals(), [])
        # The count can be reset again: the same apply moves the item.
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(bulk_cli.main(["btrfs-bulk", "apply"], TOOL, wiring=self.wiring), 0)
        self.assertLink("Programs", "apps")

    def test_apply_whose_boot_count_is_a_folder_moves_nothing(self) -> None:
        # The real CounterFile: a folder where the count belongs cannot be removed, and forget says so.
        self.write("Programs/a", "a")
        os.makedirs(self.paths.attempts)
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            rc = bulk_cli.main(["btrfs-bulk", "apply"], TOOL, wiring=self.wiring)
        self.assertEqual(rc, 1)
        self.assertEqual(
            err.getvalue(),
            "btrfs-bulk: cannot reset the count of boot attempts: "
            f"[Errno 21] Is a directory: '{self.paths.attempts}'; nothing was moved\n",
        )
        self.assertFalse(os.path.islink(self.H("Programs")))
        self.assertTrue(os.path.isdir(self.paths.attempts))

    def test_written_during_switch_is_rolled_back(self) -> None:
        self.write("Programs/a", "a")
        self.fake(self.user, "u_late_write", lambda j: True)
        deferred, _ = self.apply()
        self.assertEqual(deferred[0], "apps")
        self.assertFalse(os.path.islink(self.H("Programs")))
        self.assertEqual(self.read("Programs/a"), "a")
        self.assertTrue(os.path.isdir(self.B("apps")))
        self.assertEqual(os.listdir(self.B("apps")), [])
        self.assertEqual(self.journals(), [])
        self.assertEqual([n for n in os.listdir(self.home) if ".bulk-" in n], [])

    def test_written_during_copy_is_retried(self) -> None:
        self.write("Programs/a", "a")
        real = self.user.u_prepare

        def prepare(src: str, new: str, nocow: bool) -> object:
            stamp = real(src, new, nocow)
            self.write("Programs/late", "late")  # a write after the copy started
            return stamp

        self.fake(self.user, "u_prepare", prepare)
        deferred, _ = self.apply()
        self.assertEqual(deferred[0], "apps")
        self.assertEqual(self.read("Programs/late"), "late")
        self.assertFalse(os.path.islink(self.H("Programs")))
        self.assertFalse(os.path.exists(self.B("apps.bulk-new")))

    def crash_in(self, name: str, after_calls: int) -> tuple[Callable[..., object], Callable[..., object]]:
        """Make os.<name> raise Crash after `after_calls` successful calls
        inside u_commit/u_finish, like a kill at that instant."""
        real = cast("Callable[..., object]", getattr(os, name))
        calls = {"n": 0}

        def wrapped(*a: object, **k: object) -> object:
            if calls["n"] >= after_calls:
                raise Crash
            calls["n"] += 1
            return real(*a, **k)

        return real, wrapped

    def run_crash(self, fn_name: str, os_name: str, after_calls: int) -> None:
        real_fn = cast("Callable[..., object]", getattr(self.user, fn_name))
        real_os, wrapped = self.crash_in(os_name, after_calls)

        def patched(*a: object) -> object:
            setattr(os, os_name, wrapped)
            try:
                return real_fn(*a)
            finally:
                setattr(os, os_name, real_os)

        self.fake(self.user, fn_name, patched)
        with self.assertRaises(Crash), contextlib.redirect_stdout(io.StringIO()):
            bulk_items.apply(self.bulk)
        self.fake(self.user, fn_name, real_fn)

    def check_recovered(self) -> None:
        self.assertEqual(self.apply(), ([], []), self.out)
        self.assertLink("Programs", "apps")
        self.assertEqual(self.read("Programs/a"), "a")
        self.assertEqual(self.read("Programs/sub/b"), "b")
        self.assertEqual(self.journals(), [])
        self.assertEqual([n for r, d, f in os.walk(self.home) for n in d + f if ".bulk-" in n], [])

    def setup_programs(self) -> None:
        self.write("Programs/a", "a")
        self.write("Programs/sub/b", "b")

    def test_crash_after_first_rename_is_undone(self) -> None:
        self.setup_programs()
        self.run_crash("u_commit", "rename", 1)  # Programs -> old done, new -> T not
        self.assertFalse(os.path.lexists(self.H("Programs")))
        self.assertEqual(len(self.journals()), 1)
        self.check_recovered()
        self.assertIn("undid an interrupted move", self.out)

    def test_crash_before_symlink_is_undone(self) -> None:
        self.setup_programs()
        self.run_crash("u_commit", "symlink", 0)  # both renames done, no link
        self.assertFalse(os.path.lexists(self.H("Programs")))
        self.assertTrue(os.path.isfile(self.B("apps/a")))
        self.check_recovered()

    def test_crash_while_deleting_old_tree_is_finished(self) -> None:
        self.setup_programs()
        self.run_crash("u_finish", "unlink", 0)  # switched, old tree not deleted yet
        self.assertLink("Programs", "apps")
        self.assertTrue([n for n in os.listdir(self.home) if ".bulk-old-" in n])
        self.check_recovered()
        self.assertIn("deleted the old copy", self.out)

    def fail_in_rollback(self, os_name: str, real_os: Callable[..., object], after_calls: int) -> None:
        """Inside user.u_rollback, the call of os.OS_NAME (REAL_OS) after `after_calls` successful ones
        raises an OSError (EIO), once: a deletion or a rename that fails (the run goes on, the journal
        stays)."""
        real_fn = self.user.u_rollback
        calls = {"n": 0}

        def wrapped(*a: object, **k: object) -> object:
            calls["n"] += 1
            if calls["n"] == after_calls + 1:
                raise OSError(errno.EIO, "Input/output error")
            return real_os(*a, **k)

        def patched(j: ItemJournal) -> bool:
            with mock.patch.object(os, os_name, wrapped):
                return real_fn(j)

        self.fake(self.user, "u_rollback", patched)

    def test_a_kill_while_a_rollback_deletes_the_copy_converges(self) -> None:
        self.setup_programs()
        self.run_crash("u_commit", "rename", 0)  # the journal (with stamp2) written, no switch
        self.run_crash("u_rollback", "unlink", 1)  # the repair deletes the copy; killed after one file
        self.assertFalse(os.path.lexists(self.B("apps.bulk-new")))
        self.assertTrue(os.path.isdir(self.B("apps.bulk-new" + bulk_domain.DROP_MARK)))
        self.assertEqual(len(self.journals()), 1)
        self.check_recovered()
        self.assertIn("undid an interrupted move", self.out)
        self.assertNotIn("was written to as well", self.out)

    def test_a_kill_while_the_switch_drops_the_copy_of_a_changed_source_converges(self) -> None:
        # ~/Programs written to after the copy started: the switch deletes the copy instead
        # (u_commit), after the journal with stamp2 is on disk. A kill there leaves a marked copy,
        # not a partly deleted .bulk-new the next repair would take for a write through the link.
        self.setup_programs()
        real = self.user.u_commit

        def commit(j: ItemJournal) -> bool:
            if not os.path.exists(self.H("Programs/late")):
                self.write("Programs/late", "late")  # once: after the copy started
            return real(j)

        self.fake(self.user, "u_commit", commit)
        self.run_crash("u_commit", "unlink", 1)  # the copy's deletion; killed after one file
        self.fake(self.user, "u_commit", real)
        self.assertFalse(os.path.lexists(self.B("apps.bulk-new")))
        self.assertTrue(os.path.isdir(self.B("apps.bulk-new" + bulk_domain.DROP_MARK)))
        self.assertEqual(len(self.journals()), 1)
        self.check_recovered()
        self.assertEqual(self.read("Programs/late"), "late")
        self.assertIn("undid an interrupted move", self.out)
        self.assertNotIn("was written to as well", self.out)

    def test_a_copy_written_to_after_stamp2_keeps_its_name_and_the_journal(self) -> None:
        self.setup_programs()
        self.run_crash("u_commit", "rename", 0)
        self.write("Bulk/apps.bulk-new/mine", "mine")  # a write after the journal's stamp2
        _deferred, problems = self.apply()
        self.assertIn("apps", problems)
        self.assertIn("was written to as well", self.out)
        self.assertEqual(self.read("Bulk/apps.bulk-new/mine"), "mine")
        self.assertFalse(os.path.lexists(self.B("apps.bulk-new" + bulk_domain.DROP_MARK)))
        self.assertEqual(self.journals(), ["journal-apps.json"])
        self.assertEqual(self.read("Programs/a"), "a")

    def test_a_partly_deleted_copy_without_the_mark_still_needs_a_look(self) -> None:
        # What an older CST left after a cut deletion: it cannot be told from a copy written to.
        self.setup_programs()
        self.run_crash("u_commit", "rename", 0)
        os.unlink(self.B("apps.bulk-new/a"))
        _deferred, problems = self.apply()
        self.assertIn("apps", problems)
        self.assertIn("was written to as well", self.out)
        self.assertEqual(self.journals(), ["journal-apps.json"])
        shutil.rmtree(self.B("apps.bulk-new"))  # what the docs say to do
        self.check_recovered()

    def test_a_failed_rename_to_the_mark_keeps_the_whole_copy_until_the_next_apply(self) -> None:
        self.setup_programs()
        self.run_crash("u_commit", "rename", 0)
        self.fail_in_rollback("rename", os.rename, 0)
        _deferred, problems = self.apply()
        self.assertIn("apps", problems)
        self.assertEqual(self.read("Bulk/apps.bulk-new/sub/b"), "b")
        self.assertFalse(os.path.lexists(self.B("apps.bulk-new" + bulk_domain.DROP_MARK)))
        self.assertEqual(self.journals(), ["journal-apps.json"])
        self.check_recovered()
        self.assertNotIn("was written to as well", self.out)

    def test_a_failed_deletion_of_the_marked_copy_is_finished_by_the_next_apply(self) -> None:
        self.setup_programs()
        self.run_crash("u_commit", "rename", 0)
        self.fail_in_rollback("unlink", os.unlink, 1)
        _deferred, problems = self.apply()
        self.assertIn("apps", problems)
        self.assertIn("Input/output error", self.out)
        self.assertFalse(os.path.lexists(self.B("apps.bulk-new")))
        self.assertTrue(os.path.isdir(self.B("apps.bulk-new" + bulk_domain.DROP_MARK)))
        self.assertEqual(self.journals(), ["journal-apps.json"])
        self.check_recovered()
        self.assertNotIn("was written to as well", self.out)

    def test_drop_replaces_a_marked_folder_already_there(self) -> None:
        self.write("Bulk/x.bulk-new/f", "f")
        self.write("Bulk/x.bulk-new" + bulk_domain.DROP_MARK + "/g", "g")
        self.user.u_drop(self.B("x.bulk-new"))
        self.assertEqual([n for n in os.listdir(self.B()) if n.startswith("x.")], [])

    def test_a_marked_leftover_is_deleted_by_the_next_move(self) -> None:
        self.apply()  # the layout
        os.unlink(self.H("Programs"))
        os.rmdir(self.B("apps/jetbrains"))
        os.rmdir(self.B("apps"))
        self.setup_programs()
        self.write("Bulk/apps.bulk-new" + bulk_domain.DROP_MARK + "/x", "x")  # e.g. after an older CST's repair
        self.check_recovered()

    def test_finishing_deletes_a_marked_leftover(self) -> None:
        self.setup_programs()
        self.run_crash("u_finish", "unlink", 0)  # switched, the old tree not deleted yet
        self.write("Bulk/apps.bulk-new" + bulk_domain.DROP_MARK + "/x", "x")
        self.check_recovered()
        self.assertIn("deleted the old copy", self.out)

    def test_crash_during_copy_leaves_no_trace(self) -> None:
        self.setup_programs()
        real = self.machine.copy_tree

        def copy(src: str, dst: str, nocow: bool) -> None:
            real(src, dst, nocow)
            raise Crash

        self.fake(self.machine, "copy_tree", copy)
        with self.assertRaises(Crash), contextlib.redirect_stdout(io.StringIO()):
            bulk_items.apply(self.bulk)
        self.fake(self.machine, "copy_tree", real)
        self.assertEqual(self.journals(), [])
        self.check_recovered()

    def test_crash_in_nocow_rewrite_is_undone(self) -> None:
        # AVD already linked, but holding copy-on-write files (e.g. an old
        # subvolume renamed in, or +C removed by hand).
        self.write(".android/x", "x")
        self.apply()
        self.write(".android/avd/disk.img", "disk")
        st = os.lstat(self.B("emulators/android/avd/disk.img"))
        self.nocow.discard((st.st_dev, st.st_ino))
        state, detail = bulk_items.classify(self.bulk, bulk_domain.BY_ID["avd"], {"apps"})
        self.assertEqual(state, "nocow", detail)
        self.run_crash("u_commit", "rename", 1)
        self.assertFalse(os.path.lexists(self.B("emulators/android/avd")))
        self.assertEqual(self.apply(), ([], []), self.out)
        self.assertEqual(self.read(".android/avd/disk.img"), "disk")
        self.assertEqual(self.bulk.tree.cow_data(self.B("emulators/android/avd")), (0, False))

    def test_old_subvolume_is_renamed_in(self) -> None:
        os.makedirs(self.H("Downloads/iso"))
        self.write("Downloads/iso/f.iso", "iso")
        st = os.lstat(self.H("Downloads/iso"))
        self.subvols.add((st.st_dev, st.st_ino))
        self.assertEqual(bulk_items.classify(self.bulk, bulk_domain.BY_ID["iso"], set())[0], "move-subvol")
        self.assertEqual(self.apply(), ([], []))
        self.assertLink("Downloads/iso", "iso")
        self.assertTrue(self.machine.is_subvol(self.B("iso")))  # same subvolume, now nested in Bulk
        self.assertEqual(self.read("Downloads/iso/f.iso"), "iso")

    def test_old_avd_subvolume_is_copied_into_nocow(self) -> None:
        self.write(".android/avd/disk.img", "disk")
        st = os.lstat(self.H(".android/avd"))
        self.subvols.add((st.st_dev, st.st_ino))
        self.assertEqual(bulk_items.classify(self.bulk, bulk_domain.BY_ID["avd"], set()), ("move", "subvolume"))
        self.assertEqual(self.apply(), ([], []))
        self.assertLink(".android/avd", "emulators/android/avd")
        self.assertEqual(self.bulk.tree.cow_data(self.B("emulators/android/avd")), (0, False))

    def unset_nocow(self, rel: str) -> None:
        st = os.lstat(self.B(rel))
        self.nocow.discard((st.st_dev, st.st_ino))

    def test_emulators_parent_without_nocow_is_repaired_in_place(self) -> None:
        # +C belongs to emulators/ and emulators/android too (future emulator
        # disk folders inherit it): a parent that lost it is not "ok".
        self.write(".android/x", "x")
        self.apply()
        self.write(".android/avd/disk.img", "disk")  # btrfs: inherits +C from its folder (the fake needs it set)
        st = os.lstat(self.B("emulators/android/avd/disk.img"))
        self.nocow.add((st.st_dev, st.st_ino))
        self.unset_nocow("emulators")
        self.unset_nocow("emulators/android")
        state, detail = bulk_items.classify(self.bulk, bulk_domain.BY_ID["avd"], {"apps"})
        self.assertEqual((state, detail), ("nocow", "folder ~/Bulk/emulators without +C"))
        _, text = self.report()
        self.assertIn("+C (NOCOW): yes; NO on ~/Bulk/emulators, ~/Bulk/emulators/android", text)
        self.assertEqual(self.apply(), ([], []), self.out)
        for d in ("emulators", "emulators/android", "emulators/android/avd"):
            self.assertTrue(self.machine.is_nocow(self.B(d)), d)
        self.assertEqual(self.read(".android/avd/disk.img"), "disk")  # no rewrite: data untouched in place
        self.assertEqual(self.journals(), [])
        left, text = self.report()
        self.assertEqual(left, 0, text)
        self.assertIn("+C (NOCOW): yes\n", text)

    def test_avd_without_link_is_still_checked_for_nocow(self) -> None:
        # No ~/.android yet: the AVD folder exists in ~/Bulk without its link.
        # A parent without +C or a copy-on-write file in it is not "ok" there either.
        self.apply()
        self.assertFalse(os.path.lexists(self.H(".android")))
        self.assertEqual(bulk_items.classify(self.bulk, bulk_domain.BY_ID["avd"], {"apps"}), ("ok", "nolink"))
        self.unset_nocow("emulators")
        self.write("Bulk/emulators/android/avd/disk.img", "old")  # copy-on-write (fake: no +C)
        self.assertEqual(
            bulk_items.classify(self.bulk, bulk_domain.BY_ID["avd"], {"apps"}),
            ("nocow", "1 file(s) still copy-on-write"),
        )
        left, text = self.report()
        self.assertGreater(left, 0, text)
        self.assertIn("+C (NOCOW): NO (1 copy-on-write file(s)); NO on ~/Bulk/emulators", text)
        self.assertEqual(self.apply(), ([], []), self.out)
        self.assertIn("done:", self.out)
        self.assertTrue(self.machine.is_nocow(self.B("emulators")))
        self.assertEqual(self.bulk.tree.cow_data(self.B("emulators/android/avd")), (0, False))
        self.assertEqual(self.read("Bulk/emulators/android/avd/disk.img"), "old")
        self.assertEqual(bulk_items.classify(self.bulk, bulk_domain.BY_ID["avd"], {"apps"}), ("ok", "nolink"))
        left, text = self.report()
        self.assertIn("+C (NOCOW): yes\n", text)

    def test_symlinked_emulators_gets_no_nocow_line(self) -> None:
        # ~/Bulk/emulators is a symlink: NEEDS A LOOK, and no +C reading of
        # the folders it points to (outside ~/Bulk).
        self.apply()
        self.purge_tree(self.B("emulators"))
        os.makedirs(self.H("elsewhere/android/avd"))
        os.symlink(self.H("elsewhere"), self.B("emulators"))
        state, _detail = bulk_items.classify(self.bulk, bulk_domain.BY_ID["avd"], {"apps"})
        self.assertEqual(state, "unexpected")
        _, text = self.report()
        self.assertIn("~/Bulk/emulators is a symlink", text)
        self.assertNotIn("+C (NOCOW)", text)
        self.assertEqual(self.bulk.tree.nocow_parents(self.ctx, bulk_domain.BY_ID["avd"]), [])

    def test_nocow_rewrite_also_sets_parents(self) -> None:
        self.make_avd_cow()
        self.unset_nocow("emulators")
        self.assertEqual(self.apply(), ([], []), self.out)
        self.assertTrue(self.machine.is_nocow(self.B("emulators")))
        self.assertEqual(self.bulk.tree.cow_data(self.B("emulators/android/avd")), (0, False))
        self.assertEqual(self.read(".android/avd/disk.img"), "old")

    def test_existing_cow_emulators_folder_gets_nocow(self) -> None:
        # A ~/Bulk/emulators made by hand before (copy-on-write, with other
        # data): it gets +C (only files created later are affected), nothing moves.
        self.apply()
        self.purge_tree(self.B("emulators"))
        self.write("Bulk/emulators/other/x.img", "x")
        self.assertEqual(self.apply(), ([], []), self.out)
        self.assertTrue(self.machine.is_nocow(self.B("emulators")))
        self.assertTrue(self.machine.is_nocow(self.B("emulators/android/avd")))
        self.assertFalse(self.machine.is_nocow(self.B("emulators/other")))  # not ours: left alone
        self.assertEqual(self.read("Bulk/emulators/other/x.img"), "x")

    def test_empty_old_folder_is_replaced_by_link(self) -> None:
        os.makedirs(self.H(".var/app/ai.lmstudio.lm-studio/.lmstudio/models"))
        self.assertEqual(bulk_items.classify(self.bulk, bulk_domain.BY_ID["models"], set()), ("move", "empty"))
        self.apply()
        self.assertLink(".var/app/ai.lmstudio.lm-studio/.lmstudio/models", "models")
        # LM Studio not installed: no override.
        self.assertEqual(self.flatpaks, {})

    def test_steam_library_and_override(self) -> None:
        self.flatpaks["com.valvesoftware.Steam"] = set()
        self.write(".var/app/com.valvesoftware.Steam/.local/share/Steam/steamapps/common/G/g", "game")
        self.apply()
        self.assertTrue(os.path.isdir(self.B("steam")))
        self.assertEqual(self.flatpaks["com.valvesoftware.Steam"], {self.B("steam")})
        # steamapps is never linked or moved.
        self.assertFalse(os.path.islink(self.H(".var/app/com.valvesoftware.Steam/.local/share/Steam/steamapps")))
        self.fake(bulk_items, "BIG", 1)
        self.fake(bulk_domain, "BIG", 1)  # gib() reads it there
        _, text = self.report()
        self.assertIn("of games here, in /home snapshots", text)

    def test_plan_changes_nothing(self) -> None:
        self.write("Programs/a", "a")
        self.write(".android/avd/d.img", "d")
        before = self.tree()
        left, text = self.report("plan")
        self.assertEqual(self.tree(), before)
        self.assertIn("create (a subvolume, yours)", text)
        self.assertIn("real copy into a +C folder", text)
        self.assertGreater(left, 0)

    def test_convert_plan_drops_bulk_paths(self) -> None:
        with open(self.paths.convert_plan, "w") as f:
            f.write(
                f"# header\ncopy {self.H('.cache')}\ncopy {self.H('.android/avd')}\n"
                f"copy {self.H('Downloads/iso')}\ncopy {self.H('Workspace')}\n"
            )
        self.apply()
        with open(self.paths.convert_plan) as f:
            self.assertEqual(f.read(), f"# header\ncopy {self.H('.cache')}\ncopy {self.H('Workspace')}\n")

    def test_rmtree_handles_read_only_trees(self) -> None:
        self.write("ro/a/b", "b")
        os.chmod(self.H("ro/a/b"), 0o444)
        os.chmod(self.H("ro/a"), 0o555)
        os.chmod(self.H("ro"), 0o555)
        self.user.u_rmtree(self.H("ro"))
        self.assertFalse(os.path.lexists(self.H("ro")))

    # ---- review round 2 ----
    def make_avd_cow(self) -> None:
        """AVD linked, but holding a copy-on-write file: state nocow."""
        self.write(".android/x", "x")
        self.apply()
        self.write(".android/avd/disk.img", "old")
        st = os.lstat(self.B("emulators/android/avd/disk.img"))
        self.nocow.discard((st.st_dev, st.st_ino))
        self.assertEqual(bulk_items.classify(self.bulk, bulk_domain.BY_ID["avd"], {"apps"})[0], "nocow")

    def test_nocow_rewrite_written_during_switch_is_rolled_back(self) -> None:
        self.make_avd_cow()

        def late(j: ItemJournal) -> bool:
            # A still-open fd writes the latest state into the old tree.
            with open(os.path.join(j["old"], "disk.img"), "w") as f:
                f.write("latest")
            return True

        self.fake(self.user, "u_late_write", late)
        deferred, problems = self.apply()
        self.assertEqual((deferred, problems), (["avd"], []), self.out)
        self.assertEqual(self.read(".android/avd/disk.img"), "latest")
        self.assertEqual([n for n in os.listdir(self.B("emulators/android")) if ".bulk-" in n], [])
        self.assertEqual(self.journals(), [])

    def test_written_on_both_sides_keeps_both(self) -> None:
        self.write("Programs/a", "a")

        def late(j: ItemJournal) -> bool:
            self.write("Programs/through-link", "new")  # through the fresh link, into the copy
            with open(os.path.join(j["old"], "a"), "w") as f:
                f.write("late")  # and into the old tree
            return True

        self.fake(self.user, "u_late_write", late)
        _deferred, problems = self.apply()
        self.assertEqual(problems, ["apps"], self.out)
        self.assertIn("written to on both sides", self.out)
        old = [n for n in os.listdir(self.home) if n.startswith("Programs.bulk-old-")]
        self.assertEqual(len(old), 1)
        with open(os.path.join(self.home, old[0], "a")) as f:
            self.assertEqual(f.read(), "late")
        self.assertEqual(self.read("Programs/through-link"), "new")
        self.assertEqual(self.journals(), ["journal-apps.json"])
        _left, text = self.report()
        self.assertIn("NEEDS A LOOK", text)
        # Still stuck on the next run; resolved once the old tree is deleted.
        self.fake(self.user, "u_late_write", lambda j: False)
        self.assertIn("apps", self.apply()[1])
        shutil.rmtree(os.path.join(self.home, old[0]))
        self.assertEqual(self.apply(), ([], []), self.out)
        self.assertEqual(self.journals(), [])

    def test_recreated_old_path_after_crash_is_not_deleted(self) -> None:
        self.setup_programs()
        self.run_crash("u_commit", "rename", 1)  # Programs -> old, power loss
        self.assertTrue(os.path.exists(self.paths.flag))  # the boot service will run
        os.makedirs(self.H("Programs"))  # an app recreates it
        self.write("Programs/fresh", "fresh")
        _deferred, problems = self.apply()
        self.assertIn("apps", problems, self.out)
        self.assertIn("was created again", self.out)
        old = [n for n in os.listdir(self.home) if n.startswith("Programs.bulk-old-")]
        self.assertEqual(len(old), 1)
        self.assertTrue(os.path.isfile(os.path.join(self.home, old[0], "sub/b")))
        self.assertTrue(os.path.isfile(self.B("apps.bulk-new/a")))  # the copy is kept too
        self.assertEqual(self.journals(), ["journal-apps.json"])
        # As the message says: keep what you need, delete the new folder, run again.
        shutil.rmtree(self.H("Programs"))
        self.check_recovered()

    def test_boot_recovers_without_flag(self) -> None:
        self.setup_programs()
        self.run_crash("u_commit", "rename", 1)
        os.remove(self.paths.flag)  # e.g. an older run's state
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(bulk_commands.boot(self.bulk), 0)
        self.assertLink("Programs", "apps")
        self.assertEqual(self.read("Programs/sub/b"), "b")
        self.assertEqual(self.journals(), [])

    def named_by(self, j: Mapping[str, object]) -> list[tuple[str, str, str | bytes | int]]:
        """self.tree() limited to the paths journal j names, and the journal file itself."""
        named = [p for k in ("src", "target", "new", "old", "link") if isinstance(p := j.get(k), str) and p]
        roots = [*named, self.state.jpath("apps")]
        return [t for t in self.tree() if any(t[0] == r or t[0].startswith(r + "/") for r in roots)]

    def test_a_journal_of_the_wrong_shape_is_damaged_and_kept(self) -> None:
        # Valid JSON that btrfs-bulk never writes: a list, a key missing, a key of another type,
        # an unknown kind. Recovery names it, keeps it, touches no data, and the run needs a look.
        self.setup_programs()
        self.run_crash("u_commit", "rename", 1)
        good = self.journal("apps")
        damaged: list[object] = [
            [1, 2],
            {k: v for k, v in good.items() if k != "old"},
            {**good, "stamp": "0"},
            {**good, "stamp": True},
            {**good, "kind": "steam"},
        ]
        for bad in damaged:
            with open(self.state.jpath("apps"), "w") as f:
                json.dump(bad, f)
            before = self.named_by(good)
            self.assertGreater(len(before), 3)  # the journal and the item's data
            deferred, problems = self.apply()
            self.assertIn("apps", problems, bad)
            self.assertIn(f"NEEDS A LOOK: apps: damaged journal {self.state.jpath('apps')} (unreadable", self.out)
            self.assertEqual(bulk_items.exit_status(self.bulk, deferred, problems), 1)
            self.assertEqual(self.named_by(good), before, bad)
            _, text = self.report()
            self.assertIn("apps: NEEDS A LOOK: damaged journal", text)
        self.write_journal("apps", good)
        self.check_recovered()

    def test_an_older_journal_without_the_optional_keys_still_recovers(self) -> None:
        self.setup_programs()
        self.run_crash("u_commit", "rename", 1)
        old = {k: v for k, v in self.journal("apps").items() if k not in ("stamp2", "bulk_only", "undo", "conflict")}
        self.write_journal("apps", old)
        self.check_recovered()

    def test_mount_points_with_escaped_characters(self) -> None:
        line = "36 25 0:32 / /mnt/a\\040b\\011c\\012d\\134e\\134040f rw - btrfs /dev/x rw\n"
        with mock.patch("builtins.open", mock.mock_open(read_data=line)):
            got = bulk_machine.Primitives.mounts(self.machine)
        self.assertEqual(got, ["/mnt/a b\tc\nd\\e\\040f"])

    def test_failed_recovery_is_a_problem(self) -> None:
        self.setup_programs()
        self.run_crash("u_finish", "unlink", 0)
        real = self.user.u_finish

        def fail(j: dict[str, Any]) -> None:
            raise PermissionError(13, "Permission denied", j["old"])

        self.fake(self.user, "u_finish", fail)
        _deferred, problems = self.apply()
        self.assertIn("apps", problems)
        self.assertEqual(self.journals(), ["journal-apps.json"])
        left, _ = self.report()
        self.assertGreater(left, 0)
        self.fake(self.user, "u_finish", real)
        self.check_recovered()

    def test_entries_not_owned_are_not_moved(self) -> None:
        self.write(".m2/repository/org/x.jar", "jar")
        with mock.patch.object(os, "getuid", return_value=0):  # "every file belongs to someone else"
            _deferred, problems = self.apply()
        self.assertIn("m2", problems)
        self.assertIn("sudo chown -R root:", self.out)
        self.assertFalse(os.path.islink(self.H(".m2/repository")))
        self.assertEqual(self.read(".m2/repository/org/x.jar"), "jar")
        self.assertFalse(os.path.exists(self.B("toolchains/jvm/m2/repository.bulk-new")))

    def test_empty_old_folder_next_to_filled_target_gets_the_link(self) -> None:
        self.write(".m2/repository/x.jar", "jar")
        self.apply()
        os.unlink(self.H(".m2/repository"))
        os.makedirs(self.H(".m2/repository"))
        self.assertEqual(bulk_items.classify(self.bulk, bulk_domain.BY_ID["m2"], set()), ("move", "empty"))
        self.assertEqual(self.apply(), ([], []))
        self.assertEqual(self.read(".m2/repository/x.jar"), "jar")

    def test_convert_plan_with_blank_lines(self) -> None:
        with open(self.paths.convert_plan, "w") as f:
            f.write(f"# header\n\ncopy {self.H('.android/avd')}\n   \ncopy {self.H('Workspace')}\n")
        self.assertEqual(self.apply(), ([], []), self.out)
        with open(self.paths.convert_plan) as f:
            self.assertEqual(f.read(), f"# header\n\n   \ncopy {self.H('Workspace')}\n")

    def test_cli_plan_as_user(self) -> None:
        env = dict(
            os.environ,
            BTRFS_BULK_HOME=self.home,
            BTRFS_BULK_ETC=self.paths.etc,
            BTRFS_BULK_STATE=self.paths.state,
            BTRFS_BULK_LOCK=self.paths.lock,
        )
        self.write("Programs/a", "a")
        before = self.tree()
        r = subprocess.run(
            [sys.executable, "-I", "-B", TOOL, "plan"], check=False, env=env, capture_output=True, text=True
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("~/Programs -> ~/Bulk/apps", r.stdout)
        self.assertEqual(self.tree(), before)
        r = subprocess.run(
            [sys.executable, "-I", "-B", TOOL, "bogus"], check=False, env=env, capture_output=True, text=True
        )
        self.assertEqual(r.returncode, 2)

    # ---- review round 3 ----
    def crash_after_late_write(self, through_link: str | None = None) -> None:
        """Something writes into the old tree right after the switch, then a
        kill/power loss hits before the last check finished."""
        real = self.user.u_late_write

        def late(j: ItemJournal) -> bool:
            names = os.listdir(j["old"])
            name = "disk.img" if "disk.img" in names else "a"
            with open(os.path.join(j["old"], name), "w") as f:
                f.write("late")
            if through_link is not None:
                self.write(through_link, "new")
            raise Crash

        self.fake(self.user, "u_late_write", late)
        with self.assertRaises(Crash), contextlib.redirect_stdout(io.StringIO()):
            bulk_items.apply(self.bulk)
        self.fake(self.user, "u_late_write", real)
        self.assertEqual(len(self.journals()), 1)

    def test_crash_after_late_write_is_rolled_back(self) -> None:
        self.setup_programs()
        self.crash_after_late_write()
        self.assertLink("Programs", "apps")  # the switch was complete
        self.assertIs(self.journal("apps")["bulk_only"], False)
        self.assertIn("stamp2", self.journal("apps"))
        # The repair puts the old tree back (with the late write), then moves it again.
        self.assertEqual(self.apply(), ([], []), self.out)
        self.assertIn("the old folder was written to during the switch", self.out)
        self.assertLink("Programs", "apps")
        self.assertEqual(self.read("Programs/a"), "late")
        self.assertEqual(self.read("Programs/sub/b"), "b")
        self.assertEqual(self.journals(), [])
        self.assertEqual([n for r, d, f in os.walk(self.home) for n in d + f if ".bulk-" in n], [])

    def test_crash_after_late_write_in_nocow_rewrite_is_rolled_back(self) -> None:
        self.make_avd_cow()
        self.crash_after_late_write()
        self.assertTrue(self.journal("avd")["bulk_only"])
        self.assertEqual(self.apply(), ([], []), self.out)
        self.assertIn("the old folder was written to during the switch", self.out)
        self.assertEqual(self.read(".android/avd/disk.img"), "late")
        self.assertEqual(self.bulk.tree.cow_data(self.B("emulators/android/avd")), (0, False))
        self.assertEqual(self.journals(), [])
        self.assertEqual([n for n in os.listdir(self.B("emulators/android")) if ".bulk-" in n], [])

    def test_crash_after_writes_on_both_sides_keeps_both(self) -> None:
        self.setup_programs()
        self.crash_after_late_write(through_link="Programs/through-link")
        deferred, problems = self.apply()
        self.assertEqual(problems, ["apps"], self.out)
        self.assertIn("written to on both sides", self.out)
        self.assertEqual(bulk_items.exit_status(self.bulk, deferred, problems), 1)
        old = [n for n in os.listdir(self.home) if n.startswith("Programs.bulk-old-")]
        self.assertEqual(len(old), 1)
        with open(os.path.join(self.home, old[0], "a")) as f:
            self.assertEqual(f.read(), "late")
        self.assertEqual(self.read("Programs/through-link"), "new")
        self.assertTrue(self.journal("apps")["conflict"])
        shutil.rmtree(os.path.join(self.home, old[0]))
        self.assertEqual(self.apply(), ([], []), self.out)
        self.assertEqual(self.journals(), [])

    def test_crash_with_journal_without_stamp2_keeps_both(self) -> None:
        # A journal of an older version: no stamp2, the copy's side is unknown.
        self.setup_programs()
        self.crash_after_late_write()
        j = self.journal("apps")
        del j["stamp2"]
        self.write_journal("apps", j)
        _deferred, problems = self.apply()
        self.assertEqual(problems, ["apps"], self.out)
        self.assertIn("written to on both sides", self.out)
        self.assertTrue([n for n in os.listdir(self.home) if n.startswith("Programs.bulk-old-")])

    def test_conflict_inside_bulk_does_not_block(self) -> None:
        self.make_avd_cow()

        def late(j: ItemJournal) -> bool:
            with open(os.path.join(j["old"], "disk.img"), "w") as f:
                f.write("late")
            self.write(".android/avd/new.img", "new")  # into the copy, in use now
            return True

        self.fake(self.user, "u_late_write", late)
        deferred, problems = self.apply()
        self.assertEqual(problems, ["avd"], self.out)
        self.assertTrue(self.journal("avd")["bulk_only"])
        self.assertIn("snapshots do not wait for it", self.out)
        self.assertEqual(bulk_items.exit_status(self.bulk, deferred, problems), 4)
        self.assertEqual(bulk_items.exit_status(self.bulk, ["apps"], problems), 4)
        self.assertEqual(bulk_items.exit_status(self.bulk, [], [*problems, "iso"]), 1)
        _, text = self.report()
        self.assertIn("NEEDS A LOOK", text)
        self.assertIn("snapshots do not wait for it", text)

    def keep_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = dict(
            os.environ,
            BTRFS_BULK_HOME=self.home,
            BTRFS_BULK_ETC=self.paths.etc,
            BTRFS_BULK_STATE=self.paths.state,
            BTRFS_BULK_LOCK=self.paths.lock,
        )
        return subprocess.run(
            [sys.executable, "-I", "-B", TOOL, *args], check=False, env=env, capture_output=True, text=True
        )

    def test_keep_and_unkeep(self) -> None:
        self.write(".m2/repository/x.jar", "jar")
        r = self.keep_cli("keep", "m2", "bogus")
        self.assertEqual(r.returncode, 2)
        self.assertIn("unknown item: bogus", r.stderr)
        self.assertIn("npm-cache", r.stderr)  # the list of valid ids
        self.assertFalse(os.path.exists(self.paths.keep))
        self.assertEqual(self.keep_cli("keep").returncode, 2)
        r = self.keep_cli("keep", "m2")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.keep_cli("keep", "m2").returncode, 0)  # twice: one line
        with open(self.paths.keep) as f:
            self.assertEqual([ln for ln in f.read().splitlines() if not ln.startswith("#")], ["m2"])
        with open(self.paths.keep, "a") as f:
            f.write("# my note\n  iso   # kept on purpose\n")
        os.makedirs(self.H("Downloads/iso"))
        self.write("Downloads/iso/a.iso", "iso")
        self.assertEqual(self.apply(), ([], []), self.out)
        self.assertIn("kept:", self.out)
        self.assertFalse(os.path.islink(self.H(".m2/repository")))
        self.assertFalse(os.path.islink(self.H("Downloads/iso")))
        self.assertEqual(self.read(".m2/repository/x.jar"), "jar")
        left, text = self.report()
        self.assertEqual(left, 0, text)
        self.assertIn("kept in /home (by choice)", text)
        self.assertNotIn("NEEDS A LOOK", text)
        r = self.keep_cli("unkeep", "m2")
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(self.paths.keep) as f:
            content = f.read()
        self.assertIn("# my note", content)
        self.assertIn("iso", content)
        self.assertNotIn("m2", content.replace("#", "\n#").split("#")[0])
        self.assertEqual(self.apply(), ([], []), self.out)
        self.assertLink(".m2/repository", "toolchains/jvm/m2/repository")
        self.assertFalse(os.path.islink(self.H("Downloads/iso")))

    def test_keep_a_linked_item_says_so_and_drops_the_boot_flag(self) -> None:
        self.write(".m2/repository/x.jar", "jar")
        self.write("Programs/a", "a")
        self.busy = {self.H("Programs")}
        self.apply()
        self.assertLink(".m2/repository", "toolchains/jvm/m2/repository")
        with open(self.paths.flag) as f:
            self.assertIn("apps", f.read().split())
        r = self.keep_cli("keep", "m2", "apps")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("still a link into ~/Bulk", r.stdout)
        self.assertFalse(os.path.exists(self.paths.flag))  # nothing waits for the boot any more
        _left, text = self.report()
        self.assertIn("but still a link into ~/Bulk", text)
        # JetBrains lives inside ~/Bulk/apps: it waits, with the reason.
        self.assertIn("~/Programs is kept in /home (by choice)", text)
        self.busy = set()
        self.assertEqual(self.apply(), ([], []), self.out)
        self.assertFalse(os.path.islink(self.H("Programs")))

    # ---- review round 3, second pass ----
    def test_crash_partway_through_deleting_old_tree_is_finished(self) -> None:
        # Some files of the old tree are gone already: their folders' ctimes
        # changed, which must not look like a late write (a rollback onto the
        # half-deleted tree would delete the only full copy).
        self.write("Programs/top", "top")
        for i in range(5):
            self.write(f"Programs/sub/f{i}", str(i))
        self.run_crash("u_finish", "unlink", 2)
        self.assertTrue(self.journal("apps")["finishing"])
        self.assertEqual(self.apply(), ([], []), self.out)
        self.assertIn("deleted the old copy", self.out)
        self.assertNotIn("undid", self.out)
        self.assertLink("Programs", "apps")
        self.assertEqual(self.read("Programs/top"), "top")
        for i in range(5):
            self.assertEqual(self.read(f"Programs/sub/f{i}"), str(i))
        self.assertEqual(self.journals(), [])
        self.assertEqual([n for r, d, f in os.walk(self.home) for n in d + f if ".bulk-" in n], [])

    def test_crash_partway_through_deleting_old_tree_in_nocow_rewrite(self) -> None:
        self.make_avd_cow()
        self.write(".android/avd/img3", "img3")
        for i in range(4):
            self.write(f".android/avd/a.avd/part{i}", str(i))
        self.run_crash("u_finish", "unlink", 2)
        self.assertTrue(self.journal("avd")["finishing"])
        deferred, problems = self.apply()
        self.assertEqual((deferred, problems), ([], []), self.out)
        self.assertNotIn("undid", self.out)
        self.assertEqual(self.read(".android/avd/disk.img"), "old")
        self.assertEqual(self.read(".android/avd/img3"), "img3")
        for i in range(4):
            self.assertEqual(self.read(f".android/avd/a.avd/part{i}"), str(i))
        self.assertEqual(self.bulk.tree.cow_data(self.B("emulators/android/avd")), (0, False))
        self.assertEqual([n for n in os.listdir(self.B("emulators/android")) if ".bulk-" in n], [])

    def test_crash_while_repair_deletes_old_tree_is_finished(self) -> None:
        # A journal of an older version (no "finishing"): the repair checks,
        # marks it, deletes; a second kill there is finished by the next run.
        self.write("Programs/top", "top")
        for i in range(3):
            self.write(f"Programs/sub/f{i}", str(i))
        self.run_crash("u_finish", "unlink", 0)
        j = self.journal("apps")
        del j["finishing"]
        self.write_journal("apps", j)
        self.run_crash("u_finish", "unlink", 1)
        self.assertTrue(self.journal("apps")["finishing"])
        self.assertEqual(self.apply(), ([], []), self.out)
        self.assertNotIn("undid", self.out)
        self.assertEqual(self.read("Programs/top"), "top")
        for i in range(3):
            self.assertEqual(self.read(f"Programs/sub/f{i}"), str(i))
        self.assertEqual(self.journals(), [])

    def test_kept_parent_with_data_in_child_needs_a_look(self) -> None:
        self.write("Programs/a", "a")
        r = self.keep_cli("keep", "apps")
        self.assertEqual(r.returncode, 0, r.stderr)
        # No JetBrains data in /home: it just waits.
        os.makedirs(self.H(".local/share/JetBrains/Toolbox"))
        self.assertEqual(self.apply(), ([], []), self.out)
        self.assertIn("waits:", self.out)
        # IDE builds in /home that would stay in snapshots unnoticed: a problem.
        self.write(".local/share/JetBrains/Toolbox/apps/idea/bin", "x")
        deferred, problems = self.apply()
        self.assertEqual(problems, ["jetbrains"], self.out)
        self.assertEqual(bulk_items.exit_status(self.bulk, deferred, problems), 1)
        self.assertIn("'bulk keep jetbrains' too", self.out)
        self.assertEqual(self.keep_cli("keep", "jetbrains").returncode, 0)
        self.assertEqual(self.apply(), ([], []), self.out)
        self.assertFalse(os.path.islink(self.H(".local/share/JetBrains/Toolbox/apps")))

    def test_keep_file_not_utf8_or_unreadable(self) -> None:
        self.write(".m2/repository/x.jar", "jar")
        with open(self.paths.keep, "wb") as f:
            f.write(b"m2\n# caf\xe9 note\nbad\xff\n")
        self.assertEqual(self.apply(), ([], []), self.out)
        self.assertIn("unknown item", self.out)
        self.assertFalse(os.path.islink(self.H(".m2/repository")))  # m2 still kept
        r = self.keep_cli("keep", "iso")
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(self.paths.keep, "rb") as f:
            data = f.read()
        self.assertIn(b"caf\xe9", data)  # unreadable bytes kept as they were
        self.assertIn(b"iso\n", data)
        # A folder where the file belongs: nothing is moved, and it is a problem.
        os.remove(self.paths.keep)
        os.mkdir(self.paths.keep)
        deferred, problems = self.apply()
        self.assertEqual(problems, ["bulk-keep"], self.out)
        self.assertEqual(bulk_items.exit_status(self.bulk, deferred, problems), 1)
        self.assertFalse(os.path.islink(self.H(".m2/repository")))
        _left, text = self.report()
        self.assertIn("cannot be read", text)
        r = self.keep_cli("keep", "iso")
        self.assertEqual(r.returncode, 1)
        self.assertIn("cannot update", r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_a_keep_id_with_a_blank_beside_it_moves_nothing(self) -> None:
        # str.strip() read "apps<NBSP>" as apps. Trimmed to ASCII blanks only it would be an unknown id, and
        # the item the line keeps in /home would move. Now nobody knows what is kept: nothing moves.
        self.write("Programs/a", "a")
        self.write(".m2/repository/x.jar", "jar")
        with open(self.paths.keep, "w", encoding="utf-8") as f:
            f.write("m2  # c\napps\N{NO-BREAK SPACE}\n")
        deferred, problems = self.apply()
        self.assertEqual(problems, ["bulk-keep"], self.out)
        self.assertEqual(bulk_items.exit_status(self.bulk, deferred, problems), 1)
        self.assertIn(
            f"NEEDS A LOOK: {self.paths.keep} has a line it cannot read: line 2: apps\N{NO-BREAK SPACE}: a no-break "
            "space (U+00A0) at the end of the value",
            self.out,
        )
        self.assertFalse(os.path.islink(self.H("Programs")))
        self.assertFalse(os.path.islink(self.H(".m2/repository")))
        self.assertEqual(os.listdir(self.paths.state) if os.path.isdir(self.paths.state) else [], [], "a journal")
        left, text = self.report()
        self.assertGreaterEqual(left, 1)
        self.assertIn(f"NEEDS A LOOK: {self.paths.keep} has a line it cannot read: line 2:", text)
        # The boot step goes through apply: the same NEEDS A LOOK, never the crash path.
        with open(self.paths.flag, "w") as f:
            f.write("apps\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = bulk_commands.boot(self.bulk)
        self.assertNotEqual(rc, bulk_domain.BOOT_CRASHED_EXIT, out.getvalue())
        self.assertEqual(rc, 1, out.getvalue())
        self.assertIn("has a line it cannot read", out.getvalue() + self.out)
        self.assertFalse(os.path.islink(self.H("Programs")))
        # ASCII blanks around an id are trimmed, as before.
        with open(self.paths.keep, "w", encoding="utf-8") as f:
            f.write(" m2\t # c\r\n")
        self.assertEqual(self.state.read_keep(), ({"m2"}, []))

    def test_keep_and_unkeep_refuse_a_keep_line_with_a_blank_beside_its_id(self) -> None:
        # str.strip() read "apps<NBSP>" as apps: keep said apps was kept and left the line apply cannot read,
        # unkeep deleted it. Both now refuse, naming the line, and the file keeps its bytes.
        data = "# kept\nm2\napps\N{NO-BREAK SPACE}  # c\n".encode()
        for cmd, ident in (("keep", "apps"), ("unkeep", "apps"), ("keep", "iso"), ("unkeep", "m2")):
            with self.subTest(cmd=cmd, ident=ident):
                with open(self.paths.keep, "wb") as f:
                    f.write(data)
                r = self.keep_cli(cmd, ident)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn(
                    f"btrfs-bulk: cannot update {self.paths.keep}: line 3: apps\N{NO-BREAK SPACE}  # c: a no-break "
                    "space (U+00A0) at the end of the value",
                    r.stderr,
                )
                self.assertNotIn("Traceback", r.stderr)
                self.assertNotIn("by choice", r.stdout)
                with open(self.paths.keep, "rb") as f:
                    self.assertEqual(f.read(), data)
        # ASCII blanks around an id are trimmed, as read_keep trims them.
        with open(self.paths.keep, "w", encoding="utf-8") as f:
            f.write(" m2\t # c\napps \n")
        self.assertEqual(self.keep_cli("unkeep", "apps").returncode, 0)
        self.assertEqual(self.keep_cli("keep", "m2").returncode, 0)
        with open(self.paths.keep, encoding="utf-8") as f:
            self.assertEqual(f.read(), " m2\t # c\n")

    def test_npm_cache_clean_removes_link_and_apply_repairs(self) -> None:
        self.write(".npm/_cacache/content-v2/a", "a")
        self.write(".npm/_logs/debug.log", "log")
        self.assertEqual(self.apply(), ([], []), self.out)
        self.assertLink(".npm/_cacache", "toolchains/node/npm/_cacache")
        self.assertFalse(os.path.islink(self.H(".npm/_logs")))
        # npm cache clean --force: fs.rm on the link removes the link only;
        # the next npm command fills a new real folder.
        os.unlink(self.H(".npm/_cacache"))
        self.write(".npm/_cacache/content-v2/b", "b")
        self.assertEqual(bulk_items.classify(self.bulk, bulk_domain.BY_ID["npm-cache"], {"apps"}), ("move", "stale"))
        self.assertEqual(self.apply(), ([], []), self.out)
        self.assertIn("deleting the stale copy", self.out)
        self.assertLink(".npm/_cacache", "toolchains/node/npm/_cacache")
        self.assertEqual(self.read(".npm/_cacache/content-v2/b"), "b")
        self.assertFalse(os.path.exists(self.B("toolchains/node/npm/_cacache/content-v2/a")))
        self.assertEqual(self.read(".npm/_logs/debug.log"), "log")
        # Not a pure cache (Maven's repository): data in both is still left alone.
        self.write(".m2/repository/x.jar", "jar")
        self.write(".m2/x", "x")
        os.makedirs(self.B("toolchains/jvm/m2/repository"), exist_ok=True)
        with open(self.B("toolchains/jvm/m2/repository/y.jar"), "w") as f:
            f.write("y")
        self.assertEqual(bulk_items.classify(self.bulk, bulk_domain.BY_ID["m2"], {"apps"})[0], "unexpected")

    def test_go_clean_modcache_read_only_stale_copy(self) -> None:
        self.write("go/pkg/mod/m@v1/a.go", "a")
        self.assertEqual(self.apply(), ([], []), self.out)
        os.chmod(self.B("toolchains/go/pkg/mod/m@v1"), 0o555)  # Go's module cache is read-only
        os.unlink(self.H("go/pkg/mod"))
        self.write("go/pkg/mod/m@v2/b.go", "b")
        _, text = self.report("plan")
        self.assertIn("delete the stale", text)
        self.assertEqual(self.apply(), ([], []), self.out)
        self.assertLink("go/pkg/mod", "toolchains/go/pkg/mod")
        self.assertEqual(self.read("go/pkg/mod/m@v2/b.go"), "b")
        self.assertFalse(os.path.exists(self.B("toolchains/go/pkg/mod/m@v1")))

    def test_nocow_rewrite_failure_without_journal_is_bulk_only(self) -> None:
        self.make_avd_cow()
        self.fake(self.machine, "free_bytes", lambda path: 0)
        deferred, problems = self.apply()
        self.assertEqual(problems, ["avd"], self.out)
        self.assertIn("not enough free space", self.out)
        self.assertIn("snapshots do not wait for it", self.out)
        self.assertEqual(self.journals(), [])
        self.assertEqual(bulk_items.exit_status(self.bulk, deferred, problems), 4)
        self.assertEqual(bulk_items.exit_status(self.bulk, deferred, [*problems, "iso"]), 1)

    # ---- crash and race points found by the adversarial review of recover() ----

    def test_delete_directly_in_old_top_folder_is_a_late_write(self) -> None:
        self.write("Programs/a", "a")
        self.write("Programs/lock", "L")
        real = self.user.u_late_write

        def late(j: ItemJournal) -> bool:
            os.unlink(os.path.join(j["old"], "lock"))  # an app removes its lock file
            return real(j)

        self.fake(self.user, "u_late_write", late)
        self.apply()
        # Undone: the old tree (without the lock) is back, nothing resurrected.
        self.assertFalse(os.path.islink(self.H("Programs")))
        self.assertFalse(os.path.exists(self.H("Programs/lock")))
        self.assertTrue(os.path.exists(self.H("Programs/a")))

    def test_undo_after_kill_keeps_writes_made_through_the_link(self) -> None:
        self.write("Programs/a", "a")
        self.fake(self.user, "u_late_write", lambda j: True)
        real_rb = self.user.u_rollback

        def rb(j: dict[str, Any]) -> None:
            raise Crash

        self.fake(self.user, "u_rollback", rb)
        with self.assertRaises(Crash), contextlib.redirect_stdout(io.StringIO()):
            bulk_items.apply(self.bulk)
        self.fake(self.user, "u_rollback", real_rb)
        self.assertTrue(self.journal("apps").get("undo"))
        self.write("Programs/user-work", "important")  # through the live link
        _deferred, problems = self.apply()
        self.assertIn("apps", problems)
        found = [os.path.join(r, f) for r, _, fs in os.walk(self.home) for f in fs if f == "user-work"]
        self.assertEqual(len(found), 1, found)
        self.assertTrue(os.path.exists(self.state.jpath("apps")))

    def test_journal_ids_stay_in_the_state_folder(self) -> None:
        for ident in ("apps", "steam-570", "steam-1.2"):
            self.assertEqual(os.path.dirname(self.state.jpath(ident)), os.path.dirname(self.state.jpath("apps")))
        for ident in ("", "../x", "steam-1/../../etc", "a/b", ".hidden", "steam-1..2"):
            with self.subTest(ident=ident), self.assertRaises(ValueError):
                self.state.jpath(ident)

    def test_link_removed_after_commit_keeps_the_written_copy(self) -> None:
        self.write("Programs/a", "a")
        real = self.user.u_late_write

        def boom(j: dict[str, Any]) -> bool:
            raise Crash

        self.fake(self.user, "u_late_write", boom)
        with self.assertRaises(Crash), contextlib.redirect_stdout(io.StringIO()):
            bulk_items.apply(self.bulk)
        self.fake(self.user, "u_late_write", real)
        self.write("Programs/new-work", "w")  # into the copy, through the link
        os.unlink(self.H("Programs"))  # a tool removes the link
        _deferred, problems = self.apply()
        self.assertIn("apps", problems)
        found = [os.path.join(r, f) for r, _, fs in os.walk(self.home) for f in fs if f == "new-work"]
        self.assertEqual(len(found), 1, found)
        self.assertTrue(os.path.exists(self.H("Programs/a")))

    def test_subvol_moved_then_old_path_recreated_is_not_deleted(self) -> None:
        self.write("go/pkg/mod/a", "data")
        L = self.H("go/pkg/mod")
        st = os.lstat(L)
        self.subvols.add((st.st_dev, st.st_ino))
        real = self.user.u_move_subvol

        def mv(Lp: str, Tp: str) -> None:
            if os.path.isdir(Tp):
                os.rmdir(Tp)
            os.rename(Lp, Tp)
            raise Crash

        self.fake(self.user, "u_move_subvol", mv)
        with self.assertRaises(Crash), contextlib.redirect_stdout(io.StringIO()):
            bulk_items.apply(self.bulk)
        self.fake(self.user, "u_move_subvol", real)
        self.write("go/pkg/mod/b", "new")  # go recreates the folder
        _deferred, problems = self.apply()
        self.assertIn("go-mod", problems)
        self.assertTrue(os.path.exists(self.B("toolchains/go/pkg/mod/a")))
        self.assertTrue(os.path.exists(self.H("go/pkg/mod/b")))

    def test_subvol_target_turned_into_a_symlink_is_not_followed(self) -> None:
        # Recovery runs as root on a path under the user's ~/Bulk: a symbolic
        # link there is reported (journal kept), never listed through.
        self.write("go/pkg/mod/a", "data")
        L = self.H("go/pkg/mod")
        st = os.lstat(L)
        self.subvols.add((st.st_dev, st.st_ino))

        def mv(Lp: str, Tp: str) -> None:
            if os.path.isdir(Tp):
                os.rmdir(Tp)
            os.rename(Lp, Tp)
            raise Crash

        self.fake(self.user, "u_move_subvol", mv)
        with self.assertRaises(Crash), contextlib.redirect_stdout(io.StringIO()):
            bulk_items.apply(self.bulk)
        T = self.B("toolchains/go/pkg/mod")
        os.rename(T, T + ".elsewhere")
        empty = os.path.join(self.tmp, "empty-elsewhere")
        os.mkdir(empty)
        os.symlink(empty, T)
        _deferred, problems = self.apply()
        self.assertIn("go-mod", problems)
        self.assertTrue(os.path.exists(self.state.jpath("go-mod")), "the journal stays")
        self.assertIn(f"{T} is a symbolic link (not followed)", self.out)
        self.assertTrue(os.path.islink(T))

    def test_a_partly_unreadable_tree_is_at_least_its_sum(self) -> None:
        # What du -sxb does then: the sum of what it read on stdout, exit 1.
        answers = {
            "partial": subprocess.CompletedProcess([], 1, "5368709120\t/x\n", "du: cannot read directory '/x/b'\n"),
            "whole": subprocess.CompletedProcess([], 0, "5368709120\t/x\n", ""),
            "nothing": subprocess.CompletedProcess([], 1, "", "du: cannot access '/x': No such file or directory\n"),
        }
        answer = answers["partial"]

        def du(args: Sequence[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(list(args[:2]), ["du", "-sxb"])
            return answer

        with mock.patch.object(bulk_machine.subprocess, "run", du):
            self.assertEqual(Primitives().du_bytes("/x"), bulk_domain.TreeSize(5368709120, False))
            item = next(i for i in bulk_domain.ITEMS if i.id == "apps")
            text = bulk_items.item_text(self.bulk, item, "nocow", "folder without +C")
            self.assertEqual(text, "rewrite without copy-on-write (folder without +C, at least 5.0 GiB)")
            answer = answers["whole"]
            text = bulk_items.item_text(self.bulk, item, "nocow", "folder without +C")
            self.assertEqual(text, "rewrite without copy-on-write (folder without +C, 5.0 GiB)")
            answer = answers["nothing"]
            self.assertEqual(Primitives().du_bytes("/x"), bulk_domain.TreeSize(0, False))
        self.assertEqual(bulk_domain.du_text(bulk_domain.TreeSize(0, False)), "at least 0 MiB")

    def test_entries_nofollow(self) -> None:
        d = os.path.join(self.tmp, "real")
        os.makedirs(os.path.join(d, "sub"))
        open(os.path.join(d, "f"), "w").close()
        os.symlink(d, os.path.join(self.tmp, "link"))
        tree = self.wiring.tree
        self.assertEqual(sorted(tree.entries_nofollow(d)), ["f", "sub"])
        self.assertEqual(tree.entries_nofollow(os.path.join(self.tmp, "absent")), [])
        self.assertEqual(tree.entries_nofollow(os.path.join(d, "f")), [])
        with self.assertRaises(bulk_domain.Unexpected) as cm:
            tree.entries_nofollow(os.path.join(self.tmp, "link"))
        self.assertIn("is a symbolic link (not followed)", str(cm.exception))

    def test_toolchain_targets_are_nested_and_their_parents_made_on_the_way(self) -> None:
        # toolchains/<language>/<tool>/<the folder's own name>, all copy-on-write;
        # the Android SDK is the tool itself (toolchains/android/sdk).
        tc = [i for i in bulk_domain.ITEMS if i.target.startswith("toolchains/")]
        self.assertEqual(
            sorted(i.id for i in tc),
            sorted(
                [
                    "android-sdk",
                    "m2",
                    "gradle-caches",
                    "gradle-wrapper",
                    "go-mod",
                    "rustup",
                    "rustup-tmp",
                    "rustup-downloads",
                    "cargo-registry",
                    "cargo-git",
                    "npm-cache",
                ]
            ),
        )
        self.assertEqual(bulk_domain.BY_ID["android-sdk"].target, "toolchains/android/sdk")
        for i in tc:
            self.assertFalse(i.nocow, i.id)
            if i.id == "android-sdk":
                continue
            self.assertEqual(len(i.target.split("/")), 4, i.target)
            assert i.link is not None
            self.assertEqual(os.path.basename(i.target), os.path.basename(i.link), i.id)
        # Grouped by treatment: exactly the NOCOW items live below emulators/.
        self.assertEqual(bulk_domain.NOCOW_TOP, "emulators")
        self.assertEqual([i.id for i in bulk_domain.ITEMS if i.nocow], ["avd"])
        self.assertEqual([i.id for i in bulk_domain.ITEMS if i.target.startswith("emulators/")], ["avd"])
        self.assertEqual(bulk_domain.BY_ID["avd"].target, "emulators/android/avd")
        self.assertFalse(any(i.target.split("/")[0] == "android" for i in bulk_domain.ITEMS))
        # No target lies inside another one (each would be moved into the other).
        targets = [i.target for i in bulk_domain.ITEMS]
        for a in targets:
            for b in targets:
                if a != b and b.startswith(a + "/"):
                    self.assertEqual((a, b), ("apps", "apps/jetbrains"))
        self.write(".m2/repository/org/x.jar", "jar")
        self.write(".gradle/caches/c", "c")
        self.write(".rustup/toolchains/stable/rustc", "rustc")
        self.write(".cargo/git/db/a", "git")
        self.assertEqual(self.apply(), ([], []))
        for d in (
            "toolchains",
            "toolchains/jvm",
            "toolchains/jvm/m2",
            "toolchains/jvm/gradle",
            "toolchains/go",
            "toolchains/go/pkg",
            "toolchains/rust",
            "toolchains/rust/rustup",
            "toolchains/rust/cargo",
            "toolchains/node",
            "toolchains/node/npm",
        ):
            st = os.lstat(self.B(d))
            self.assertTrue(stat.S_ISDIR(st.st_mode), d)
            self.assertEqual(stat.S_IMODE(st.st_mode), 0o755, d)
            self.assertEqual(st.st_uid, os.getuid(), d)
        self.assertLink(".m2/repository", "toolchains/jvm/m2/repository")
        self.assertLink(".gradle/caches", "toolchains/jvm/gradle/caches")
        self.assertLink(".gradle/wrapper", "toolchains/jvm/gradle/wrapper")
        self.assertLink(".cargo/git", "toolchains/rust/cargo/git")
        self.assertLink(".cargo/registry", "toolchains/rust/cargo/registry")
        self.assertEqual(self.read(".rustup/toolchains/stable/rustc"), "rustc")
        # Nothing of the move is left next to the targets (.bulk-new, .bulk-stamp).
        leftovers = [p for p, *_ in self.tree() if ".bulk-" in p]
        self.assertEqual(leftovers, [])
        before = self.tree()
        self.assertEqual(self.apply(), ([], []))
        self.assertEqual(self.tree(), before)
        left, text = self.report()
        self.assertEqual(left, 0, text)
        self.assertIn("~/.m2/repository -> ~/Bulk/toolchains/jvm/m2/repository", text)

    def test_symlink_or_file_in_a_toolchain_parent_is_untouched(self) -> None:
        self.apply()
        os.makedirs(self.H("elsewhere"))
        shutil.rmtree(self.B("toolchains/jvm"))
        os.symlink(self.H("elsewhere"), self.B("toolchains/jvm"))  # a parent is a symlink
        shutil.rmtree(self.B("toolchains/rust/cargo"))
        self.write("Bulk/toolchains/rust/cargo", "a file")  # a parent is a file
        self.write(".m2/repository/x.jar", "jar")
        self.write(".cargo/registry/index/a", "crate")
        before = self.tree()
        deferred, problems = self.apply()
        self.assertEqual(deferred, [])
        self.assertEqual(
            sorted(problems), sorted(["m2", "gradle-caches", "gradle-wrapper", "cargo-registry", "cargo-git"])
        )
        self.assertEqual(self.tree(), before)
        self.assertEqual(os.listdir(self.H("elsewhere")), [])
        _, text = self.report()
        self.assertIn("~/Bulk/toolchains/jvm is a symlink", text)
        self.assertIn("~/Bulk/toolchains/rust/cargo is a file", text)

    def test_old_toolchain_subvolume_is_renamed_into_a_nested_target(self) -> None:
        self.write("go/pkg/mod/a", "data")
        st = os.lstat(self.H("go/pkg/mod"))
        self.subvols.add((st.st_dev, st.st_ino))
        self.assertEqual(self.apply(), ([], []))
        self.assertLink("go/pkg/mod", "toolchains/go/pkg/mod")
        self.assertTrue(self.machine.is_subvol(self.B("toolchains/go/pkg/mod")))
        self.assertEqual(self.read("go/pkg/mod/a"), "data")

    # ---- the journal's format version ("v", cst_core/domain/contracts.py): an older btrfs-bulk's
    # journal (no "v") is still finished or undone; a newer one's is left alone, never read as broken.
    def journal_crashed(self) -> bytes:
        self.setup_programs()
        self.crash_after_late_write()
        with open(self.state.jpath("apps"), "rb") as f:
            return f.read()

    def files_now(self) -> list[tuple[str, list[str], list[str]]]:
        """What is there of the move of apps (the journal's src, link, new and old, and its target)."""
        j = self.journal("apps")
        tops = sorted({p for k in ("src", "target", "new", "old", "link") if isinstance(p := j.get(k), str)})
        found: list[tuple[str, list[str], list[str]]] = [(p, [kind_of(p)], []) for p in tops]
        found += [(r, sorted(d), sorted(f)) for p in tops if not os.path.islink(p) for r, d, f in os.walk(p)]
        return found

    def test_a_journal_carries_its_format_version(self) -> None:
        self.journal_crashed()
        self.assertEqual(self.journal("apps")["v"], 1)

    def test_a_journal_without_a_version_is_finished_or_undone_as_before(self) -> None:
        self.journal_crashed()
        j = self.journal("apps")
        del j["v"]  # as btrfs-bulk wrote it before the field
        self.write_journal("apps", j)
        self.assertEqual(self.apply(), ([], []), self.out)
        self.assertIn("the old folder was written to during the switch", self.out)
        self.assertEqual(self.read("Programs/a"), "late")
        self.assertEqual(self.journals(), [])

    def test_a_journal_of_a_newer_btrfs_bulk_is_left_alone(self) -> None:
        self.journal_crashed()
        j = self.journal("apps")
        j["v"] = 2
        self.write_journal("apps", j)
        with open(self.state.jpath("apps"), "rb") as f:
            raw = f.read()
        before = self.files_now()
        deferred, problems = self.apply()
        self.assertEqual(problems, ["apps"], self.out)
        self.assertEqual(bulk_items.exit_status(self.bulk, deferred, problems), 1)
        path = self.state.jpath("apps")
        self.assertIn(
            f"NEEDS A LOOK: apps: {path} is format 2 of the bulk-journal (this CST reads format 1 and older): "
            "written by a newer CST; left as it is",
            self.out,
        )
        with open(path, "rb") as f:
            self.assertEqual(f.read(), raw)
        self.assertEqual(self.files_now(), before)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertGreaterEqual(bulk_items.report_journals(self.bulk), 1)
        self.assertIn(f"apps: NEEDS A LOOK: {path} is format 2 of the bulk-journal", out.getvalue())

    def test_a_version_that_is_no_whole_number_makes_an_unreadable_journal(self) -> None:
        self.journal_crashed()
        path = self.state.jpath("apps")
        for bad in (True, "1", -1, 1.0):
            with self.subTest(bad=bad):
                j = self.journal("apps")
                j["v"] = bad
                self.write_journal("apps", j)
                self.out = ""
                self.assertEqual(self.apply()[1], ["apps"], self.out)
                self.assertIn(
                    f"NEEDS A LOOK: apps: damaged journal {path} (unreadable, or not as btrfs-bulk writes it", self.out
                )

    def test_the_writer_produces_the_checked_in_journals_exactly(self) -> None:
        # The bytes main's btrfs-bulk was shown to read (REPORT, the mixed-version proof). Each fixture
        # holds every field of its record: a field added to ItemJournal, SteamJournal or SteamPart
        # fails here, and needs that proof again.
        for ident, name, keys in (
            ("apps", "bulk-journal", ItemJournal.__required_keys__ | ItemJournal.__optional_keys__),
            ("steam-570", "bulk-journal-steam", SteamJournal.__required_keys__ | SteamJournal.__optional_keys__),
        ):
            with self.subTest(name):
                with open(os.path.join(STATE_FIXTURES, f"{name}-v0.json"), "rb") as f:
                    v0 = f.read()
                record = json.loads(v0)
                self.assertEqual(set(record), keys)
                self.state.jwrite(ident, record)
                with (
                    open(self.state.jpath(ident), "rb") as f,
                    open(os.path.join(STATE_FIXTURES, f"{name}-v1.json"), "rb") as g,
                ):
                    self.assertEqual(f.read(), g.read())
                with open(self.state.jpath(ident), "wb") as f:
                    f.write(v0)
                read = self.state.jread_item(ident) if ident == "apps" else self.state.jread_steam(ident)
                self.assertEqual(read, record)
        with open(os.path.join(STATE_FIXTURES, "bulk-journal-steam-v0.json")) as f:
            self.assertEqual(set(json.load(f)["parts"][0]), SteamPart.__required_keys__ | SteamPart.__optional_keys__)

    def test_a_real_journal_has_only_the_fields_of_its_record(self) -> None:
        # What apply writes, not only what a fixture holds: no field outside ItemJournal (and "v").
        self.journal_crashed()
        keys = ItemJournal.__required_keys__ | ItemJournal.__optional_keys__
        self.assertLessEqual(set(self.journal("apps")), keys | {"v"})


class SnapshotSeamTest(BulkBase):
    def test_btrfs_snapshot_never_gets_its_test_seam(self) -> None:
        # CST_SNAPSHOT_ROOT moves every file of btrfs-snapshot below another folder (tests only):
        # btrfs-bulk, which runs as root, never hands it on to the busy check or a conversion.
        log = os.path.join(self.tmp, "seen")
        fake = os.path.join(self.tmp, "btrfs-snapshot")
        with open(fake, "w", encoding="utf-8") as f:
            f.write(f'printf "%s %s\\n" "$1" "${{CST_SNAPSHOT_ROOT-unset}}" >>{log}\n')
        host = Host(self.paths, self.wiring.tree, lambda: fake)
        bulk = os.path.join(self.home, "Bulk")
        # The run gets this process's environment: a clean one (no BASH_ENV; SHLVL set, so the bash
        # it starts with the runner's socket as stdin reads no ~/.bashrc).
        clean = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "SHLVL": "1"}
        seam = {"CST_SNAPSHOT_ROOT": os.path.join(self.tmp, "elsewhere"), "KEPT": "1"}
        with mock.patch.dict(os.environ, {**clean, **seam}, clear=True):
            self.assertEqual(host.busy_paths([bulk], self.home), set())
            host.convert_bulk_dir(bulk)
        with open(log, encoding="utf-8") as f:
            self.assertEqual(f.read().splitlines(), ["busy unset", "convert-one unset"])
        # Everything else of the environment still goes through.
        with mock.patch.dict(os.environ, {"CST_SNAPSHOT_ROOT": "/x", "KEPT": "1"}):
            env = snapshot_env()
        self.assertEqual((env.get("KEPT"), "CST_SNAPSHOT_ROOT" in env), ("1", False))


class StateFilesDurableTest(BulkBase):
    """bulk-at-boot, bulk-keep and convert-plan decide what the boot step and
    apply do: each is replaced with its file and its folder fsynced."""

    def test_bulk_at_boot(self) -> None:
        with recorded_fsyncs() as synced:
            self.state.write_flag(["apps"])
        assert_replaced_durably(self, self.paths.flag, synced)
        with open(self.paths.flag) as f:
            self.assertEqual(f.read(), "apps\n")

    def test_bulk_keep(self) -> None:
        with recorded_fsyncs() as synced:
            self.state.edit_keep(["apps"], [])
        assert_replaced_durably(self, self.paths.keep, synced)
        self.assertEqual(self.state.read_keep(), ({"apps"}, []))

    def test_convert_plan(self) -> None:
        with open(self.paths.convert_plan, "w") as f:
            f.write(f"# header\ncopy {self.H('.android/avd')}\ncopy {self.H('Workspace')}\n")
        with recorded_fsyncs() as synced:
            self.apply()
        assert_replaced_durably(self, self.paths.convert_plan, synced)
        with open(self.paths.convert_plan) as f:
            self.assertEqual(f.read(), f"# header\ncopy {self.H('Workspace')}\n")


class GibTest(unittest.TestCase):
    """bulk shows GiB from a tenth of a GiB on (old data worth pointing out), else whole MiB."""

    def test_threshold_and_units(self) -> None:
        tenth = bulk_domain.BIG // 10 + 1
        self.assertEqual(bulk_domain.gib(tenth), "0.1 GiB")
        self.assertEqual(bulk_domain.gib(tenth - 2), "102 MiB")
        self.assertEqual(bulk_domain.gib(bulk_domain.BIG // 10), "102 MiB")  # just under a tenth
        self.assertEqual(bulk_domain.gib(3 * bulk_domain.BIG), "3.0 GiB")
        self.assertEqual(bulk_domain.gib((5 << 20) + (1 << 19)), "5 MiB")  # floored


_BAD_CP = "sys.stderr.buffer.write(b\"cp: cannot open 'src/\\xff' for reading: Permission denied\\n\")\nsys.exit(1)\n"
_BAD_SYNC = "sys.stderr.buffer.write(b\"sync: error syncing '\\xff': Input/output error\\n\")\nsys.exit(1)\n"
_BAD_FLATPAK = (
    "if sys.argv[1] == 'info':\n"
    "    sys.stdout.buffer.write(b'Ref: app/org.example.App\\xff\\n')\n"
    "    sys.exit(0)\n"
    "sys.stderr.buffer.write(b\"error: cannot write '\\xff'\\n\")\n"
    "sys.exit(1)\n"
)
_CP_TEXT = "cp: cannot open 'src/\ufffd' for reading: Permission denied"


def _flatpak_shows(path: str) -> str:
    """A flatpak whose override --show lists PATH among the app's filesystems,
    next to bytes that are not UTF-8 on stdout and a warning on stderr."""
    listed = b"[Context]\nfilesystems=/other/\xff;" + path.encode() + b";\n"
    return (
        "if sys.argv[1] == 'info':\n"
        "    sys.exit(0)\n"
        "if sys.argv[3] == '--show':\n"
        "    sys.stderr.buffer.write(b'warning: \\xff\\n')\n"
        f"    sys.stdout.buffer.write({listed!r})\n"
        "    sys.exit(0)\n"
        "sys.exit(9)\n"
    )


class ToolMessagesTest(unittest.TestCase):
    """A message of cp, sync or flatpak whose bytes are not UTF-8 is shown
    with U+FFFD in its place, through the real runner and a real child
    process; it never becomes a UnicodeDecodeError instead of the message.
    The same holds for the answers bulk parses (stat -f, du, flatpak
    override --show): what is UTF-8 in them is still read."""

    @override
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="cst-bulk-test-")
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)
        self.bin = os.path.join(self.tmp, "bin")
        os.mkdir(self.bin)
        self.machine = Primitives(SubprocessCommandRunner(base_env={"PATH": self.bin}))
        self.files = UserFiles(HomeTree(self.machine), None, self.tmp)
        self.src = os.path.join(self.tmp, "src")
        os.mkdir(self.src)
        with open(os.path.join(self.src, "a"), "w") as f:
            f.write("data\n")

    def bad_tools(self) -> None:
        python_program(self.bin, "cp", _BAD_CP)
        python_program(self.bin, "sync", _BAD_SYNC)
        python_program(self.bin, "flatpak", _BAD_FLATPAK)

    def test_copy_tree_shows_cp_message(self) -> None:
        self.bad_tools()
        dst = os.path.join(self.tmp, "dst")
        os.mkdir(dst)
        with self.assertRaises(RuntimeError) as cm:
            self.machine.copy_tree(self.src, dst, nocow=False)
        self.assertEqual(str(cm.exception), f"copy failed: {_CP_TEXT}")

    def test_copy_reflink_shows_cp_message(self) -> None:
        self.bad_tools()
        with self.assertRaises(RuntimeError) as cm:
            self.machine.copy_reflink(os.path.join(self.src, "a"), os.path.join(self.tmp, "b"))
        self.assertEqual(str(cm.exception), f"reflink copy failed: {_CP_TEXT}")

    def test_reflink_probe_keeps_its_hint(self) -> None:
        # The probe turns only a RuntimeError into its Unexpected with the hint.
        self.bad_tools()
        library = os.path.join(self.tmp, "library")
        os.mkdir(library)
        with self.assertRaises(bulk_domain.Unexpected) as cm:
            self.files.u_reflink_probe(os.path.join(self.src, "a"), library)
        self.assertEqual(
            str(cm.exception),
            "reflink of a copy-on-write file into ~/Bulk/steam failed (is ~/Bulk on another filesystem?): "
            f"reflink copy failed: {_CP_TEXT}",
        )
        self.assertFalse(os.path.lexists(os.path.join(library, ".bulk-probe")))

    def test_prepare_shows_cp_message_and_drops_the_copy(self) -> None:
        # tree_stats asks is_subvol, which runs stat -f only for an inode 256: none here.
        self.bad_tools()
        new = os.path.join(self.tmp, "new")
        with self.assertRaises(RuntimeError) as cm:
            self.files.u_prepare(self.src, new, nocow=False)
        self.assertEqual(str(cm.exception), f"copy failed: {_CP_TEXT}")
        self.assertFalse(os.path.lexists(new))

    def test_verify_content_shows_sync_message(self) -> None:
        self.bad_tools()
        with self.assertRaises(RuntimeError) as cm:
            self.files.u_verify_content(self.src, self.src, "src", 5)
        self.assertEqual(
            str(cm.exception),
            "the copy could not be written to the disk (sync: sync: error syncing '\ufffd': Input/output error)",
        )

    def test_flatpak_override_shows_its_message(self) -> None:
        self.bad_tools()
        with self.assertRaises(RuntimeError) as cm:
            self.machine.flatpak_add_fs("org.example.App", os.path.join(self.tmp, "Bulk"))
        self.assertEqual(str(cm.exception), "flatpak override failed: error: cannot write '\ufffd'")

    def test_flatpak_info_reads_only_the_return_code(self) -> None:
        self.bad_tools()
        self.assertTrue(self.machine.flatpak_installed("org.example.App"))

    def test_flatpak_step_reaches_the_override(self) -> None:
        # override --show fails with a non-UTF-8 message: no access yet, so the step adds it.
        self.bad_tools()
        app, bulk = "org.example.App", os.path.join(self.tmp, "Bulk")
        self.assertEqual(self.files.u_flatpak_state(app, bulk), "missing")
        with self.assertRaises(RuntimeError) as cm:
            self.files.u_flatpak(app, bulk)
        self.assertEqual(str(cm.exception), "flatpak override failed: error: cannot write '\ufffd'")

    def test_flatpak_show_still_read(self) -> None:
        app, bulk = "org.example.App", os.path.join(self.tmp, "Bulk")
        python_program(self.bin, "flatpak", _flatpak_shows(bulk))
        self.assertEqual(self.files.u_flatpak_state(app, bulk), "ok")
        self.assertEqual(self.files.u_flatpak(app, bulk), "ok")
        self.assertFalse(self.machine.flatpak_has_fs(app, os.path.join(self.tmp, "Other")))

    def test_du_echoes_a_non_utf8_path(self) -> None:
        # du -sxb prints the path back as it is; only the sum is read.
        for rc, size in (
            (0, bulk_domain.TreeSize(4096, complete=True)),
            (1, bulk_domain.TreeSize(4096, complete=False)),
        ):
            with self.subTest(rc=rc):
                python_program(
                    self.bin,
                    "du",
                    f"sys.stderr.buffer.write(b'du: cannot read \\xff\\n')\n"
                    f"sys.stdout.buffer.write(b'4096\\t' + sys.argv[3].encode() + b'\\xff\\n')\nsys.exit({rc})\n",
                )
                self.assertEqual(self.machine.du_bytes(self.src), size)

    def test_fs_magic_of_a_failed_stat_is_zero(self) -> None:
        for body, magic in (
            ("sys.stderr.buffer.write(b'stat: cannot read \\xff\\n')\nsys.exit(1)\n", 0),
            ("sys.stdout.write('9123683e\\n')\n", bulk_machine.BTRFS_MAGIC),
        ):
            with self.subTest(magic=magic):
                python_program(self.bin, "stat", body)
                self.assertEqual(self.machine.fs_magic(self.src), magic)

    def test_clean_run_unchanged(self) -> None:
        # Control: passes on the old code too; replace changes nothing for a clean run.
        python_program(self.bin, "cp", "sys.exit(0)\n")
        python_program(self.bin, "sync", "sys.exit(0)\n")
        dst = os.path.join(self.tmp, "dst")
        os.mkdir(dst)
        self.assertIsNone(self.machine.copy_tree(self.src, dst, nocow=False))
        self.assertIsNone(self.machine.copy_reflink(os.path.join(self.src, "a"), os.path.join(self.tmp, "b")))
        other = os.path.join(self.tmp, "other")
        os.mkdir(other)
        with open(os.path.join(other, "a"), "w") as f:
            f.write("data\n")
        self.assertEqual(self.files.u_verify_content(self.src, other, "src", 5), "")


def _u_echo(a: int, *, b: str) -> dict[str, Json]:
    return {"a": a, "b": b, "uid": os.getuid()}


def _u_refuse(path: str) -> bool:
    raise bulk_domain.Unexpected(f"{path} appeared meanwhile")


def _is_echo(v: object) -> TypeIs[dict[str, Json]]:
    return json_object(v)


class ChildResultTest(unittest.TestCase):
    """as_user's parent side: the child's JSON answer, and a result of another shape refused."""

    def test_the_answers(self) -> None:
        ok = bulk_child.child_result(b'{"ok": true}', bulk_child.is_bool)
        self.assertTrue(ok)
        self.assertIsInstance(ok, bool)
        self.assertEqual(bulk_child.child_result(b'{"ok": [1, "a"]}', bulk_child.is_list), [1, "a"])
        self.assertIsNone(bulk_child.child_result(b'{"ok": null}', bulk_child.is_none))
        with self.assertRaisesRegex(bulk_domain.Unexpected, "^gone$"):
            bulk_child.child_result(b'{"unexpected": "gone"}', bulk_child.is_bool)
        with self.assertRaisesRegex(RuntimeError, "^OSError: boom$"):
            bulk_child.child_result(b'{"error": "OSError: boom"}', bulk_child.is_bool)
        for data in (b"", b"not json", b"[1]", b'"ok"'):
            with self.subTest(data=data), self.assertRaisesRegex(RuntimeError, "^child process died$"):
                bulk_child.child_result(data, bulk_child.is_bool)

    def test_a_result_of_another_shape_is_refused(self) -> None:
        # Returned as it was before: a step's caller took "x" for its bool.
        def refused(call: Callable[[], object]) -> None:
            with self.assertRaisesRegex(RuntimeError, "result of another shape"):
                call()

        refused(lambda: bulk_child.child_result(b'{"ok": "x"}', bulk_child.is_bool))
        refused(lambda: bulk_child.child_result(b'{"ok": true}', bulk_child.is_int))
        refused(lambda: bulk_child.child_result(b'{"ok": 3}', bulk_child.is_str))
        refused(lambda: bulk_child.child_result(b'{"ok": "nope"}', bulk_child.is_flatpak_access))
        refused(
            lambda: bulk_child.child_result(
                b'{"ok": {"b64": "", "mtime": "1", "mode": 1, "uid": 0}}', bulk_child.is_user_read
            )
        )
        self.assertEqual(bulk_child.child_result(b'{"ok": "ok"}', bulk_child.is_flatpak_access), "ok")


class AsUserTest(unittest.TestCase):
    """as_user runs fn in a child process as the user (the uid and group calls faked: the run is not root)."""

    @override
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="cst-bulk-as-user-")
        self.addCleanup(shutil.rmtree, self.tmp)
        self.pw = pwd.getpwuid(os.getuid())
        for name in ("setgroups", "setresgid", "setresuid"):
            patcher = mock.patch.object(bulk_user.os, name, return_value=None)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_positional_and_keyword_arguments_reach_the_child_and_the_result_comes_back(self) -> None:
        got = as_user(self.pw, self.tmp, _is_echo, _u_echo, 7, b="x")
        self.assertEqual(got, {"a": 7, "b": "x", "uid": os.getuid()})

    def test_without_a_user_it_runs_here_with_the_same_arguments(self) -> None:
        self.assertEqual(as_user(None, self.tmp, _is_echo, _u_echo, 1, b="y")["b"], "y")

    def test_unexpected_in_the_child_is_raised_again(self) -> None:
        with self.assertRaisesRegex(bulk_domain.Unexpected, "/x appeared meanwhile"):
            as_user(self.pw, self.tmp, bulk_child.is_bool, _u_refuse, "/x")

    def test_user_files_steps_run_in_the_child_and_their_results_come_back(self) -> None:
        files = UserFiles(HomeTree(Primitives()), self.pw, self.tmp)
        made = files.mkdirs(self.tmp, "a/b", nocow=False)
        self.assertEqual(made, os.path.join(self.tmp, "a", "b"))
        self.assertTrue(os.path.isdir(made))
        pair = [os.path.join(self.tmp, "one.vdf"), os.path.join(self.tmp, "two.vdf")]
        for p in pair:
            with open(p, "wb") as f:
                f.write(b"old")
        got = files.read(pair[0])
        assert got is not None
        self.assertEqual((got["data"], got["mtime"], got["uid"]), (b"old", os.stat(pair[0]).st_mtime_ns, os.getuid()))
        self.assertIsNone(files.read(os.path.join(self.tmp, "absent.vdf")))
        mtimes = files.write_vdf_pair(
            pair, [b"old", b"old"], [os.stat(p).st_mtime_ns for p in pair], b"new", "20261117T000000", backup=False
        )
        for p in pair:
            with open(p, "rb") as f:
                self.assertEqual(f.read(), b"new")
        self.assertEqual(mtimes, [os.stat(p).st_mtime_ns for p in pair])


class BulkPathsTest(unittest.TestCase):
    def test_the_defaults_root_uses_are_the_same_files_as_under_the_real_folders(self) -> None:
        self.assertEqual(
            BulkPaths(),
            BulkPaths.under(etc="/etc/btrfs-setup", state="/var/lib/btrfs-bulk", lock="/run/btrfs-snapshot.lock"),
        )


if __name__ == "__main__":
    unittest.main()
