<!-- SPDX-License-Identifier: MPL-2.0 -->
# `cst doctor`: a read-only check-up

This folder holds `cst-doctor`, the program behind `cst doctor`. It is not a
module with its own setup script: it installs nothing and has nothing to
undo, so `cst` runs it directly (`cst doctor`), and `cst status` runs its
short form as its last section. How to set up `cst`:
[../README.md](../README.md#the-cst-command).

> **In short**
>
> - `cst doctor` **only reads**. It never changes a file, a package or a
>   service, and it never asks for `sudo`.
> - It prints one line per check, grouped by area: `ok`, `info`, `WARN` or
>   `ERROR`. When there is a command that fixes a `WARN` or `ERROR`, the
>   line under it, `fix:`, is that command alone, ready to paste. You decide
>   whether to run it. Some lines have no fix, for example "not checked
>   (...)" when a query failed.
> - It ends with a summary line. Exit status: **0** when everything is ok
>   (or only `info`), **1** when there is at least one `WARN` or `ERROR`,
>   **2** when the command line was wrong.
> - It runs as your user, also inside a toolbox (there it asks the host).
>   In a toolbox the fix line reads `fix (on the host):`: the commands only
>   work on the host, so run them in a host terminal.

---

## 1. Quick start

```
cst doctor            # every check, grouped by area
cst doctor --brief    # only the summary and the problems (what cst status shows)
cst doctor help
```

## 2. What it checks

| Area | Check | Level when it finds something |
|---|---|---|
| `rpm-ostree` | Layered packages requested **with a version** (`containerd-2.3.4-1.fc44` instead of `containerd`), in the booted deployment and in the one of the next boot | `WARN` for the deployment of the next boot (see [section 3](#3-why-pinned-layered-packages-are-a-problem)) |
| `rpm-ostree` | Local RPM files layered (`rpm-ostree install ./file.rpm`) | `WARN`: upgrades never update them |
| `rpm-ostree` | Base packages replaced by another version (`rpm-ostree override replace`) | `WARN`: they stay at that version through every upgrade |
| `rpm-ostree` | Base packages removed (`rpm-ostree override remove`) | `info`: usually on purpose |
| `rpm-ostree` | A deployment waiting for a reboot: a staged one (and how old it is), or one left first by `rpm-ostree rollback` | `info` |
| `services` | Failed and crash-looping (`auto-restart`, `auto-restart-queued`) systemd units of the system and of your user | `WARN` (failed units get a `reset-failed` `fix:`; crash-looping units get a `journalctl` hint without `reset-failed`); transient units of `systemd-run` (`run-*.scope`, `run-*.service`) only `info` (low priority) |
| `services` | `systemd-journald` rate-limit suppressions (`MESSAGE_ID=a596d6fe7bfa4994828e72309e95d61e`) and rotated archived journal files (`*@*.journal` under `/var/log/journal`) in the last 24h | `WARN` on suppressions (names the top offending units/scopes) or 4+ rotated files in 24h; `ok` when persistent journal store exists and neither tripped |
| `alerts` | CST desktop alerts kept for the next login in `/var/lib/cst-alerts/pending` (last 7 days) that you have not seen yet | `ERROR` for a critical alert, `WARN` for a normal one, fix: `cst-pending-alerts --list` (or, when `/usr/local/bin/cst-pending-alerts` is missing and no login would show it, `cst btrfs install`); `info` once you have seen it |
| `alerts` | Installed units whose programs alert through `/usr/local/sbin/btrfs-notify` (`btrfs-bulk-boot`, `btrfs-health-check`, `btrfs-snapshot`, `btrfs-snapshot-nas`, `btrfs-stall-alert`, `docker-volumes-nocow`), while it is missing: their alerts reach no desktop, only the journal (`btrfs-bulk-boot`'s, `btrfs-snapshot-nas`'s and `docker-volumes-nocow`'s are also kept in the pending folder, so the row above shows them; so are `btrfs-snapshot`'s, except those of its conversion step, which is bash) | `WARN`, fix: `cst btrfs install`; nothing when none of them is installed |
| `alerts` | `/var/lib/f44-alerts` (a link or folder left by the versions named f44-tools) | `WARN`, fix: `cst btrfs install` |
| `btrfs` | How full the chunks are: data and metadata, used of allocated, and metadata as a share of data (see [section 6](#6-the-btrfs-check-chunks-and-unallocated-space)) | `ok` (numbers only) |
| `btrfs` | The weekly scrub's speed limit: `SCRUB_LIMIT` in `/etc/btrfs-setup/snapshots.conf` (read with bash's rules, as `cst btrfs install` reads it), the limit the drop-in of `btrfs-scrub-weekly.service` sets, and `scrub_speed_max` of each btrfs device in sysfs now ([btrfs/README.md, 4.3](../btrfs/README.md#43-weekly-scrub)) | `info` with the limit and the value now; `WARN` when the setting is not a plain size (install refuses; one per bad `SCRUB_LIMIT` line, with its line number as bash counts it, and, when CST's Python programs find a problem on that line too, what the settings files row below says of it) or differs from the service (fix: `cst btrfs install`); `WARN` when systemd has not loaded `btrfs-scrub-weekly.service` as it is on disk (`NeedDaemonReload` yes: a `cst btrfs scrub-limit set` or `off` that stopped before its `daemon-reload`, so the scrub runs with the limit systemd loaded before; fix: `sudo systemctl daemon-reload`; nothing when systemctl cannot be asked); nothing when the scrub unit is not installed and the setting is fine |
| `btrfs` | Automatic data reclaim (`dynamic_reclaim`, `periodic_reclaim`) on | `WARN` when off on the root filesystem, fix: `cst btrfs install`; `info` on other btrfs filesystems or on kernels without these switches |
| `cpu`, `btrfs`, `vm` | Lines of `/etc/cpu-setup/cpu-setup.conf`, `/etc/btrfs-setup/snapshots.conf` and `/etc/cst/vm.conf` that are not plain `KEY=VALUE` assignments as CST's one reader reads them (bash's rules for the first two: older CST versions sourced both in bash, and `btrfs-snapshot` reads `snapshots.conf` with the same rules; `vm.conf` also allows blanks around `=`): blanks around `=`, a `$`, backtick or backslash outside single quotes, an unclosed quote, text after the value (in `snapshots.conf`, a value an older CST wrote with backslashes, `a\ b` or `$'...'`, is read as bash reads it and is no problem: [btrfs/SNAPSHOTS.md](../btrfs/SNAPSHOTS.md#how-cst-writes-snapshotsconf)) | `WARN` per line, with its line number: CST's Python programs take nothing from it (for `cpu-setup.conf` the warning says the game profile does not switch on; for `snapshots.conf`, that `btrfs-snapshot` ignores it too; a bad `SCRUB_LIMIT` line there gets one warning, the scrub row's, which says this too; `snapshots.conf` is read with its line ends, as `btrfs-snapshot`, `btrfs-health-check` and `cst vm` read it, so a carriage return is part of its line, as in bash, and that line sets nothing: a `KEY=VALUE` with a Windows line end gets a warning; `cpu-setup.conf` and `vm.conf` are read as the game profile and `cst vm` read them, a carriage return ending the line), and the cst commands that change the machine with that file (`cst cpu vm-pin apply`, `cst vm backup`, ...) refuse to run. The game profile does not switch on over such a line (and its `tick` changes nothing); `btrfs-snapshot` (and `cst btrfs snapshots status`) ignore it with a warning in the journal and do not refuse: the snapshot runs without it. Nothing when the files are fine or absent || `btrfs` | The numbers of `/etc/btrfs-setup/snapshots.conf` the hourly `btrfs-snapshot` run cannot use, judged by the run's own parsers on the settings merged as the run merges them (its defaults, then each line whose key it reads; a problem line above sets nothing): the space guard's `SKIP_AT_OR_BELOW_GIB`, `RESUME_ABOVE_GIB` and `EMERGENCY_AT_OR_BELOW_GIB` (a number of GiB as bash arithmetic computes it, within 64 bits: `250GiB`, `abc`, `08` or a no-break space is none), and, with `NAS_ENABLED=1`, `NAS_STALE_DAYS`, `NAS_PRUNE_EVERY_DAYS` and `NAS_CHECK_EVERY_DAYS` | `WARN` per value: a guard limit means the run takes no snapshot until it is fixed; a NAS number means the step it governs is skipped and the run fails; nothing when the file cannot be read or is not there |

| `cpu` | `TARGET_USER` of `/etc/cpu-setup/cpu-setup.conf` that names no account of the host (`getent passwd`, run on the host, also from a toolbox): `on` refuses it, and the watchdog does not start the profile while a game runs ([cpu/README.md, section 6.2](../cpu/README.md#62-settings-file)) | `WARN`: the game profile does not switch on; set `TARGET_USER` to your user (`id -un`). No fix line. Nothing when it names an account, is not set, or `getent` cannot answer, or when the file is absent |
| `cpu` | While the game profile is on (`/run/cpu-setup/game.state` exists): the settings it made that no longer hold ("drift"), compared with what it recorded in `/run/cpu-setup/game.intended` right after `on` (see [section 8](#8-the-cpu-checks-game-profile-and-user-manager)) | `WARN`, fix: `sudo systemctl restart cpu-game.service` (`cst cpu game off && cst cpu game on` for a profile switched on by hand); `ok` when they all hold, or "game profile: off"; `info` when a profile switched on by an older version recorded nothing, when `game.intended` is of a newer format than this CST reads, or its first line names the format with no version number ("drift not checked"; systemd is not asked), or a unit could not be asked; nothing when the cpu module is not installed |
| `cpu` | While the game profile is off: its MemoryLow drop-ins `/run/systemd/system/*.d/zz-cst-game.conf` still there | `WARN`, fix: `sudo /usr/local/sbin/cpu-game-profile off` |
| `cpu` | Settings the game profile's `off` could not undo, kept in `/run/cpu-setup/game.leftovers` for the next `off` and the watchdog's tick (see [section 8.4](#84-settings-off-could-not-undo)) | `WARN` naming each one, fix (while the profile is off): `sudo /usr/local/sbin/cpu-game-profile off`; no fix line while it is on (the next `off` retries them); `info` when the file cannot be read or is of a newer format; nothing when it is not there or holds none |
| `cpu` | Your user manager's cgroup tree (`/sys/fs/cgroup/user.slice/user-<uid>.slice/user@<uid>.service`): top-level slices other than `app.slice`, `session.slice`, `background.slice`, `user.slice` and `sccache.slice` (CST's host shared sccache server), with the CPU time each used (`cpu.stat`); `systemd-run --user` jobs (`run-*.scope`, `run-*.service`) straight in `app.slice` | `WARN` per unknown slice, with the name to use instead (`user-<name>.slice`; no fix line, it is a change in whatever starts the jobs); one `info` line for the jobs, busiest first; `ok` when there are none; nothing when there is no user manager to look at (CI, containers) |
| `swap` | Each zswap parameter that `/etc/tmpfiles.d/zswap.conf` (installed by `cst swap apply`) sets and this kernel does not have in `/sys/module/zswap/parameters` (a new kernel can rename or drop one; `systemd-tmpfiles` then skips it at boot without a word) | `WARN` per parameter (no fix line: it needs another kernel or a change in CST); one `WARN` when the kernel has no zswap at all; `ok` when they are all there; `info` "cannot read" when it is there but cannot be read (a FIFO or another file that is not a regular file included: it is never opened in a way that waits); nothing when the file is not installed |
| `swap` | Each sysfs memory knob that `/etc/tmpfiles.d/cst-mm-responsiveness.conf` (installed by `cst swap apply`) sets and this kernel lacks | `WARN` per missing knob; `ok` when all are present; nothing when the file is not installed |
| `swap` | The swap partition in `/etc/cst/swap.conf` (`SWAP_PARTUUID`, `SWAP_SIZE_BYTES`, `SWAP_NAME`; [swap/README.md, section 2.3](../swap/README.md#23-the-encrypted-swap-partition)), read as `cst swap` reads it (the same resolution, `resolve_settings` in `swap/domain.py`; doctor reads the first 64 KiB of it, of `/etc/crypttab` and of `/etc/fstab`) | `ok` with the partition; `WARN` per problem line or value, and for a file that is not a regular file (a folder, a link that points nowhere, a FIFO or a device, or a link to one such as `/dev/null`: none of them is opened in a way that waits, and `/etc/crypttab` or `/etc/fstab` that is not a regular file reads as empty, as `cst swap` reads them), that root cannot read, or whose read fails for another reason than a refusal (an I/O error: `cst swap apply` refuses); `info` when this user may not read it (its mode, or a folder above it the user may not enter; root in a toolbox, `sudo cst doctor` there, counts as a user: on the host, `cst swap status --root` reads it), never "not configured"; `WARN` with the fix `cst swap apply` when the file is missing on a machine an older CST set up (its marked `/etc/fstab` line, and `/etc/crypttab` with its marked line, or one this user may not read: apply writes the file from it); `WARN` when the file is missing and `/etc/crypttab` is not a regular file (a FIFO, a device, a folder, or a link to one or nowhere: no one can read an older CST's line there; as `cst swap plan` says); `WARN` "not configured" when the file has no partition, when swap is installed without it, or when an older CST's marked `/etc/fstab` line has no marked `/etc/crypttab` line to write it from (none there, or one naming a partition that is not here: `cst swap apply` refuses); nothing where swap is not set up |
| `swap` | `machine.slice`'s `MemoryLow` as systemd applies it (`systemctl show`), read as `cst swap status` reads it | `info` naming the drop-in when one that systemd applies after CST's `10-swap-memory-low.conf` sets another value (status shows it as `over`; `cst swap` leaves it); `ok` when CST's value applies; nothing when CST's drop-in is not installed or systemd cannot be asked |
| `vm` | A libvirt VM with `<cpu mode='host-passthrough'>` that does not disable CET and nested MBEC (`cet-ss`, `cet-ibt`, `vmx-mbec`, `vmx-exit-save-cet`, `vmx-entry-load-cet`) while this QEMU offers them (see [section 7](#7-the-vm-checks)) | `WARN`, fix: `cst cpu vm-pin plan`; `ok` when QEMU does not offer them; `info` when that could not be read |
| `vm` | The virtualization packages (QEMU, libvirt, UEFI firmware `edk2-ovmf`, `swtpm`, `libtpms`) differ between the rollback and the booted deployment | `WARN` when a VM exists and the rollback is not pinned (fix: `sudo ostree admin pin N`) or no VM backup, local or on the NAS, was made since the booted deployment was built (fix: `cst vm backup --nas` when the NAS backup is set up, else `cst vm backup`); `info` when both are in place; `ok` when nothing changed |
| `vm` | A disk of a VM that points to an overlay of a NAS backup (`<image>.cst-overlay-<time>`, in the running VM or in its definition): `cst vm backup --nas` could not merge it back | `WARN`, fix by case: still running on the overlay: `virsh blockcommit`; only the definition names a stale overlay: `virsh edit` (never `qemu-img commit`); shut off on a newer overlay: `qemu-img commit`; unclear: a command that only looks (see [section 7](#7-the-vm-checks)); `info` while that backup is still running |
| `vm` | `/var/lib/cst/vm-backups.json` of a newer format than this checkout's `cst vm` reads (its `"version"`; written by a newer CST) | `WARN` (no fix line: use the `cst vm` of that CST); the virtualization packages row then says `last backup: unknown` |
| `vm` | `/var/lib/cst/vm-backups.json` there but not readable as an index (not JSON, a byte that is not UTF-8 included, as `cst vm` reads it; no `"backups"` list; a read error) | `WARN` naming the reason: `cst vm` refuses to back up or list with it; move it aside to start a new index. The virtualization packages row then counts no backup from it (`last backup: never`) |
| `vm` | `/var/lib/cst/vm-nas-torn.json` names restic snapshots a failed NAS backup recorded as torn (no backup: incomplete, not consistent, or saved by restic before a stop ended it; a stopped backup forgets nothing, so its snapshot stays recorded until the next NAS backup; vm/README.md, section 10.2) | `WARN` naming each VM, short ID and time: the next `cst vm backup VM --nas` to the same repository forgets them (or drops those already forgotten) before its retention, and skips the retention until then; fix: or by hand, `restic forget ID`, and for a VM or repository with no more NAS backups, or an older `cst-vm` the weekly timer runs, vm/README.md, section 10.6. The same file of a newer format, or not readable as the record (not JSON, no `"torn"` list, a read error): `WARN` (`cst vm backup --nas` refuses to run with it). An empty record or none: no row. Only the file is read: no restic |
| `vm` | The weekly NAS backup timer of each VM (`cst-vm-backup@VM.timer`) | `info`: on or off. Never `WARN` |
| `vm` | A VM's weekly NAS backup timer is on, but `/usr/local/sbin/btrfs-notify` (which a failed backup alerts through) is missing, as `cst btrfs uninstall` leaves it when snapshots are not set up: a failed backup then reaches no desktop, only the journal and the pending alerts (the `alerts` rows) | `WARN`, fix: `cst btrfs install` (it installs `btrfs-notify` with the alerts kept for the next login); nothing when no timer is on |
| `responsiveness` | Live responsiveness probes shared with [perf/README.md](../perf/README.md) for each axis (`memory` / `cpu` / `io` / `gpu`) whose CST module (`swap`, `cpu`, or `btrfs`) is installed or configured on the host: memory headroom/reclaim stalls/THP/MGLRU/zswap/`session.slice` floors, cpuidle latency/`ntsync`/`irqbalance`/IRQ overlap on `BUILD_CPUS`, `blk-iocost`/NVMe APST/dirty writeback/btrfs commit latency/`SCRUB_LIMIT`, and connected GPU runtime PM / AMD game power profile | `WARN` on `BOTTLENECK` or findings with a `fix:` command (`cst swap apply`, `cst btrfs install`, `cst btrfs scrub-limit set 500M`, `cst btrfs iocost apply`, `cst cpu install`, `cst cpu irq apply`, `cst cpu game off && cst cpu game on`, `sudo systemctl restart cpu-game.service`); `INFO` for advisory items; nothing for axes without CST files installed (`cst perf` always checks all four axes unconditionally) |
| `toolchains` | Executable `sccache` binary (`~/.cargo/bin/sccache`, `~/.local/bin/sccache`, `/usr/local/bin/sccache`, or `/usr/bin/sccache`) when CST's `rustc-wrapper` is configured as `[build] rustc-wrapper` in `~/.cargo/config.toml` | `ok` when found; `WARN` with `fix: cst toolchains config apply` when missing (host builds would fall back directly to `rustc`); nothing when CST's `rustc-wrapper` is not active |
| `toolchains` | Dedicated per-user cargo `build-dir` tmpfs (`~/.cache/cargo-build-tmpfs`): CST `.mount` unit in `/etc/systemd/system/`, `/etc/tmpfiles.d/cst-cargo-build-tmpfs-USER.conf`, active `tmpfs` in `/proc/mounts`, and coherence with `[build] build-dir` in `~/.cargo/config.toml` (`RUST_BUILD_TMPFS`) | `ok` when unit, tmpfiles rule, and active `tmpfs` mount match; `WARN` if `build-dir` points to unmounted `cargo-build-tmpfs`, unit is unmounted, or its `tmpfiles.d` rule is missing (`fix: cst toolchains tmpfs apply`, or `cst toolchains config apply` to fall back to NVMe); `info` when tmpfs is mounted while `build-dir` still points to `~/.cache/cargo-build` and `RUST_BUILD_TMPFS` is not `no`; nothing when unconfigured |
| `desktop` | GNOME `localsearch-3` indexing scope and user unit mask state (`org.freedesktop.Tracker3.Miner.Files`, `~/.config/cst/desktop-gnome-localsearch.json`) | `ok` when restricted or disabled cleanly; `info` when still indexing `$HOME` by default (`fix: cst desktop gnome localsearch apply`); `WARN` when drifted from saved CST mode or state file is corrupt (`fix: cst desktop gnome localsearch apply [--mode disable]`) |
| `desktop` | Browser profile RAM overlay (`cst-desktop-psd@.service`, `/run/cst-psd/<uid>`, `/proc/mounts`, `~/.config/cst/desktop.conf`, `~/.local/share/cst/psd/recovery`) | `ok` when all existing configured profiles are active in RAM without pending warning-level recovery; `info` when installed but unmounted, or when a valid live crash-recovery snapshot belongs to an active overlay; `WARN` on invalid `~/.config/cst/desktop.conf` / `PSD_PROFILES`, symlinked profile folders (`SYMLINK_BLOCKED`), conflicting non-CST mounts (`CONFLICT_MOUNT`), unmounted post-crash recovery snapshots (`fix: cst desktop psd recover --user USER`), incomplete/invalid recovery snapshots (`fix: cst desktop psd sync --user USER` when active, `cst desktop psd recover --discard --user USER` when inactive), or tmpfs usage `>= 80%` (`fix: cst desktop psd sync --user USER`) |
| `install` | What CST installed, from its install records (`/var/lib/cst/installed.json` for root's files, `~/.local/state/cst/installed.json` for yours; see [section 9](#9-the-install-check)): per recorded file, missing; differs on disk from its record (its sha256 differs from the record's: changed by hand, or written by an install that could not update the record); a component installed only in part (a file of it was recorded and its setup command has not finished since: the record says `pending`; for `btrfs:iocost`, whose `cst btrfs iocost revert` marks it pending before it changes anything, the warning also names that revert, which finishes a removal that stopped); a unit whose CST program (a word under `/usr/local/` or `%h/` in its command lines: `ExecStart=`, `ExecStartPre=`, `ExecStop=` and the like, not `ExecSearchPath=` or `ExecPaths=`) is missing or not executable; a record written by a newer CST, that is no record, or that is there and cannot be read (a folder in its place, a read error: every install and removal of CST stops at it after changing its files; no fix line: move it aside) | `WARN`, fix: the command that installs the component again (`cst btrfs install`, `cst btrfs docker-gc enable`, ...) |
| `install` | A unit file or drop-in CST installed (from its install records: `/etc/systemd/system/` for the system manager, `/etc/systemd/user/` and `~/.config/systemd/user/` for yours, and the folder your user manager reads your own units from (the first entry of `systemctl --user show -p UnitPath --value` that ends in `/systemd/user`: `$XDG_CONFIG_HOME/systemd/user/` only when the manager itself has that variable), where `cst bluetooth apply` writes the LDAC watcher's unit, the same under `cst doctor` and `sudo cst status`, whose step down drops the shell's `XDG_CONFIG_HOME`; that one question is asked only when your record names a unit file or drop-in in another folder ending in `/systemd/user`; a template's drop-in applies to its instances) whose unit systemd has loaded and has not loaded as its files are on disk (`NeedDaemonReload` yes, asked with one `systemctl show --state=loaded '*'` per manager, which loads no unit): a command that wrote it stopped before its `daemon-reload`, or reloaded only another user's manager, or a hand edit of one of the unit's files | `WARN` per unit, naming CST's files of it, fix: `sudo systemctl daemon-reload` (`systemctl --user daemon-reload` for yours); nothing for a unit systemd has not loaded (it reads the files as they are when it loads it), for `btrfs-scrub-weekly.service` while its unit file `/etc/systemd/system/btrfs-scrub-weekly.service` is there (the `btrfs` scrub row says it; once that file is gone, the scrub row says nothing and this check names the unit for CST's drop-in of it), for a unit with a drop-in of the game profile (`/run/systemd/system/NAME.d/zz-cst-game.conf`, written without a reload on purpose: the `cpu` rows cover it), for a file CST removed (the record no longer names it), when CST installed no unit file or drop-in (then no systemctl call), when systemctl cannot be asked, or, as root, for a unit of a user manager (root asks none) |
| `install` | A recorded file older than this checkout (what CST installed differs from what this checkout installs now: manifest entries and templates with recorded values, `toolchains/rustc-wrapper` with recorded settings, and deterministic generated files such as `toolchains:auto`, `toolchains:tmpfs` with recorded params, `vm:backup-timer` timer and parameterized service, `cpu:core` `ntsync`/HWP files, `cpu:toolbox` drop-ins, and `cpu:irq` files); a mode other than the one CST installed; a file not readable as your user (the record is then compared with this checkout only); a record you may not read (its folder's mode) | `info`, one line per component for the older files, naming the command that refreshes them. Legacy generated records without recorded parameters and stateful/boot-path generated files (`cst btrfs degraded-boot`, the scrub drop-in, the stall-report launcher, `cst bluetooth`'s LDAC watcher path) are only checked against the record |
| `install` | Without a record (an install from before it): each component's installed files compared with this checkout | `info` per component with files that differ, naming the command that installs and records them; nothing for a component that is not installed, or when this checkout cannot build a file to compare with |
| `install` | Every recorded file as CST installed it | `ok`, with the number of files per record |
| `vm` | A VM whose disks or network card differ from what `cst vm tune` recommends (SATA/IDE disks instead of virtio-scsi, disk driver without `cache='none' io='native' discard='unmap' detect_zeroes='unmap'`, e1000/e1000e/rtl8139 card; see [section 7](#7-the-vm-checks)) | `info`, naming the first differences and `cst vm tune plan VM`; `ok` when it matches. Never `WARN` |
| `vm` | A VM image folder on btrfs (`/var/lib/libvirt/images`, `~/.local/share/libvirt/images`, the two GNOME Boxes folders) without the NOCOW mark (`+C`), or with images still copy-on-write | `info` (`cst vm nocow apply` for the mark; `cst vm nocow plan` for how to convert an image); `info` "not readable as your user" for root's folder, never a finding; `ok` when NOCOW and clean; nothing for folders that are not there (CI, containers). Never `WARN` |
| `btrfs` | Unallocated space per disk, estimated from sysfs | `WARN` below 50 GiB, `ERROR` below 5 GiB (the same levels as the hourly health check: those of the installed `btrfs-health-check`, the one that alerts (its `btrfs/health_check/domain.py` inside the zipapp, or the text of a bash version), else of this checkout's `btrfs/health_check/domain.py`; no fix line: follow the recovery steps); `ERROR` also when metadata is almost full; `info` "needs root" when the layout gives no per-disk number |
| `btrfs` | Snapshots left writable (see [section 6.1](#61-snapshots-left-writable)): names in `/var/lib/btrfs-snapshot/core-unfinished` (an hourly run stopped between taking a snapshot and making it read-only), and writable entries named like CST's snapshots in `/var/lib/btrfs-snapshot/core-writable` that no run left | `WARN`; fix: `sudo systemctl start btrfs-snapshot.service` for the first, `sudo btrfs subvolume show <path>` (it only looks) for the second; `ok` when there are none; `info` when the lists cannot be read; nothing when snapshots were never set up |
| `btrfs` | The boot-time NOCOW migration of Docker volumes postponed (see [section 6.2](#62-docker-volumes-nocow-migration-postponed)): the record `/var/lib/docker-volumes-nocow/postponed` that `docker-volumes-nocow` keeps of the boots it had to wait at | `WARN` from two boots on, with the reason of the last one; fix: `journalctl -b -u docker-volumes-nocow` (it only looks), or for a `/etc/docker/daemon.json` that cannot be read `sudo dockerd --validate --config-file /etc/docker/daemon.json` (it only checks the file); `info` for one boot, when the record cannot be read, or for a record of a newer format (a newer CST wrote it: the line names it); nothing when there is no record |
| `btrfs` | A Docker volumes NOCOW migration no boot will ask for (see [section 6.3](#63-docker-volumes-nocow-migration-that-no-boot-will-schedule)): with `docker-volumes-nocow` installed and no flag `/etc/btrfs-setup/docker-nocow-pending`, the `not-scheduled` record an install left in `/var/lib/docker-volumes-nocow/outcome`, or a count of boots left in `/var/lib/docker-volumes-nocow/attempts` | `WARN` with the install's time and reason, or with the count; fix: `cst btrfs install`; `info` when the record or the flag cannot be read; nothing beside a flag, for a give-up's record (its alert and `status` show it), or when the helper is not installed |
| `btrfs` | Root btrfs (the filesystem of `/sysroot`, else `/`, else `/var`, whose UUID picks the root's `UUID=` lines in `/etc/fstab`; a separate btrfs `/home` is left out) compression option coherence across `/etc/fstab`, `rpm-ostree kargs` (falling back to `/proc/cmdline`), live mounts, and `/etc/systemd/system/var-mnt-btrfs\x2dtop.mount` when installed (`btrfs.compress.domain.assess_coherence`) | `ok` when all active layers agree on `compress=...` or `compress-force=...`; `WARN` with `fix: cst btrfs compress-force apply` (or `revert`) when layers disagree; `info` when no compression option is set anywhere; nothing when no root btrfs source is present |
| `btrfs` | Root btrfs `commit=` interval coherence across `/etc/fstab`, `rpm-ostree kargs` (falling back to `/proc/cmdline`), live mounts, and `var-mnt-btrfs\x2dtop.mount` (`btrfs.commit.domain.assess_commit_coherence`) | `ok` when all active layers agree on a custom `commit=N` interval; `WARN` with `fix: cst btrfs commit-interval apply [N]` (or `revert`) when layers disagree; nothing at kernel default `30 s` or when no root btrfs source is present |
| `btrfs` | Root btrfs `flushoncommit` option coherence across `/etc/fstab`, `rpm-ostree kargs` (falling back to `/proc/cmdline`), live mounts, and `var-mnt-btrfs\x2dtop.mount` (`btrfs.flushoncommit.domain.assess_flush_coherence`) | `WARN` with `fix: cst btrfs flushoncommit apply` when layers disagree; `info` with `fix: cst btrfs flushoncommit apply` when coherently enabled (CST default omits `flushoncommit` to reduce commit latency and SSD wear); silent when coherently omitted or when no root btrfs source is present |
| `btrfs` | The dedicated NVMe cache drive's `/etc/cst/btrfs-cache.conf` (when present: regular file, valid keys/UUID/byte size, backing `/dev/disk/by-partuuid/...` exists), mounts (`/var/mnt/cache`, `/var/mnt/scratchpad`), `/etc/crypttab` `nofail` (the drive's mapping is the one behind a base's source, `/dev/mapper/NAME` or the name of `/dev/dm-N` in `/sys/class/block/dm-N/dm/name`, or one of the default names `cache`, `cache-*`, `luks-cache*`; the root disks' `luks-*` lines are left alone), absence of `flushoncommit`, `compress-force=zstd:1` on CST-provisioned base mounts (`provision=base`), per-user bind mounts managed by `cst btrfs cache`, and system cache bind mounts managed by `cst btrfs cache system` (`scope=system`: `/var/log/below`, `/var/log/btrfs-stall-monitor`, `/var/tmp`) (`btrfs.cache.domain.health.assess_cache_mount_health`) | `ok` when `/etc/cst/btrfs-cache.conf` (if present), active mounts, managed user bindings, and active system binds are healthy without `flushoncommit` (and CST-provisioned bases use `compress-force=zstd:1`); `info` when `/var/tmp` (`scope=system id=var-tmp`) is staged in `/etc/fstab` for the next reboot; `WARN` on corrupt/non-regular `/etc/cst/btrfs-cache.conf` or missing `PARTUUID` device, `flushoncommit`, CST-provisioned base without `compress-force=zstd:1` in `/etc/fstab` or live mount (`fix: cst btrfs cache provision apply`), missing `nofail` in `/etc/crypttab`, non-btrfs/unmounted base, an unmounted managed user binding or system `below`/`stall-monitor` bind (`fix: cst btrfs cache system apply --only ID`), or a managed target whose mount is not CST's bind (another device; where findmnt shows a root for the bind, another folder than `<base root>/<user>` or `<base root>/system/<rel>`, a base shown without one being at the drive's top level; a bind shown without a root under a base shown with one, which is the drive's top level; with no root shown at all, only `/proc/mounts`, it cannot tell and says nothing; fix: `cst btrfs cache status --user NAME` or `cst btrfs cache system status`); `WARN` when systemd has not loaded `/etc/fstab` as it is on disk (for either user or system cache lines: `systemctl show --state=loaded '*.mount'` reports `NeedDaemonReload=yes` or a managed target uses a unit from `/proc/self/mountinfo`; fix: `sudo systemctl daemon-reload`; asked only where the cache is set up) |
| `btrfs` | User hot-data offloads in `~/.config/cst/scratchpad-offload.toml` (`cst btrfs cache offload`): `~/Scratchpad` directory presence, per-entry symlinks and targets, backup mirror state (`~/.local/share/cst/scratchpad-mirrors/*` and `~/.local/state/cst/scratchpad-offload-backups.json`), and `cst-scratchpad-backup.timer` when `backup = true` | `ok` when active entries link cleanly to `~/Scratchpad` and cold backups succeeded within 7 days; `info` when initialized with 0 active entries, not applied yet, or awaiting first backup; `WARN` on invalid TOML/state, broken or conflicting links, failed or stale (`> 7` days) backups, or inactive/disabled user backup timer (`fix: cst btrfs cache offload ...`); silent when `~/.config/cst/scratchpad-offload.toml` does not exist |

"Deployment" is the Silverblue word for one bootable version of the system.
The **booted** one is running now; a **staged** one was prepared by an
update and becomes the system at the next boot. After `rpm-ostree rollback`
the next boot is an older deployment that is not staged: `cst doctor` calls
it **pending (next boot)**. Either way, the next boot is the first
deployment that `rpm-ostree status` lists, and it is the one that
`rpm-ostree install` and `uninstall` change.

Not checked: whether a pinned version is still in the Fedora repositories.
That needs the repository metadata, which only a slow, networked query has;
`cst doctor` stays fast and offline.

## 3. Why pinned layered packages are a problem

On Silverblue, extra packages are **layered** on top of the system image
(`rpm-ostree install NAME`). rpm-ostree remembers exactly what you typed and
asks for it again at every update.

- If you typed a **name** (`containerd`), every update takes the newest
  `containerd` of the repositories. This is what you want.
- If you typed a **full version** (`containerd-2.3.4-1.fc44`), rpm-ostree
  asks for **that exact version** at every update. The package never gets
  security fixes. And Fedora keeps only the newest version in its update
  repositories: once `2.3.4-1.fc44` is gone, every update fails with
  "package not found", and the system stops updating.

This happens easily by copy and paste, for example from the output of
`rpm -q` or from an error message. The rule here: **layer by name only**.

The fix is one transaction that drops the pinned requests and asks for the
same packages by name:

```
sudo rpm-ostree uninstall containerd-2.3.4-1.fc44 pigz-2.8-8.fc44 --install=containerd --install=pigz
```

`cst doctor` builds that command for you, from the requests of the
deployment of the next boot (the staged or pending one if there is one,
else the booted one). Then reboot. Some of the packages may only be there as dependencies of
another one (for example `containerd` for `moby-engine`): you may leave
their `--install=` out, and rpm-ostree still brings them in.

How it recognises a pinned request: it reads the deployment's package list
(`rpm-ostree db list CHECKSUM`) and compares. A request that is the exact
name of an installed package is fine, even with digits and dashes in it
(`python3.13`, `gtk4`, `java-21-openjdk`). A request that is the
name-version-release (with or without epoch and architecture) of an
installed package is pinned, and the fix uses that package's real name. Only
when the package list cannot be read does it fall back to the form
`name-version-release.fcNN` and says so. A request such as `vim` that
installs a package with another name (`vim-enhanced`) is a name, not a pin.

The architecture is kept when it matters. A request that names one
(`wine-core-9.0-1.fc44.i686`), or that matches only a package of another
architecture than the machine's, comes back as `--install=wine-core.i686`.
A bare `--install=wine-core` would install the `x86_64` package instead and
break a 32-bit setup.

A request that looks pinned but matches no installed package is reported
on its own: it is probably an **inactive** request, for example because the
base image now has that package (another build). The fix drops it without
an `--install=` for it, because rpm-ostree refuses to layer a package the
base already has, and that refusal would cancel the whole transaction.

If the booted deployment has pinned requests but the next boot's one has
none (you already fixed it), you get an `info` line: reboot to use it.
Packages that came in only as dependencies are not requested by it at all,
which is fine.

## 4. How to read the output

```
cst doctor: read-only check-up (nothing is changed)

== rpm-ostree
  WARN   booted deployment 44.20261028.0: 13 of 21 layered packages are pinned to a version (...): containerd-2.3.4-1.fc44, ...
         fix: sudo rpm-ostree uninstall containerd-2.3.4-1.fc44 ... --install=containerd ...
  ok     booted deployment 44.20261028.0: no local RPM files layered

== services
  info   user: 1 transient unit(s) failed (systemd-run, low priority): run-p1964432-i22912428.scope; to clear: systemctl --user reset-failed run-p1964432-i22912428.scope

== alerts
  ok     no pending alerts

doctor: needs attention: 0 ERROR, 1 WARN, 1 info, 3 ok
```

- `ok`: nothing to do. `info`: worth knowing, nothing to do (it may show a
  command, if you want to tidy up). `WARN`: should be fixed; `ERROR`: fix
  soon.
- Every `fix:` is a suggestion: read it before you run it. It holds only
  the command; remarks are in the line above. For a failed unit, the line
  above names its log (`journalctl -b -u UNIT`): read it first, because the
  fix (`reset-failed`) only clears the mark, it does not fix the cause.
- Lines without a `fix:` have no single command that fixes them, for
  example "not checked (...)" or a check that failed itself (`ERROR`).
- A line "not checked (...)" means the query itself failed (for example
  `rpm-ostree` did not answer). It counts as a `WARN`.
- In `cst status` (and with `--brief`) you see the summary line and only the
  `WARN` and `ERROR` lines, each with its area in brackets.

## 5. Where it reads, and as which user

- On the host it runs the queries directly. Inside a toolbox it runs them on
  the host through `flatpak-spawn --host` (`rpm-ostree status --json`,
  `rpm-ostree db list`, `systemctl [--user] list-units --state=failed,auto-restart,auto-restart-queued`) and
  reads host files under `/run/host` (`/run/ostree-booted`,
  `/var/lib/cst-alerts`, `/var/lib/f44-alerts`).
- The fixes it prints do not work inside the toolbox (there is no
  `rpm-ostree`, and `journalctl` there does not see the host's system log).
  So in a toolbox the output starts with a note, and each fix line reads
  `fix (on the host):`. Run them in a host terminal; a command without
  `sudo` also works with `flatpak-spawn --host` in front of it.
- The `vm` checks ask libvirt's system connection (`virsh -r -c
  qemu:///system list --all --name`, `dumpxml --inactive` and
  `domblklist VM --details`, never with `--security-info`, and `domstate VM` only when a
  disk points to a backup overlay; `virsh -c qemu:///system domcapabilities`, which libvirt
  does not answer on a read-only connection), always in the C locale
  (`LC_ALL=C`: virsh translates "running" and "shut off"), and read the world-readable
  index `/var/lib/cst/vm-backups.json` written by `cst vm backup`, the
  world-readable record of torn NAS snapshots `/var/lib/cst/vm-nas-torn.json`
  (no restic call), the
  world-readable `/etc/btrfs-setup/snapshots.conf` (is the NAS backup set
  up?), the lock file `/run/cst-vm/nas-VM.lock` with `/proc/<pid>` (is a NAS
  backup running?) and `/etc/systemd/system/timers.target.wants` (is the
  weekly timer on?). Your user
  needs libvirt's permission for the system connection: membership of the
  `libvirt` group, or an equivalent polkit rule. `domcapabilities` is asked
  only when a VM lacks one of the disables. No `virsh`, no permission,
  libvirt not running, no VM: `info` or `ok`, never `WARN`. The hardware
  and image folder checks import the `vm` package of the same CST copy (no
  second copy of its rules) and read the folders' inode flags with an ioctl; they
  run no extra command.
- The `cpu` check reads `/run/cpu-setup/game.state`, `game.intended` (with
  the game profile's own reader: a last line cut short is skipped) and
  `manual` (the by-hand mark, which picks the fix command), and `TARGET_USER` in `/etc/cpu-setup/cpu-setup.conf` (all world-readable),
  asks `getent passwd TARGET_USER` on the host (through `flatpak-spawn --host` in a toolbox) whether it names an account,
  and asks `systemctl show -p LoadState -p PROP... UNIT` once per unit, of
  the system and of your user manager (`systemctl --user show`; as root,
  `systemctl --user -M USER@ show`). USER is the one the profile acts for, as
  its tick and `cst cpu game state` ask: the user whose `user@UID.service`
  `game.state` names (`on` records it first), so a `TARGET_USER` changed while
  the profile is on does not move the check to another user; `TARGET_USER`
  when `game.state` names none. When no account has the uid `game.state`
  names, the user manager's units are not compared (`info`: `drift not
  checked for UNIT (no account has uid UID, the user 'on' acted for)`), as
  the tick and `state` leave that side alone: `TARGET_USER`'s manager is
  another user's (versions before 2026-11 compared them there, and warned of
  a drift the tick never repairs). When the
  profile is for another user than the one running the doctor, the user
  manager's units are skipped (`info`). A `cpuset.cpus` file the profile wrote directly is read under
  `/sys/fs/cgroup`. While the profile is off it lists
  `/run/systemd/system/*.d/zz-cst-game.conf`. It reads
  `/run/cpu-setup/game.leftovers` (world-readable) with the game profile's
  own reader, and asks nothing about it. The check of the user
  manager's boxes reads only files: the folder names and `cpu.stat` under
  `/sys/fs/cgroup/user.slice/user-<uid>.slice/user@<uid>.service` (your uid,
  or, when run as root, the user the profile acts for, as above: the one
  `game.state` names, else `TARGET_USER`; under `/run/host` in a toolbox).
- The `btrfs` check reads `/sys/fs/btrfs` (under `/run/host` in a toolbox),
  asks `findmnt -t btrfs` on the host to name each filesystem by its mount
  point, and `stat -f` on that mount point for the filesystem's size. It
  never runs a `btrfs` command: those need root.
- The snapshots check reads `/var/lib/btrfs-snapshot/core-unfinished` and
  `core-writable` (world-readable, written by the hourly snapshot run) and
  `TOP`/`SNAP_DIR_NAME` from `/etc/btrfs-setup/snapshots.conf` for the path in
  its fix line. It never opens the snapshot folder (root-only) and runs no
  command. The names of those two files come from the `btrfs.snapshot`
  package of the same CST copy (what btrfs-snapshot-core writes).
- The Docker NOCOW checks read `/var/lib/docker-volumes-nocow/postponed`,
  `outcome` and `attempts` (world-readable, written by `docker-volumes-nocow`
  at boot and by `install`), and look whether the flag
  `/etc/btrfs-setup/docker-nocow-pending` and the installed helper
  `/usr/local/sbin/docker-volumes-nocow` exist. As a user they never open
  Docker's folders (root-only) and run no command; as root on the host, with
  no flag, no outcome record and no count, they read the volumes folder's
  `+C` and scan its volumes with the helper's own adapters (section 6.3).
- Each text file the checks read (`/etc/fstab`, `machine.slice`'s drop-ins,
  `/etc/tmpfiles.d/zswap.conf`, `/proc/mounts`, the files under `/sys`) is
  opened only when it is a regular file: a FIFO, a device or a folder there is
  a file it cannot read, at once. Versions before 2026-11 opened a FIFO and
  waited for a writer for ever.
- Which alerts you have already seen comes from your record in
  `~/.local/state/cst-alerts/delivered` (written by `cst-pending-alerts` at
  login; the older `~/.local/state/f44-alerts` is read when the new one does
  not exist). `cst doctor` only reads it.
- The `install` check asks `systemctl show --state=loaded -p Id -p
  LoadState -p NeedDaemonReload '*'` of each manager its install records
  name a unit file or drop-in of (on the host through `flatpak-spawn
  --host` in a toolbox; `systemctl --user show` for your user manager,
  never as root). It loads no unit.
- Started as root (`cst status` asks `sudo` once for the modules that need
  it), `cst` runs the doctor as the user who called `sudo`, so it checks
  your user's units. Run as root without `sudo`, the user units are skipped.

## 6. The btrfs check: chunks and unallocated space

btrfs reserves disk space in pieces of about 1 GiB, the **chunks**: data
chunks for file contents, metadata chunks for the index of all files. Space
that is in no chunk yet is **unallocated**. Metadata can only grow into
unallocated space, so when that runs out btrfs fails with "No space left"
although `df` still shows free space inside data chunks. Why, and how to
recover: [btrfs/README.md, "When btrfs says 'No space left' but df shows free space"](../btrfs/README.md#when-btrfs-says-no-space-left-but-df-shows-free-space).

```
== btrfs
  ok     btrfs /var (RAID1): data chunks 729.4 GiB used of 930.0 GiB allocated (78%), metadata chunks 13.6 GiB used of 20.0 GiB allocated (68%), metadata is 1.9% of data
  ok     btrfs /var: automatic data reclaim on (dynamic, periodic): 0 chunk(s) reclaimed since mount
  ok     btrfs /var: unallocated per device /dev/mapper/luks-... 585.9 GiB, /dev/mapper/luks-... 585.9 GiB (warning below 50 GiB, critical below 5 GiB; ...)
```

- One block of lines per mounted btrfs filesystem, named by its mount point
  (`/var` for the root filesystem on Silverblue, where `/` itself is not the
  btrfs mount).
- **Unallocated per device** is computed from sysfs, without root: the size
  of each disk minus one copy of every chunk. That is exact for RAID1 over
  two disks (each disk holds one copy of every chunk), for RAID1C3/C4 over
  three/four disks, and for one disk with `single` or `dup`, as long as each
  btrfs device fills its whole block device. The check confirms that with
  `stat -f` on the mount point (the filesystem's size, as `df` sees it): when
  the btrfs devices are smaller than their disks (shrunk with
  `btrfs filesystem resize`), or the size cannot be read, the number is only
  an upper bound. It then still warns when even that bound is below a level
  (shown as "at most"), but never says `ok`: above the levels it shows
  `info: per-device unallocated needs root` instead. For other layouts, or with a disk missing, it
  shows the total over all disks (exact) and `info: per-device unallocated
  needs root: sudo btrfs filesystem usage -T /var`; it still warns when even
  the average per disk is below 50 GiB, because then at least one disk is.
  The hourly `btrfs-health-check` (root) always reads the exact numbers.
- The levels (50 GiB warning, 5 GiB critical) are the health check's own:
  `UNALLOC_MIN_GIB` and `UNALLOC_CRIT_GIB` in `btrfs/health_check/domain.py`.
  Doctor reads them from the installed `/usr/local/sbin/btrfs-health-check`
  first, since that copy is the one that alerts: from that module inside the
  zipapp, or from the text of a bash version installed before the port. Then
  from the checkout's `btrfs/health_check/domain.py`, and last from its own
  copy of that module.
- There is no `fix:` for low unallocated space: the way out is several steps
  (free space first, then a careful balance), not one command.

### 6.1 Snapshots left writable

The hourly snapshot run takes each snapshot writable, drops its cache
folders (`CACHEDIR.TAG`) and then makes it read-only
([btrfs/SNAPSHOTS.md, section 3](../btrfs/SNAPSHOTS.md#cache-folders-cachedirtag-dropped-from-every-new-snapshot)).
The snapshot folder is root-only, so this check does not open it. It reads
two lists the run keeps in `/var/lib/btrfs-snapshot` (world-readable):

- `core-unfinished`: snapshots taken and not yet read-only. A name stays
  there only when a run was stopped in between; the next hourly run
  finishes it. `WARN` until then, with the command that starts a run now.
  If the warning stays, the run's journal says why (usually: the listed
  entry is not a snapshot of that source, and it is left alone).
- `core-writable`: writable entries named like CST's snapshots that the
  last run saw. One that is not in `core-unfinished` was not left by a CST
  run (made by hand, for example). CST never deletes or counts it. `WARN`,
  with a command that only shows it.

```
== btrfs
  WARN   snapshots: Workspace.20261115T0400 left writable by an interrupted run (cache folders perhaps not dropped yet); the next hourly run finishes it (if this stays: journalctl -u btrfs-snapshot)
         fix: sudo systemctl start btrfs-snapshot.service
```

### 6.2 Docker volumes: NOCOW migration postponed

At every boot, before Docker starts, `docker-volumes-nocow.service` rewrites
Docker volumes that still hold copy-on-write data
([btrfs/README.md, section 4.10](../btrfs/README.md#410-docker-volumes-without-copy-on-write-nocow)).
It waits, and tries again at the next boot, when it cannot be sure nothing
uses the volumes: Docker is running, systemd gives no clear state for
`docker.service`, or another `dockerd` uses the same data folder. It waits too
when `/etc/docker/daemon.json` cannot be read (not JSON, for example): then
which volumes folder Docker uses is unknown. Such a boot
is not counted as a failed attempt and sends no alert, so a migration could
wait forever without a word. The helper records it instead, in
`/var/lib/docker-volumes-nocow/postponed`: the reason of the last boot, its
time, and how many boots were held back (once per boot). The first boot
that is not held back removes the record. When Docker or another `dockerd`
held the boot back, so do a boot that finds no volumes folder (Docker
removed, or its `data-root` moved) and one with nothing to do (no migration
scheduled, and the folder has `+C` already); a boot held back by
`daemon.json` is always recorded. A file in place
of `/var/lib/docker-volumes-nocow` is no record (nothing is shown), as the
helper reads it. A record of a newer format (a newer CST wrote it) is an
`info` that names it; a time the record holds that no clock can show reads
`at an unknown time`.

One boot is `info`: it can happen once (Docker started by hand early, for
example). From two boots on it is a `WARN`: something holds the migration
back at every boot. The fix line only shows that boot's journal; for a
`daemon.json` that cannot be read the warning says to fix the file instead, and
the fix line is `sudo dockerd --validate --config-file /etc/docker/daemon.json`,
which checks it as dockerd reads it and changes nothing. The reasons
and what to do are in
[btrfs/README.md, section 13](../btrfs/README.md#docker-volumes-migration-postponed-at-n-boots-in-a-row).

```
== btrfs
  WARN   Docker volumes NOCOW: the boot-time migration was postponed at 3 boot(s) in a row, last 2026-11-15 08:02: Docker is running; the volumes keep copy-on-write data (and new ones may too) until a boot where nothing uses them
         fix: journalctl -b -u docker-volumes-nocow
```

### 6.3 Docker volumes: NOCOW migration that no boot will schedule

A boot asks for the migration only when the volumes folder has no `+C`.
When `install` finds the folder with `+C` already (a give-up removed the
flag and kept `+C`, or an older install stopped between its `+C` and its
flag) and cannot write the request, no boot asks again; `install`
then records it in `/var/lib/docker-volumes-nocow/outcome`
(`not-scheduled`, with its time and reason). A count of boots left in
`/var/lib/docker-volumes-nocow/attempts` with no flag means an install or a
boot could not reset it. A request resets such a count before it writes its
flag, and fails while it cannot, so no migration is asked for until the
count can be reset
([btrfs/README.md, section 4.10](../btrfs/README.md#410-docker-volumes-without-copy-on-write-nocow)).
As a user the doctor cannot look at `+C` itself (Docker's folders are root's
only), so it reads what the helper leaves on disk, with the helper installed and no
flag (a flag is a scheduled migration):

- a `not-scheduled` record is a `WARN` with the install's time and reason;
- else a count above 0 is a `WARN` naming it;
- else, with no record (or one it cannot read) and only when the doctor runs as
  root on the host (a bare `sudo cst doctor` or root's login; `cst status`
  runs it as the user who called `sudo`), it reads the volumes folder with
  docker-volumes-nocow's own adapters: `+C` on it and a volume that keeps
  copy-on-write data is a `WARN` ("no boot asks for it", as `cst btrfs
  status` says), naming the first such volume (the scan stops there);
- both have the fix `cst btrfs install`, once the cause is fixed;
- a record or a flag that cannot be read is `info`.

It says nothing beside a flag, for a give-up's record (the give-up's alert,
kept for the next login, and `status` show it), when the helper is not
installed, and when neither file is there. As a user, an older install that
was stopped half-way and left no record is shown by `cst btrfs status` only
(`no boot asks for it`); `sudo cst doctor` shows it too.

```
== btrfs
  WARN   Docker volumes NOCOW: /var/lib/docker/volumes keeps copy-on-write data and no boot will migrate it (the folder has +C already, and a boot asks only for one without it), and the install at 2026-11-24 10:15 failed: cannot schedule the migration: [Errno 30] Read-only file system: '/etc/btrfs-setup/docker-nocow-pending'; fix that, then run the install
         fix: cst btrfs install
```

## 7. The vm checks

**CET/MBEC on host-passthrough.** QEMU 11 (Fedora 45) passes Intel CET and
nested MBEC to a guest with `<cpu mode='host-passthrough'>`, and Windows 11
with Hyper-V/VBS/WSL2 then loops in Automatic Repair
([QEMU issue 3215](https://gitlab.com/qemu-project/qemu/-/issues/3215);
the full story: [vm/README.md](../vm/README.md)). `cst cpu vm-pin` adds the
`<feature policy='disable' .../>` lines.

"This QEMU offers them" is read from `virsh domcapabilities`: the
`<feature>` names of its `host-model` CPU. libvirt builds that list from what
the installed QEMU and KVM can give a guest on this CPU, so it is one query
that already accounts for the QEMU version, the kernel and the processor
(a QEMU version number alone would not know whether the CPU has CET). Only
the names that are both offered and in the list of `cst cpu vm-pin` count.
The list is `VM_CPU_DISABLE` in `/etc/cpu-setup/cpu-setup.conf` when that
line exists (empty switches the check off, on purpose), else
`CPU_DISABLE_DEFAULT` in `cpu/domain.py` (the list `cst cpu vm-pin` uses).

**Virtualization packages changed.** A Fedora upgrade brings a new QEMU,
libvirt, UEFI firmware and TPM emulator at once, and the guest sees new
virtual hardware. The way back is the **rollback** deployment (the one that
`ostree admin status` marks `(rollback)`: the next one after the booted
deployment). The check compares the package lists of the two
(`rpm-ostree db list`), for names starting with `qemu-kvm`,
`qemu-system-x86`, `libvirt-daemon`, `edk2-ovmf`, `swtpm` and `libtpms`.
When they differ and libvirt has at least one VM, it wants two things:

- the rollback deployment **pinned**, so that the next upgrades do not
  remove it. The fix is `sudo ostree admin pin N`, where N is the
  deployment's position in the list of `rpm-ostree status` (counting from 0,
  a staged deployment included), which is the index `ostree admin pin` takes:
  `ostree admin status` lists the same deployments in the same order.
  Unpin it later with `sudo ostree admin pin --unpin N`, once the VMs work on
  the new deployment;
- a **VM backup** made after the booted deployment was built: an entry in
  `/var/lib/cst/vm-backups.json` newer than the deployment's timestamp (only an
  entry `cst vm list` shows counts: one it keeps without understanding it, such
  as a NAS entry without its snapshot, does not). The fix is `cst vm backup`
  (with the VM shut off).

With both in place the line is `info`. A NAS backup (`mode` `nas` in the
index) counts like a local one. When the NAS backup of `/home` is set up
(`NAS_ENABLED=1` and `NAS_PATH` in `/etc/btrfs-setup/snapshots.conf`, a
world-readable file), the fix is `cst vm backup --nas`, which works with the
VM running; else `cst vm backup` with the VM shut off. Best practice: before
every Fedora major upgrade, back the VM up (`cst vm backup --nas --keep-tag
NAME`, and/or a local `cst vm backup` with it shut off); after it, keep the
old deployment pinned until the VM boots on the new one.

**A disk left on a backup overlay.** `cst vm backup --nas` puts a
short-lived overlay file (`<image>.cst-overlay-<UTC time>`) in front of each
disk of a running VM and merges it back at the end
([vm/README.md, section 10.2](../vm/README.md#102-how-a-running-vm-is-backed-up)).
When a disk still points to such a file, in the running VM
(`virsh -r domblklist VM --details`) or in its definition, the merge did not
finish: `WARN`. The fix depends on the case, which the doctor works out from
`virsh -r domstate` and the two listings:

- **Running (or paused) on the overlay:** the `virsh blockcommit` command.
  The text also covers a commit left "ready" at 100 %: `virsh blockjob VM
  DISK --pivot`.
- **Running on the image, but the definition names the overlay:** the overlay
  is stale. The fix is `virsh edit VM` to point the definition back, and the
  text says not to `qemu-img commit` it, which would overwrite newer data.
- **Shut off:** the doctor compares the times of the image and the overlay.
  If the overlay is newer, it holds the last writes and the fix is
  `qemu-img commit`. If the image is newer, the doctor cannot tell. A merge
  cut short also writes the image while the overlay is still needed, so
  the fix only looks (the `ls` command that shows the times), and the text
  says to check the backup's own message first. The same applies when the
  times cannot be read.
- **The state or the live listing cannot be read:** the fix only looks
  (`virsh domblklist`); nothing is called stale.

A disk whose definition has no `<target dev=...>` (libvirt refuses such a
definition, so this is only a safeguard) is shown as disk `?` and does not
stop the check for the other disks. While the VM runs, the doctor cannot
match that disk to the live listing, so its fix only looks
(`virsh domblklist`).

After the fix, check that both `domblklist` listings show the image again,
and only then remove the overlay file
([vm/README.md, section 10.8](../vm/README.md#108-if-a-backup-left-an-overlay)).
While the backup still runs, the line is `info` instead. "Still runs" means
its lock file `/run/cst-vm/nas-VM.lock` names a live process whose command
line is `cst-vm`, so a reused pid does not count.

**Weekly NAS backup timer.** One `info` line per VM: whether
`cst-vm-backup@VM.timer` is enabled (a link in
`/etc/systemd/system/timers.target.wants`). `cst vm backup-timer on VM`
turns it on.

**Hardware differs from `cst vm tune`.** For each VM, the definition
(the same `dumpxml --inactive` as above, asked once) goes through the
transform of `cst vm tune` as if the guest had its virtio drivers. Any
change it would make is listed in one `info` line, with
`cst vm tune plan VM`. For Windows the line adds that the drivers go in
first (the plan prints the steps). The knobs of `/etc/cst/vm.conf`
(`VM_TUNE_DISK_BUS`, `VM_TUNE_DISK_DRIVER`, `VM_TUNE_NIC`) are honoured.
Details: [vm/README.md, section 8](../vm/README.md#8-cst-vm-tune-the-recommended-virtual-hardware).

**VM image folders without NOCOW.** For each VM image folder that exists
on btrfs: no `+C` mark, or images in it without `+C`, is an `info` line.
The system folder `/var/lib/libvirt/images` is root's (mode 0711), so as
your user its flags cannot be read: the line then says so and points to
`cst vm nocow plan --root`; it never claims the folder is copy-on-write.
A folder that is a symbolic link is not checked. With `VM_NOCOW=no` in
`/etc/cst/vm.conf` the check only prints one `info` line saying the
folders are not managed. Details:
[vm/README.md, section 9](../vm/README.md#9-cst-vm-nocow-vm-image-folders-without-copy-on-write).

## 8. The cpu checks: game profile and user manager

### 8.1 Game profile drift

While a game runs, `cst cpu`'s game profile changes systemd properties with
`systemctl set-property --runtime` (CPU weights and CPU sets of the VM, the
toolboxes and Docker, and `MemoryLow` along the game's chain of boxes).
Those changes can be undone before the game ends: a `daemon-reload` reads
every drop-in again, and uresourced (a Fedora service) keeps
`50-MemoryLow.conf` files with `MemoryLow=0` that win over the profile's.
The profile's watchdog sets them again within 30 s. The check compares, for
each setting, the value the profile read back right after setting it with
the value systemd reports now, and says `WARN` for each one that differs:

```
== cpu
  WARN   game profile: ON, but 2 of its settings no longer hold: machine.slice CPUWeight is 50 (the profile set 10); user.slice MemoryLow is 0 (the profile set 17179869184). ...
         fix: sudo systemctl restart cpu-game.service
```

Right after a reload this can show for up to 30 s, until the watchdog's
next run; run the doctor again before acting. If it stays, the fix switches
the profile off (the exact revert) and on again. For a profile switched on
by hand (`/run/cpu-setup/manual` exists) the fix is
`cst cpu game off && cst cpu game on` instead: `off` removes the by-hand
mark, so after a plain restart the watchdog would switch the profile off
when no game runs. A setting whose record is missing from `game.state` is
one the watchdog does not set again (`off` could not undo it): the check
still warns about it, and the same fix, which writes fresh records, is the
right one. Details, and why each cause happens: [cpu/README.md, section 7.5](../cpu/README.md#75-when-something-undoes-a-setting-drift).

A profile switched on by a version of `cpu-game-profile` older than this
check recorded no values: the check says so (`info`) and compares nothing
until the profile is switched off and on again.

### 8.2 MemoryLow drop-ins left behind

While it is on, the profile also writes
`/run/systemd/system/<unit>.d/zz-cst-game.conf` for the system `user.slice`,
`user-<uid>.slice` and `user@<uid>.service`. Such a file wins over
uresourced's `50-MemoryLow.conf` at every `daemon-reload`
([cpu/README.md, section 7.5](../cpu/README.md#75-when-something-undoes-a-setting-drift)).
`off` and the watchdog remove them. One that is still there while the
profile is off keeps the game's memory protection until the next reboot, so
the check says `WARN`. The fix runs `off` once more: it removes the files
also without a `game.state`, and reloads systemd. (`cst cpu game off` would
not: with the profile already off, stopping `cpu-game.service` runs nothing.)

### 8.3 Boxes of the user manager outside CST's rules

The game profile handles the boxes it knows: `app.slice` (the game), the
toolboxes' `user.slice`, and, during games, every other top-level slice and
the `systemd-run` jobs in `app.slice`
([cpu/README.md, section 7.1](../cpu/README.md#71-what-it-does-while-a-game-runs)).
Outside games, a top-level slice of the user manager that CST does not know
runs at the default weight on all CPUs, beside the desktop. That is usually
a project that starts its jobs with `systemd-run --user --slice=NAME.slice`.
The check reads the user manager's cgroup folder (files only, no command):

```
== cpu
  WARN   user manager: lushtext.slice is a slice of its own next to app.slice, where the game runs (69,000 CPU-seconds (19.2 CPU-hours) since it was created). ... Name it user-lushtext.slice so it nests under the toolboxes' user.slice, or start it with --slice=user-lushtext.slice
  info   user manager: 1 systemd-run job(s) run straight in app.slice, next to the game, ...: run-u7.service (12 CPU-seconds). ...
```

The CPU time counts from when systemd made the box: a slice that emptied
and came back starts again at zero. `background.slice` (GNOME's file
indexer), `session.slice` (gnome-shell) and `sccache.slice` (the host's shared
sccache server, started by `toolchains/rustc-wrapper`) are known and not reported. The
user manager looked at is your own, or, when the doctor runs as root, the
user the game profile acts for: the one `game.state` names while the
profile is on (as the drift check asks, and as the tick demotes that user's
boxes), else the `TARGET_USER` of `/etc/cpu-setup/cpu-setup.conf`. While no account
has the uid the profile is on for, the profile calls no user manager until
`off`, and the check says it leaves that manager alone instead of making
its boxes idle while a game runs. The check reads that uid once for all its
lines, so they say the same when an `off` removes `game.state` while it runs.

### 8.4 Settings 'off' could not undo

When one undo of the game profile's `off` fails (a `set-property` that
systemd refuses, a sysfs or EPP file that cannot be written), `off` still
switches the profile off and keeps that setting in
`/run/cpu-setup/game.leftovers`; the next `off` and the watchdog's tick
while the profile is off undo it again
([cpu/README.md, section 7.4](../cpu/README.md#74-the-exact-revert)).
Until one of them does, that setting keeps the game's value (for example
`machine.slice` keeps the game's `CPUWeight`, and the VM stays starved), and
the tick retries it quietly. So the check says `WARN` for each one kept, by
name:

```
  WARN   game profile: 1 setting(s) 'off' could not undo keep the game's value: machine.slice CPUWeight (kept in /run/cpu-setup/game.leftovers). ...
         fix: sudo /usr/local/sbin/cpu-game-profile off
```

A reload due (a `daemon-reload` that failed in `off`, or that an `off`
killed after its removals never ran) is named in the same list
(`daemon-reload of the system manager`, `daemon-reload of uid UID's user
manager`): until it runs, systemd still shows the game's values of what that
`off` removed. It is counted apart from the settings, and the line then
says what `off` could not finish (`game profile: 1 setting(s) and 1
daemon-reload(s) 'off' could not finish keep the game's value: ...`).

The fix runs `off` once more, which retries them and names in the journal
why each one still fails. While the profile is on there is no fix line: the
next `off` retries them anyway. A file of a newer format than this CST reads,
or one it cannot read, gets `info` ("not checked").

## 9. The install check

`cst btrfs install`, `cst cpu install`, `cst vm backup-timer on` and the other
commands that install CST's files list each file they write in an **install
record**: `/var/lib/cst/installed.json` for the files root owns,
`~/.local/state/cst/installed.json` for the files in your home. A line per
file: where it came from in CST, its component (the part of a module one
command installs: `btrfs:core`, `btrfs:docker-gc`, ...), its sha256, mode and
owner, a template's values, and the commit of the CST folder that installed
it. A component is "pending" from the first write until its command finishes.
A command that rewrites one file of a component outside that component's
setup command (`cst btrfs scrub-limit`, for its drop-in of `btrfs:core`)
leaves the component's state as it was.

The `install` area compares three things: the record, the files as they are,
and what this CST folder would install now.

- A file the record lists that is gone, or whose bytes differ from the
  record's: something other than CST changed it, or an install wrote it and
  could not update the record (its folder not writable, a full disk).
  `WARN`, with the command that installs the component again.
- A component still "pending": a file of it was recorded (written, or
  adopted: found on disk from an install before the record, or recorded
  otherwise, and recorded as it is) and its command has not finished
  since. Its command was interrupted (an error, a Ctrl-C) between its
  first record write and its end; or another command wrote one file of it
  before its command ever ran (`cst btrfs scrub-limit set` on a machine
  where `cst btrfs install` never ran, or an older CST's scrub-limit
  stopped after its installer). `WARN`, same fix.
- A unit whose program is missing (a unit of one component running a program
  of another that was removed, for example). `WARN`.
- A unit file or drop-in CST installed that systemd has not loaded as it
  is on disk: systemd has loaded the unit and one of its files changed
  since (`NeedDaemonReload` yes), because a command that wrote it stopped
  before its `daemon-reload` or reloaded only another user's manager
  (another user's manager that has the unit loaded keeps the old copy; `cst
  btrfs install` reloads every running user manager after it rewrites
  `/etc/systemd/user/cst-pending-alerts.service`), or because of a hand
  edit. `WARN` per unit,
  naming CST's files of it (systemd does not say which file changed, so a
  hand edit of another drop-in of the unit counts too; the same reload
  fixes it), with `sudo systemctl daemon-reload` (`systemctl --user
  daemon-reload` for a unit of your user manager). Your user manager's
  own folder comes from its `UnitPath`, not from the shell's
  `XDG_CONFIG_HOME`, which the manager does not read. The question is one
  `systemctl show --state=loaded -p Id -p LoadState -p NeedDaemonReload '*'`
  per manager, asked only when the record names a unit file or drop-in of
  it: `--state=loaded` lists every loaded unit, active or inactive (without
  it a glob hides the inactive units with no job queued, and would miss a timer's service
  between its runs), and loads none (a unit's own name would load it). Left
  out: a unit systemd has not loaded (it reads the files as they are when
  it loads it: nothing is stale); a file CST removed (an uninstall that
  stopped before its reload: the record no longer names it); a machine
  without a record; prefix and type-wide drop-ins (`a-.slice.d`,
  `service.d`: CST installs none) and unit aliases (the Id is matched);
  `btrfs-scrub-weekly.service` while its unit file is there, which the
  `btrfs` scrub row reports with what it costs (without the unit file
  this check names it, for CST's drop-in of it); a unit with a drop-in of the game profile in
  `/run/systemd/system/NAME.d/zz-cst-game.conf` (`user@UID.service`
  during a game: the profile writes it without a reload on purpose, and the
  `cpu` rows cover it; a CST file changed in that time is reported after
  the next reload); and, as root (`sudo cst doctor`, or root's own
  login), the units of the user managers: root asks none of them, not even
  its own, which a login of root starts (as the `services` area's user
  units).
- The record's bytes differ from what this folder installs now: the
  installed copy is **older** (or newer) than this checkout, the normal
  state after a `git pull` until the next install. `info`, once per component,
  naming the command that brings it up to date. The programs that timers run
  are the installed copies, not this folder's.
- No record at all (CST installed the files before it kept one): each
  component's files are compared with this checkout directly, as `info`.
  The next install of that component records them.

A record that is there and cannot be read (a folder in its place, a file
where its folder belongs, a read error) is a `WARN` naming its path: every
CST install and removal reads it and stops at it before it changes anything
(versions before 2026-11 changed their files first and failed at the
record's update). Move it aside; there is no fix line, since no one
command fixes it safely. A record you may not read (its folder's mode) is
`info` "not readable as your user", as below.

A file root may read only (the polkit rule's folder is
`drwxr-x--- root:polkitd`) is checked against the record only: `info`
"not readable as your user".

## 10. Adding a check and internal layout

The code is split into four layers under `doctor/`:

- `doctor/domain.py`: pure domain model, rules, parsers and formatting (no
  filesystem I/O or subprocess calls).
- `doctor/ports.py`: port protocols (`DoctorHostPort`, `CheckFn`, `VmToolsPort`, `InstalledFilesPort`).
- `doctor/adapters.py`: `Host` adapter (direct or `flatpak-spawn --host` /
  `/run/host`, as cst_core's `HostExecutionContext` detects, unless
  `CST_DOCTOR_CONTAINER` says; its commands go through cst_core's `SubprocessCommandRunner`
  with `on_host`, and virsh through cst_core's `SubprocessVirshAdapter` over
  the same runner (`Host.virsh`), in the doctor's own words for a command
  that is missing or does not answer; it also opens, lists and stats the
  host's files for the checks, and knows where the CST checkout is) and `VmTools` (the knobs and
  the image folder probe of `vm.adapters.images`), and `InstalledFiles` (the
  install records and the files this checkout would install).
- `doctor/application/`: the checks, one module per check area
  (`rpm_ostree.py`, `services.py`, `alerts.py`, `btrfs.py`, `cpu.py`,
  `swap.py`, `vm.py`, `install.py`), each with its own probes.
  `registry.py` holds `AREAS` (the area modules in their output order),
  `CHECKS` (their checks, in that order), `wired_checks` and `run_checks`.
  `findmnt.py` holds the btrfs area's two `findmnt` probes (the live mounts as /proc/mounts lines).
  `docker_nocow.py` holds the btrfs area's Docker volumes NOCOW checks, which `btrfs.py` registers in
  their place among its own.
  `shared.py` holds what several areas use: the `@check` decorator, the settings-file readers, and `DoctorFacts`: what
  several checks ask (rpm-ostree with every deployment, through cst_core's
  one query `cst_core.domain.ostree`, the libvirt domains, each VM's
  definition), asked once per `Host` and kept here, not on the host port.
  No direct I/O: files and commands go through `DoctorHostPort`
  (`tests/test_architecture.py` checks it).
- `doctor/presenter.py`: `render`, the report as text.
- `doctor/cli.py`: the command line: arguments, the VM checks wired with the
  VM tools, the report.
- `doctor/wiring.py`: the composition root: the environment, the signals, the
  `Host` (with the checkout the doctor runs from), `VmTools` and
  `InstalledFiles` (`installed_files()`).
- `doctor/cst-doctor`: the entry point: only the bootstrap and a `main()` that
  runs `cli.py`.

Each check is a small function in its area's module under
`doctor/application/`, registered with `@check(CHECKS, "area")` in that
module's `CHECKS` list. It gets a `DoctorHostPort` (how to run a query and
where host files are) and yields `Result(status, message, fix)`. Areas are
printed in the order of `AREAS` in `doctor/application/registry.py`, and the
checks of an area in the order its module registers them. A new area gets
its own module and a place in `AREAS`. A host file is named by a
`HostPath` (`/etc/cst/vm.conf`) and read through `host.path(...)`, which
gives the `ViewPath` this process can open (`/run/host/...` in a toolbox);
the host's file methods take a `ViewPath` only, so ty catches a path that
was not mapped or was mapped twice (`view_join` and `host_join` join on each
side). A check that crashes becomes one `ERROR` line; the others still run. A check must never change anything:
only read files and run query commands. Modules can add their own checks
here later.

All `doctor/` modules (including `doctor/tests/test_doctor.py`), like every
Python file, are under ruff's annotation rules ([docs/dev-tools.md](../docs/dev-tools.md),
"ANN applies to every file"): every function has type annotations, so a new check reads
`def check_name(host: DoctorHostPort) -> Iterator[Result]:`, and
`invowk cmd test types` (ty and ruff's ANN rules) fails until it does.

## 11. Tests

```
python3 -I -B -m unittest discover -s doctor/tests -t . -v
```

This runs the doctor tests only. The whole suite, the way CI runs it, is
`python3 -I -B tests/run_unit.py` ([AGENTS.md, "Commands"](../AGENTS.md#commands)).

The tests use fixture outputs of `rpm-ostree status --json` and
`rpm-ostree db list` (`tests/fixtures/`), a fixture `/sys/fs/btrfs` tree
built per test, fixture `systemctl show` answers and game profile records,
a fixture cgroup tree of the user manager and leftover game drop-ins,
fixture lists of snapshots left writable, fixture records of postponed
Docker NOCOW migrations and of migrations no boot will schedule,
and stub `rpm-ostree`, `systemctl`, `findmnt`, `stat`,
`virsh` and `flatpak-spawn` programs that log every call. They check the tricky
names, the fix command, the btrfs levels and layouts, the exit codes, the
toolbox path, the `cst status` section, and that only read-only queries were
made. The doctor runs its commands with the environment it was given (its
`PATH` finds them), so the stubs reach every command; a test checks that no
command a run starts, nor the one `flatpak-spawn --host` would run, resolves
outside the stub folder.
