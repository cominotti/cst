# SPDX-License-Identifier: MPL-2.0
"""Unit tests for the vm module: vm/cst-vm (what a domain definition is
made of, backup with its refusals, the manifest and the world-readable
index, list, status) and the shell frontend vm-setup.sh.

Nothing reaches the real host: virsh, cp, rpm and rpm-ostree are stubs in a
scratch bin folder first in PATH (cp hands the copy to the real cp without
--reflink, since scratch folders are rarely btrfs), the backup folder, the
index and the swtpm folder are scratch paths (CST_VM_*), and backup runs as
the user (CST_VM_NONROOT_OK).

Run from the repository root (-B: no __pycache__ in the repository):
    python3 -I -B -m unittest discover -s vm/tests -t . -v
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, redirect_stderr
from dataclasses import replace
import datetime
import errno
import io
import json
import os
import re
import shlex
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
from typing import Protocol, override
import unittest
from unittest import mock
import xml.etree.ElementTree as ET

from cst_core.adapters import SystemctlAdapter, nocow as inode_attrs
from cst_core.adapters.zipapp import build_python_zipapp
from cst_core.domain.dispatch import MODULE_BY_NAME
from cst_core.domain.errors import Refused, Usage
from cst_core.domain.files import OwnedState, UnitFileState
from cst_core.ports import CommandFailed, CommandResult, DecodeErrors, OutputMode, StdinMode, UnitName
from tests.probes import NoUnitQueries
from tests.probes import assert_replaced_durably, bytes_program, recorded_fsyncs
from vm import adapters as vm_adapters, cli as vm_cli, domain as vm_domain
from vm.adapters import backup as vm_adapters_backup, images as vm_adapters_images
from vm.domain import tune as vm_domain_tune
from vm.domain.backup import BootedDeployment
from vm import application as vm_application, wiring as vm_wiring
from vm.application import backup as vm_application_backup
from vm.cli import (
    backup as vm_cli_backup,
    nocow as vm_cli_nocow,
    status as vm_cli_status,
    timer as vm_cli_timer,
    tune as vm_cli_tune,
)

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
# A VM backup index as cst vm writes it (tests/fixtures/state-formats).
INDEX_FIXTURE = os.path.join(
    os.path.dirname(os.path.dirname(HERE)), "tests", "fixtures", "state-formats", "vm-index-v1.json"
)
VM_DIR = os.path.dirname(HERE)
TOOL = os.path.join(VM_DIR, "cst-vm")
REPO = os.path.dirname(VM_DIR)
SETUP = os.path.join(REPO, "vm-setup.sh")
UUID = "ff2515e6-3708-42be-be94-d4356f12bfc2"
NOW = 1794100000
# The machine's paths (no CST_VM_* variable): a test moves the one it needs with replace().
PATHS = vm_wiring.vm_paths({})


class FakeCommands:
    """A VmCommandsPort over a fake virsh function (args, timeout, detach) -> (rc, stdout, stderr)."""

    def __init__(self, virsh: Callable[..., tuple[int, str, str]]) -> None:
        self.fake = virsh

    def virsh(self, args: Sequence[str], timeout: int, *, detach: bool | None) -> tuple[int, str, str]:
        return self.fake(*args, timeout=timeout, detach=detach)

    def define(self, text: str) -> tuple[int, str, str]:
        """virsh define FILE of the fake, with text in a temporary file (as VmCommands.define)."""
        with tempfile.NamedTemporaryFile("w", prefix="cst-vm-test-", suffix=".xml") as f:
            f.write(text)
            f.flush()
            return self.fake("define", f.name, timeout=60, detach=None)

    def package_versions(self) -> dict[str, str]:
        raise AssertionError("tune reads no package version")

    def detached(self) -> AbstractContextManager[None]:
        raise AssertionError("tune runs nothing detached")

    def booted_deployment(self) -> BootedDeployment | None:
        raise AssertionError("tune reads no deployment")


class _NoCommands:
    """A runner that refuses every command: a test that reaches the real virsh fails."""

    def run(self, argv: Sequence[str], **_: object) -> CommandResult:
        raise AssertionError(f"a test ran a real command: {list(argv)}")

    def call(self, *args: str, **_: object) -> CommandResult:
        raise AssertionError(f"a test ran the real virsh: {list(args)}")


def no_real_commands() -> AbstractContextManager[object]:
    """Within it, vm's own runner (COMMANDS_OF_VM, RUNNER) and the timer's systemctl
    (wiring.systemd, a runner of its own) raise instead of running anything."""
    stack = ExitStack()
    stack.enter_context(mock.patch.object(vm_adapters.COMMANDS_OF_VM, "runner", _NoCommands()))
    stack.enter_context(mock.patch.object(vm_adapters.COMMANDS_OF_VM, "virsh_adapter", _NoCommands()))
    stack.enter_context(mock.patch.object(vm_wiring, "systemd", return_value=SystemctlAdapter(_NoCommands())))
    return stack


class _VirshFake(Protocol):
    def __call__(self, *args: str, timeout: int = 60, detach: bool | None = None) -> tuple[int, str, str]: ...


def _patch_vm_attrs(name: str, new: object) -> tuple[ExitStack, bool]:
    stack = ExitStack()
    found = False
    for mod in [m for n, m in sorted(sys.modules.items()) if n == "vm" or n.startswith("vm.")]:
        if hasattr(mod, name):
            stack.enter_context(mock.patch.object(mod, name, new))
            found = True
    return stack, found


def patch_vm(name: str, new: object) -> AbstractContextManager[object]:
    """Patch `name` in every loaded vm module that has it (the cli groups, adapters,
    domain), so every caller sees the fake, wherever it lives."""
    if name == "virsh":
        raise ValueError("use patch_virsh for virsh")
    stack, found = _patch_vm_attrs(name, new)
    if not found:
        raise AttributeError(f"no vm module defines {name}")
    return stack


def patch_virsh(new: _VirshFake) -> AbstractContextManager[object]:
    """Patch virsh across every loaded vm module and VmCommandsPort."""
    stack, found = _patch_vm_attrs("virsh", new)

    def port_virsh(args: Sequence[str], timeout: int, *, detach: bool | None) -> object:
        return new(*args, timeout=timeout, detach=detach)

    stack.enter_context(mock.patch.object(vm_adapters.COMMANDS_OF_VM, "virsh", port_virsh))
    if not found:
        raise AttributeError("no vm module defines virsh")
    return stack


VIRSH = """#!/bin/sh
echo "virsh $*" >>"$STUB_LOG"
echo "LC_ALL=$LC_ALL" >"$FIX/virsh-locale.txt"
for a in "$@"; do last="$a"; done
case " $* " in
  *" domstate "*) cat "$FIX/state.txt"; exit 0 ;;
  *" list --all --with-managed-save --name "*) cat "$FIX/managed.txt" 2>/dev/null; exit 0 ;;
  *" dumpxml "*) exec cat "$FIX/domain.xml" ;;
esac
exit 1
"""
CP = """#!/bin/sh
echo "cp $*" >>"$STUB_LOG"
if [ -n "$FIX_CP_FAIL" ]; then
  case " $* " in *" --reflink=always "*) echo "cp: failed to clone: Invalid cross-device link" >&2; exit 1 ;; esac
fi
if [ -n "$FIX_CP_STARTS_VM" ]; then
  echo "$FIX_CP_STARTS_VM" >"$FIX/state.txt"; touch -d '+1 min' "$FIX_CP_TOUCH"
fi
if [ -n "$FIX_CP_WRITES_INDEX" ]; then
  cat "$FIX_CP_WRITES_INDEX" >"$CST_VM_INDEX"
fi
args=""
for a in "$@"; do
  case "$a" in --reflink=*|--sparse=*) ;; *) set -- "$@" "$a" ;; esac
  shift
done
if [ -n "$FIX_CP_REMOVES" ]; then
  case " $* " in *"$FIX_CP_REMOVE_WHEN"*) /usr/bin/cp "$@" || exit; rm -rf "$FIX_CP_REMOVES"; exit 0 ;; esac
fi
exec /usr/bin/cp "$@"
"""
RPM = """#!/bin/sh
echo "rpm $*" >>"$STUB_LOG"
for a in "$@"; do last="$a"; done
v="$(sed -n "s/^$last=//p" "$FIX/rpm.txt")"
[ -n "$v" ] || { echo "package $last is not installed"; exit 1; }
echo "$v"
"""
RPM_OSTREE = """#!/bin/sh
echo "rpm-ostree $*" >>"$STUB_LOG"
[ -f "$FIX/status.json" ] && exec cat "$FIX/status.json"
exit 1
"""


class Scratch(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="cst-vm-test-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.bin = os.path.join(self.tmp, "bin")
        self.fix = os.path.join(self.tmp, "fix")
        self.images = os.path.join(self.tmp, "images")
        self.swtpm = os.path.join(self.tmp, "swtpm")
        self.backups = os.path.join(self.tmp, "cst-backups")
        self.index = os.path.join(self.tmp, "lib-cst", "vm-backups.json")
        for d in (self.bin, self.fix, self.images, os.path.join(self.swtpm, UUID, "tpm2")):
            os.makedirs(d)
        for name, body in (("virsh", VIRSH), ("cp", CP), ("rpm", RPM), ("rpm-ostree", RPM_OSTREE)):
            p = os.path.join(self.bin, name)
            with open(p, "w") as f:
                f.write(body)
            os.chmod(p, 0o755)
        self.disk = os.path.join(self.images, "win.qcow2")
        with open(self.disk, "wb") as f:
            f.write(b"QFI\xfb" + b"\0" * 12 + b"data")
        self.nvram = os.path.join(self.images, "win_VARS.qcow2")
        with open(self.nvram, "wb") as f:
            f.write(b"vars")
        with open(os.path.join(self.swtpm, UUID, "tpm2", "tpm2-00.permall"), "wb") as f:
            f.write(b"tpm")
        self.state("shut off")
        self.domain(self.domain_xml())
        with open(os.path.join(self.fix, "rpm.txt"), "w") as f:
            f.write("qemu-kvm=qemu-kvm-11.1.3-1.fc45.x86_64\nlibvirt-daemon=libvirt-daemon-12.6.0-2.fc45.x86_64\n")
        with open(os.path.join(self.fix, "status.json"), "w") as f:
            json.dump(
                {
                    "deployments": [
                        {"booted": False, "checksum": "s" * 64},
                        {"booted": True, "checksum": "b" * 64, "version": "45.1", "timestamp": NOW - 86400},
                    ]
                },
                f,
            )
        self.log = os.path.join(self.tmp, "stub.log")
        self.env: dict[str, str] = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "HOME": self.tmp,
            "LANG": "C.UTF-8",
            "TZ": "UTC",
            "STUB_LOG": self.log,
            "FIX": self.fix,
            "CST_VM_NONROOT_OK": "1",
            "CST_VM_NOW": str(NOW),
            "CST_VM_BACKUP_DIR": self.backups,
            "CST_VM_INDEX": self.index,
            "CST_VM_RUN_DIR": os.path.join(self.tmp, "run"),
            "CST_VM_SWTPM_DIR": self.swtpm,
            "CST_PROG": "cst vm",
            "CST_VM_CPU_CONF": os.path.join(self.tmp, "cpu-setup.conf"),
            # Never the host's btrfs-notify or its pending alerts folder.
            "CST_VM_NOTIFY": os.path.join(self.tmp, "no-btrfs-notify"),
            "CST_VM_ALERTS": os.path.join(self.tmp, "alerts", "pending"),
        }

    def state(self, s: str) -> None:
        with open(os.path.join(self.fix, "state.txt"), "w") as f:
            f.write(s + "\n\n")

    def domain_xml(self, extra_disk: str = "", cpu: str = "<cpu mode='host-passthrough'/>") -> str:
        return f"""<domain type='kvm'>
  <name>win</name><uuid>{UUID}</uuid>
  <os firmware='efi'><nvram template='/usr/share/x.qcow2' format='qcow2'>{self.nvram}</nvram></os>
  {cpu}
  <devices>
    <disk type='file' device='disk'><source file='{self.disk}'/><target dev='sda'/></disk>
    <disk type='file' device='cdrom'><source file='/iso/virtio.iso'/><target dev='sdb'/></disk>
    {extra_disk}
    <graphics type='spice' passwd='s3cret'/>
    <tpm model='tpm-crb'><backend type='emulator' version='2.0'/></tpm>
  </devices>
</domain>
"""

    def domain(self, xml: str) -> None:
        with open(os.path.join(self.fix, "domain.xml"), "w") as f:
            f.write(xml)

    def run_tool(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["python3", "-I", TOOL, *args], check=False, env=self.env, capture_output=True, text=True, timeout=60
        )

    def calls(self) -> list[str]:
        try:
            with open(self.log) as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []

    def dest(self) -> str:
        return os.path.join(self.backups, "win", "20261108T010640Z")


class PartsTest(unittest.TestCase):
    def test_disks_nvram_tpm(self) -> None:
        xml = f"""<domain><uuid>{UUID}</uuid><os><nvram><source file='/n/VARS.fd'/></nvram></os><devices>
          <disk type='file' device='disk'><source file='/a.qcow2'/><target dev='vda'/></disk>
          <disk type='file'><source file='/b.raw'/><target dev='vdb'/></disk>
          <disk type='file' device='cdrom'><target dev='sdc'/></disk>
          <tpm><backend type='emulator'/></tpm></devices></domain>"""
        p = vm_domain.domain_parts(xml)
        self.assertEqual(p.uuid, UUID)
        self.assertEqual(p.disks, ["/a.qcow2", "/b.raw"])
        self.assertEqual(p.nvram, "/n/VARS.fd")
        self.assertTrue(p.tpm)
        self.assertEqual(p.problems, [])
        self.assertEqual(p.skipped, ["sdc (cdrom, not copied)"])

    def test_a_disk_without_a_target_name_is_named_by_its_source(self) -> None:
        # libvirt requires <target dev>; a definition without one must not print "None".
        xml = """<domain><devices>
          <disk type='file' device='cdrom'><source file='/iso/win.iso'/><target bus='sata'/></disk>
          <disk type='file' device='cdrom'><target bus='sata'/></disk>
          <disk type='block' device='disk'><source dev='/dev/vg/x'/><target bus='virtio'/></disk>
          <disk type='file' device='disk'><target bus='virtio'/></disk>
          <disk type='file' device='disk'><source file='/a.qcow2'/></disk></devices></domain>"""
        p = vm_domain.domain_parts(xml)
        self.assertEqual(
            p.skipped,
            [
                "unnamed disk on /iso/win.iso (cdrom, not copied)",
                "unnamed disk (cdrom, not copied)",
                "unnamed disk (no source file)",
            ],
        )
        self.assertEqual(len(p.problems), 1)
        self.assertTrue(p.problems[0].startswith("unnamed disk: a block disk (/dev/vg/x): "), p.problems)
        self.assertEqual(p.disks, ["/a.qcow2"])
        self.assertNotIn("None", repr(p))
        live = vm_domain.live_disks(xml)
        self.assertEqual([d.target for d in live], ["", "", "", "", ""])
        self.assertEqual(vm_domain.disk_label(live[4].target, word="disk "), "unnamed disk")
        self.assertEqual(vm_domain.disk_label("sda", "/a.qcow2", word="disk "), "disk sda")
        self.assertEqual(vm_domain.disk_label(None, "/a.qcow2"), "unnamed disk on /a.qcow2")

    def test_block_and_network_disks_are_problems(self) -> None:
        xml = """<domain><devices>
          <disk type='block' device='disk'><source dev='/dev/vg/win'/><target dev='vda'/></disk>
          <disk type='network' device='disk'><source protocol='rbd' name='pool/img'/><target dev='vdb'/></disk>
          <tpm><backend type='passthrough'/></tpm></devices></domain>"""
        p = vm_domain.domain_parts(xml)
        self.assertEqual(len(p.problems), 2)
        self.assertIn("vda: a block disk (/dev/vg/win)", p.problems[0])
        self.assertIn("vdb: a network disk (pool/img)", p.problems[1])
        self.assertFalse(p.tpm)
        self.assertEqual(p.nvram, "")

    def test_parse_args(self) -> None:
        def short(argv: Sequence[str]) -> tuple[str, str | None, str | None, bool, bool, bool]:
            a = vm_domain.parse_args(argv)
            return a.cmd, a.sub, a.vm, a.full, a.guest_virtio, a.root

        self.assertEqual(short(["backup", "x", "--full"]), ("backup", None, "x", True, False, False))
        self.assertEqual(short(["list"]), ("list", None, None, False, False, False))
        self.assertEqual(short([]), ("help", None, None, False, False, False))
        self.assertEqual(short(["tune", "plan", "w", "--guest-has-virtio"]), ("tune", "plan", "w", False, True, False))
        self.assertEqual(short(["nocow", "plan", "--root"]), ("nocow", "plan", None, False, False, True))
        self.assertEqual(short(["nocow", "apply"]), ("nocow", "apply", None, False, False, False))
        # An empty name names no VM, for every command that takes one.
        for argv in (["list", ""], ["status", ""], ["backup", "", "--nas"], ["backup-timer", "on", ""]):
            with self.subTest(argv=argv):
                self.assertIsNone(vm_domain.parse_args(argv).vm)
        for bad in (
            ["status", "--full"],
            ["backup", "a", "b"],
            ["prune"],
            ["backup", "--full", "--full"],
            ["tune"],
            ["tune", "go"],
            ["tune", "plan", "--full"],
            ["nocow", "plan", "vm"],
            ["nocow", "apply", "--root"],
            ["backup", "--guest-has-virtio"],
        ):
            with self.assertRaises(Usage):
                vm_domain.parse_args(bad)

    def test_a_non_file_disk_without_a_source_and_a_path_given_twice(self) -> None:
        xml = """<domain><devices>
          <disk type='block' device='disk'><target dev='vda'/></disk>
          <disk type='file' device='disk'><source file='/a.qcow2'/><target dev='vdb'/></disk>
          <disk type='file' device='disk'><source file='/a.qcow2'/><target dev='vdc'/></disk></devices></domain>"""
        p = vm_domain.domain_parts(xml)
        self.assertEqual(p.problems, ["vda: a block disk: only file disks can be copied; back it up by hand"])
        self.assertEqual((p.disks, p.skipped), (["/a.qcow2"], []))

    def test_the_nvram_path_from_its_text_or_its_source(self) -> None:
        for nvram, want in (
            ("<nvram> /n/text.fd </nvram>", "/n/text.fd"),
            ("<nvram>/n/text.fd<source file='/n/src.fd'/></nvram>", "/n/text.fd"),
            ("<nvram>  <source file='/n/src.fd'/></nvram>", "/n/src.fd"),
            ("<nvram><source dev='/dev/x'/></nvram>", ""),
            ("<nvram/>", ""),
            ("", ""),
        ):
            with self.subTest(nvram=nvram):
                xml = f"<domain><os>{nvram}</os><devices/></domain>"
                self.assertEqual(vm_domain.domain_parts(xml).nvram, want)

    def test_parse_args_help_keep_tag_and_the_order_of_its_refusals(self) -> None:
        with self.assertRaisesRegex(Usage, "^help takes no arguments$"):
            vm_domain.parse_args(["help", "x"])
        for argv, want in (
            (["backup", "w", "--nas", "--keep-tag", "pre-f46"], ("w", "pre-f46", True, False)),
            (["backup", "--keep-tag=a.b", "--nas", "w", "--no-quiesce"], ("w", "a.b", True, True)),
        ):
            with self.subTest(argv=argv):
                a = vm_domain.parse_args(argv)
                self.assertEqual((a.vm, a.keep, a.nas, a.no_quiesce), want)
        for argv, words in (
            (["backup", "w", "--nas", "--keep-tag"], "--keep-tag '': a name of letters"),
            (["backup", "--keep-tag=", "--nas"], "--keep-tag '': a name of letters"),
            (["backup", "w", "--nas", "--keep-tag=cst-x"], "--keep-tag 'cst-x': a name of letters"),
            (["backup", "--keep-tag", "k", "--keep-tag", "k2", "--nas"], "backup: unexpected argument '--keep-tag'"),
            (["status", "--keep-tag", "k"], "status: unexpected argument '--keep-tag'"),
            (["backup", "a", "b", "--full", "--nas"], "backup: unexpected argument 'b'"),
            (["backup", "--full", "--nas", "--keep-tag", "k"], "backup: --full is for the local copy"),
            (["backup", "--keep-tag", "k", "--full"], "backup: --keep-tag and --no-quiesce go with --nas"),
            (["backup", "w", "--no-quiesce"], "backup: --keep-tag and --no-quiesce go with --nas"),
            (["tune"], "tune: plan or apply"),
        ):
            with self.subTest(argv=argv), self.assertRaisesRegex(Usage, "^" + re.escape(words)):
                vm_domain.parse_args(argv)

    def test_version_changes(self) -> None:
        self.assertEqual(
            vm_domain.version_changes({"qemu-kvm": "a", "swtpm": "x"}, {"qemu-kvm": "b", "swtpm": "x"}),
            ["qemu-kvm: a -> b"],
        )
        # A downgrade (rpm-ostree rollback) is a change too; a package missing on one side is not.
        self.assertEqual(
            vm_domain.version_changes({"qemu-kvm": "b", "swtpm": "x"}, {"qemu-kvm": "a"}),
            ["qemu-kvm: b -> a"],
        )

    def test_read_conf_takes_blanks_around_the_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "vm.conf")
            with open(p, "w") as f:
                f.write("VM_NOCOW = 0\n# VM_TUNE=x\nVM_TUNE_DISK_BUS='scsi'\n")
            self.assertEqual(vm_adapters.read_conf(p, nas_conf=""), {"VM_NOCOW": "0", "VM_TUNE_DISK_BUS": "scsi"})
            self.assertEqual(vm_adapters.read_conf(os.path.join(tmp, "absent"), nas_conf=""), {})

    def test_read_conf_last_line_wins_with_or_without_blanks(self) -> None:
        # main's cst-vm stripped the key line by line, so the last line in the file won.
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "vm.conf")
            for text, want in (
                ("VM_NOCOW=1\nVM_NOCOW = 0\nVM_NOCOW=1\n", "1"),
                ("VM_NOCOW=1\nVM_NOCOW =0\nVM_NOCOW=yes\n", "yes"),
                ("VM_NOCOW=1\nVM_NOCOW = 0\n", "0"),
            ):
                with self.subTest(text=text):
                    with open(p, "w", encoding="utf-8") as f:
                        f.write(text)
                    self.assertEqual(vm_adapters.read_conf(p, nas_conf=""), {"VM_NOCOW": want})

    def test_read_conf_lines_end_at_newlines_only(self) -> None:
        # main read the file line by line: a form feed or \u2028 inside a line does not end it.
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "vm.conf")
            with open(p, "w", encoding="utf-8") as f:
                f.write("A=1\x0cB=2\nC=3\u2028D=4\r\nE=5\n")
            self.assertEqual(vm_adapters.read_conf(p, nas_conf=""), {"A": "1\x0cB=2", "C": "3\u2028D=4", "E": "5"})

    def test_read_conf_replaces_undecodable_bytes(self) -> None:
        # Intended change from main (which stopped with a UnicodeDecodeError traceback): the
        # settings around a non-UTF-8 byte are still read.
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "vm.conf")
            with open(p, "wb") as f:
                f.write(b"VM_NOCOW=no\n# caf\xe9\n")
            self.assertEqual(vm_adapters.read_conf(p, nas_conf=""), {"VM_NOCOW": "no"})

    def test_cpu_disable_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conf = os.path.join(tmp, "c.conf")
            self.assertEqual(vm_adapters.cpu_disable_list(replace(PATHS, cpu_conf=conf))[0], "cet-ss")
            with open(conf, "w") as f:
                f.write("VM_CPU_DISABLE=''\n")
            self.assertEqual(vm_adapters.cpu_disable_list(replace(PATHS, cpu_conf=conf)), [])

    def test_cpu_disable_list_splits_at_ascii_blanks_only(self) -> None:
        # A no-break space or another Unicode blank stays inside a feature name, as bash keeps it.
        cases = (
            ("pdpe1gb x2apic", ["pdpe1gb", "x2apic"]),
            ("pdpe1gb\tx2apic   cet-ss", ["pdpe1gb", "x2apic", "cet-ss"]),
            ("pdpe1gb\N{NO-BREAK SPACE}x2apic", ["pdpe1gb\N{NO-BREAK SPACE}x2apic"]),
            ("a\N{IDEOGRAPHIC SPACE}b", ["a\N{IDEOGRAPHIC SPACE}b"]),
            ("a\x1cb c", ["a\x1cb", "c"]),
        )
        with tempfile.TemporaryDirectory() as tmp:
            conf = os.path.join(tmp, "c.conf")
            for value, words in cases:
                with self.subTest(value=value):
                    with open(conf, "w", encoding="utf-8") as f:
                        f.write(f"VM_CPU_DISABLE='{value}'\n")
                    self.assertEqual(vm_adapters.cpu_disable_list(replace(PATHS, cpu_conf=conf)), words)


class BackupTest(Scratch):
    def test_reflink_backup(self) -> None:
        r = self.run_tool("backup", "win")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        dest = self.dest()
        for d in (self.backups, os.path.dirname(dest), dest):
            self.assertEqual(stat.S_IMODE(os.stat(d).st_mode), 0o700, d)
        with open(os.path.join(dest, "files", self.disk.lstrip("/")), "rb") as f:
            self.assertTrue(f.read().endswith(b"data"))
        self.assertTrue(os.path.isfile(os.path.join(dest, "files", self.nvram.lstrip("/"))))
        self.assertTrue(
            os.path.isfile(os.path.join(dest, "files", self.swtpm.lstrip("/"), UUID, "tpm2", "tpm2-00.permall"))
        )
        xml = os.path.join(dest, "domain.xml")
        self.assertEqual(stat.S_IMODE(os.stat(xml).st_mode), 0o600)
        with open(xml) as f:
            self.assertIn("s3cret", f.read())
        with open(os.path.join(dest, "manifest.json")) as f:
            man = json.load(f)
        self.assertEqual((man["vm"], man["uuid"], man["mode"], man["epoch"]), ("win", UUID, "reflink", NOW))
        self.assertEqual([f["kind"] for f in man["files"]], ["disk", "nvram", "tpm"])
        self.assertEqual(man["versions"]["qemu-kvm"], "qemu-kvm-11.1.3-1.fc45.x86_64")
        self.assertEqual(man["versions"]["swtpm"], "not installed")
        self.assertEqual(man["deployment"], {"version": "45.1", "checksum": "b" * 64, "timestamp": NOW - 86400})
        self.assertIn("sdb (cdrom, not copied)", man["notes"])
        # The index: world-readable, without secrets.
        self.assertEqual(stat.S_IMODE(os.stat(self.index).st_mode), 0o644)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(self.index)).st_mode), 0o755)
        with open(self.index) as f:
            text = f.read()
        self.assertNotIn("s3cret", text)
        with open(self.index) as f:
            idx = json.load(f)["backups"]
        self.assertEqual(len(idx), 1)
        self.assertEqual((idx[0]["path"], idx[0]["epoch"], idx[0]["mode"]), (dest, NOW, "reflink"))
        cps = [c for c in self.calls() if c.startswith("cp ")]
        self.assertTrue(cps[0].startswith(f"cp --reflink=always -a -- {self.disk} "), cps)
        self.assertTrue(cps[1].startswith(f"cp -a -- {self.nvram} "), cps)
        self.assertIn("virsh -c qemu:///system dumpxml --inactive --security-info win", self.calls())
        self.assertIn(f"sudo virsh -c qemu:///system define {dest}/domain.xml", r.stdout)
        self.assertIn(f"sudo cp --reflink=auto -a {dest}/files{self.disk} {self.disk}", r.stdout)
        self.assertIn("not against losing the disks", r.stdout)
        self.assertNotIn("s3cret", r.stdout + r.stderr)

    def test_an_unreadable_rpm_ostree_answer_records_no_deployment(self) -> None:
        # Every answer rpm-ostree status --json could give that names no booted deployment: the backup
        # goes on and records null. {"deployments": 5} stopped it with a TypeError before.
        status = os.path.join(self.fix, "status.json")
        answers: list[str | None] = [
            '{"deployments": 5}',
            '{"deployments": true}',
            '{"deployments": null}',
            "{}",
            "[]",
            "not json",
            '{"deployments": [{"booted": false, "version": "45.0"}, "x"]}',
            None,  # rpm-ostree fails
        ]
        for i, answer in enumerate(answers):
            with self.subTest(answer=answer):
                if answer is None:
                    os.unlink(status)
                else:
                    with open(status, "w") as f:
                        f.write(answer)
                self.env["CST_VM_NOW"] = str(NOW + 10 * i)
                r = self.run_tool("backup", "win")
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertNotIn("Traceback", r.stderr)
                stamp = datetime.datetime.fromtimestamp(NOW + 10 * i, datetime.UTC)
                dest = os.path.join(self.backups, "win", stamp.strftime("%Y%m%dT%H%M%SZ"))
                with open(os.path.join(dest, "manifest.json")) as f:
                    self.assertIsNone(json.load(f)["deployment"])

    def test_read_only_commands_stop_quietly_on_a_closed_pipe_and_a_backup_does_not(self) -> None:
        # `cst vm status | head -1` ended in "Exception ignored ... BrokenPipeError",
        # exit 120. A read-only command now dies of SIGPIPE, silently, as a shell tool does.
        def closed_pipe(*args: str) -> subprocess.CompletedProcess[bytes]:
            r, w = os.pipe()
            os.close(r)
            try:
                return subprocess.run(
                    ["python3", "-I", TOOL, *args],
                    check=False,
                    env=self.env,
                    stdout=w,
                    stderr=subprocess.PIPE,
                    stdin=subprocess.DEVNULL,
                    timeout=60,
                )
            finally:
                os.close(w)

        for args in (("status", "win"), ("help",)):
            p = closed_pipe(*args)
            self.assertEqual((p.returncode, p.stderr), (-signal.SIGPIPE, b""), args)
        # A local backup keeps going with nowhere to print, and leaves a complete backup.
        p = closed_pipe("backup", "win")
        self.assertEqual((p.returncode, p.stderr), (0, b""))
        self.assertTrue(os.path.isfile(os.path.join(self.dest(), "manifest.json")))

    def test_an_index_of_a_newer_cst_vm_stops_the_backup_before_it_copies(self) -> None:
        # After going back to an older CST: the backup would end in write_index, which would drop
        # what this cst vm does not know of the newer index. Refused before anything is copied.
        os.makedirs(os.path.dirname(self.index))
        text = json.dumps({"version": 2, "backups": [{"vm": "win", "path": "/x", "epoch": 1, "timestamp": "a"}]})
        with open(self.index, "w") as f:
            f.write(text)
        for args in (("backup", "win"), ("list",)):
            with self.subTest(args=args):
                r = self.run_tool(*args)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn(
                    f"cst vm: {self.index} is format 2 of the vm-index (this CST reads format 1 and older): "
                    "written by a newer CST: left as it is, and nothing is backed up or listed with it",
                    r.stderr,
                )
        self.assertEqual([c for c in self.calls() if c.startswith("cp ")], [])
        self.assertFalse(os.path.exists(self.backups) and os.listdir(self.backups))
        with open(self.index) as f:
            self.assertEqual(f.read(), text)

    def test_an_index_changed_during_the_copy_keeps_the_backup_and_says_it_is_not_indexed(self) -> None:
        # A newer cst vm (or a damage) rewrote the index while this one copied. The backup was made,
        # but the message said "nothing is backed up".
        newer = os.path.join(self.tmp, "index-written-during-the-copy")
        for text, problem, advice in (
            (
                json.dumps({"version": 2, "backups": []}),
                f"{self.index} is format 2 of the vm-index (this CST reads format 1 and older): written by a newer CST",
                "use the cst vm of that CST (in that checkout: cst vm backup-timer on installs it)",
            ),
            (
                "{",
                f"{self.index} cannot be read as cst vm's backup index (not JSON)",
                f"move it aside (mv {self.index} {self.index}.bad) to start a new index",
            ),
        ):
            with self.subTest(problem=problem):
                shutil.rmtree(os.path.dirname(self.index), ignore_errors=True)
                shutil.rmtree(self.backups, ignore_errors=True)
                with open(newer, "w") as f:
                    f.write(text)
                self.env["FIX_CP_WRITES_INDEX"] = newer
                os.makedirs(os.path.dirname(self.index))
                r = self.run_tool("backup", "win")
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn(
                    f"cst vm: the backup {self.dest()} is complete but not in the index: {problem}, so the index "
                    "was left as it is and cst vm does not list this backup; the folder stays until removed by "
                    "hand, and its manifest.json says what it holds (restore by hand: vm/README.md, section 5). "
                    f"Then: {advice}",
                    r.stderr,
                )
                self.assertNotIn("nothing is backed up", r.stderr)
                self.assertNotIn("incomplete backup removed", r.stdout + r.stderr)
                self.assertTrue(os.path.isfile(os.path.join(self.dest(), "manifest.json")))
                with open(self.index) as f:
                    self.assertEqual(f.read(), text)

    def test_a_backup_not_indexed_still_prints_its_notes_and_how_to_restore_it(self) -> None:
        # The refusal came before the notes and the restore lines: a missing TPM state went unsaid, and
        # the backup cst vm does not list had only the README to restore it by.
        shutil.rmtree(os.path.join(self.swtpm, UUID))
        newer = os.path.join(self.tmp, "index-written-during-the-copy")
        with open(newer, "w") as f:
            f.write(json.dumps({"version": 2, "backups": []}))
        self.env["FIX_CP_WRITES_INDEX"] = newer
        os.makedirs(os.path.dirname(self.index))
        r = self.run_tool("backup", "win")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("is complete but not in the index", r.stderr)
        self.assertIn("  note: TPM state", r.stdout)
        self.assertIn("BitLocker", r.stdout)
        self.assertIn("To restore (never done automatically; read each line first):", r.stdout)
        self.assertIn(self.dest(), r.stdout.split("To restore", 1)[1])
        self.assertNotIn("the next backup drops it from", r.stdout)

    def test_a_damaged_index_stops_backup_and_list_and_is_left_as_it_is(self) -> None:
        # Read as empty, the next backup wrote an index with only itself: every older entry lost.
        os.makedirs(os.path.dirname(self.index))
        for text, why in (
            (b"{", "not JSON"),
            (b'{"backups": ["\xff"]}', "not JSON"),  # a byte that is not UTF-8: not JSON either, never a crash
            (b"[]", 'no "backups" list'),
            (b'{"backups": {}}', 'no "backups" list'),
            (b"{}", 'no "backups" list'),
        ):
            with open(self.index, "wb") as f:
                f.write(text)
            for args in (("backup", "win"), ("list",), ("status", "win")):
                with self.subTest(text=text, args=args):
                    r = self.run_tool(*args)
                    self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                    self.assertIn(
                        f"cst vm: {self.index} cannot be read as cst vm's backup index ({why}): left as it is, "
                        f"and nothing is backed up or listed with it; move it aside (mv {self.index} {self.index}.bad)",
                        r.stderr,
                    )
            with open(self.index, "rb") as f:
                self.assertEqual(f.read(), text)
        self.assertEqual([c for c in self.calls() if c.startswith("cp ")], [])
        self.assertFalse(os.path.exists(self.backups) and os.listdir(self.backups))

    def test_entries_this_cst_vm_does_not_understand_are_kept_as_they_are(self) -> None:
        # A hand edit or another tool: never listed, pruned or dropped; written back after the others.
        os.makedirs(os.path.dirname(self.index))
        kept = os.path.join(self.tmp, "kept")
        os.makedirs(kept)
        foreign: list[object] = [
            {"vm": "win", "mode": "nas", "path": "/p", "timestamp": "x"},  # a NAS entry without its snapshot
            {"vm": 3, "path": kept},
            {"vm": "win", "path": kept, "epoch": "1"},
            {"other": 1},
            "junk",
        ]
        mine = {"vm": "win", "path": kept, "epoch": 1}  # no timestamp: listed with "?"
        with open(self.index, "w") as f:
            json.dump({"backups": [mine, *foreign]}, f)
        r = self.run_tool("list")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([line.split()[:2] for line in r.stdout.splitlines() if line.startswith("win")], [["win", "?"]])
        r = self.run_tool("backup", "win")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(self.index) as f:
            stored = json.load(f)["backups"]
        self.assertEqual(stored[0], mine)
        self.assertEqual(stored[1]["path"], self.dest())
        self.assertEqual(stored[2:], foreign)

    def test_the_index_writer_produces_the_checked_in_file_exactly(self) -> None:
        # The bytes main's cst vm and doctor read (the format did not change; REPORT has the proof):
        # a local and a NAS entry with every field. The real entries' fields are checked against them
        # (here, and in test_vm_nas for a NAS backup), so a new field fails and needs the proof again.
        with open(INDEX_FIXTURE) as f:
            text = f.read()
        entries = json.loads(text)["backups"]
        path = os.path.join(self.tmp, "index.json")
        vm_adapters_backup.write_index(entries, path)
        with open(path) as f:
            self.assertEqual(f.read(), text)
        with open(path, "w") as f:
            json.dump({"backups": entries}, f)  # no "version": as the first cst vm wrote it
        self.assertEqual(vm_adapters_backup.read_index(vm_wiring.vm_settings({"CST_VM_INDEX": path})), entries)
        self.assertEqual(self.run_tool("backup", "win").returncode, 0)
        with open(self.index) as f:
            [real] = json.load(f)["backups"]
        self.assertEqual(set(real), set(entries[0]))
        self.assertEqual(set(real["deployment"]), set(entries[0]["deployment"]))

    def test_index_drops_removed_backups(self) -> None:
        os.makedirs(os.path.dirname(self.index))
        kept = os.path.join(self.tmp, "kept")
        os.makedirs(kept)
        with open(self.index, "w") as f:
            json.dump(
                {
                    "backups": [
                        {"vm": "win", "path": kept, "epoch": 1, "timestamp": "a"},
                        {"vm": "win", "path": os.path.join(self.tmp, "gone"), "epoch": 2, "timestamp": "b"},
                    ]
                },
                f,
            )
        r = self.run_tool("backup", "win")
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(self.index) as f:
            paths = [e["path"] for e in json.load(f)["backups"]]
        self.assertEqual(paths, [kept, self.dest()])

    def test_full_backup_flags(self) -> None:
        r = self.run_tool("backup", "win", "--full")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        cps = [c for c in self.calls() if c.startswith("cp ")]
        self.assertTrue(cps[0].startswith("cp --reflink=never --sparse=auto -a -- "), cps)
        self.assertTrue(cps[1].startswith(f"cp --reflink=never -a -- {self.nvram} "), cps)
        self.assertTrue(cps[2].startswith("cp --reflink=never -a -- "), cps)
        with open(os.path.join(self.dest(), "manifest.json")) as f:
            self.assertEqual(json.load(f)["mode"], "full")

    def test_refuses_a_running_vm(self) -> None:
        self.state("running")
        r = self.run_tool("backup", "win")
        self.assertEqual(r.returncode, 1)
        self.assertIn("win is running: shut it down first", r.stderr)
        self.assertFalse(os.path.exists(self.backups))
        self.assertFalse([c for c in self.calls() if "dumpxml" in c])

    def test_refuses_block_disks(self) -> None:
        self.domain(
            self.domain_xml("<disk type='block' device='disk'><source dev='/dev/sdz'/><target dev='sdc'/></disk>")
        )
        r = self.run_tool("backup", "win")
        self.assertEqual(r.returncode, 1)
        self.assertIn("sdc: a block disk (/dev/sdz): only file disks can be copied", r.stderr)
        self.assertFalse(os.path.exists(self.backups))

    def test_refuses_qcow2_overlays(self) -> None:
        with open(self.disk, "wb") as f:
            f.write(b"QFI\xfb\0\0\0\3" + struct.pack(">Q", 512))
        r = self.run_tool("backup", "win")
        self.assertEqual(r.returncode, 1)
        self.assertIn("qcow2 overlay with a backing file", r.stderr)

    def test_reflink_failure_hints_full_and_cleans_up(self) -> None:
        self.env["FIX_CP_FAIL"] = "1"
        r = self.run_tool("backup", "win")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Invalid cross-device link", r.stderr)
        self.assertIn("cst vm backup VM --full", r.stderr)
        self.assertIn("incomplete backup removed", r.stderr)
        self.assertFalse(os.path.exists(self.dest()))
        self.assertFalse(os.path.exists(self.index))

    def test_refuses_a_managed_saved_vm(self) -> None:
        with open(os.path.join(self.fix, "managed.txt"), "w") as f:
            f.write("other\nwin\n\n")
        r = self.run_tool("backup", "win")
        self.assertEqual(r.returncode, 1)
        self.assertIn("win was saved (managed save), not shut down", r.stderr)
        self.assertIn("managedsave-remove win", r.stderr)
        self.assertFalse(os.path.exists(self.backups))

    def test_virsh_answers_in_english(self) -> None:
        self.env["LC_ALL"] = "pt_BR.UTF-8"
        r = self.run_tool("backup", "win")
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(os.path.join(self.fix, "virsh-locale.txt")) as f:
            self.assertEqual(f.read().strip(), "LC_ALL=C")

    def test_vm_started_during_the_copy(self) -> None:
        for state, needle in (
            ("running", "state changed during the copy"),
            ("shut off", "changed during the copy (the VM was started?)"),
        ):
            with self.subTest(state=state):
                self.state("shut off")
                self.env.update(FIX_CP_STARTS_VM=state, FIX_CP_TOUCH=self.disk)
                r = self.run_tool("backup", "win")
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertIn(needle, r.stderr)
                self.assertIn("incomplete backup removed", r.stderr)
                self.assertFalse(os.path.exists(self.dest()))
                self.assertFalse(os.path.exists(self.index))

    def test_symlinked_disk_is_copied_with_its_data(self) -> None:
        real = os.path.join(self.tmp, "bulk", "win.qcow2")
        os.makedirs(os.path.dirname(real))
        os.replace(self.disk, real)
        os.symlink(real, self.disk)
        r = self.run_tool("backup", "win")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        kept = os.path.join(self.dest(), "files", real.lstrip("/"))
        self.assertFalse(os.path.islink(kept))
        with open(kept, "rb") as f:
            self.assertTrue(f.read().endswith(b"data"))
        self.assertFalse(os.path.lexists(os.path.join(self.dest(), "files", self.disk.lstrip("/"))))
        self.assertIn(f"disk {self.disk} is a symbolic link", r.stdout)
        self.assertIn(f"{kept} {real}", r.stdout)  # restored to the file it points to
        with open(os.path.join(self.dest(), "manifest.json")) as f:
            man = json.load(f)
        self.assertEqual(man["files"][0]["source"], real)

    def test_a_disk_that_is_not_there_is_refused_before_any_copy(self) -> None:
        gone = os.path.join(self.images, "gone.qcow2")
        self.domain(
            self.domain_xml(f"<disk type='file' device='disk'><source file='{gone}'/><target dev='sdc'/></disk>")
        )
        r = self.run_tool("backup", "win")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"cst vm: win: disk {gone} not found\n", r.stderr)
        self.assertFalse(os.path.exists(self.backups))
        self.assertFalse([c for c in self.calls() if c.startswith("cp ")])

    def test_two_disks_through_one_file_are_copied_once(self) -> None:
        link = os.path.join(self.images, "link.qcow2")
        os.symlink(self.disk, link)
        self.domain(
            self.domain_xml(f"<disk type='file' device='disk'><source file='{link}'/><target dev='sdc'/></disk>")
        )
        r = self.run_tool("backup", "win")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(os.path.join(self.dest(), "manifest.json")) as f:
            man = json.load(f)
        self.assertEqual(
            [(e["source"], e["kind"]) for e in man["files"]],
            [(self.disk, "disk"), (self.nvram, "nvram"), (os.path.join(self.swtpm, UUID), "tpm")],
        )
        self.assertEqual(
            man["notes"],
            [
                "sdb (cdrom, not copied)",
                f"disk {link} is a symbolic link: copied (and restored) through it: {self.disk}",
            ],
        )
        self.assertIn("Done: 3 item(s), definition and manifest in", r.stdout)

    def test_a_definition_without_uefi_variables_or_tpm(self) -> None:
        xml = self.domain_xml()
        xml = xml.replace(f"<nvram template='/usr/share/x.qcow2' format='qcow2'>{self.nvram}</nvram>", "")
        xml = xml.replace("<tpm model='tpm-crb'><backend type='emulator' version='2.0'/></tpm>", "")
        self.domain(xml)
        r = self.run_tool("backup", "win")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(os.path.join(self.dest(), "manifest.json")) as f:
            man = json.load(f)
        self.assertEqual([e["source"] for e in man["files"]], [self.disk])
        self.assertEqual(man["notes"], ["sdb (cdrom, not copied)"])
        self.assertIn("Done: 1 item(s), definition and manifest in", r.stdout)

    def test_uefi_variables_not_there_yet_are_a_note(self) -> None:
        os.unlink(self.nvram)
        r = self.run_tool("backup", "win")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(
            f"  note: UEFI variables {self.nvram} not there yet (the VM never started?): not copied\n", r.stdout
        )
        with open(os.path.join(self.dest(), "manifest.json")) as f:
            self.assertEqual([e["kind"] for e in json.load(f)["files"]], ["disk", "tpm"])

    def test_a_source_removed_during_the_copy_is_a_change(self) -> None:
        self.env.update(FIX_CP_REMOVES=self.disk, FIX_CP_REMOVE_WHEN=os.path.join(self.swtpm, UUID))
        r = self.run_tool("backup", "win")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(
            "cst vm: changed during the copy (the VM was started?), the copy is not consistent: "
            f"{self.disk}. Shut the VM off and run the backup again\n",
            r.stderr,
        )
        self.assertIn(f"  incomplete backup removed: {self.dest()}", r.stderr)
        self.assertFalse(os.path.exists(self.dest()))
        self.assertFalse(os.path.exists(self.index))

    def test_a_backup_folder_of_the_same_second_is_refused(self) -> None:
        os.makedirs(self.dest())
        r = self.run_tool("backup", "win")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"cst vm: {self.dest()} already exists: wait a second and run it again\n", r.stderr)
        self.assertEqual(os.listdir(self.dest()), [])
        self.assertFalse([c for c in self.calls() if c.startswith("cp ")])

    def test_missing_tpm_state_is_a_note(self) -> None:
        shutil.rmtree(os.path.join(self.swtpm, UUID))
        r = self.run_tool("backup", "win")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("TPM state", r.stdout)
        self.assertIn("BitLocker", r.stdout)

    def test_needs_root(self) -> None:
        del self.env["CST_VM_NONROOT_OK"]
        if os.geteuid() == 0:
            self.skipTest("running as root")
        r = self.run_tool("backup", "win")
        self.assertEqual(r.returncode, 1)
        self.assertIn("backup needs root", r.stderr)
        self.assertEqual(self.calls(), [])

    def test_full_refuses_without_space(self) -> None:
        fake = os.statvfs_result((4096, 4096, 100, 10, 10, 0, 0, 0, 0, 255))
        with (
            mock.patch.dict(os.environ, self.env),
            mock.patch.object(os, "statvfs", return_value=fake),
            self.assertRaises(Refused) as cm,
        ):
            vm_cli_backup.cmd_backup(vm_wiring.vm_settings(self.env), "win", True)
        self.assertIn("--full needs", str(cm.exception))
        self.assertIn("allocated size", str(cm.exception))
        self.assertFalse(os.path.exists(self.backups))


class ListStatusTest(Scratch):
    def test_default_vm_from_cpu_setup_conf(self) -> None:
        with open(self.env["CST_VM_CPU_CONF"], "w") as f:
            f.write("VM_NAME='win'\n")
        r = self.run_tool("status")
        self.assertIn("win: shut off", r.stdout)
        self.assertIn("virsh -c qemu:///system domstate win", self.calls())

    def test_list_and_status(self) -> None:
        r = self.run_tool("list")
        self.assertEqual(r.returncode, 0)
        self.assertIn("no VM backups", r.stdout)
        r = self.run_tool("status", "win")
        self.assertEqual(r.returncode, 0)
        self.assertIn("win: shut off", r.stdout)
        self.assertIn("NOT disabled: cet-ss cet-ibt", r.stdout)
        self.assertIn("last backup: none", r.stdout)
        self.assertEqual(self.run_tool("backup", "win").returncode, 0)
        r = self.run_tool("list")
        self.assertIn("win              20261108T010640Z  reflink  deployment 45.1  qemu-kvm-11.1.3", r.stdout)
        with open(os.path.join(self.fix, "rpm.txt"), "w") as f:
            f.write("qemu-kvm=qemu-kvm-11.2.0-1.fc45.x86_64\nlibvirt-daemon=libvirt-daemon-12.6.0-2.fc45.x86_64\n")
        r = self.run_tool("status", "win")
        self.assertIn("qemu-kvm: qemu-kvm-11.1.3-1.fc45.x86_64 -> qemu-kvm-11.2.0-1.fc45.x86_64", r.stdout)
        self.assertNotIn("libvirt-daemon:", r.stdout)

    def test_list_with_an_empty_vm_name_lists_every_vm(self) -> None:
        # "" names no VM (as status, tune and backup take it): it printed "no VM backups in INDEX".
        self.assertEqual(self.run_tool("backup", "win").returncode, 0)
        with open(self.index) as f:
            data = json.load(f)
        other = dict(data["backups"][0], vm="linux", path=os.path.join(self.backups, "linux", "20261108T010640Z"))
        os.makedirs(other["path"])
        data["backups"].append(other)
        with open(self.index, "w") as f:
            json.dump(data, f)
        for args, vms in ((("list", ""), ["linux", "win"]), (("list",), ["linux", "win"]), (("list", "win"), ["win"])):
            with self.subTest(args=args):
                r = self.run_tool(*args)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual([ln.split()[0] for ln in r.stdout.splitlines()], vms, r.stdout)

    def test_status_with_fixed_cpu_and_without_virsh(self) -> None:
        self.domain(
            self.domain_xml(
                cpu="<cpu mode='host-passthrough'>"
                + "".join(
                    f"<feature policy='disable' name='{n}'/>"
                    for n in ("cet-ss", "cet-ibt", "vmx-mbec", "vmx-exit-save-cet", "vmx-entry-load-cet")
                )
                + "</cpu>"
            )
        )
        r = self.run_tool("status", "win")
        self.assertIn("cpu mode host-passthrough: disabled cet-ss", r.stdout)
        self.assertNotIn("--security-info", "\n".join(self.calls()))
        os.unlink(os.path.join(self.bin, "virsh"))
        self.env["PATH"] = f"{self.bin}"
        r = subprocess.run(
            [sys.executable, "-I", TOOL, "status", "win"],
            check=False,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("virsh not found", r.stdout)

    def status_head(self) -> list[str]:
        """The lines of status win before the image folders (those depend on the machine's folders)."""
        self.env.update(CST_VM_CONF=os.path.join(self.tmp, "vm.conf"), CST_VM_UNIT_DIR=os.path.join(self.tmp, "units"))
        r = self.run_tool("status", "win")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        lines = r.stdout.replace(self.tmp, "TMP").splitlines()
        return lines[: lines.index("VM image folders (NOCOW):")]

    def virsh_stub(self, body: str) -> None:
        p = os.path.join(self.bin, "virsh")
        with open(p, "w") as f:
            f.write(body)
        os.chmod(p, 0o755)

    def test_status_when_the_state_is_not_readable(self) -> None:
        self.virsh_stub(
            '#!/bin/sh\necho "virsh $*" >>"$STUB_LOG"\n'
            'case " $* " in *" domstate "*) echo "error: failed to get domain win" >&2; exit 1 ;; esac\nexit 1\n'
        )
        self.assertEqual(
            self.status_head(),
            [
                "win: state not readable (error: failed to get domain win)",
                (
                    "  last backup: none (to the NAS, also while it runs: cst vm backup --nas; a local copy with the VM "
                    "shut off: cst vm backup)"
                ),
                "  weekly NAS backup timer: off (cst vm backup-timer status win)",
            ],
        )
        self.assertFalse([c for c in self.calls() if " dumpxml " in c])

    def test_status_when_the_definition_cannot_be_read_or_parsed(self) -> None:
        tail = [
            (
                "  last backup: none (to the NAS, also while it runs: cst vm backup --nas; a local copy with the VM "
                "shut off: cst vm backup)"
            ),
            "  weekly NAS backup timer: off (cst vm backup-timer status win)",
        ]
        self.domain("not xml")
        self.assertEqual(
            self.status_head(),
            [
                "win: shut off",
                "  cpu: no <cpu> element (or not readable)",
                "  hardware: definition not readable",
                *tail,
            ],
        )
        self.virsh_stub(VIRSH.replace('exec cat "$FIX/domain.xml"', 'echo "error: no" >&2; exit 1'))
        self.assertEqual(self.status_head(), ["win: shut off", "  cpu: no <cpu> element (or not readable)", *tail])

    def test_status_with_packages_unchanged_and_an_older_nas_backup(self) -> None:
        self.assertEqual(self.run_tool("backup", "win").returncode, 0)
        head = [
            "win: shut off",
            (
                "  cpu mode host-passthrough: NOT disabled: cet-ss cet-ibt vmx-mbec vmx-exit-save-cet vmx-entry-load-cet "
                "(Windows may bootloop under QEMU 11; fix: cst cpu vm-pin plan)"
            ),
            "  hardware: 4 difference(s) from tune (Windows: virtio drivers first, the plan shows how): cst vm tune plan",
            (
                "  last backup: win              20261108T010640Z  reflink  deployment 45.1  qemu-kvm-11.1.3-1.fc45.x86_64  "
                "TMP/cst-backups/win/20261108T010640Z"
            ),
            "  virtualization packages: unchanged since the last backup",
        ]
        timer = "  weekly NAS backup timer: off (cst vm backup-timer status win)"
        self.assertEqual(self.status_head(), [*head, timer])
        with open(self.index) as f:
            data = json.load(f)
        data["backups"].insert(
            0,
            {
                "vm": "win",
                "timestamp": "20261108T000640Z",
                "epoch": NOW - 3600,
                "mode": "nas",
                "snapshot": "a1b2c3d4" + "e" * 56,
                "repository": "sftp:nas:/r",
                "host": "nas-host",
                "consistency": "quiesced",
                "keep": None,
                "versions": {},
                "deployment": None,
            },
        )
        with open(self.index, "w") as f:
            json.dump(data, f)
        self.assertEqual(
            self.status_head(),
            [
                *head,
                "  last NAS backup: win              20261108T000640Z  nas      deployment ?  ?  restic a1b2c3d4 (quiesced)",
                timer,
            ],
        )

    def test_usage(self) -> None:
        r = self.run_tool("bogus")
        self.assertEqual(r.returncode, 2)
        self.assertIn("usage:", r.stderr)
        r = self.run_tool("help")
        self.assertEqual(r.returncode, 0)
        self.assertIn("reflink", r.stdout)


# ---- tune: the recommended virtual hardware ------------------------------------------------------
FIXTURES = os.path.join(HERE, "fixtures")
ALL_ON = {"VM_NOCOW": True, "VM_TUNE_DISK_BUS": True, "VM_TUNE_DISK_DRIVER": True, "VM_TUNE_NIC": True}


def real_domain() -> str:
    """win11-devbox as migrated by hand (2026-11-14): virtio-scsi, cache='none'..., virtio NIC."""
    with open(os.path.join(FIXTURES, "win11-devbox.xml")) as f:
        return f.read()


def old_domain(text: str | None = None) -> str:
    """The same VM before the migration: disk on SATA, plain driver, e1000e,
    no virtio-scsi controller."""
    x = text or real_domain()
    x = x.replace(
        "<driver name='qemu' type='qcow2' cache='none' io='native' discard='unmap' detect_zeroes='unmap'/>",
        "<driver name='qemu' type='qcow2'/>",
    )
    x = x.replace("<target dev='sda' bus='scsi'/>", "<target dev='sda' bus='sata'/>")
    start = x.index("<controller type='scsi'")
    end = x.index("</controller>", start) + len("</controller>")
    x = x[:start] + x[end:]
    x = x.replace(
        "<model type='virtio'/>\n      <address type='pci' domain='0x0000' bus='0x01'",
        "<model type='e1000e'/>\n      <address type='pci' domain='0x0000' bus='0x01'",
    )
    assert "bus='sata'/>\n      <address type='drive' controller='0' bus='0' target='0' unit='0'/>" in x
    return x


def with_devices(devices: str, extra: str = "") -> str:
    return (
        f"<domain type='kvm'><name>t</name>{extra}<devices>{devices}<memballoon model='virtio'/></devices></domain>\n"
    )


def _child(el: ET.Element, tag: str) -> ET.Element:
    child = el.find(tag)
    assert child is not None
    return child


class TuneTransformTest(unittest.TestCase):
    def tune(
        self, xml: str, allow: bool = True, kn: Mapping[str, bool] | None = None
    ) -> tuple[str | None, list[str], list[str], list[str]]:
        return vm_domain_tune.tune_domain(xml, kn or ALL_ON, allow)

    def disks(self, xml: str) -> list[ET.Element]:
        return ET.fromstring(xml).findall("devices/disk")

    def test_hand_migrated_vm_has_no_diff(self) -> None:
        after: str | None = None
        for allow in (True, False):
            after, changes, held, notes = self.tune(real_domain(), allow)
            self.assertEqual((changes, held, notes), ([], [], []))
            self.assertEqual(after, vm_domain_tune.normalized(real_domain()))
        assert after is not None
        self.assertIn("libosinfo:os id=", after)  # prefixes kept, no ns0
        self.assertNotIn("ns0", after)

    def test_sata_to_virtio_scsi_without_a_controller(self) -> None:
        after, changes, held, _ = self.tune(old_domain())
        assert after is not None
        self.assertEqual(held, [])
        self.assertIn("add a virtio-scsi controller (index 0)", changes)
        self.assertIn("disk sda: bus sata -> scsi (virtio-scsi controller 0, unit 0)", changes)
        self.assertIn("disk sda: cache (default) -> none", changes)
        self.assertIn("network card 52:54:00:48:14:b1: e1000e -> virtio (same MAC)", changes)
        disk, cdrom = self.disks(after)
        self.assertEqual(_child(disk, "target").attrib, {"dev": "sda", "bus": "scsi"})
        self.assertEqual(
            _child(disk, "address").attrib,
            {"type": "drive", "controller": "0", "bus": "0", "target": "0", "unit": "0"},
        )
        self.assertEqual(
            _child(disk, "driver").attrib,
            {
                "name": "qemu",
                "type": "qcow2",
                "cache": "none",
                "io": "native",
                "discard": "unmap",
                "detect_zeroes": "unmap",
            },
        )
        # The CD-ROM stays on SATA, address and all.
        self.assertEqual(_child(cdrom, "target").attrib, {"dev": "sdb", "bus": "sata"})
        self.assertEqual(_child(cdrom, "address").get("unit"), "1")
        self.assertEqual(_child(cdrom, "driver").attrib, {"name": "qemu", "type": "raw"})
        self.assertIn("<mac address='52:54:00:48:14:b1' />", after.replace('"', "'"))
        self.assertEqual(after.count('model="virtio-scsi"'), 1)
        # Idempotent: a second pass changes nothing.
        again, changes2, _, _ = self.tune(after)
        self.assertEqual(changes2, [])
        self.assertEqual(again, after)

    def test_windows_without_drivers_gets_only_the_driver_attributes(self) -> None:
        after, changes, held, _ = self.tune(old_domain(), allow=False)
        assert after is not None
        self.assertEqual(
            held, ["disk sda: bus sata -> scsi (virtio-scsi)", "network card 52:54:00:48:14:b1: e1000e -> virtio"]
        )
        self.assertTrue(all(c.startswith("disk sda: ") and " bus " not in c for c in changes), changes)
        self.assertNotIn("virtio-scsi", after)
        self.assertIn("e1000e", after)
        self.assertEqual(_child(self.disks(after)[0], "target").get("bus"), "sata")
        self.assertEqual(_child(self.disks(after)[0], "driver").get("cache"), "none")

    def test_existing_lsilogic_controller_gets_a_new_virtio_scsi_one(self) -> None:
        xml = with_devices(
            "<disk type='file' device='disk'><source file='/a'/><target dev='sda' bus='sata'/>"
            "<address type='drive' controller='0' bus='0' target='0' unit='0'/></disk>"
            "<disk type='file' device='disk'><source file='/b'/><target dev='sdb' bus='scsi'/>"
            "<address type='drive' controller='0' bus='0' target='0' unit='0'/></disk>"
            "<controller type='scsi' index='0' model='lsilogic'/>"
        )
        after, changes, _, _ = self.tune(xml)
        assert after is not None
        self.assertIn("add a virtio-scsi controller (index 1)", changes)
        a, b = self.disks(after)
        self.assertEqual(_child(a, "address").get("controller"), "1")
        self.assertEqual(_child(a, "address").get("unit"), "0")
        self.assertEqual(_child(b, "address").get("controller"), "0")  # the lsilogic disk is not moved

    def test_multiple_disks_units_and_ide_rename(self) -> None:
        xml = with_devices(
            "<disk type='file' device='disk'><source file='/a'/><target dev='sda' bus='sata'/></disk>"
            "<disk type='block' device='disk'><source dev='/dev/x'/><target dev='sdb' bus='sata'/></disk>"
            "<disk type='file' device='disk'><source file='/c'/><target dev='hda' bus='ide'/></disk>"
            "<disk type='network' device='disk'><source protocol='nbd' name='n'/>"
            "<target dev='sdd' bus='sata'/></disk>"
            "<disk type='file' device='cdrom'><target dev='sde' bus='sata'/></disk>"
            "<controller type='scsi' index='0' model='virtio-scsi'/>"
        )
        after, changes, _, notes = self.tune(xml)
        assert after is not None
        units = [
            (
                _child(d, "target").get("dev"),
                _child(d, "target").get("bus"),
                addr.get("unit") if (addr := d.find("address")) is not None else None,
            )
            for d in self.disks(after)
        ]
        self.assertEqual(
            units,
            [
                ("sda", "scsi", "0"),
                ("sdb", "scsi", "1"),
                ("sdc", "scsi", "2"),
                ("sdd", "sata", None),
                ("sde", "sata", None),
            ],
        )
        self.assertIn("disk hda: bus ide -> scsi (virtio-scsi controller 0, unit 2), renamed hda -> sdc", changes)
        self.assertNotIn("add a virtio-scsi controller (index 0)", changes)
        self.assertEqual(notes[0], "disk sdd: a network disk: left as it is (only file and block disks are tuned)")
        self.assertIn("disk sdb: io (default) -> native", changes)  # block disks: tuned too

    def test_driver_attributes_merge_and_missing_driver(self) -> None:
        xml = with_devices(
            "<disk type='file' device='disk'><driver name='qemu' type='raw' cache='writeback' "
            "error_policy='stop' discard='unmap'/><source file='/a'/><target dev='vda' bus='virtio'/>"
            "</disk><disk type='file' device='disk'><source file='/b'/>"
            "<target dev='vdb' bus='virtio'/></disk>"
        )
        after, changes, _, _ = self.tune(xml)
        assert after is not None
        a, b = self.disks(after)
        self.assertEqual(
            _child(a, "driver").attrib,
            {
                "name": "qemu",
                "type": "raw",
                "cache": "none",
                "error_policy": "stop",
                "discard": "unmap",
                "io": "native",
                "detect_zeroes": "unmap",
            },
        )
        self.assertEqual(
            _child(b, "driver").attrib,
            {"name": "qemu", "cache": "none", "io": "native", "discard": "unmap", "detect_zeroes": "unmap"},
        )
        self.assertEqual(next(iter(b)).tag, "driver")
        self.assertIn("disk vda: cache writeback -> none", changes)
        self.assertNotIn("disk vda: discard", " ".join(changes))
        self.assertFalse(any(" bus " in c for c in changes))  # virtio-blk stays

    def test_knobs_skip_items(self) -> None:
        kn = dict(ALL_ON, VM_TUNE_DISK_BUS=False, VM_TUNE_NIC=False)
        _, changes, held, _ = self.tune(old_domain(), kn=kn)
        self.assertEqual(held, [])
        self.assertFalse(any(" bus " in c or "network" in c for c in changes))
        _, changes, _, _ = self.tune(old_domain(), kn=dict(ALL_ON, VM_TUNE_DISK_DRIVER=False))
        self.assertFalse(any("cache" in c for c in changes))
        self.assertTrue(any(" bus " in c for c in changes))

    def test_nic_notes_and_memballoon(self) -> None:
        xml = (
            "<domain><devices><interface type='network'><mac address='52:54:00:00:00:01'/>"
            "<model type='rtl8139'/></interface><interface type='bridge'><mac address='52:54:00:00:00:02'/>"
            "</interface><interface type='hostdev'><mac address='52:54:00:00:00:03'/>"
            "<model type='e1000e'/></interface></devices></domain>"
        )
        after, changes, _, notes = self.tune(xml)
        assert after is not None
        self.assertEqual(changes, ["network card 52:54:00:00:00:01: rtl8139 -> virtio (same MAC)"])
        self.assertIn("network card 52:54:00:00:00:02: no <model>", notes[0])
        self.assertIn("no <memballoon>: not added", notes[1])
        for mac in ("01", "02", "03"):
            self.assertIn(f"52:54:00:00:00:{mac}", after)
        self.assertIn("e1000e", after)  # hostdev: not an emulated card

    def test_guest_kind_and_disk_names(self) -> None:
        osinfo = (
            "<metadata><libosinfo:libosinfo xmlns:libosinfo='http://libosinfo.org/xmlns/libvirt/domain/1.0'>"
            "<libosinfo:os id='{}'/></libosinfo:libosinfo></metadata>"
        )

        def kind(extra: str) -> str:
            return vm_domain_tune.guest_kind(ET.fromstring(f"<domain>{extra}</domain>"))[0]

        self.assertEqual(kind(osinfo.format("http://microsoft.com/win/11")), "windows")
        self.assertEqual(kind(osinfo.format("http://fedoraproject.org/fedora/43")), "linux")
        self.assertEqual(kind(osinfo.format("http://freebsd.org/freebsd/14.0")), "unknown")
        self.assertEqual(kind("<features><hyperv mode='custom'/></features>"), "windows")
        self.assertEqual(kind(""), "unknown")
        for i, n in ((0, "sda"), (25, "sdz"), (26, "sdaa")):
            self.assertEqual(vm_domain_tune.disk_name(i), n)
            self.assertEqual(vm_domain_tune.disk_index(n), i)
        self.assertEqual(vm_domain_tune.disk_index("hdb"), 1)
        self.assertIsNone(vm_domain_tune.disk_index("xvda"))


class TuneEdgeCaseTest(unittest.TestCase):
    """Cases found in review: default namespaces, SCSI host devices, socket NICs."""

    def tune(self, xml: str, allow: bool = True) -> tuple[str | None, list[str], list[str], list[str]]:
        return vm_domain_tune.tune_domain(xml, ALL_ON, allow)

    def test_default_namespace_in_metadata_stays_on_its_element(self) -> None:
        x = old_domain()
        x = x.replace("</metadata>", "  <app xmlns='http://example.com/app/1'><v>1</v></app>\n  </metadata>", 1)
        self.assertIn("example.com/app/1", x)
        after, changes, _, _ = self.tune(x)
        assert after is not None
        self.assertTrue(changes)
        root = ET.fromstring(after)
        self.assertEqual(root.tag, "domain")  # libvirt elements keep no namespace
        self.assertIsNotNone(root.find("devices/disk"))
        self.assertIsNotNone(root.find("metadata/{http://example.com/app/1}app/{http://example.com/app/1}v"))
        self.assertIn("libosinfo:os id=", after)
        self.assertEqual(ET.fromstring(vm_domain_tune.normalized(x)).tag, "domain")
        again, changes2, _, _ = self.tune(after)
        self.assertEqual((changes2, again), ([], after))

    def test_a_scsi_hostdev_unit_is_not_reused(self) -> None:
        devs = (
            "<disk type='file' device='disk'><driver name='qemu' type='qcow2'/><source file='/x.qcow2'/>"
            "<target dev='sda' bus='sata'/><address type='drive' controller='0' bus='0' target='0' unit='0'/>"
            "</disk><controller type='scsi' index='0' model='virtio-scsi'/>"
            "<hostdev mode='subsystem' type='scsi'><source><adapter name='scsi_host0'/>"
            "<address bus='0' target='0' unit='0'/></source>"
            "<address type='drive' controller='0' bus='0' target='0' unit='0'/></hostdev>"
        )
        after, changes, _, _ = self.tune(with_devices(devs))
        assert after is not None
        self.assertIn("disk sda: bus sata -> scsi (virtio-scsi controller 0, unit 1)", changes)
        disk = ET.fromstring(after).find("devices/disk")
        assert disk is not None
        self.assertEqual(_child(disk, "address").get("unit"), "1")

    def test_socket_network_cards_are_tuned(self) -> None:
        for kind in ("mcast", "server", "client", "udp", "null"):
            devs = (
                f"<interface type='{kind}'><mac address='52:54:00:00:00:01'/><source address='230.0.0.1' "
                f"port='5558'/><model type='rtl8139'/></interface>"
            )
            after, changes, held, _ = self.tune(with_devices(devs))
            assert after is not None
            self.assertEqual(changes, ["network card 52:54:00:00:00:01: rtl8139 -> virtio (same MAC)"], kind)
            self.assertIn("52:54:00:00:00:01", after)
            _, _, held, _ = self.tune(with_devices(devs), allow=False)
            self.assertEqual(held, ["network card 52:54:00:00:00:01: rtl8139 -> virtio"], kind)
        devs = "<interface type='vhostuser'><mac address='52:54:00:00:00:02'/><model type='virtio'/></interface>"
        self.assertEqual(self.tune(with_devices(devs))[1], [])

    def test_no_devices_and_the_memballoon_notes(self) -> None:
        self.assertEqual(
            self.tune("<domain type='kvm'><name>t</name></domain>\n"),
            (None, [], [], ["no <devices> in the definition"]),
        )
        _, changes, held, notes = self.tune(
            "<domain type='kvm'><name>t</name><devices><memballoon model='none'/></devices></domain>\n"
        )
        self.assertEqual((changes, held, notes), ([], [], ["memballoon model='none': left as it is"]))

    def test_a_driver_other_than_qemu_is_left_as_it_is(self) -> None:
        devs = "<disk type='file' device='disk'><driver name='tap'/><source file='/a'/><target dev='vda' bus='virtio'/></disk>"
        after, changes, held, notes = self.tune(with_devices(devs))
        assert after is not None
        self.assertEqual((changes, held, notes), ([], [], ["disk vda: driver tap: left as it is"]))
        self.assertIn('<driver name="tap" />', after)

    def test_without_any_controller_the_new_one_goes_after_the_last_disk(self) -> None:
        devs = (
            "<disk type='file' device='disk'><source file='/a'/><target dev='sda' bus='sata'/></disk>"
            "<disk type='file' device='cdrom'><target dev='sdb' bus='sata'/></disk>"
            "<interface type='network'><model type='virtio'/></interface>"
        )
        after, changes, held, notes = self.tune(with_devices(devs))
        assert after is not None
        self.assertEqual(
            changes,
            [
                "disk sda: cache (default) -> none",
                "disk sda: io (default) -> native",
                "disk sda: discard (default) -> unmap",
                "disk sda: detect_zeroes (default) -> unmap",
                "add a virtio-scsi controller (index 0)",
                "disk sda: bus sata -> scsi (virtio-scsi controller 0, unit 0)",
            ],
        )
        self.assertEqual((held, notes), ([], []))
        self.assertEqual(
            [c.tag for c in _child(ET.fromstring(after), "devices")],
            ["disk", "disk", "controller", "interface", "memballoon"],
        )


class TuneCommandTest(unittest.TestCase):
    """cmd_tune with a fake virsh (in-process: apply asks on a terminal)."""

    @override
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="cst-vm-test-")
        self.addCleanup(shutil.rmtree, self.tmp)
        self.state = "shut off"
        self.calls: list[tuple[str, ...]] = []
        self.defined: list[str] = []
        self.managed = ""
        self.xml = old_domain()
        secret = self.xml.replace("<graphics type='spice'>", "<graphics type='spice' passwd='s3cret'>")
        self.secret = secret

        def virsh(*args: str, timeout: int = 60, detach: bool | None = None) -> tuple[int, str, str]:
            self.calls.append(args)
            if args[0] == "domstate":
                return 0, self.state + "\n", ""
            if args[0] == "dumpxml":
                return 0, (self.secret if "--security-info" in args else self.xml), ""
            if args[:3] == ("list", "--all", "--with-managed-save"):
                return 0, self.managed, ""
            if args[0] == "define":
                with open(args[1]) as f:
                    self.defined.append(f.read())
                self.xml = self.secret = self.defined[-1]
                return 0, "", ""
            return 1, "", "unsupported"

        def _knobs(paths: object) -> dict[str, bool]:
            return dict(ALL_ON)

        self.cfg = vm_wiring.vm_settings(
            {
                "CST_VM_BACKUP_DIR": self.tmp,
                "CST_VM_CPU_CONF": os.path.join(self.tmp, "none.conf"),
                "CST_VM_NONROOT_OK": "1",
            }
        )
        self.commands = FakeCommands(virsh)
        patches: list[AbstractContextManager[object]] = [
            patch_vm("knobs", _knobs),
            no_real_commands(),
        ]
        for p in patches:
            self.enterContext(p)

    def run_cmd(self, apply: bool, flag: bool, answer: bool = True) -> tuple[int, str]:
        out = io.StringIO()

        def _confirm(q: str) -> bool:
            return answer

        with mock.patch("sys.stdout", out):
            rc = vm_cli_tune.cmd_tune(self.cfg, "win11-devbox", apply, flag, commands=self.commands, confirm=_confirm)
        return rc, out.getvalue()

    def test_plan_windows_without_flag(self) -> None:
        rc, out = self.run_cmd(False, False)
        self.assertEqual(rc, 0)
        self.assertIn("guest: Windows (libosinfo http://microsoft.com/win/11)", out)
        self.assertIn("held back: disk sda: bus sata -> scsi", out)
        self.assertIn("pnputil /add-driver D:\\vioscsi\\w11\\amd64\\vioscsi.inf /install", out)
        self.assertIn("sc qc vioscsi", out)
        self.assertIn("cst vm tune apply win11-devbox --guest-has-virtio", out)
        self.assertIn('+      <driver name="qemu" type="qcow2" cache="none"', out)
        self.assertIn("CPU (owned by cst cpu vm-pin, not by tune): CET/MBEC disabled; vCPUs pinned to 12-23", out)
        self.assertEqual(self.defined, [])
        self.assertFalse(any("--security-info" in c for c in self.calls))
        self.assertNotIn("s3cret", out)

    def test_apply_with_flag_refuses_a_running_windows(self) -> None:
        self.state = "running"
        with self.assertRaises(Refused) as e:
            self.run_cmd(True, True)
        self.assertIn("only with the VM shut off", str(e.exception))
        self.assertEqual(self.defined, [])
        # Driver attributes alone may be defined while it runs (effective at the next start).
        rc, out = self.run_cmd(True, False)
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.defined), 1)
        self.assertIn("Effective at the next start", out)

    def test_apply_with_flag_refuses_a_managed_saved_windows(self) -> None:
        self.managed = "win11-devbox\n"
        with self.assertRaises(Refused) as e:
            self.run_cmd(True, True)
        self.assertIn("was saved (managed save), not shut down", str(e.exception))
        self.assertIn("managedsave-remove win11-devbox", str(e.exception))
        self.assertEqual(self.defined, [])
        rc, out = self.run_cmd(False, True)  # the plan says so instead of failing
        self.assertEqual(rc, 0)
        self.assertIn("was saved (managed save)", out)
        # Without the flag only the driver attributes change: no reason to refuse.
        rc, out = self.run_cmd(True, False)
        self.assertEqual((rc, len(self.defined)), (0, 1))

    def test_windows_steps_ask_for_a_full_shutdown(self) -> None:
        _rc, out = self.run_cmd(False, False)
        self.assertIn("shutdown /s /t 0", out)
        self.assertIn("Fast Startup", out)

    def test_apply_with_flag_defines_and_keeps_the_old_definition(self) -> None:
        rc, out = self.run_cmd(True, True)
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.defined), 1)
        new = self.defined[0]
        self.assertIn('passwd="s3cret"', new)  # defined from the --security-info dump
        self.assertIn('model="virtio-scsi"', new)
        self.assertIn("52:54:00:48:14:b1", new)
        self.assertNotIn("s3cret", out)
        keep = os.path.join(self.tmp, "win11-devbox", "definitions")
        saved = [os.path.join(keep, n) for n in os.listdir(keep)]
        self.assertEqual(len(saved), 1)
        self.assertTrue(saved[0].endswith(".before-tune.xml"))
        self.assertEqual(stat.S_IMODE(os.stat(saved[0]).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(keep).st_mode), 0o700)
        with open(saved[0]) as f:
            self.assertIn("bus='sata'", f.read())
        self.assertNotIn("still different", out)
        rc, out = self.run_cmd(False, True)
        self.assertIn("already as cst vm tune recommends", out)

    def test_no_answer_changes_nothing(self) -> None:
        rc, out = self.run_cmd(True, True, answer=False)
        self.assertEqual(rc, 0)
        self.assertIn("Nothing changed.", out)
        self.assertEqual(self.defined, [])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "win11-devbox")))

    def test_hand_migrated_plan_is_clean(self) -> None:
        self.xml = self.secret = real_domain()
        rc, out = self.run_cmd(False, False)
        self.assertEqual(rc, 0)
        self.assertIn("win11-devbox: disks and network card already as cst vm tune recommends.", out)
        self.assertNotIn("held back", out)

    def test_plan_of_a_linux_guest_with_a_knob_off_and_a_note(self) -> None:
        x = old_domain().replace("http://microsoft.com/win/11", "http://fedoraproject.org/fedora/43")
        self.xml = self.secret = x.replace("<memballoon model='virtio'", "<memballoon model='none'")

        def _knobs(paths: object) -> dict[str, bool]:
            return {**ALL_ON, "VM_TUNE_NIC": False}

        with patch_vm("knobs", _knobs):
            rc, out = self.run_cmd(apply=False, flag=False)
        self.assertEqual(rc, 0)
        lines = out.splitlines()
        self.assertEqual(
            lines[: lines.index("--- current")],
            [
                "win11-devbox: shut off; guest: Linux (libosinfo http://fedoraproject.org/fedora/43)",
                f"  skipped by {self.cfg.paths.vm_conf}: VM_TUNE_NIC=no",
                "  change: disk sda: cache (default) -> none",
                "  change: disk sda: io (default) -> native",
                "  change: disk sda: discard (default) -> unmap",
                "  change: disk sda: detect_zeroes (default) -> unmap",
                "  change: add a virtio-scsi controller (index 0)",
                "  change: disk sda: bus sata -> scsi (virtio-scsi controller 0, unit 0)",
                "  note: memballoon model='none': left as it is",
                (
                    "  CPU (owned by cst cpu vm-pin, not by tune): CET/MBEC disabled; vCPUs pinned to 12-23; check: cst cpu "
                    "vm-pin plan"
                ),
                (
                    "  note: Linux has the virtio drivers in its kernel; an initramfs built with only the needed drivers "
                    "(hostonly) may lack virtio_scsi: check `lsinitrd | grep virtio` in the guest first."
                ),
                "",
            ],
        )
        self.assertEqual(
            lines[-2:],
            ["", "Plan only. Apply with: cst vm tune apply win11-devbox   (effective at the VM's next start)"],
        )

    def test_apply_needs_root(self) -> None:
        def _uid() -> int:
            return 1000

        self.cfg = replace(self.cfg, nonroot_ok=False)
        with mock.patch.object(os, "geteuid", _uid), self.assertRaises(Refused):
            self.run_cmd(True, True)


# ---- NOCOW of the VM image folders ----------------------------------------------------------------
class NocowTest(unittest.TestCase):
    """The probe with fake inode flags (scratch folders are rarely btrfs)."""

    @override
    def setUp(self) -> None:
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="cst-vm-test-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.home = os.path.join(self.tmp, "home")
        self.system = os.path.join(self.tmp, "var", "lib", "libvirt", "images")
        self.boxes = os.path.join(self.home, ".local", "share", "gnome-boxes", "images")
        for d in (self.system, self.boxes):
            os.makedirs(d)
        self.flags: dict[str, int | None] = {}  # path -> flags (None: not readable); missing: 0 (copy-on-write)

        def _is_btrfs(p: str) -> bool:
            return True

        def _inode_flags(p: str) -> int | None:
            return self.flags.get(p, 0)

        def _user_home(sudo_user: str | None) -> str:
            return self.home

        def _knobs(paths: object) -> dict[str, bool]:
            return dict(ALL_ON)

        self.cfg = vm_wiring.vm_settings({"CST_VM_SYSTEM_IMAGES": self.system})
        patches: list[AbstractContextManager[object]] = [
            patch_vm("is_btrfs", _is_btrfs),
            patch_vm("readable_inode_flags", _inode_flags),
            patch_vm("user_home", _user_home),
            patch_vm("knobs", _knobs),
        ]
        for p in patches:
            self.enterContext(p)

    def file(self, d: str, name: str, size: int = 4096) -> str:
        p = os.path.join(d, name)
        with open(p, "wb") as f:
            f.write(b"x" * size)
        return p

    def dirs(self) -> dict[str, vm_domain.ImageProbe]:
        return {d.path: vm_adapters_images.probe_dir(d) for d in vm_adapters_images.image_dirs(self.cfg)}

    def out(self, fn: Callable[..., int | None], *args: object) -> tuple[int | None, str]:
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = fn(self.cfg, *args)
        return rc, buf.getvalue()

    def test_probe_and_plan(self) -> None:
        win = self.file(self.system, "win.qcow2")
        self.file(self.system, "virtio-win.iso")
        self.file(self.system, "old.qcow2.cow-old")
        self.flags[self.system] = inode_attrs.FS_NOCOW_FL
        self.flags[self.boxes] = 0
        good = self.file(self.boxes, "fedora")
        self.flags[good] = inode_attrs.FS_NOCOW_FL
        d = self.dirs()
        s = d[self.system]
        self.assertEqual((s.present, s.nocow, s.listed), (True, True, True))
        self.assertEqual([i.name for i in s.images], ["win.qcow2"])
        self.assertEqual(s.leftovers, ["old.qcow2.cow-old"])
        self.assertFalse(d[os.path.join(self.home, ".local/share/libvirt/images")].present)
        rc, out = self.out(vm_cli_nocow.cmd_nocow_plan)
        self.assertEqual(rc, 0)
        self.assertIn("still copy-on-write: win.qcow2", out)
        self.assertIn(f"sudo mv {win} {win}.cow-old", out)
        self.assertIn(f"sudo cp -a --reflink=never --sparse=auto {win}.cow-old {win}", out)
        self.assertIn("leftover of a conversion: old.qcow2.cow-old", out)
        self.assertIn(f"{self.boxes}  [GNOME Boxes (RPM)]\n  NOCOW mark (+C): no", out)
        self.assertIn("NOCOW images: fedora", out)
        self.assertIn(f"Set the mark with: cst-vm nocow apply   (folders: {self.boxes})", out)
        self.assertIn("not present", out)
        self.assertNotIn("virtio-win.iso", out)

    def test_nocow_lines_of_an_unlistable_folder_and_of_cow_images_without_the_hints(self) -> None:
        system = vm_domain.ImageProbe("system", "/s", "sys", present=True, btrfs=True, nocow=None, listed=False)
        self.assertEqual(
            vm_domain.nocow_lines(system, "cst vm"),
            ["/s  [sys]", "  NOCOW mark (+C): not readable as your user (root-only folder): cst vm nocow plan --root"],
        )
        user = vm_domain.ImageProbe("user", "/u", "usr", present=True, btrfs=True, nocow=False, listed=False)
        self.assertEqual(
            vm_domain.nocow_lines(user, "cst vm"),
            [
                "/u  [usr]",
                "  NOCOW mark (+C): no: cst vm nocow apply sets it (only files created later get it)",
                "  images: folder not listable as your user",
            ],
        )
        empty = vm_domain.ImageProbe("user", "/e", "e", present=True, btrfs=None, nocow=True, listed=True)
        self.assertEqual(vm_domain.nocow_lines(empty, "p"), ["/e  [e]", "  NOCOW mark (+C): yes", "  images: none"])
        images = [
            vm_domain.ImageInfo("a.qcow2", "/i/a.qcow2", 3 * 2**30, 5 * 2**30, nocow=False),
            vm_domain.ImageInfo("b.raw", "/i/b.raw", 0, 0, None),
            vm_domain.ImageInfo("c.qcow2", "/i/c.qcow2", 0, 0, nocow=True),
            vm_domain.ImageInfo("d.qcow2", "/i/d.qcow2", 2**20, 2**21, nocow=False),
        ]
        folder = vm_domain.ImageProbe(
            "system",
            "/i",
            "img",
            present=True,
            btrfs=True,
            nocow=True,
            listed=True,
            images=images,
            leftovers=["x.cow-old"],
        )
        self.assertEqual(
            vm_domain.nocow_lines(folder, "p", verbose=False),
            [
                "/i  [img]",
                "  NOCOW mark (+C): yes",
                "  NOCOW images: c.qcow2",
                "  images whose mark is not readable as your user: b.raw (p nocow plan --root)",
                "  still copy-on-write: a.qcow2  3.0 GiB allocated, 5.0 GiB apparent",
                "  still copy-on-write: d.qcow2  1.0 MiB allocated, 2.0 MiB apparent",
                "  leftover of a conversion: x.cow-old (remove it once the VM booted well from the new file)",
            ],
        )
        verbose = vm_domain.nocow_lines(folder, "p")
        self.assertEqual(verbose[5], "    to convert (every VM using it shut off; needs about 3.0 GiB free):")
        self.assertEqual(verbose[6:12], [f"      {ln}" for ln in vm_domain.convert_lines(images[0], system=True)])
        self.assertEqual(verbose[12], "  still copy-on-write: d.qcow2  1.0 MiB allocated, 2.0 MiB apparent")
        self.assertEqual(len(verbose), 21)

    def test_mark_system_dir_as_root(self) -> None:
        path = os.path.join(self.tmp, "var", "lib", "libvirt", "new-images")
        ran: list[list[str]] = []

        def fake_run(cmd: Sequence[str], timeout: int = 120) -> tuple[int, str, str]:
            ran.append(list(cmd))
            return 0, "", ""

        def _root() -> int:
            return 0

        def mark(p: str) -> None:
            self.flags[p] = inode_attrs.FS_NOCOW_FL

        def no_mark(p: str) -> None:
            pass

        def refused(p: str) -> None:
            raise OSError(errno.EPERM, "Operation not permitted")

        absent = vm_domain.ImageProbe("system", path, "x")
        present = vm_domain.ImageProbe("system", path, "x", present=True)
        with mock.patch.object(os, "geteuid", _root), patch_vm("run", fake_run):
            with patch_vm("mark_folder_nocow", mark):
                self.assertEqual(vm_adapters_images.mark_system_dir(absent, print), "")
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o711)
            self.assertEqual(ran, [["restorecon", path]])
            self.flags[path] = 0
            with patch_vm("mark_folder_nocow", no_mark):
                self.assertEqual(vm_adapters_images.mark_system_dir(present, print), f"{path}: the mark did not stick")
            with patch_vm("mark_folder_nocow", refused):
                self.assertEqual(vm_adapters_images.mark_system_dir(present, print), f"{path}: Operation not permitted")
            orphan = vm_domain.ImageProbe("system", os.path.join(self.tmp, "no", "such", "images"), "x")
            with patch_vm("mark_folder_nocow", mark):
                self.assertEqual(
                    vm_adapters_images.mark_system_dir(orphan, print), f"{orphan.path}: No such file or directory"
                )
        self.assertEqual(ran, [["restorecon", path]])

    def test_mark_system_dir_through_sudo_stops_at_the_failed_step(self) -> None:
        new = self.system + " new"
        ran: list[list[str]] = []
        said: list[str] = []

        def on_terminal(cmd: Sequence[str]) -> int:
            ran.append(list(cmd))
            return 1 if cmd[2] == "install" else 0

        def fake_run(cmd: Sequence[str], timeout: int = 120) -> tuple[int, str, str]:
            ran.append(list(cmd))
            return 1, "", ""

        def _user() -> int:
            return 1000

        with (
            mock.patch.object(os, "geteuid", _user),
            patch_vm("run_on_terminal", on_terminal),
            patch_vm("run", fake_run),
        ):
            err = vm_adapters_images.mark_system_dir(vm_domain.ImageProbe("system", new, "x"), said.append)
            self.assertEqual(err, f"sudo install {shlex.quote(new)}: exit 1")
            self.assertEqual(ran, [["sudo", "--", "install", "-d", "-o", "root", "-g", "root", "-m", "0711", new]])
            self.assertEqual(said, [f"  sudo install -d -o root -g root -m 0711 {shlex.quote(new)}"])
            ran.clear()
            present = vm_domain.ImageProbe("system", self.system, "x", present=True)
            err = vm_adapters_images.mark_system_dir(present, said.append)
        self.assertEqual(err, f"{self.system}: the mark could not be confirmed (sudo lsattr -d {self.system})")
        self.assertEqual(
            ran, [["sudo", "--", "chattr", "+C", self.system], ["sudo", "--", "lsattr", "-d", self.system]]
        )

    def test_convert_lines_order(self) -> None:
        img = vm_domain.ImageInfo("w b.qcow2", "/i/w b.qcow2", 0, 0, False)
        lines = vm_domain.convert_lines(img, False)
        self.assertEqual([ln.split()[0] for ln in lines], ["mv", "install", "chattr", "cp", "cmp", "#"])
        self.assertIn("install -m 0600 /dev/null '/i/w b.qcow2'", lines[1])
        self.assertTrue(lines[-1].startswith("# start the VM; after a good boot: rm "))
        self.assertTrue(all(ln.startswith(("sudo ", "# ")) for ln in vm_domain.convert_lines(img, True)))

    def test_unreadable_is_never_copy_on_write(self) -> None:
        self.file(self.system, "win.qcow2")
        self.flags[self.system] = None
        self.flags[os.path.join(self.system, "win.qcow2")] = None
        self.flags[self.boxes] = inode_attrs.FS_NOCOW_FL
        real_scandir = os.scandir

        def scandir(p: str) -> AbstractContextManager[Iterator[os.DirEntry[str]]]:
            if p == self.system:
                raise PermissionError(13, "Permission denied")
            return real_scandir(p)

        with mock.patch.object(os, "scandir", scandir):
            _rc, out = self.out(vm_cli_nocow.cmd_nocow_plan)
        self.assertIn("NOCOW mark (+C): not readable as your user (root-only folder): cst-vm nocow plan --root", out)
        self.assertNotIn("still copy-on-write", out)
        self.assertNotIn(": no:", out)
        # Readable listing but unreadable image flags (qemu's 0600 files): reported as unknown.
        _rc, out = self.out(vm_cli_nocow.cmd_nocow_plan)
        self.assertIn("images whose mark is not readable as your user: win.qcow2", out)
        self.assertNotIn("still copy-on-write", out)

    def test_not_btrfs_and_missing_system_folder(self) -> None:
        def _not_btrfs(p: str) -> bool:
            return False

        with patch_vm("is_btrfs", _not_btrfs):
            _rc, out = self.out(vm_cli_nocow.cmd_nocow_plan)
        self.assertIn("not on btrfs (NOCOW does not apply)", out)
        self.assertIn("No folder to mark.", out)
        os.rmdir(self.system)
        d = self.dirs()[self.system]
        self.assertTrue(vm_adapters_images.needs_mark(d))  # /var/lib/libvirt is there: create it
        os.rmdir(os.path.dirname(self.system))
        self.assertFalse(vm_adapters_images.needs_mark(self.dirs()[self.system]))  # libvirt not installed

    def test_knob_off(self) -> None:
        def _knobs_off(paths: object) -> dict[str, bool]:
            return dict(ALL_ON, VM_NOCOW=False)

        with patch_vm("knobs", _knobs_off):
            _rc, out = self.out(vm_cli_nocow.cmd_nocow_plan)
            self.assertIn("VM_NOCOW=no", out)
            _rc, out = self.out(vm_cli_nocow.cmd_nocow_apply)
            self.assertIn("nothing to do", out)

    def test_apply_marks_user_folders_and_uses_sudo_for_the_system_one(self) -> None:
        self.flags[self.system] = None
        self.flags[self.boxes] = 0
        marked: list[str] = []
        sudo: list[list[str]] = []

        def mark_folder_nocow(p: str) -> None:
            marked.append(p)
            self.flags[p] = inode_attrs.FS_NOCOW_FL

        def fake_sub_run(
            cmd: Sequence[str], check: bool = False, env: Mapping[str, str] | None = None
        ) -> subprocess.CompletedProcess[bytes]:
            sudo.append(list(cmd))
            return subprocess.CompletedProcess(list(cmd), 0)

        def fake_run(cmd: Sequence[str], timeout: int = 120) -> tuple[int, str, str]:
            sudo.append(list(cmd))
            return 0, "-----C---- x", ""

        def _uid() -> int:
            return 1000

        def _confirm(q: str) -> bool:
            return True

        with (
            patch_vm("mark_folder_nocow", mark_folder_nocow),
            mock.patch.object(os, "geteuid", _uid),
            mock.patch.object(subprocess, "run", fake_sub_run),
            patch_vm("run", fake_run),
            patch_vm("confirm", _confirm),
        ):
            rc, out = self.out(vm_cli_nocow.cmd_nocow_apply)
        self.assertEqual(rc, 0, out)
        self.assertEqual(marked, [self.boxes])
        self.assertEqual(
            sudo, [["sudo", "--", "chattr", "+C", self.system], ["sudo", "--", "lsattr", "-d", self.system]]
        )
        self.assertIn(f"done: {self.system}", out)
        self.assertIn("existing images stay as they are", out)
        # An existing folder whose mark this user cannot read: set again, and said so.
        self.assertIn(
            f"  mark +C: {self.system} (sudo) (its mark is not readable as your user: set again, harmless)",
            out.splitlines(),
        )

    def test_apply_creates_a_missing_system_folder_like_libvirt(self) -> None:
        os.rmdir(self.system)
        self.flags[self.boxes] = inode_attrs.FS_NOCOW_FL
        sudo: list[list[str]] = []

        def fake_sub_run(
            cmd: Sequence[str], check: bool = False, env: Mapping[str, str] | None = None
        ) -> subprocess.CompletedProcess[bytes]:
            sudo.append(list(cmd))
            return subprocess.CompletedProcess(list(cmd), 0)

        def fake_run(cmd: Sequence[str], timeout: int = 120) -> tuple[int, str, str]:
            return 0, "-----C---- x", ""

        def _uid() -> int:
            return 1000

        def _confirm(q: str) -> bool:
            return True

        with (
            mock.patch.object(os, "geteuid", _uid),
            mock.patch.object(subprocess, "run", fake_sub_run),
            patch_vm("run", fake_run),
            patch_vm("confirm", _confirm),
        ):
            rc, out = self.out(vm_cli_nocow.cmd_nocow_apply)
        self.assertEqual(rc, 0, out)
        self.assertEqual(
            sudo,
            [
                ["sudo", "--", "install", "-d", "-o", "root", "-g", "root", "-m", "0711", self.system],
                ["sudo", "--", "restorecon", self.system],
                ["sudo", "--", "chattr", "+C", self.system],
            ],
        )
        # A folder about to be created has no mark to read: the line says it is created with it, nothing more.
        self.assertIn(f"  create (root:root 0711) and mark +C: {self.system} (sudo)", out.splitlines())
        self.assertNotIn("not readable", out)

    def test_a_symlinked_folder_is_never_created_or_marked(self) -> None:
        real = os.path.join(self.tmp, "elsewhere")
        os.makedirs(real)
        os.chmod(real, 0o755)
        os.rmdir(self.system)
        os.symlink(real, self.system)
        libvirt_user = os.path.join(self.home, ".local", "share", "libvirt", "images")
        os.makedirs(os.path.dirname(libvirt_user))
        os.symlink(real, libvirt_user)
        self.flags[self.boxes] = inode_attrs.FS_NOCOW_FL
        d = self.dirs()
        for p in (self.system, libvirt_user):
            self.assertEqual((d[p].present, d[p].link), (False, real))
            self.assertFalse(vm_adapters_images.needs_mark(d[p]))
        rc, out = self.out(vm_cli_nocow.cmd_nocow_plan)
        self.assertIn(
            f"{self.system}  [libvirt qemu:///system: virt-manager, virsh]: a symbolic link to {real}: "
            "not managed by CST",
            out,
        )
        self.assertIn("No folder to mark.", out)
        self.assertNotIn("not created yet", out)
        sudo: list[list[str]] = []

        def fake_sub_run(
            cmd: Sequence[str], check: bool = False, env: Mapping[str, str] | None = None
        ) -> subprocess.CompletedProcess[bytes]:
            sudo.append(list(cmd))
            return subprocess.CompletedProcess(list(cmd), 0)

        def _confirm(q: str) -> bool:
            return True

        with (
            mock.patch.object(subprocess, "run", fake_sub_run),
            patch_vm("confirm", _confirm),
        ):
            rc, out = self.out(vm_cli_nocow.cmd_nocow_apply)
        self.assertEqual((rc, sudo), (0, []))
        self.assertIn("already has the NOCOW mark (+C) (symbolic links are not managed).", out)
        self.assertEqual(stat.S_IMODE(os.stat(real).st_mode), 0o755)  # target untouched
        # Even if the folder turns into a link between the probe and the action.
        probe = vm_domain.ImageProbe("system", self.system, "x", present=False, link=None, nocow=None)
        self.assertIn("symbolic link: not touched", vm_adapters_images.mark_system_dir(probe, print))

    def test_apply_with_nothing_to_do_and_without_a_terminal(self) -> None:
        self.flags[self.system] = self.flags[self.boxes] = inode_attrs.FS_NOCOW_FL
        _rc, out = self.out(vm_cli_nocow.cmd_nocow_apply)
        self.assertIn("already has the NOCOW mark", out)
        self.flags[self.boxes] = 0
        with mock.patch("sys.stdin", io.StringIO("")), self.assertRaises(Refused):
            self.out(vm_cli_nocow.cmd_nocow_apply)

    def test_status_lists_the_folders(self) -> None:
        self.flags[self.system] = self.flags[self.boxes] = inode_attrs.FS_NOCOW_FL

        def _virsh(*a: str, timeout: int = 60, detach: bool | None = None) -> tuple[int, str, str]:
            return (0, "shut off\n", "") if a[0] == "domstate" else (0, real_domain(), "")

        def _read_index(cfg: object) -> list[dict[str, object]]:
            return []

        with (
            patch_virsh(_virsh),
            patch_vm("read_index", _read_index),
        ):
            _rc, out = self.out(vm_cli_status.cmd_status, "win11-devbox", TOOL)
        self.assertIn("hardware: disks and network card as tune recommends", out)
        self.assertIn("VM image folders (NOCOW):", out)
        self.assertIn(f"  {self.system}  [libvirt qemu:///system: virt-manager, virsh]", out)
        self.assertNotIn("to convert", out)


class BtrfsReflinkTest(unittest.TestCase):
    """On a real btrfs (a scratch folder under ~/.cache, skipped elsewhere):
    a NOCOW image still gets a reflink backup, because the backup pre-creates
    a NOCOW destination; without it, the clone fails (the negative control)."""

    @override
    def setUp(self) -> None:
        cache = os.path.join(os.path.expanduser("~"), ".cache")
        if not os.path.isdir(cache) or vm_adapters_images.is_btrfs(cache) is not True:
            self.skipTest("~/.cache is not on btrfs")
        self.tmp = tempfile.mkdtemp(prefix="cst-vm-reflink-", dir=cache)
        self.addCleanup(shutil.rmtree, self.tmp)
        # The scratch folder itself copy-on-write, whatever ~/.cache has.
        flags = vm_adapters_images.readable_inode_flags(self.tmp)
        assert flags is not None
        self.setflags(self.tmp, flags & ~inode_attrs.FS_NOCOW_FL, directory=True)

    def setflags(self, path: str, flags: int, directory: bool = False) -> None:
        import fcntl

        fd = os.open(path, os.O_RDONLY | (os.O_DIRECTORY if directory else 0))
        try:
            fcntl.ioctl(fd, inode_attrs.FS_IOC_SETFLAGS, struct.pack("l", flags))
        finally:
            os.close(fd)

    def test_reflink_of_a_nocow_image(self) -> None:
        src = os.path.join(self.tmp, "img.qcow2")
        open(src, "wb").close()
        src_flags = vm_adapters_images.readable_inode_flags(src)
        assert src_flags is not None
        self.setflags(src, src_flags | inode_attrs.FS_NOCOW_FL)  # only while empty
        with open(src, "ab") as f:
            f.write(os.urandom(1 << 20))
        if not vm_adapters_images.nocow(src):
            self.skipTest("NOCOW not settable here")
        plain = os.path.join(self.tmp, "plain.qcow2")
        r = subprocess.run(["cp", "--reflink=always", src, plain], check=False, capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0, "btrfs cloned NOCOW -> COW: the negative control failed")
        dest = os.path.join(self.tmp, "backup", "img.qcow2")
        vm_adapters_backup.copy(vm_wiring.vm_settings({}), src, dest, "reflink", True)
        self.assertTrue(vm_adapters_images.nocow(dest))
        with open(src, "rb") as a, open(dest, "rb") as b:
            self.assertEqual(a.read(), b.read())
        # Restoring a copy-on-write backup onto the NOCOW image (the restore
        # commands use --reflink=auto): a real copy, and the image stays NOCOW.
        cow = os.path.join(self.tmp, "cow-backup.qcow2")
        with open(cow, "wb") as f:
            f.write(os.urandom(1 << 20))
        self.assertFalse(vm_adapters_images.nocow(cow))
        r = subprocess.run(["cp", "--reflink=auto", "-a", cow, src], check=False, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(vm_adapters_images.nocow(src))
        with open(src, "rb") as a, open(cow, "rb") as b:
            self.assertEqual(a.read(), b.read())


class SetupScriptTest(unittest.TestCase):
    def run_setup(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", SETUP, *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
            env={"PATH": "/usr/bin:/bin", "CST_PROG": "cst vm"},
            stdin=subprocess.DEVNULL,
        )

    def test_tune_and_nocow_routing(self) -> None:
        r = self.run_setup("tune")
        self.assertEqual(r.returncode, 2)
        self.assertIn("tune plan|apply", r.stderr)
        r = self.run_setup("nocow", "bogus")
        self.assertEqual(r.returncode, 2)
        # Changing commands refuse in a container, before any sudo.
        for args in (("tune", "apply", "w"), ("nocow", "apply"), ("nocow", "plan", "--root")):
            r = subprocess.run(
                ["bash", SETUP, *args],
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
                env={"PATH": "/usr/bin:/bin", "CST_PROG": "cst vm", "CST_VM_CONTAINER": "1"},
                stdin=subprocess.DEVNULL,
            )
            self.assertEqual(r.returncode, 1, args)
            self.assertIn("must run on the host", r.stderr)

    def test_help_and_unknown(self) -> None:
        r = self.run_setup("help")
        self.assertEqual(r.returncode, 0)
        self.assertIn("backup [VM] [--full]", r.stdout)
        self.assertIn("tune plan [VM] [--guest-has-virtio]", r.stdout)
        self.assertIn("nocow plan [--root]", r.stdout)
        self.assertIn("Usage: cst vm <command>", r.stdout)
        r = self.run_setup("nope")
        self.assertEqual(r.returncode, 2)
        self.assertIn("Unknown command: nope", r.stderr)

    def test_status_in_a_container_without_flatpak_spawn(self) -> None:
        # A CI container: no way to the host, no virsh. Info lines, exit 0.
        tmp = tempfile.mkdtemp(prefix="cst-vm-test-")
        self.addCleanup(shutil.rmtree, tmp)
        for tool in ("bash", "python3", "readlink", "dirname", "sed", "env"):
            resolved = shutil.which(tool)
            assert resolved is not None
            os.symlink(resolved, os.path.join(tmp, tool))
        r = subprocess.run(
            ["bash", SETUP, "status", "win"],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
            env={
                "PATH": tmp,
                "CST_PROG": "cst vm",
                "CST_VM_CONTAINER": "1",
                "CST_VM_INDEX": os.path.join(tmp, "none.json"),
                "CST_VM_CPU_CONF": os.path.join(tmp, "none.conf"),
            },
            stdin=subprocess.DEVNULL,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("cannot reach the host from this container", r.stdout)
        self.assertIn("win: virsh not found", r.stdout)
        self.assertNotIn("not found", r.stderr)

    def test_registered_in_cst(self) -> None:
        r = subprocess.run(
            ["bash", os.path.join(REPO, "cst"), "help"],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
            stdin=subprocess.DEVNULL,
        )
        self.assertIn("vm         the libvirt VM", r.stdout)
        self.assertEqual(MODULE_BY_NAME["vm"].script, "vm-setup.sh")
        self.assertFalse(MODULE_BY_NAME["vm"].status_needs_root)


class PackageTest(unittest.TestCase):
    """The vm package's settings, parsing, dispatch and virsh wrapper (in-process)."""

    def test_settings_from_the_environment(self) -> None:
        variables = {
            "backup_dir": "CST_VM_BACKUP_DIR",
            "index": "CST_VM_INDEX",
            "torn": "CST_VM_TORN",
            "swtpm_dir": "CST_VM_SWTPM_DIR",
            "vm_conf": "CST_VM_CONF",
            "cpu_conf": "CST_VM_CPU_CONF",
            "system_images": "CST_VM_SYSTEM_IMAGES",
            "nas_conf": "CST_VM_NAS_CONF",
            "restic_password": "CST_VM_RESTIC_PASSWORD",
            "restic_cache": "CST_VM_RESTIC_CACHE",
            "nas_stage": "CST_VM_NAS_STAGE",
            "run_dir": "CST_VM_RUN_DIR",
            "notify": "CST_VM_NOTIFY",
            "alerts": "CST_VM_ALERTS",
            "unit_dir": "CST_VM_UNIT_DIR",
            "sbin_copy": "CST_VM_SBIN_COPY",
            "install_record": "CST_VM_INSTALL_RECORD",
        }
        moved = vm_wiring.vm_paths({var: f"/t/{field}" for field, var in variables.items()})
        self.assertEqual({f: getattr(moved, f) for f in variables}, {f: f"/t/{f}" for f in variables})
        machine = vm_wiring.vm_paths(dict.fromkeys(variables.values(), ""))  # empty: the machine's path
        self.assertEqual(machine.torn, "/var/lib/cst/vm-nas-torn.json")
        self.assertEqual(
            (machine.backup_dir, machine.index, machine.vm_conf, machine.unit_dir, machine.sbin_copy),
            (
                "/var/lib/libvirt/cst-backups",
                "/var/lib/cst/vm-backups.json",
                "/etc/cst/vm.conf",
                "/etc/systemd/system",
                "/usr/local/sbin/cst-vm",
            ),
        )
        cfg = vm_wiring.vm_settings({"CST_PROG": "./cst vm", "CST_VM_NONROOT_OK": "1", "CST_VM_COMMIT_TIMEOUT": "60"})
        self.assertEqual((cfg.prog, cfg.cst, cfg.nonroot_ok, cfg.under_systemd), ("./cst vm", "./cst", True, False))
        self.assertEqual((cfg.commit_timeout, cfg.snapshot_timeout, cfg.snapshot_settle), (60, 600, 600))
        plain = vm_wiring.vm_settings({"INVOCATION_ID": "x", "CST_VM_NOW": "5"})
        self.assertEqual((plain.prog, plain.cst, plain.under_systemd, plain.now), ("cst-vm", "cst", True, "5"))
        with self.assertRaises(ValueError):
            vm_wiring.vm_settings({"CST_VM_SNAPSHOT_TIMEOUT": "ten"})

    def test_knobs_and_nas_numbers_from_vm_conf(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conf = os.path.join(tmp, "vm.conf")
            self.assertEqual(
                vm_adapters.knobs(replace(PATHS, vm_conf=conf)),
                {"VM_NOCOW": True, "VM_TUNE_DISK_BUS": True, "VM_TUNE_DISK_DRIVER": True, "VM_TUNE_NIC": True},
            )
            numbers = ("VM_NAS_KEEP_WEEKLY", "VM_NAS_KEEP_MONTHLY", "VM_NAS_TIMEOUT_HOURS")
            self.assertEqual([vm_adapters.conf_number(replace(PATHS, vm_conf=conf), k) for k in numbers], [4, 3, 6])
            with open(conf, "w") as f:
                f.write(
                    "# comment\n"
                    "VM_NOCOW='no'\n"
                    "VM_TUNE_DISK_BUS=yes\n"
                    "VM_TUNE_DISK_DRIVER=0\n"
                    "VM_TUNE_NIC=off\n"
                    'VM_NAS_KEEP_WEEKLY="8"\n'
                    "VM_NAS_KEEP_MONTHLY=bad\n"
                    "VM_NAS_TIMEOUT_HOURS=12\n"
                )
            self.assertEqual(
                vm_adapters.knobs(replace(PATHS, vm_conf=conf)),
                {"VM_NOCOW": False, "VM_TUNE_DISK_BUS": True, "VM_TUNE_DISK_DRIVER": False, "VM_TUNE_NIC": False},
            )
            # VM_NAS_KEEP_MONTHLY=bad does not read: None (a NAS backup names it and skips its retention).
            self.assertEqual([vm_adapters.conf_number(replace(PATHS, vm_conf=conf), k) for k in numbers], [8, None, 12])

    def test_vm_conf_numbers_in_other_digits_do_not_read(self) -> None:
        # str.isdigit() takes them all; int() refuses the first and past its digit limit, and reads the
        # Arabic-Indic eight as 8, a number bash does not read. None: a NAS backup names each (it used
        # to take the default without a word).
        with tempfile.TemporaryDirectory() as tmp:
            conf = os.path.join(tmp, "vm.conf")
            with open(conf, "w", encoding="utf-8") as f:
                f.write(
                    "VM_NAS_KEEP_WEEKLY=\N{SUPERSCRIPT TWO}\n"
                    "VM_NAS_KEEP_MONTHLY=\N{ARABIC-INDIC DIGIT EIGHT}\n"
                    f"VM_NAS_TIMEOUT_HOURS={'1' * 5000}\n"
                )
            numbers = ("VM_NAS_KEEP_WEEKLY", "VM_NAS_KEEP_MONTHLY", "VM_NAS_TIMEOUT_HOURS")
            self.assertEqual(
                [vm_adapters.conf_number(replace(PATHS, vm_conf=conf), k) for k in numbers], [None, None, None]
            )
            with open(conf, "w", encoding="utf-8") as f:
                f.write("VM_NAS_KEEP_WEEKLY=''\n")  # empty: the default, as a missing key
            self.assertEqual(vm_adapters.conf_number(replace(PATHS, vm_conf=conf), "VM_NAS_KEEP_WEEKLY"), 4)

    def test_a_nas_number_that_does_not_read_is_printed_by_the_commands_that_only_read(self) -> None:
        # No problem line: a NAS backup runs and names it in its run (vm.tests.test_vm_nas); every other
        # command prints it on stderr and goes on, also one that changes the machine.
        with tempfile.TemporaryDirectory() as tmp:
            conf = os.path.join(tmp, "vm.conf")
            with open(conf, "w", encoding="utf-8") as f:
                f.write("VM_NAS_KEEP_WEEKLY='4w'\nVM_NAS_KEEP_MONTHLY=3\nVM_NAS_TIMEOUT_HOURS='1 x'\n")
            paths = replace(PATHS, vm_conf=conf, cpu_conf=os.path.join(tmp, "cpu"), nas_conf=os.path.join(tmp, "nas"))
            weekly = (
                f"VM_NAS_KEEP_WEEKLY='4w' in {conf} is not a whole number in ASCII digits: a NAS backup skips its "
                "retention (nothing forgotten) and ends with exit 1 until it is fixed"
            )
            timeout = (
                f"VM_NAS_TIMEOUT_HOURS='1 x' in {conf} is not a whole number in ASCII digits: a NAS backup refuses "
                "to start (nothing backed up) until it is fixed"
            )
            for cmd, sub, nas, shown in (
                (vm_domain.VmCommand.STATUS, None, False, True),
                (vm_domain.VmCommand.LIST, None, False, True),
                (vm_domain.VmCommand.BACKUP_TIMER, vm_domain.VmSub.ON, False, True),
                (vm_domain.VmCommand.BACKUP, None, False, True),
                (vm_domain.VmCommand.BACKUP, None, True, False),
            ):
                with self.subTest(cmd=cmd, sub=sub, nas=nas):
                    err = io.StringIO()
                    with redirect_stderr(err), mock.patch.object(vm_adapters, "restore_default_signals"):
                        vm_adapters.prepare_command(paths, cmd, sub, nas=nas, vm="win")
                    self.assertEqual(err.getvalue(), f"{weekly}\n{timeout}\n" if shown else "")

    def test_a_vm_conf_number_with_a_no_break_space_is_a_problem_line(self) -> None:
        # The reader trims ASCII blanks only, and a no-break space beside a value makes the line a problem
        # (it used to stay in the value, which then read as no number: the default 4, without a word).
        # Every command that changes the machine with vm.conf then refuses before it reads a number.
        with tempfile.TemporaryDirectory() as tmp:
            conf = os.path.join(tmp, "vm.conf")
            with open(conf, "w", encoding="utf-8") as f:
                f.write("VM_NAS_KEEP_WEEKLY=\N{NO-BREAK SPACE}8\nVM_NAS_KEEP_MONTHLY = 5\t\n")
            # The other settings files in the scratch folder too (missing): only vm.conf has a line.
            paths = replace(PATHS, vm_conf=conf, cpu_conf=os.path.join(tmp, "cpu"), nas_conf=os.path.join(tmp, "nas"))
            got = vm_adapters.settings_file(conf, bash_sourced=False, nas_conf=paths.nas_conf)
            self.assertEqual([p.line for p in got.problems], [1])
            self.assertIn("a no-break space (U+00A0) at the start of the value", got.problems[0].reason)
            self.assertEqual(dict(got.values), {"VM_NAS_KEEP_MONTHLY": "5"})
            for cmd, sub in (
                (vm_domain.VmCommand.BACKUP, None),
                (vm_domain.VmCommand.TUNE, vm_domain.VmSub.APPLY),
                (vm_domain.VmCommand.NOCOW, vm_domain.VmSub.APPLY),
            ):
                with self.subTest(cmd=cmd), self.assertRaises(Refused) as e:
                    vm_adapters.prepare_command(paths, cmd, sub, nas=False, vm="win")
                self.assertIn(f"{conf} line 1: VM_NAS_KEEP_WEEKLY=", str(e.exception))
                self.assertIn("Fix these lines first; nothing was changed.", str(e.exception))

    def test_every_no_word_turns_a_knob_off_and_anything_else_leaves_it_on(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conf = os.path.join(tmp, "vm.conf")
            for word, on in (("false", False), ("' FALSE '", False), ("Off", False), ("maybe", True), ("TRUE", True)):
                with self.subTest(word=word):
                    with open(conf, "w") as f:
                        f.write(f"VM_NOCOW={word}\n")
                    self.assertEqual(vm_adapters.knobs(replace(PATHS, vm_conf=conf))["VM_NOCOW"], on)

    def test_a_knob_with_a_blank_beside_it_refuses_nocow_apply(self) -> None:
        # str.strip() read VM_NOCOW='no<NBSP>' as no; a no-break space or U+001C beside the word now makes
        # the line a problem: nocow apply refuses, and no word with such a blank is read as a no word.
        with tempfile.TemporaryDirectory() as tmp:
            conf = os.path.join(tmp, "vm.conf")
            paths = replace(PATHS, vm_conf=conf, cpu_conf=os.path.join(tmp, "cpu"), nas_conf=os.path.join(tmp, "nas"))
            for word in ("'no\N{NO-BREAK SPACE}'", "no\x1c", "'\N{IDEOGRAPHIC SPACE}off'"):
                with self.subTest(word=word):
                    with open(conf, "w", encoding="utf-8") as f:
                        f.write(f"VM_NOCOW={word}\n")
                    with self.assertRaises(Refused) as e:
                        vm_adapters.prepare_command(
                            paths, vm_domain.VmCommand.NOCOW, vm_domain.VmSub.APPLY, nas=False, vm=None
                        )
                    self.assertIn(f"{conf} line 1: VM_NOCOW=", str(e.exception))
                    self.assertTrue(vm_adapters.knobs(paths)["VM_NOCOW"], "the line sets nothing: the default")

    def test_domain_parts_and_tune_domain(self) -> None:
        parts = vm_domain.domain_parts(old_domain())
        self.assertEqual(parts.uuid, UUID)
        self.assertIn("/var/lib/libvirt/images/win11-devbox.qcow2", parts.disks)
        self.assertTrue(parts.tpm)
        after, _, held, _ = vm_domain_tune.tune_domain(old_domain(), ALL_ON, allow_bus=False)
        self.assertIsNotNone(after)
        self.assertTrue(held)
        _, changes, held, notes = vm_domain_tune.tune_domain(real_domain(), ALL_ON, allow_bus=True)
        self.assertEqual((changes, held, notes), ([], [], []))

    def test_parsing_and_backup_helpers(self) -> None:
        a = vm_domain.parse_args(["backup", "win", "--nas", "--keep-tag=pre-f46", "--no-quiesce"])
        self.assertEqual((a.cmd, a.vm, a.nas, a.keep, a.no_quiesce), ("backup", "win", True, "pre-f46", True))
        for bad in (
            ["backup", "--full", "--nas"],
            ["backup", "--keep-tag", "pre-f46"],
            ["backup", "--keep-tag=cst-bad"],
        ):
            with self.assertRaises(Usage):
                vm_domain.parse_args(bad)
        self.assertTrue(vm_domain.valid_keep("pre-f46"))
        for bad_tag in (None, "", "cst-auto", "vm:win", "home", "bad/tag"):
            self.assertFalse(vm_domain.valid_keep(bad_tag), bad_tag)
        self.assertEqual(vm_domain.overlay_kind("running", "/live.qcow2", "/base.qcow2"), "live")
        self.assertEqual(vm_domain.overlay_kind("running", "/base.qcow2", "/base.qcow2"), "definition")
        # Equal paths, not the same object or ordering: an overlay path sorting before the image is still live.
        self.assertEqual(vm_domain.overlay_kind("running", "/a-overlay.qcow2", "/base.qcow2"), "live")
        self.assertEqual(
            vm_domain.overlay_kind("running", os.path.join("/", "base.qcow2"), "/base.qcow2"), "definition"
        )
        self.assertEqual(vm_domain.overlay_kind("shut off", "/live.qcow2", "/base.qcow2"), "offline")
        self.assertEqual(vm_domain.overlay_kind("weird", "/live.qcow2", "/base.qcow2"), "unknown")
        args = vm_domain.forget_args("win", "workstation", 4, 3)
        self.assertIn("cst-vm,vm:win", args)
        self.assertIn("cst-keep", args)
        self.assertEqual(
            vm_domain.version_changes({"qemu-kvm": "1"}, {"qemu-kvm": "2", "edk2-ovmf": "3"}), ["qemu-kvm: 1 -> 2"]
        )

    def test_main_dispatch(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        helped: list[bool] = []
        with (
            mock.patch("sys.stdout", out),
            # In-process: SIGPIPE at its default would stay so for the rest of the test run.
            mock.patch.object(vm_adapters, "restore_default_signals", side_effect=lambda: helped.append(True)),
        ):
            self.assertEqual(vm_cli.main(["help"], doc="DOC", entry_file=TOOL), 0)
        self.assertEqual((out.getvalue(), helped), ("DOC\n", [True]))
        with mock.patch("sys.stderr", err):
            self.assertEqual(vm_cli.main(["bogus"], doc="DOC", entry_file=TOOL), 2)
        self.assertIn("unknown command 'bogus'", err.getvalue())
        out = io.StringIO()
        restored: list[bool] = []
        with (
            patch_vm("read_index", lambda cfg: []),
            mock.patch("sys.stdout", out),
            # In-process: SIGPIPE at its default would stay so for the rest of the test run.
            mock.patch.object(vm_adapters, "restore_default_signals", side_effect=lambda: restored.append(True)),
        ):
            self.assertEqual(vm_cli.main(["list", "win"], doc="DOC", entry_file=TOOL), 0)
        self.assertIn("no VM backups of win", out.getvalue())
        self.assertEqual(restored, [True], "a read-only command must get SIGPIPE back at its default")

    def test_virsh_runs_with_the_c_locale(self) -> None:
        recorded: list[tuple[list[str], bool, str]] = []

        def fake_run(
            cmd: Sequence[str],
            *,
            check: bool = False,
            capture_output: bool = False,
            text: bool = False,
            timeout: int = 60,
            stdin: int | None = None,
            env: Mapping[str, str] | None = None,
            start_new_session: bool = False,
            errors: str | None = None,
        ) -> subprocess.CompletedProcess[str]:
            recorded.append((list(cmd), start_new_session, (env or {}).get("LC_ALL", "")))
            return subprocess.CompletedProcess(list(cmd), 0, "shut off\n", "")

        with mock.patch.object(subprocess, "run", fake_run):
            rc, out, err = vm_adapters.virsh("domstate", "win", timeout=15, detach=True)
        self.assertEqual((rc, out, err), (0, "shut off\n", ""))
        self.assertEqual(recorded, [(["virsh", "-c", "qemu:///system", "domstate", "win"], True, "C")])

        def fake_missing(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
            raise FileNotFoundError("virsh")

        with mock.patch.object(subprocess, "run", fake_missing):
            self.assertEqual(vm_adapters.virsh("domstate", "win"), (127, "", "virsh: not found"))

        def fake_timeout(cmd: Sequence[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            raise subprocess.TimeoutExpired(list(cmd), 5)

        with mock.patch.object(subprocess, "run", fake_timeout):
            self.assertEqual(vm_adapters.virsh("domstate", "win", timeout=5), (124, "", "virsh: no answer within 5 s"))

    def test_timer_units_and_installed_program(self) -> None:
        # The bytes of the service cst-vm wrote before render_unit_file (a
        # change would rewrite every installed unit; status then calls it OLDER).
        before = (
            "# Managed by cst vm (CST): installed by `cst vm backup-timer on`; not edited by hand.\n"
            "# The weekly backup of the libvirt VM %i to the NAS (restic): a live\n"
            "# snapshot while restic reads the disks, then merged back. Why and how:\n"
            "# vm/README.md in CST.\n"
            "[Unit]\n"
            "Description=CST: backup of the VM %i to the NAS (cst vm backup --nas)\n"
            "Wants=network-online.target\n"
            "After=network-online.target virtqemud.service libvirtd.service\n"
            "ConditionPathExists=/usr/local/sbin/cst-vm\n"
            "\n"
            "[Service]\n"
            "Type=oneshot\n"
            'Environment="CST_PROG=cst vm"\n'
            "ExecStart=/usr/bin/python3 -I /usr/local/sbin/cst-vm backup %i --nas\n"
            "Nice=19\n"
            "IOSchedulingClass=idle\n"
            "CPUWeight=20\n"
            "IOWeight=20\n"
            "# On stop, SIGTERM reaches the program only: it stops restic and merges the\n"
            "# snapshot back before it ends (KillMode=mixed). TimeoutStopSec covers a held\n"
            "# snapshot call plus the merge's own limit (virsh blockcommit --timeout) plus\n"
            "# a margin, so systemd never kills a merge half done. No start limit: every step has its own (restic:\n"
            "# VM_NAS_TIMEOUT_HOURS in /etc/cst/vm.conf).\n"
            "KillMode=mixed\n"
            "TimeoutStartSec=infinity\n"
            "TimeoutStopSec=75min\n"
        )
        # The one change since: its journal lines carry the name cst-vm, not python3.
        self.assertEqual(
            vm_domain.render_service("/usr/local/sbin/cst-vm", "75min"),
            before.replace(" %i --nas\n", " %i --nas\nSyslogIdentifier=cst-vm\n", 1),
        )
        timer = vm_domain.render_timer()
        self.assertIn("\n[Timer]\nOnCalendar=Sat *-*-* 04:30:00\nRandomizedDelaySec=30min\nPersistent=true\n", timer)
        self.assertTrue(timer.endswith("\n\n[Install]\nWantedBy=timers.target\n"))
        self.assertTrue(vm_domain.is_cst_vm_program(b'#!/usr/bin/python3 -I\n"""cst-vm: old plain script'))
        self.assertTrue(vm_domain.is_cst_vm_program(build_python_zipapp(REPO, "vm/cst-vm")))
        self.assertFalse(vm_domain.is_cst_vm_program(b"#!/usr/bin/python3 -I\nprint(1)\n"))
        self.assertFalse(vm_domain.is_cst_vm_program(b'#!/bin/sh\n"""cst-vm:'))


class FakeTimers:
    """A TimerFilesPort over a dict of file states and a list of timers on: what was asked, in order."""

    def __init__(self, states: dict[str, UnitFileState], on: list[str]) -> None:
        self.states, self.on = states, on
        self.done: list[str] = []

    def file_states(self, unit: str) -> dict[str, UnitFileState]:
        return dict(self.states)

    def install(self, states: Mapping[str, UnitFileState], report: Callable[[vm_domain.TimerStep], None]) -> None:
        for p, st in states.items():
            if st != "ok":
                self.done.append(f"write {p}")
                report(
                    vm_domain.TimerStep(
                        vm_domain.TimerStepKind.INSTALLED if st == "missing" else vm_domain.TimerStepKind.UPDATED, p
                    )
                )

    def mark_complete(self) -> None:
        self.done.append("complete")

    def remove(self, path: str) -> None:
        self.done.append(f"remove {path}")

    def forget(self, removed: Sequence[str]) -> None:
        self.done.append(f"forget {' '.join(removed)}")

    def timers_on(self) -> list[str]:
        return list(self.on)


class FakeSystemd(NoUnitQueries):
    """A SystemdPort for the timer use cases: what they ask goes to timers.done (one order for both),
    enable and disable change timers.on; fail: "on", "off" or "reload" fails that step."""

    def __init__(self, timers: FakeTimers, fail: str = "") -> None:
        self.timers, self.fail = timers, fail

    def daemon_reload(self) -> None:
        if self.fail == "reload":
            raise CommandFailed(["systemctl", "daemon-reload"], 1, "", "Access denied\n")
        self.timers.done.append("reload")

    def enable(self, unit: str, *, now: bool = False, output: OutputMode = OutputMode.CAPTURE) -> CommandResult:
        del now, output
        if self.fail == "on":
            return CommandResult(1, "", "failed\n")
        self.timers.done.append(f"on {unit}")
        self.timers.on.append(unit)
        return CommandResult(0, "", "")

    def disable(self, unit: str, *, now: bool = False, output: OutputMode = OutputMode.CAPTURE) -> CommandResult:
        del now, output
        if self.fail == "off":
            return CommandResult(1, "", "denied\n")
        self.timers.done.append(f"off {unit}")
        if unit in self.timers.on:
            self.timers.on.remove(unit)
        return CommandResult(0, "", "")

    def clean(self, unit: str, *, what: str, output: OutputMode = OutputMode.CAPTURE) -> CommandResult:
        del what, output
        self.timers.done.append(f"clean {unit}")
        return CommandResult(0, "", "")

    def show(self, unit: str, props: Sequence[str], *, user: bool = False) -> dict[str, str]:
        if user:
            raise AssertionError(f"the timer's status reads the local systemd: {unit}")
        return {p: {"NextElapseUSecRealtime": "Sat", "Result": "success"}[p] for p in props}

    def start(self, unit: str, *, output: OutputMode = OutputMode.CAPTURE) -> CommandResult:
        del output
        raise AssertionError(unit)

    def stop(self, unit: str, *, output: OutputMode = OutputMode.CAPTURE) -> CommandResult:
        del output
        raise AssertionError(unit)

    def restart(self, unit: str, *, output: OutputMode = OutputMode.CAPTURE) -> CommandResult:
        del output
        raise AssertionError(unit)

    def escape_path(self, path: str, *, suffix: str) -> UnitName:
        raise AssertionError(path)


class TimerUseCaseTest(unittest.TestCase):
    """vm.application's backup-timer on, off and status over a fake TimerFilesPort and SystemdPort."""

    unit = "cst-vm-backup@win.timer"

    def test_on_installs_turns_on_then_records(self) -> None:
        timers = FakeTimers({"/p": OwnedState.MISSING, "/u": OwnedState.CHANGE, "/t": OwnedState.OK}, [])
        steps: list[vm_domain.TimerStep] = []
        vm_application.timer_on(timers, FakeSystemd(timers), "win", lambda: None, steps.append)
        self.assertEqual(timers.done, ["write /p", "write /u", "reload", f"on {self.unit}", "complete"])
        self.assertEqual([(s.kind, s.path) for s in steps], [("installed", "/p"), ("updated", "/u")])

    def test_on_refuses_before_any_change(self) -> None:
        def no_nas() -> None:
            raise Refused("the NAS backup is not set up")

        cases: list[tuple[dict[str, UnitFileState], Callable[[], None], str]] = [
            ({"/p": OwnedState.CONFLICT}, lambda: None, "not CST's files"),
            ({"/p": OwnedState.OK, "/own": OwnedState.MASKED}, lambda: None, "nothing was changed"),
            ({"/p": OwnedState.MISSING}, no_nas, "not set up"),
        ]
        for states, ready, words in cases:
            timers = FakeTimers(states, [])
            systemd = FakeSystemd(timers)
            with self.subTest(states=states), self.assertRaisesRegex(Refused, words):
                vm_application.timer_on(timers, systemd, "win", ready, lambda s: None)
            self.assertEqual(timers.done, [])

    def test_an_empty_masked_refusal_still_refuses_before_any_change(self) -> None:
        # A refusal is any text, "" too: on must not go on and install the files.
        timers = FakeTimers({"/p": OwnedState.MISSING}, [])
        with (
            mock.patch.object(vm_application, "masked_refusal", return_value=""),
            self.assertRaisesRegex(Refused, "nothing was changed"),
        ):
            vm_application.timer_on(timers, FakeSystemd(timers), "win", lambda: None, lambda s: None)
        self.assertEqual(timers.done, [])

    def test_a_failed_start_leaves_the_record_pending(self) -> None:
        for fail, words, done in (
            ("on", f"^systemctl enable --now {self.unit}: failed$", ["write /p", "reload"]),
            ("reload", "^systemctl daemon-reload: Access denied$", ["write /p"]),
        ):
            timers = FakeTimers({"/p": OwnedState.MISSING}, [])
            systemd = FakeSystemd(timers, fail)
            with self.subTest(fail=fail), self.assertRaisesRegex(Refused, words):
                vm_application.timer_on(timers, systemd, "win", lambda: None, lambda s: None)
            self.assertEqual(timers.done, done)

    def test_off_removes_the_files_when_no_timer_is_left(self) -> None:
        timers = FakeTimers({"/p": OwnedState.OK, "/u": OwnedState.MISSING, "/own": OwnedState.MASKED}, [self.unit])
        steps: list[vm_domain.TimerStep] = []
        self.assertEqual(vm_application.timer_off(timers, FakeSystemd(timers), "win", steps.append), [])
        # /u already gone (removed by hand, or an earlier off stopped after its removal): forgotten too,
        # or the record keeps it and doctor warns "missing" for a timer that is off.
        self.assertEqual(timers.done, [f"off {self.unit}", f"clean {self.unit}", "remove /p", "forget /p /u", "reload"])
        self.assertEqual([s.kind for s in steps], ["off", "removed", "left"])
        # The last daemon-reload is best effort: its failure leaves the files removed.
        timers = FakeTimers({"/p": OwnedState.OK}, [self.unit])
        self.assertEqual(vm_application.timer_off(timers, FakeSystemd(timers, "reload"), "win", lambda s: None), [])

    def test_off_keeps_the_files_for_another_vm(self) -> None:
        other = "cst-vm-backup@other.timer"
        timers = FakeTimers({"/p": OwnedState.OK}, [self.unit, other])
        self.assertEqual(vm_application.timer_off(timers, FakeSystemd(timers), "win", lambda s: None), [other])
        self.assertEqual(timers.done, [f"off {self.unit}", f"clean {self.unit}"])

    def test_off_refuses_when_the_timer_stays_on(self) -> None:
        timers = FakeTimers({"/p": OwnedState.OK}, [self.unit])
        systemd = FakeSystemd(timers, "off")
        with self.assertRaisesRegex(Refused, f"^systemctl disable --now {self.unit}: denied$"):
            vm_application.timer_off(timers, systemd, "win", lambda s: None)
        self.assertEqual(timers.done, [])
        timers = FakeTimers({"/p": OwnedState.OK}, [])  # off already: the failure does not matter
        vm_application.timer_off(timers, FakeSystemd(timers, "off"), "win", lambda s: None)
        self.assertIn("remove /p", timers.done)

    def test_status(self) -> None:
        timers = FakeTimers({"/p": OwnedState.OK}, [self.unit])
        st = vm_application.timer_status(timers, FakeSystemd(timers), "win")
        self.assertEqual(
            (st.unit, st.on, st.files, st.next_run, st.last_result), (self.unit, True, {"/p": "ok"}, "Sat", "success")
        )
        timers = FakeTimers({"/p": OwnedState.OK}, [])
        st = vm_application.timer_status(timers, FakeSystemd(timers), "win")
        self.assertEqual((st.on, st.next_run, st.last_result), (False, "", ""))
        timers = FakeTimers({}, [])
        systemd = FakeSystemd(timers)
        with self.assertRaises(Refused):
            vm_application.timer_status(timers, systemd, "bad name")


class NoRealCommandsTest(unittest.TestCase):
    """no_real_commands() also stops systemctl: the timer's systemd (wiring.systemd) is built over a
    runner of its own, not over COMMANDS_OF_VM."""

    def test_backup_timer_status_reaches_no_systemctl(self) -> None:
        tmp = tempfile.mkdtemp(prefix="cst-vm-test-")
        self.addCleanup(shutil.rmtree, tmp)
        marker = os.path.join(tmp, "systemctl-ran")
        stub = os.path.join(tmp, "systemctl")
        with open(stub, "w") as f:
            f.write(f"#!/bin/sh\ntouch '{marker}'\n")
        os.chmod(stub, 0o755)
        timers = FakeTimers({"/p": OwnedState.OK}, ["cst-vm-backup@win.timer"])
        cfg = vm_wiring.vm_settings({"CST_VM_INDEX": os.path.join(tmp, "vm-backups.json")})
        with (
            mock.patch.dict(os.environ, {"PATH": f"{tmp}:{os.environ.get('PATH', '/usr/bin')}"}),
            mock.patch("sys.stdout", io.StringIO()),
            no_real_commands(),
            self.assertRaisesRegex(AssertionError, "a test ran a real command"),
        ):
            vm_cli_timer.cmd_timer(cfg, vm_domain.VmSub.STATUS, "win", TOOL, timers=timers)
        self.assertFalse(os.path.exists(marker), "the stub systemctl ran")


class PatchVmTest(unittest.TestCase):
    """patch_virsh(fake) reaches every virsh call, also those over the VmCommandsPort."""

    def test_a_fake_virsh_reaches_the_backup_checks(self) -> None:
        def _virsh(*a: str, timeout: int = 60, detach: bool | None = None) -> tuple[int, str, str]:
            return (0, "shut off\n", "") if a[0] == "domstate" else (0, "win\n", "")

        with no_real_commands(), patch_virsh(_virsh), self.assertRaisesRegex(Refused, "managed save"):
            vm_application_backup.check_shut_off(vm_wiring.vm_commands(), "win")


class DetachedTest(unittest.TestCase):
    """VmCommands.detached(): every child of the block runs in a session of its own, then not."""

    def test_detached_block(self) -> None:
        sessions: list[tuple[str, bool]] = []

        class Recorder:
            def run(
                self,
                argv: Sequence[str],
                *,
                check: bool = False,
                timeout: float | None = None,
                input_text: str | None = None,
                env: Mapping[str, str] | None = None,
                unset: Sequence[str] = (),
                base_env: Mapping[str, str] | None = None,
                cwd: str | None = None,
                locale_c: bool = False,
                new_session: bool = False,
                on_host: bool = False,
                stdin: StdinMode = "devnull",
                output: OutputMode = OutputMode.CAPTURE,
                decode_errors: DecodeErrors = "replace",
                nice: int | None = None,
                pass_fds: Sequence[int] = (),
                on_line: Callable[[str], None] | None = None,
            ) -> CommandResult:
                sessions.append((argv[0], new_session))
                return CommandResult(0, "", "")

        commands = vm_adapters.VmCommands(Recorder())
        commands.run(["rpm"], 5, None, detach=None)
        with commands.detached():
            commands.run(["rpm"], 5, None, detach=None)
            commands.virsh(["domstate", "win"], 5, detach=None)
            commands.virsh(["domstate", "win"], 5, detach=False)  # a call's own detach= wins
        commands.virsh(["domstate", "win"], 5, detach=None)
        with self.assertRaises(RuntimeError), commands.detached():
            raise RuntimeError
        commands.run(["rpm"], 5, None, detach=None)
        self.assertEqual(
            sessions,
            [("rpm", False), ("rpm", True), ("virsh", True), ("virsh", False), ("virsh", False), ("rpm", False)],
        )


class VmLockTest(unittest.TestCase):
    def test_lock_folder_and_pid_file_are_readable_under_a_077_umask(self) -> None:
        # `sudo cst vm backup --nas` keeps a user's 077 umask; /run/cst-vm came out 0700 and the
        # lock 0600, so cst doctor (not root) could not read the pid and called a running backup's
        # overlay "left behind".
        tmp = tempfile.mkdtemp(prefix="cst-vm-lock-")
        self.addCleanup(shutil.rmtree, tmp)
        run_dir = os.path.join(tmp, "run", "cst-vm")
        old = os.umask(0o077)
        try:
            with vm_adapters_backup.VmLock("win", run_dir) as lock:
                self.assertEqual(os.stat(run_dir).st_mode & 0o7777, 0o755)
                self.assertEqual(os.stat(os.path.dirname(run_dir)).st_mode & 0o7777, 0o755)
                self.assertEqual(os.stat(lock.path).st_mode & 0o7777, 0o644)
                with open(lock.path) as f:
                    self.assertEqual(f.read(), f"{os.getpid()}\n")  # the pid is in the flocked file itself
                with self.assertRaisesRegex(Refused, "another NAS backup"), vm_adapters_backup.VmLock("win", run_dir):
                    pass
        finally:
            os.umask(old)
        with open(lock.path) as f:
            self.assertEqual(f.read(), "", "the pid is cleared when the lock is released")


class NotUtf8OutputTest(unittest.TestCase):
    """run() and virsh(): bytes of a command's output that are not UTF-8 become U+FFFD (they raised UnicodeDecodeError)."""

    def test_run_and_virsh(self) -> None:
        tmp = tempfile.mkdtemp(prefix="cst-vm-bytes-")
        self.addCleanup(shutil.rmtree, tmp)
        bytes_program(tmp, "virsh", b"shut \xff off\n")
        printf = ["printf", "\\377abc"]
        self.assertEqual(vm_adapters.run(printf), (0, "\ufffdabc", ""))
        with mock.patch.dict(os.environ, {"PATH": f"{tmp}:/usr/bin:/bin"}):
            self.assertEqual(vm_adapters.virsh("domstate", "win"), (0, "shut \ufffd off\n", ""))


class IndexDurableTest(unittest.TestCase):
    """write_index: the file and its folder are fsynced (a lost index hides a finished backup)."""

    def test_file_and_folder_fsynced(self) -> None:
        tmp = os.path.realpath(tempfile.mkdtemp(prefix="cst-vm-index-"))
        self.addCleanup(shutil.rmtree, tmp)
        index = os.path.join(tmp, "lib-cst", "vm-backups.json")
        with recorded_fsyncs() as synced:
            vm_adapters_backup.write_index([{"vm": "win", "path": "/b/win-1"}], path=index)
        assert_replaced_durably(self, index, synced)
        self.assertEqual(
            vm_adapters_backup.read_index(vm_wiring.vm_settings({"CST_VM_INDEX": index})),
            [{"vm": "win", "path": "/b/win-1"}],
        )


if __name__ == "__main__":
    unittest.main()
