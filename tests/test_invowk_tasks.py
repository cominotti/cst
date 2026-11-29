# SPDX-License-Identifier: MPL-2.0
"""Unit tests for dev/CI invowk tasks in cst.invowkmod/invowkfile.cue."""

from __future__ import annotations

from fnmatch import fnmatch
import json
from pathlib import Path
import re
import subprocess
import tempfile
import tomllib
from typing import ClassVar, Final, TypedDict, override
import unittest

from tests.repo_files import REPO
from tests.test_workflow_audit import CI, INVOWKFILE, task_block, task_script

_STUB_SCRIPT = """#!/usr/bin/env python3
import json
import os
import sys

exe = os.path.basename(sys.argv[0])
stdin_data = sys.stdin.read() if (exe == "invowk" and sys.argv[1:3] == ["tui", "filter"]) else None
log_path = os.environ["CST_TASK_STUB_LOG"]
with open(log_path, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"exe": exe, "argv": sys.argv[1:], "stdin": stdin_data}) + "\\n")

if exe == "docker" and sys.argv[1:3] == ["image", "inspect"]:
    sys.exit(int(os.environ.get("CST_DOCKER_INSPECT_RC", "0")))
if exe == "git" and sys.argv[1:2] == ["ls-files"]:
    sys.stdout.write(os.environ.get("CST_GIT_FILES", ""))
    sys.exit(0)
if exe == "invowk" and sys.argv[1:2] == ["tui"]:
    rc = int(os.environ.get("CST_TUI_RC", "0"))
    if rc == 0:
        sys.stdout.write(os.environ.get("CST_TUI_OUT", ""))
    sys.exit(rc)
sys.exit(0)
"""


class _StubCall(TypedDict):
    exe: str
    argv: list[str]
    stdin: str | None


_INVOWK_MIN_VERSION: Final = "0.20.0"
_SETUP_INVOWK_ACTION: Final = ".github/actions/setup-invowk/action.yml"
_INVOWKMOD_CUE: Final = "cst.invowkmod/invowkmod.cue"

_PASSTHROUGH_CST_TASKS: Final[tuple[str, ...]] = (
    "cst doctor",
    "cst status",
    "cst perf",
    "cst sync plan",
)

_UNPRIVILEGED_TASKS: Final[tuple[str, ...]] = (
    "check",
    "fmt",
    "test unit",
    "test arch",
    "test affected",
    "test module",
    "test pick",
    "test docs",
    "test license",
    "fix license",
    "fix budgets",
    "test lint",
    "test pylint",
    "test types",
    "test workflows",
    "test coverage",
    "test mbt",
    "test mutation",
    "test quint",
    "test e2e list",
    "test all",
    "cst doctor",
    "cst perf",
    "cst sync plan",
)

_ORCHESTRATING_CMDS: Final[dict[str, tuple[str, ...]]] = {
    "check": ("test lint", "test pylint", "test types", "test workflows", "test unit"),
    "test affected": ("test mbt",),
    "test pick": ("test module",),
    "test e2e pick": ("test e2e tier1",),
    "test all": ("check",),
}

_WATCHED_DEV_TASKS: Final[tuple[str, ...]] = (
    "test arch",
    "test affected",
    "test module",
    "test docs",
    "test license",
    "test lint",
    "test pylint",
    "test types",
)

_TIMEOUT_TASKS: Final[tuple[str, ...]] = (
    "check",
    "test unit",
    "test arch",
    "test affected",
    "test coverage",
    "test mbt",
    "test mutation",
    "test quint",
    "test e2e tier1",
    "test e2e pick",
    "test e2e tier2",
    "test all",
    "ci uv-audit",
    "ci fast-gates",
    "ci pin-invowk",
)

_UNRESTRICTED_TASKS: Final[tuple[str, ...]] = (
    "ci audit",
    "ci uv-audit",
    "ci fast-gates",
    "ci pin-invowk",
    "test e2e tier1",
    "test e2e pick",
    "test e2e tier2",
    "cst status",
)

_TASK_NAME_RE: Final = re.compile(r'^\t\tname:\s*"([^"]+)"\s*$', re.MULTILINE)
_STANDALONE_UNPRIVILEGED_RE: Final = re.compile(r'\{\s*alternatives:\s*\[\s*"unprivileged"\s*\]\s*,?\s*\}')


def _task_header_lines(cue: str, name: str) -> str:
    """Return uncommented lines of a task block before its top-level implementations key."""
    block = task_block(cue, name)
    assert block is not None, f"missing task {name!r} in {INVOWKFILE}"
    parts = re.split(r"^\t\timplementations:\s*", block, maxsplit=1, flags=re.MULTILINE)
    assert len(parts) == 2, f"missing implementations block in task {name!r}"
    return "\n".join(line for line in parts[0].splitlines() if not line.lstrip().startswith("//"))


def _bracket_block(header: str, key: str) -> str:
    """Return the bracketed `<key>: [...]` slice of a task header, or empty string."""
    match = re.search(rf"^\s*{re.escape(key)}:\s*\[", header, re.MULTILINE)
    if match is None:
        return ""
    start = match.end() - 1
    depth = 0
    for idx in range(start, len(header)):
        ch = header[idx]
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return header[start : idx + 1]
    raise AssertionError(f"unclosed {key} list in task header: {header!r}")


def _parse_semver(text: str) -> tuple[int, int, int]:
    parts = text.split(".")
    assert len(parts) == 3, f"expected X.Y.Z SemVer, got {text!r}"
    return int(parts[0]), int(parts[1]), int(parts[2])


def _load_task(name: str) -> str:
    cue = (Path(REPO) / INVOWKFILE).read_text(encoding="utf-8")
    script = task_script(cue, name)
    assert script is not None, f"missing task {name!r} in {INVOWKFILE}"
    return script


def _read_calls(log_path: Path) -> list[_StubCall]:
    out: list[_StubCall] = []
    if not log_path.exists():
        return out
    for line in log_path.read_text(encoding="utf-8").splitlines():
        raw = json.loads(line)
        assert isinstance(raw, dict)
        exe = raw["exe"]
        argv = raw["argv"]
        stdin = raw.get("stdin")
        assert isinstance(exe, str)
        assert isinstance(argv, list) and all(isinstance(item, str) for item in argv)
        assert stdin is None or isinstance(stdin, str)
        out.append({"exe": exe, "argv": argv, "stdin": stdin})
    return out


class FastGatesTaskTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.script = _load_task("ci fast-gates")
        tmp = tempfile.TemporaryDirectory(prefix="cst-fast-gates-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        self.bin_dir = self.root / "bin"
        self.repo.mkdir()
        self.bin_dir.mkdir()
        self.log_path = self.root / "calls.jsonl"
        for tool in ("docker", "invowk"):
            path = self.bin_dir / tool
            path.write_text(_STUB_SCRIPT, encoding="utf-8")
            path.chmod(0o755)

    def _run_task(self, *, inspect_rc: str = "0", **env: str) -> list[_StubCall]:
        if self.log_path.exists():
            self.log_path.unlink()
        proc_env = {
            "PATH": f"{self.bin_dir}:/usr/bin:/bin",
            "HOME": str(self.root),
            "CST_TASK_STUB_LOG": str(self.log_path),
            "CST_DOCKER_INSPECT_RC": inspect_rc,
            **env,
        }
        proc = subprocess.run(
            ["bash", "-c", self.script],
            cwd=self.repo,
            env=proc_env,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return _read_calls(self.log_path)

    def test_default_skips_build_mounts_ro_and_runs_check_only(self) -> None:
        calls = self._run_task(inspect_rc="0")
        self.assertEqual([c["argv"][:2] for c in calls], [["image", "inspect"], ["run", "--rm"]])
        run_argv = calls[1]["argv"]
        self.assertIn(f"{self.repo}:/repo:ro", run_argv)
        self.assertIn(f"{self.bin_dir / 'invowk'}:/usr/local/bin/invowk:ro", run_argv)
        self.assertNotIn(f"{self.repo}:/repo:z", run_argv)
        if Path("/sys/fs/selinux/enforce").exists() or Path("/run/host/sys/fs/selinux/enforce").exists():
            idx = run_argv.index("--security-opt")
            self.assertEqual(run_argv[idx + 1], "label=disable")
        self.assertEqual(run_argv[-1], "false")
        self.assertIn("invowk cmd check", run_argv[-3])

    def test_mbt_and_jobs_flags(self) -> None:
        calls = self._run_task(INVOWK_FLAG_MBT="true", INVOWK_FLAG_JOBS="4")
        run_argv = calls[1]["argv"]
        self.assertIn("CST_TEST_JOBS=4", run_argv)
        self.assertEqual(run_argv[-1], "true")
        self.assertIn("invowk cmd test mbt --profile ci", run_argv[-3])

    def test_rebuild_forces_no_cache_build(self) -> None:
        calls = self._run_task(INVOWK_FLAG_REBUILD="true")
        self.assertEqual(
            calls[0]["argv"],
            ["build", "--no-cache", "-t", "cst-ci-fast-gates:local", "-f", "tests/ci/fast-gates.Dockerfile", "."],
        )

    def test_missing_image_builds_automatically(self) -> None:
        calls = self._run_task(inspect_rc="1")
        self.assertEqual([c["argv"][0] for c in calls], ["image", "build", "run"])
        self.assertEqual(
            calls[1]["argv"],
            ["build", "-t", "cst-ci-fast-gates:local", "-f", "tests/ci/fast-gates.Dockerfile", "."],
        )

    def test_dockerfile_uv_pin_matches_ci_workflow(self) -> None:
        ci_text = (Path(REPO) / CI).read_text(encoding="utf-8")
        ci_ver = re.search(r"astral-sh/setup-uv@[^\n]+\n\s+with:\n\s+version:\s*'([^']+)'", ci_text)
        ci_sha = re.search(r"checksum:\s*'([0-9a-f]{64})'", ci_text)
        self.assertIsNotNone(ci_ver)
        self.assertIsNotNone(ci_sha)
        assert ci_ver is not None and ci_sha is not None

        df_text = (Path(REPO) / "tests" / "ci" / "fast-gates.Dockerfile").read_text(encoding="utf-8")
        df_ver = re.search(r"^ARG UV_VERSION=([^\s]+)$", df_text, re.MULTILINE)
        df_sha = re.search(r"^ARG UV_SHA256=([0-9a-f]{64})$", df_text, re.MULTILINE)
        self.assertIsNotNone(df_ver)
        self.assertIsNotNone(df_sha)
        assert df_ver is not None and df_sha is not None

        self.assertEqual(df_ver.group(1), ci_ver.group(1))
        self.assertEqual(df_sha.group(1), ci_sha.group(1))


class CstWrapperAndPickerTasksTest(unittest.TestCase):
    _cue_text: ClassVar[str]

    @classmethod
    @override
    def setUpClass(cls) -> None:
        cls._cue_text = (Path(REPO) / INVOWKFILE).read_text(encoding="utf-8")

    @override
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="cst-picker-tasks-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        self.bin_dir = self.root / "bin"
        self.repo.mkdir()
        self.bin_dir.mkdir()
        self.log_path = self.root / "calls.jsonl"
        for tool in ("git", "invowk"):
            path = self.bin_dir / tool
            path.write_text(_STUB_SCRIPT, encoding="utf-8")
            path.chmod(0o755)
        cst_stub = self.repo / "cst"
        cst_stub.write_text(_STUB_SCRIPT, encoding="utf-8")
        cst_stub.chmod(0o755)
        e2e_dir = self.repo / "tests" / "e2e"
        e2e_dir.mkdir(parents=True)
        (e2e_dir / "run.py").write_text(
            "print('Tier 1 (2 tests):')\nprint('  test_a [cpu, doctor]')\nprint('  test_b [btrfs, cpu]')\n",
            encoding="utf-8",
        )

    def _run_named(self, name: str, *args: str, **env: str) -> list[_StubCall]:
        if self.log_path.exists():
            self.log_path.unlink()
        script = task_script(self._cue_text, name)
        assert script is not None, f"missing task {name!r} in {INVOWKFILE}"
        proc_env = {
            "PATH": f"{self.bin_dir}:/usr/bin:/bin",
            "HOME": str(self.root),
            "CST_TASK_STUB_LOG": str(self.log_path),
            **env,
        }
        proc = subprocess.run(
            ["bash", "-c", script, "invowk-task", *args],
            cwd=self.repo,
            env=proc_env,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return _read_calls(self.log_path)

    def test_cst_passthrough_wrappers_forward_args_verbatim(self) -> None:
        self.assertEqual([c["argv"] for c in self._run_named("cst doctor")], [["doctor"]])
        self.assertEqual(
            [c["argv"] for c in self._run_named("cst doctor", "--", "--brief", "--help")],
            [["doctor", "--", "--brief", "--help"]],
        )
        self.assertEqual([c["argv"] for c in self._run_named("cst status")], [["status"]])
        self.assertEqual(
            [c["argv"] for c in self._run_named("cst status", "--unknown", "with space", "")],
            [["status", "--unknown", "with space", ""]],
        )
        self.assertEqual([c["argv"] for c in self._run_named("cst perf")], [["perf"]])
        self.assertEqual(
            [c["argv"] for c in self._run_named("cst perf", "--axis", "memory,io", "--compact", "--json")],
            [["perf", "--axis", "memory,io", "--compact", "--json"]],
        )
        self.assertEqual([c["argv"] for c in self._run_named("cst sync plan")], [["sync", "plan"]])
        self.assertEqual(
            [c["argv"] for c in self._run_named("cst sync plan", "--include-risky", "--overwrite-modified", "--help")],
            [["sync", "plan", "--include-risky", "--overwrite-modified", "--help"]],
        )

    def test_test_pick_runs_selected_module_and_exits_zero_on_cancel(self) -> None:
        git_files = "vm/tests/test_vm.py\nbtrfs/tests/test_cache.py\n"
        calls = self._run_named(
            "test pick",
            CST_GIT_FILES=git_files,
            CST_TUI_OUT="btrfs.tests.test_cache\n",
        )
        self.assertEqual(calls[0]["argv"], ["ls-files", "*test_*.py"])
        self.assertEqual(calls[1]["argv"][:2], ["tui", "filter"])
        self.assertEqual(calls[1]["stdin"], "btrfs.tests.test_cache\nvm.tests.test_vm\n")
        self.assertEqual(calls[2]["argv"], ["cmd", "test", "module", "btrfs.tests.test_cache"])

        cancelled = self._run_named("test pick", CST_GIT_FILES=git_files, CST_TUI_RC="1")
        self.assertEqual(len(cancelled), 2)

    def test_test_e2e_pick_joins_tags_forwards_flags_and_handles_cancel(self) -> None:
        calls = self._run_named(
            "test e2e pick",
            CST_TUI_OUT="btrfs\ncpu\n",
            INVOWK_FLAG_KEEP_LOGS="true",
            INVOWK_FLAG_REBUILD="true",
            INVOWK_FLAG_JOBS="2",
        )
        self.assertEqual(
            calls[0]["argv"],
            ["tui", "choose", "--no-limit", "--title", "Pick Tier 1 E2E tag(s)", "btrfs", "cpu", "doctor"],
        )
        self.assertEqual(
            calls[1]["argv"],
            ["cmd", "test", "e2e", "tier1", "--tag", "btrfs,cpu", "--keep_logs", "--rebuild", "--jobs", "2"],
        )

        cancelled = self._run_named("test e2e pick", CST_TUI_RC="1")
        self.assertEqual(len(cancelled), 1)

    def test_test_e2e_list_runs_tier1_list_tests_and_forwards_filters(self) -> None:
        (self.repo / "tests" / "e2e" / "run.py").write_text(
            "import json, os, sys\n"
            "with open(os.environ['CST_TASK_STUB_LOG'], 'a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps({'exe': 'run.py', 'argv': sys.argv[1:], 'stdin': None}) + '\\n')\n",
            encoding="utf-8",
        )
        self.assertEqual([c["argv"] for c in self._run_named("test e2e list")], [["--tier", "1", "--list-tests"]])
        filtered = self._run_named(
            "test e2e list",
            INVOWK_FLAG_MATCH="test_02,test_157",
            INVOWK_FLAG_TAG="btrfs,cpu",
        )
        self.assertEqual(
            [c["argv"] for c in filtered],
            [["--tier", "1", "--list-tests", "--match", "test_02,test_157", "--tag", "btrfs,cpu"]],
        )


class InvowkModulePolicyTest(unittest.TestCase):
    def test_invowk_version_matches_setup_action(self) -> None:
        invowkmod_text = (Path(REPO) / _INVOWKMOD_CUE).read_text(encoding="utf-8")
        invowkfile_text = (Path(REPO) / INVOWKFILE).read_text(encoding="utf-8")
        action_text = (Path(REPO) / _SETUP_INVOWK_ACTION).read_text(encoding="utf-8")

        ver_re = re.compile(r'^invowk_version:\s*">=(\d+\.\d+\.\d+)"\s*$', re.MULTILINE)
        mod_match = ver_re.search(invowkmod_text)
        file_match = ver_re.search(invowkfile_text)
        default_match = re.search(r"^\s+default:\s*'v(\d+\.\d+\.\d+)'\s*$", action_text, re.MULTILINE)

        self.assertIsNotNone(mod_match, f"missing invowk_version in {_INVOWKMOD_CUE}")
        self.assertIsNotNone(file_match, f"missing invowk_version in {INVOWKFILE}")
        self.assertIsNotNone(default_match, f"missing default version in {_SETUP_INVOWK_ACTION}")
        assert mod_match is not None and file_match is not None and default_match is not None

        mod_ver = mod_match.group(1)
        file_ver = file_match.group(1)
        action_ver = default_match.group(1)

        self.assertEqual(mod_ver, file_ver)
        self.assertGreaterEqual(_parse_semver(mod_ver), _parse_semver(_INVOWK_MIN_VERSION))
        self.assertGreaterEqual(_parse_semver(action_ver), _parse_semver(mod_ver))
        self.assertIn(f"v{action_ver}/amd64)", action_text)
        self.assertIn(f"v{action_ver}/arm64)", action_text)

    def test_cst_wrappers_use_passthrough_without_flags_or_args(self) -> None:
        cue = (Path(REPO) / INVOWKFILE).read_text(encoding="utf-8")
        for task_name in _PASSTHROUGH_CST_TASKS:
            with self.subTest(task=task_name):
                header = _task_header_lines(cue, task_name)
                self.assertRegex(header, re.compile(r"^\s*passthrough:\s*true\s*$", re.MULTILINE), msg=task_name)
                self.assertNotRegex(header, re.compile(r"^\s*(?:flags|args)\s*:", re.MULTILINE), msg=task_name)

    def test_every_task_has_explicit_privilege_policy(self) -> None:
        cue = (Path(REPO) / INVOWKFILE).read_text(encoding="utf-8")
        all_tasks = _TASK_NAME_RE.findall(cue)
        self.assertEqual(len(all_tasks), len(set(all_tasks)), "duplicate task names in invowkfile.cue")
        self.assertEqual(set(_UNPRIVILEGED_TASKS) & set(_UNRESTRICTED_TASKS), set())
        self.assertEqual(set(all_tasks), set(_UNPRIVILEGED_TASKS) | set(_UNRESTRICTED_TASKS))

        for task_name in _UNPRIVILEGED_TASKS:
            with self.subTest(task=task_name, policy="unprivileged"):
                caps = _bracket_block(_task_header_lines(cue, task_name), "capabilities")
                self.assertRegex(caps, _STANDALONE_UNPRIVILEGED_RE, msg=task_name)
        for task_name in _UNRESTRICTED_TASKS:
            with self.subTest(task=task_name, policy="unrestricted"):
                header = _task_header_lines(cue, task_name)
                self.assertNotIn("unprivileged", header, msg=task_name)

    def test_every_task_uses_explicit_env_inherit_allow(self) -> None:
        cue = (Path(REPO) / INVOWKFILE).read_text(encoding="utf-8")
        self.assertNotIn("SSH_AUTH_SOCK", cue)
        self.assertIn('"GITHUB_ACTIONS"', cue)
        self.assertIn('"TZ"', cue)
        self.assertIn('"XDG_DATA_DIRS"', cue)
        for task_name in ("test workflows", "ci uv-audit"):
            block = task_block(cue, task_name)
            assert block is not None
            self.assertNotIn("_env_uv_cache", block, msg=task_name)
        for task_name in ("test e2e tier1", "test e2e pick", "test e2e tier2"):
            block = task_block(cue, task_name)
            assert block is not None
            self.assertNotIn("CST_TEST_JOBS", block, msg=task_name)
        for task_name in _TASK_NAME_RE.findall(cue):
            with self.subTest(task=task_name):
                block = task_block(cue, task_name)
                assert block is not None
                self.assertRegex(block, re.compile(r'^\s*env_inherit_mode:\s*"allow"\s*$', re.MULTILINE), msg=task_name)
                self.assertRegex(block, re.compile(r"^\s*env_inherit_allow:\s*", re.MULTILINE), msg=task_name)

    def test_audit_tasks_run_at_info_severity(self) -> None:
        cue = (Path(REPO) / INVOWKFILE).read_text(encoding="utf-8")
        self.assertIn("invowk audit --severity info cst.invowkmod", task_script(cue, "check") or "")
        self.assertIn("invowk audit --format json --severity info cst.invowkmod", task_script(cue, "ci audit") or "")

    def test_orchestrators_and_tools_declare_depends_on(self) -> None:
        cue = (Path(REPO) / INVOWKFILE).read_text(encoding="utf-8")
        for task_name, wanted_cmds in _ORCHESTRATING_CMDS.items():
            with self.subTest(task=task_name):
                cmds_block = _bracket_block(_task_header_lines(cue, task_name), "cmds")
                for subcmd in wanted_cmds:
                    self.assertIn(f'"{subcmd}"', cmds_block, msg=f"{task_name} missing depends_on.cmds {subcmd!r}")
        for task_name in (
            "check",
            "test unit",
            "test arch",
            "test docs",
            "test license",
            "fix license",
            "test lint",
            "test coverage",
            "test mbt",
            "test all",
        ):
            with self.subTest(task=task_name, check="git-tool"):
                tools_block = _bracket_block(_task_header_lines(cue, task_name), "tools")
                self.assertIn('"git"', tools_block, msg=f"{task_name} missing depends_on.tools 'git'")
        self.assertIn('"invowk"', _bracket_block(_task_header_lines(cue, "ci audit"), "tools"))
        affected_tools = _bracket_block(_task_header_lines(cue, "test affected"), "tools")
        self.assertIn('"git"', affected_tools)
        self.assertIn('"invowk"', affected_tools)
        e2e_list_header = _task_header_lines(cue, "test e2e list")
        self.assertNotIn('"docker"', e2e_list_header)
        self.assertNotIn('"containers"', e2e_list_header)
        self.assertIn('"internet"', _bracket_block(_task_header_lines(cue, "ci uv-audit"), "capabilities"))
        self.assertIn('"internet"', _bracket_block(_task_header_lines(cue, "ci pin-invowk"), "capabilities"))

    def test_flags_args_timeouts_and_watch_policies(self) -> None:
        cue = (Path(REPO) / INVOWKFILE).read_text(encoding="utf-8")
        for task_name in ("test unit", "test affected", "test mbt", "test e2e tier1", "test e2e pick", "ci fast-gates"):
            with self.subTest(task=task_name, check="jobs-validation"):
                self.assertRegex(
                    _task_header_lines(cue, task_name),
                    re.compile(r'name:\s*"jobs".*validation:\s*"\^\[0-9\]\+\$"'),
                )
        self.assertRegex(
            _task_header_lines(cue, "test mbt"),
            re.compile(r'name:\s*"profile".*validation:\s*"\^\(dev\|ci\|nightly\)\$"'),
        )
        self.assertRegex(
            _task_header_lines(cue, "test mbt"),
            re.compile(r'name:\s*"examples".*validation:\s*"\^\[0-9\]\+\$"'),
        )
        self.assertRegex(
            _task_header_lines(cue, "test mbt"),
            re.compile(r'name:\s*"seed".*validation:\s*"\^\[0-9\]\+\$"'),
        )
        self.assertRegex(
            _task_header_lines(cue, "test mutation"),
            re.compile(r'name:\s*"timeout".*validation:\s*"\^\[1-9\]\[0-9\]\*\$"'),
        )
        self.assertRegex(
            _task_header_lines(cue, "test e2e tier1"),
            re.compile(r'name:\s*"shard".*validation:\s*"\^\[1-9\]\[0-9\]\*/\[1-9\]\[0-9\]\*\$"'),
        )
        self.assertRegex(
            _task_header_lines(cue, "test coverage"),
            re.compile(r'name:\s*"out".*validation:\s*"\^/"'),
        )
        self.assertRegex(
            _task_header_lines(cue, "ci pin-invowk"),
            re.compile(r'name:\s*"version".*validation:\s*"\^v'),
        )
        self.assertIn('".github/**"', _task_header_lines(cue, "test arch"))
        lint_header = _task_header_lines(cue, "test lint")
        self.assertIn('"btrfs/btrfs-stall-watch"', lint_header)
        self.assertIn('"tests/uv-dev"', lint_header)
        for task_name in _TIMEOUT_TASKS:
            with self.subTest(task=task_name, check="timeout"):
                block = task_block(cue, task_name)
                assert block is not None
                self.assertRegex(block, re.compile(r'^\s*timeout:\s*"\d+[mh]"', re.MULTILINE), msg=task_name)
        for task_name in _WATCHED_DEV_TASKS:
            with self.subTest(task=task_name, check="watch"):
                self.assertRegex(_task_header_lines(cue, task_name), re.compile(r"^\s*watch:\s*\{", re.MULTILINE))

    def test_watch_python_covers_extensionless_entrypoints_and_arch_watch(self) -> None:
        cue = (Path(REPO) / INVOWKFILE).read_text(encoding="utf-8")
        watch_python_match = re.search(r"^_watch_python:\s*(\[.*?\])", cue, re.MULTILINE | re.DOTALL)
        assert watch_python_match is not None, f"missing _watch_python in {INVOWKFILE}"
        watch_python_patterns = re.findall(r'"([^"]+)"', watch_python_match.group(1))
        self.assertIn("**/*.py", watch_python_patterns)
        self.assertIn("pyproject.toml", watch_python_patterns)
        ruff_cfg = tomllib.loads((Path(REPO) / "pyproject.toml").read_text(encoding="utf-8"))
        for py_entry in ruff_cfg["tool"]["ruff"]["extend-include"]:
            with self.subTest(python_entrypoint=py_entry):
                self.assertTrue(
                    any(fnmatch(py_entry, pat) for pat in watch_python_patterns),
                    msg=f"_watch_python misses extensionless Python entrypoint {py_entry!r}",
                )
        for task_name in ("test arch", "test affected", "test module", "test pylint", "test types"):
            with self.subTest(task=task_name, check="watch-python"):
                self.assertIn("_watch_python", _task_header_lines(cue, task_name))
        arch_header = _task_header_lines(cue, "test arch")
        for pattern in ('"**/*.md"', '"**/*.sh"', '"**/*.bash"', '"cst.invowkmod/**"', '".github/**"'):
            self.assertIn(pattern, arch_header)


if __name__ == "__main__":
    unittest.main()
