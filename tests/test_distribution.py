# SPDX-License-Identifier: MPL-2.0
"""Distribution gate: what `install` writes works where it is written.

For INSTALL_MANIFEST (cst_core/domain/install.py), the one list of installed
files:
- the manifest and the repository agree: every source exists, and every
  file that looks installable is in the manifest or named as checkout-only;
- every python-entry's zipapp is self-contained: each import of each member
  (function-level ones too, by AST) is the standard library or a package in
  the archive, and no member loads code from a file path at run time;
- modes let the runner read (and run) the file;
- every entry belongs to a component COMPONENTS knows (with the command
  that installs it again), of its own module, with one owner per component;
- where an entry has a known safe help mode, its zipapp runs it from `/`
  with `/usr/bin/python3 -I` and no PYTHONPATH (exit as expected, no
  ImportError), staged under a temporary root;
- every file a shell script sources is named by a `# shellcheck source=`
  line and exists in the checkout;
- every shell file of the checkout (tests/shell_files.py, the list
  `invowk cmd test lint` lints) is a known kind: an installed shell
  program, a setup entry point or sourced library, a checkout-only
  executable or an E2E script, and parses with bash -n.

Nothing here touches the machine: zipapps are built in memory or staged
under temporary folders.
"""

import ast
from collections.abc import Mapping, Sequence
import io
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Final
import unittest
import zipfile

from cst_core.adapters.zipapp import build_python_zipapp
from cst_core.domain.imports import imported_modules, loads_code_by_path
from cst_core.domain.install import (
    CHECKOUT_ONLY_EXECUTABLES,
    CHECKOUT_ONLY_FILES,
    COMPONENTS,
    GENERATED_COMPONENTS,
    INSTALL_MANIFEST,
    SETUP_ENTRYPOINTS,
    ArtifactKind,
    InstallEntry,
    Owner,
    python_entry_srcs,
)
from cst_core.domain.values import OctalMode
from tests.duplication import is_shell
from tests.repo_files import REPO, repo_files
from tests.shell_files import SHELL_TEST_SCRIPTS, shell_files
from tests.test_workflow_audit import INVOWKFILE, INVOWKMOD_DIR, module_script_files

SYSTEM_PYTHON: Final = "/usr/bin/python3"

# A safe help mode per python-entry: argv that returns before the program
# touches the machine (read from each main()), and the exit status it gives.
# An entry without one is checked statically only.
HELP_MODES: Final[dict[str, tuple[tuple[str, ...], int]]] = {
    "btrfs/btrfs-bulk": (("--help",), 2),
    "btrfs/btrfs-iocost": (("--help",), 0),
    "btrfs/btrfs-snapshot-core": (("--help",), 0),
    "btrfs/btrfs-snapshot-runtime": (("--help",), 2),
    "btrfs/btrfs-stall-monitord": (("--help",), 0),
    "cpu/cpu-irq": (("--help",), 0),
    "btrfs/btrfs-stall-report": (("--help",), 0),
    "btrfs/cst-pending-alerts": (("--help",), 2),
    "btrfs/docker-gc": (("--help",), 2),
    "btrfs/docker-volumes-nocow": (("--help",), 2),
    "cpu/cpu-power": (("--help",), 0),
    "cpu/cpu-watch": (("--help",), 2),
    "cpu/game-profile": (("--help",), 2),
    "cpu/vm-pin": (("--help",), 2),
    "bluetooth/bt-ldac-watch": (("--help",), 0),
    "btrfs/btrfs-cache-offload": (("help",), 0),
    "desktop/cst-desktop": (("help",), 0),
    "toolchains/cst-toolchains": (("help",), 0),
    "vm/cst-vm": (("help",), 0),
}

# Repository folders and names that hold installable files: anything under
# them must be a manifest source (or checkout-only, with a reason).
_INSTALLABLE_DIRS: Final = ("/units/", "/sysctl/", "/tmpfiles/", "/snapshots/")
_INSTALLABLE_SUFFIXES: Final = (".in", ".conf", ".ini", ".rules", ".service", ".timer", ".slice", ".mount")
_NOT_SHIPPED_PREFIXES: Final = ("tests/", ".github/", "docs/", f"{INVOWKMOD_DIR}/")
_INVOWK_SCRIPTS_PREFIX: Final = f"{INVOWKMOD_DIR}/scripts/"


def _is_production(rel: str) -> bool:
    return not rel.startswith(_NOT_SHIPPED_PREFIXES) and "/tests/" not in rel


def _stdlib(name: str) -> bool:
    top = name.split(".", 1)[0]
    return top in sys.stdlib_module_names or top == "__future__"


def zipapp_import_problems(src: str, data: bytes) -> list[str]:
    """Imports in the zipapp of `src` that neither the stdlib nor the archive provides."""
    problems: list[str] = []
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        names = zf.namelist()
        provided = {n.split("/", 1)[0] for n in names if "/" in n} | {
            n[: -len(".py")] for n in names if "/" not in n and n.endswith(".py")
        }
        for member in names:
            if not member.endswith(".py"):
                continue
            text = zf.read(member).decode("utf-8")
            for mod in sorted(imported_modules(text, member)):
                top = mod.split(".", 1)[0]
                if not _stdlib(mod) and top not in provided:
                    problems.append(f"{src}: {member} imports {mod}, which the zipapp does not hold")
            problems.extend(
                f"{src}: {member}:{line} loads code from a file path (invisible to the bundle)"
                for line in loads_code_by_path(text, member)
            )
    return problems


def mode_problems(e: InstallEntry) -> list[str]:
    """Problems with the entry's mode for its runner."""
    bits = e.mode.bits
    need = 0o5 if e.kind in ("python-entry", "shell") else 0o4  # r-x for programs, r-- for the rest
    shift = 6 if e.runner == e.owner else 0  # the owner's bits, else everyone's
    if (bits >> shift) & need != need:
        return [f"{e.src}: mode {bits:04o} does not let {e.runner} {'run' if need == 0o5 else 'read'} {e.dest}"]
    return []


def component_problems[K: str](
    manifest: Sequence[InstallEntry], components: Mapping[K, str], generated: Mapping[K, Owner]
) -> list[str]:
    """What is wrong with the components: every entry's is known, every one has a file (or is declared
    in generated, the components of generated text only, and then has none), all of one module with
    that module's refresh command, and one owner each."""
    used = {e.component for e in manifest}
    problems = [f"{c}: a manifest component COMPONENTS does not know" for c in sorted(used - set(components))]
    problems += [
        f"{c}: a component no manifest entry belongs to" for c in sorted(set(components) - used - set(generated))
    ]
    problems += [f"{c}: generated only, but not in COMPONENTS" for c in sorted(set(generated) - set(components))]
    problems += [f"{c}: generated only, but the manifest has files of it" for c in sorted(set(generated) & used)]
    for name, refresh in components.items():
        module = name.split(":", 1)[0]
        entries = [e for e in manifest if e.component == name]
        if not refresh.startswith(f"cst {module} "):
            problems.append(f"{name}: refreshed by {refresh!r}, not a command of {module}")
        if name in generated and not entries:
            continue  # no manifest file to check: its owner is the declared one
        # The component is a part of one module, and the command that refreshes it is that module's.
        if {e.module for e in entries} != {module}:
            problems.append(f"{name}: files of {sorted({e.module for e in entries})}, not of {module}")
        # One installer call per component: root and user files never share one (the user's are
        # written by a process running as the user).
        if len({e.owner for e in entries}) != 1:
            problems.append(f"{name}: {len({e.owner for e in entries})} owners: {[e.src for e in entries]}")
    return problems


def manifest_completeness_problems(files: list[str]) -> list[str]:
    """Sources missing from the repository, and installable-looking files missing from the manifest."""
    srcs = {e.src for e in INSTALL_MANIFEST}
    problems = [f"manifest source missing: {s}" for s in sorted(srcs) if not os.path.isfile(os.path.join(REPO, s))]
    for rel in files:
        if not _is_production(rel) or rel in srcs or rel in CHECKOUT_ONLY_FILES:
            continue
        if rel in SETUP_ENTRYPOINTS or rel in CHECKOUT_ONLY_EXECUTABLES:
            continue
        path = os.path.join(REPO, rel)
        looks = any(d in "/" + rel for d in _INSTALLABLE_DIRS) or rel.endswith(_INSTALLABLE_SUFFIXES)
        executable = os.access(path, os.X_OK) and not os.path.isdir(path)
        if looks or executable:
            problems.append(f"{rel}: installable-looking file in neither INSTALL_MANIFEST nor a checkout-only list")
    return problems


_SOURCE_LINE = re.compile(r"^\s*(?:source|\.)\s+\S")
_DIRECTIVE = re.compile(r"#\s*shellcheck\s+source=(\S+)")


def invowk_script_problems(cue: str, files: Sequence[str], repo: str = REPO) -> tuple[set[str], list[str]]:
    """Validate `script: {file: ...}` references in invowkfile.cue against `cst.invowkmod/scripts/`.

    Returns `(valid_script_paths, problems)`: every referenced file must stay under
    `cst.invowkmod/scripts/` and exist as a regular file on disk, and every shell file
    under `cst.invowkmod/scripts/` must be referenced by a task.
    """
    problems: list[str] = []
    valid_refs: set[str] = set()
    scripts_root = (Path(repo) / _INVOWK_SCRIPTS_PREFIX).resolve()
    mod_root = (Path(repo) / INVOWKMOD_DIR).resolve()
    for ref in sorted(module_script_files(cue)):
        rel = ref.removeprefix(f"{INVOWKMOD_DIR}/")
        if not rel or rel.startswith("/"):
            problems.append(f"{INVOWKFILE}: script file {rel!r} must be a relative path under scripts/")
            continue
        raw_candidate = mod_root / rel
        if raw_candidate.is_symlink():
            problems.append(f"{INVOWKFILE}: script file {rel!r} must not be a symlink")
            continue
        candidate = raw_candidate.resolve()
        try:
            rel_to_scripts = candidate.relative_to(scripts_root)
        except ValueError:
            problems.append(f"{INVOWKFILE}: script file {rel!r} escapes {_INVOWK_SCRIPTS_PREFIX}")
            continue
        repo_rel = f"{_INVOWK_SCRIPTS_PREFIX}{rel_to_scripts.as_posix()}"
        if not candidate.is_file():
            problems.append(f"{INVOWKFILE}: script file {repo_rel} does not exist")
            continue
        valid_refs.add(repo_rel)
    problems.extend(
        f"{rel}: unreferenced script under {_INVOWK_SCRIPTS_PREFIX}"
        for rel in files
        if rel.startswith(_INVOWK_SCRIPTS_PREFIX) and rel not in valid_refs
    )
    return valid_refs, problems


def source_problems(rel: str, text: str) -> list[str]:
    """`source`/`.` lines without a `# shellcheck source=` naming an existing file."""
    problems: list[str] = []
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if not _SOURCE_LINE.match(line):
            continue
        prev = lines[i - 1] if i else ""
        m = _DIRECTIVE.search(prev)
        if m is None:
            problems.append(f"{rel}:{i + 1}: sources a file without a '# shellcheck source=PATH' line above it")
        elif not os.path.isfile(os.path.join(REPO, m.group(1))):
            problems.append(f"{rel}:{i + 1}: sources {m.group(1)}, which is not in the checkout")
    return problems


class DistributionGateTest(unittest.TestCase):
    def test_manifest_and_repository_agree(self) -> None:
        problems = manifest_completeness_problems(repo_files())
        self.assertEqual(problems, [], "\n".join(problems))

    def test_checker_flags_an_unlisted_unit(self) -> None:
        self.assertTrue(manifest_completeness_problems(["cpu/units/new.service"]))
        self.assertEqual(manifest_completeness_problems(["cpu/README.md"]), [])

    def test_every_python_entry_zipapp_is_self_contained(self) -> None:
        problems: list[str] = []
        for e in python_entry_srcs():
            problems.extend(zipapp_import_problems(e.src, build_python_zipapp(REPO, e.src)))
        self.assertEqual(problems, [], "\n".join(problems))

    def test_every_managed_by_line_reaches_the_zipapp(self) -> None:
        # `grep managed-by` on an installed program names who installed it: the line in the
        # entry's first comment lines (after the shebang and the license header) is copied
        # in front of the archive. A longer header above it would push it out of reach.
        marked: list[str] = []
        problems: list[str] = []
        for e in python_entry_srcs():
            head: list[bytes] = []
            for line in Path(REPO, e.src).read_bytes().splitlines(keepends=True)[1:]:
                if not line.startswith(b"#"):
                    break
                head.append(line)
            managed = [line for line in head if line.startswith(b"# managed-by:")]
            if not managed:
                continue
            marked.append(e.src)
            preamble = build_python_zipapp(REPO, e.src).split(b"PK\x03\x04", 1)[0]
            if managed[0] not in preamble:
                problems.append(f"{e.src}: {managed[0]!r} is not in front of the zipapp")
        self.assertEqual(problems, [], "\n".join(problems))
        self.assertIn("bluetooth/bt-ldac-watch", marked)
        self.assertIn("toolchains/cst-toolchains", marked)

    def test_import_checker_sees_function_level_and_path_loads(self) -> None:
        tmp = tempfile.mkdtemp(prefix="cst-dist-")
        self.addCleanup(shutil.rmtree, tmp)
        Path(tmp, "cst_core").mkdir()
        Path(tmp, "cst_core", "__init__.py").write_text("")
        Path(tmp, "x").mkdir()
        Path(tmp, "x", "tool").write_text(
            "def main():\n    import notbundled.sub\n    import importlib.machinery\n"
            "    importlib.machinery.SourceFileLoader('m', '/repo/m')\n"
        )
        problems = zipapp_import_problems("x/tool", build_python_zipapp(tmp, "x/tool"))
        self.assertEqual(len(problems), 2, problems)

    def test_modes_let_the_runner_use_the_file(self) -> None:
        problems = [p for e in INSTALL_MANIFEST for p in mode_problems(e)]
        self.assertEqual(problems, [], "\n".join(problems))
        bad = InstallEntry(
            "m/x", "/usr/local/bin/x", OctalMode(0o750), Owner.ROOT, ArtifactKind.SHELL, Owner.USER, "m:x"
        )
        self.assertTrue(mode_problems(bad))

    def test_every_entry_has_a_known_component_and_every_component_a_refresh_command(self) -> None:
        problems = component_problems(INSTALL_MANIFEST, COMPONENTS, GENERATED_COMPONENTS)
        self.assertEqual(problems, [], "\n".join(problems))

    def test_component_problems_reports_planted_components(self) -> None:
        # The gate on planted inputs: one manifest file of m:x, and components around it.
        manifest = (
            InstallEntry(
                "m/x", "/usr/local/bin/x", OctalMode(0o755), Owner.ROOT, ArtifactKind.SHELL, Owner.ROOT, "m:x"
            ),
        )
        known = {"m:x": "cst m install"}
        cases: dict[str, tuple[dict[str, str], dict[str, Owner], str | None]] = {
            "a component of generated files only, declared": ({"m:gen": "cst m install"}, {"m:gen": Owner.USER}, None),
            "a component with no file, not declared": (
                {"m:gen": "cst m install"},
                {},
                "m:gen: a component no manifest",
            ),
            "declared, but it has a manifest file": ({}, {"m:x": Owner.ROOT}, "m:x: generated only, but the manifest"),
            "declared, but not in COMPONENTS": ({}, {"m:gen": Owner.ROOT}, "m:gen: generated only, but not in"),
            "declared, refreshed by another module": (
                {"m:gen": "cst n install"},
                {"m:gen": Owner.ROOT},
                "m:gen: refreshed",
            ),
        }
        for label, (more, generated, want) in cases.items():
            with self.subTest(label):
                problems = component_problems(manifest, {**known, **more}, generated)
                if want is None:
                    self.assertEqual(problems, [])
                else:
                    self.assertTrue(any(p.startswith(want) for p in problems), problems)

    def test_help_modes_name_python_entries(self) -> None:
        self.assertLessEqual(set(HELP_MODES), {e.src for e in python_entry_srcs()})

    @unittest.skipUnless(os.access(SYSTEM_PYTHON, os.X_OK), "needs /usr/bin/python3")
    def test_python_entries_run_their_help_from_root_without_the_checkout(self) -> None:
        stage = tempfile.mkdtemp(prefix="cst-dist-run-")
        self.addCleanup(shutil.rmtree, stage)
        for e in python_entry_srcs():
            if e.src not in HELP_MODES:
                continue
            argv, rc = HELP_MODES[e.src]
            dest = os.path.join(stage, e.src.replace("/", "_"))
            Path(dest).write_bytes(build_python_zipapp(REPO, e.src))
            os.chmod(dest, e.mode.bits)
            with self.subTest(src=e.src):
                r = subprocess.run(
                    [SYSTEM_PYTHON, "-I", dest, *argv],
                    check=False,
                    capture_output=True,
                    text=True,
                    cwd="/",
                    env={"PATH": "/usr/bin:/bin", "HOME": stage, "LC_ALL": "C.UTF-8"},
                    stdin=subprocess.DEVNULL,
                    timeout=60,
                )
                self.assertNotRegex(r.stderr, r"ImportError|ModuleNotFoundError|Traceback", r.stderr)
                self.assertEqual(r.returncode, rc, r.stdout + r.stderr)
                # argparse names a zipapp "python3 ARCHIVE" unless the program sets prog=.
                self.assertNotRegex(r.stdout + r.stderr, r"(?m)^usage: python", "usage names the program")

    @unittest.skipUnless(os.access(SYSTEM_PYTHON, os.X_OK), "needs /usr/bin/python3")
    def test_an_installed_entry_finds_its_siblings_at_their_installed_dests(self) -> None:
        # btrfs-bulk runs btrfs-snapshot: from a zipapp, the installed one, not a path inside the archive.
        stage = tempfile.mkdtemp(prefix="cst-dist-sibling-")
        self.addCleanup(shutil.rmtree, stage)
        dest = os.path.join(stage, "btrfs-bulk")
        Path(dest).write_bytes(build_python_zipapp(REPO, "btrfs/btrfs-bulk"))
        # What main() does with the entry's __file__, run from the archive's own copy of the package.
        main_file = os.path.join(dest, "__main__.py")
        probe = (
            f"import sys; sys.path.insert(0, {dest!r})\n"
            "from btrfs.bulk.wiring import Wiring\n"
            f"print(Wiring.from_environment({main_file!r}).snapshot_program())"
        )
        r = subprocess.run(
            [SYSTEM_PYTHON, "-I", "-c", probe],
            check=False,
            capture_output=True,
            text=True,
            cwd="/",
            env={"PATH": "/usr/bin:/bin"},
            stdin=subprocess.DEVNULL,
        )
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "/usr/local/sbin/btrfs-snapshot"), r.stderr)

    def test_shell_files_source_only_checkout_files(self) -> None:
        problems: list[str] = []
        shell = [e.src for e in INSTALL_MANIFEST if e.kind == "shell"]
        # bash -n: test_every_shell_file_is_known_and_parses, on every shell file.
        for rel in sorted(set(shell) | SETUP_ENTRYPOINTS):
            problems.extend(source_problems(rel, Path(REPO, rel).read_text(encoding="utf-8")))
        # An installed shell program runs without the checkout: it may source nothing of CST.
        for rel in shell:
            for i, line in enumerate(Path(REPO, rel).read_text(encoding="utf-8").splitlines()):
                if _SOURCE_LINE.match(line):
                    problems.append(f"{rel}:{i + 1}: an installed shell program sources a file")
        self.assertEqual(problems, [], "\n".join(problems))

    def test_every_shell_file_is_known_and_parses(self) -> None:
        installed = {e.src for e in INSTALL_MANIFEST if e.kind == "shell"}
        cue = Path(REPO, INVOWKFILE).read_text(encoding="utf-8")
        files = shell_files()
        invowk_scripts, script_problems = invowk_script_problems(cue, files)
        known = installed | SETUP_ENTRYPOINTS | CHECKOUT_ONLY_EXECUTABLES | SHELL_TEST_SCRIPTS | invowk_scripts
        problems = list(script_problems)
        problems += [
            f"{rel}: a shell file of no known kind: add it to INSTALL_MANIFEST (kind shell), SETUP_ENTRYPOINTS "
            "or CHECKOUT_ONLY_EXECUTABLES (cst_core/domain/install.py), or SHELL_TEST_SCRIPTS (tests/shell_files.py)"
            for rel in files
            if rel not in known
        ]
        problems += [
            f"{rel}: in SHELL_TEST_SCRIPTS but not a shell file" for rel in sorted(SHELL_TEST_SCRIPTS - set(files))
        ]
        for rel in files:
            r = subprocess.run(
                ["bash", "-n", os.path.join(REPO, rel)],
                check=False,
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
            )
            if r.returncode != 0:
                problems.append(f"{rel}: bash -n: {r.stderr.strip()}")
        self.assertEqual(problems, [], "\n".join(problems))
        # Every shell kind in the lists is found by the inventory (a lint list cannot miss one).
        missing = sorted(rel for rel in installed | SETUP_ENTRYPOINTS | invowk_scripts if rel not in files)
        self.assertEqual(missing, [], "shell entries tests/shell_files.py does not find")

    def test_invowk_script_problems_checks_refs_missing_escapes_and_orphans(self) -> None:
        tmp = tempfile.mkdtemp(prefix="cst-invowk-scripts-")
        self.addCleanup(shutil.rmtree, tmp)
        scripts_dir = Path(tmp, _INVOWK_SCRIPTS_PREFIX)
        scripts_dir.mkdir(parents=True)
        (scripts_dir / "ok.sh").write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")
        (scripts_dir / "orphan.sh").write_text("#!/usr/bin/env bash\necho orphan\n", encoding="utf-8")
        (scripts_dir / "alias.sh").symlink_to("ok.sh")
        cue = (
            "cmds: [\n"
            '\t{name: "ok", implementations: [{script: {file: "scripts/ok.sh"}}]},\n'
            '\t{name: "alias", implementations: [{script: {file: "scripts/alias.sh"}}]},\n'
            '\t{name: "missing", implementations: [{script: {file: "scripts/missing.sh"}}]},\n'
            '\t{name: "escape", implementations: [{script: {file: "../escape.sh"}}]},\n'
            '\t{name: "abs", implementations: [{script: {file: "/tmp/abs.sh"}}]},\n'
            "]\n"
        )
        valid, problems = invowk_script_problems(
            cue,
            [f"{_INVOWK_SCRIPTS_PREFIX}ok.sh", f"{_INVOWK_SCRIPTS_PREFIX}orphan.sh"],
            repo=tmp,
        )
        self.assertEqual(valid, {f"{_INVOWK_SCRIPTS_PREFIX}ok.sh"})
        self.assertEqual(len(problems), 5, problems)
        self.assertTrue(any("must not be a symlink" in p for p in problems), problems)
        self.assertTrue(any("scripts/missing.sh does not exist" in p for p in problems), problems)
        self.assertTrue(any("escapes" in p for p in problems), problems)
        self.assertTrue(any("must be a relative path" in p for p in problems), problems)
        self.assertTrue(any("unreferenced script" in p for p in problems), problems)

    def test_shell_detection(self) -> None:
        tmp = tempfile.mkdtemp(prefix="cst-shell-")
        self.addCleanup(shutil.rmtree, tmp)
        for name, first in (
            ("a", "#!/usr/bin/env bash"),
            ("b", "#!/usr/bin/bash"),
            ("c", "#!/bin/sh"),
            ("d", "# shellcheck shell=bash"),
            ("e", "#!/usr/bin/python3 -I"),
            ("f.bash", ""),
            ("g", "# a comment"),
        ):
            Path(tmp, name).write_text(first + "\n:\n")
        self.assertEqual([n for n in sorted(os.listdir(tmp)) if is_shell(n, tmp)], ["a", "b", "c", "d", "f.bash"])

    def test_source_checker(self) -> None:
        self.assertTrue(source_problems("x.sh", 'source "$DIR/a.bash"\n'))
        self.assertTrue(source_problems("x.sh", '# shellcheck source=no/such.bash\n. "$DIR/a"\n'))
        self.assertEqual(source_problems("x.sh", '# shellcheck source=cst-link.bash\nsource "$D/cst-link.bash"\n'), [])

    def test_entry_sources_parse(self) -> None:
        for e in python_entry_srcs():
            with self.subTest(src=e.src):
                ast.parse(Path(REPO, e.src).read_text(encoding="utf-8"), filename=e.src)


if __name__ == "__main__":
    unittest.main()
