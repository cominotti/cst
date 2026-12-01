# SPDX-License-Identifier: MPL-2.0
"""Unit tests for managing `GOTMPDIR` in `~/.config/go/env` via `cst toolchains config`."""

from __future__ import annotations

import os
import sys

_CHECKOUT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _CHECKOUT not in sys.path:
    sys.path.insert(0, _CHECKOUT)

from toolchains.domain import common as tcd_common
from toolchains.domain import go_env as tcd_go_env
from toolchains.tests.test_prune_rust_build import Base

sys.dont_write_bytecode = True


class GoEnvConfigTest(Base):
    def _go_env_path(self) -> str:
        return os.path.join(self.home, tcd_go_env.GO_ENV_REL)

    def _conf_path(self) -> str:
        return os.path.join(self.home, tcd_common.CONF_REL)

    def test_plan_apply_idempotent_and_preserves_other_keys(self) -> None:
        os.makedirs(os.path.dirname(self._go_env_path()), exist_ok=True)
        with open(self._go_env_path(), "w", encoding="utf-8") as fh:
            fh.write("# Go env\nGOPRIVATE=example.com\n")

        rc, plan = self.run_main("config", "plan")
        self.assertEqual(rc, 0, plan)
        self.assertIn("~/.config/go/env", plan)
        self.assertIn("GOTMPDIR=/tmp", plan)
        with open(self._go_env_path(), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "# Go env\nGOPRIVATE=example.com\n")

        rc, out = self.run_main("config", "apply")
        self.assertEqual(rc, 0, out)
        self.assertIn("GOTMPDIR=/tmp", out)
        with open(self._go_env_path(), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "# Go env\nGOPRIVATE=example.com\nGOTMPDIR=/tmp\n")

        rc, again = self.run_main("config", "apply")
        self.assertEqual(rc, 0, again)
        self.assertIn("GOTMPDIR=/tmp already set", again)

    def test_never_overwrites_foreign_gotmpdir_and_undo_removes_only_csts(self) -> None:
        os.makedirs(os.path.dirname(self._go_env_path()), exist_ok=True)
        with open(self._go_env_path(), "w", encoding="utf-8") as fh:
            fh.write("  GOTMPDIR=/var/home/danilo/Scratchpad/go-tmp\n")

        rc, plan = self.run_main("config", "plan")
        self.assertEqual(rc, 0, plan)
        self.assertIn("GOTMPDIR=/var/home/danilo/Scratchpad/go-tmp is yours: left as it is", plan)

        rc, apply_out = self.run_main("config", "apply")
        self.assertEqual(rc, 0, apply_out)
        with open(self._go_env_path(), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "  GOTMPDIR=/var/home/danilo/Scratchpad/go-tmp\n")

        # GO_GOTMPDIR=off also leaves custom user value intact.
        os.makedirs(os.path.dirname(self._conf_path()), exist_ok=True)
        with open(self._conf_path(), "w", encoding="utf-8") as fh:
            fh.write("GO_GOTMPDIR=off\n")
        rc, off_out = self.run_main("config", "apply")
        self.assertEqual(rc, 0, off_out)
        with open(self._go_env_path(), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "  GOTMPDIR=/var/home/danilo/Scratchpad/go-tmp\n")

        # When GOTMPDIR=/tmp was written by CST, GO_GOTMPDIR=off removes only that line
        # and does not split lines on U+2028.
        with open(self._go_env_path(), "w", encoding="utf-8") as fh:
            fh.write("GOPRIVATE=a\u2028b\nGOTMPDIR=/tmp\n")
        rc, rm_plan = self.run_main("config", "plan")
        self.assertEqual(rc, 0, rm_plan)
        self.assertIn("remove CST's GOTMPDIR=/tmp", rm_plan)
        rc, rm_out = self.run_main("config", "apply")
        self.assertEqual(rc, 0, rm_out)
        self.assertIn("removed:", rm_out)
        with open(self._go_env_path(), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "GOPRIVATE=a\u2028b\n")

    def test_bad_settings_leaves_go_env_untouched(self) -> None:
        os.makedirs(os.path.dirname(self._conf_path()), exist_ok=True)
        with open(self._conf_path(), "w", encoding="utf-8") as fh:
            fh.write("GO_GOTMPDIR=relative\n")
        rc, plan = self.run_main("config", "plan")
        self.assertEqual(rc, 0, plan)
        self.assertIn("settings could not be read: left as it is", plan)
        rc, out = self.run_main("config", "apply")
        self.assertEqual(rc, 0, out)
        self.assertFalse(os.path.exists(self._go_env_path()))

    def test_invalid_go_gotmpdir_setting_refused(self) -> None:
        for bad in ("relative/tmp", "/", "bad\nline"):
            with self.assertRaises(tcd_common.ConfigError, msg=bad):
                tcd_common.parse_go_gotmpdir(bad)
        self.assertEqual(tcd_common.parse_go_gotmpdir(" off "), "")
        self.assertEqual(tcd_common.parse_go_gotmpdir("/tmp/"), "/tmp")
