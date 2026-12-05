#!/usr/bin/env python3
"""Install the easyvm agent boot hook into an INSTALLED Android-x86 disk (blissos16).

= WHAT IT WRITES, AND WHERE - ALL MEASURED ON THE REAL DISK ============================

Android-x86's initrd (`/init`) sources `/scripts/*` and `/src/scripts/*` before it hands off to
Android. `/src = /mnt/$SRC`, and the installed GRUB entry sets `SRC=/android-2024-10-11`, so the
second location is `/android-2024-10-11/scripts/` ON THE EXT4 PARTITION - a plain small file, NOT
inside system.img. MEASURED: the disk boots normally with it present.

Two files are written, both into the ext4 data partition's `/android-2024-10-11`:

  scripts/easyvm-boot.sh              the hook: `setsid /data/local/tmp/easyvm-agent -connect ...`
  data/local/tmp/easyvm-agent         the static linux/amd64 agent (no libc -> runs on bionic)

= WHY THESE TWO AND NOT MORE =============================================================

  * Editing `system.img` (the nested ext4) makes the disk REBOOT-LOOP even for a one-comment change -
    MEASURED. So the hook must live in the OUTER ext4, and the initrd's /scripts hook is exactly that.
  * adbd on the installed disk is USB-only; `172.30.0.2:5555` is closed - MEASURED. So adb cannot be
    the launch channel; the agent dials out itself.
  * A process started from the initramfs dies at `switch_root`, but a STATIC binary in /data survives
    (MEASURED). Hence the agent lives in /data, launched with `setsid`.

= HOW IT EDITS THE DISK ==================================================================

It needs the ext4 partition's offset (the Android partition, GPT type 8300). It writes with `debugfs`
in write mode against `<disk>?offset=<partition_offset>`, which edits the filesystem without mounting
(it does not need CAP_SYS_ADMIN, which a CI job container does not have). The files are SMALL (a 4 KB
script, a 4 MB binary), so the free-block counters stay consistent - the 4.4 GB system.img is what
corrupted them, and is deliberately not touched.

usage: android-disk-config.py DISK --agent AGENT [--root-path /android-2024-10-11] [--dry-run]
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile

# THE HOOK. Runs from the initrd's `/src/scripts` glob (SRC=/android-2024-10-11, so it lives at
# <root>/scripts/). It ONLY arms the switch: it sets SWITCH to easyvm-switch.sh, which android-x86's
# init runs as its very last act (`exec ${SWITCH:-switch_root} /android /init`).
#
# WHY NOT START THE AGENT HERE (MEASURED): the initrd ends with `switch_root /android /init`, which
# DELETES this initramfs. A process started here keeps the now-deleted root: it can make syscalls (its
# pages are in memory) but CANNOT exec a shell - the agent's per-exec defaultShell() stats /bin/sh and
# /system/bin/sh, and BOTH are gone with the initramfs. MEASURED failure: `fork/exec /bin/sh: no such
# file or directory` even though /healthz (no shell) answered. So the agent must run inside /android,
# which is the vfsmount switch_root moves to `/`. easyvm-switch.sh does exactly that.
HOOK = r"""#!/system/bin/sh
# easyvm android boot hook - arm a switch wrapper that starts the agent inside /android.
# Written by android-disk-config.py; sourced by the android-x86 initrd's /src/scripts loop.
R="/mnt/${SRC:-android-2024-10-11}"
mount -o remount,rw /mnt 2>/dev/null || true
L="$R/easyvm-hook.log"
echo "easyvm android hook sourced at $(date) (host=__AGENT_HOST__ src=${SRC:-unset})" >> "$L" 2>/dev/null || true
if [ -x "$R/easyvm-switch.sh" ]; then
    # android-x86 init ends with: exec ${SWITCH:-switch_root} /android /init
    SWITCH="$R/easyvm-switch.sh"
    export SWITCH
    echo "easyvm android hook: SWITCH=$SWITCH" >> "$L" 2>/dev/null || true
else
    echo "easyvm android hook: $R/easyvm-switch.sh MISSING; boot unchanged" >> "$L" 2>/dev/null || true
fi
"""

# THE SWITCH. android-x86's init execs this as `easyvm-switch.sh /android /init` (its last line). It
# starts the agent INSIDE the new root (chroot into $1), then performs the normal switch so Android boots
# exactly as before. The agent binary is copied to $1/data first: /android is the read-only system.img,
# but mount_data has bound our writable partition's data dir at /android/data by now.
SWITCH_SH = r"""#!/bin/busybox sh
# easyvm switch: start the agent inside the FUTURE root, then do the real switch_root.
# argv: $1 = new root (/android), $2 = init (/init). Written by android-disk-config.py.
#
# THIS FILE MUST NOT LIVE IN <root>/scripts/: the initrd SOURCES every /src/scripts/* file at boot, so a
# wrapper there would run at load time with EMPTY $1/$2 and `exec switch_root "" ""` would kill the boot
# (MEASURED: the agent never connected after such a run). It lives at <root>/easyvm-switch.sh, which is
# never sourced, and the guard below refuses to act unless android-x86's init exec'd it with two args.
if [ $# -lt 2 ] || [ -z "$1" ] || [ -z "$2" ]; then
    echo "easyvm-switch: refusing to run without (newroot, init) - sourced, not executed" >&2
    return 0 2>/dev/null || exit 0
fi
NEWROOT="$1"
INIT="$2"
SRC="${SRC:-android-2024-10-11}"
LOG="/mnt/$SRC/easyvm-hook.log"
say() { echo "easyvm-switch: $*" >> "$LOG" 2>/dev/null || true; }
say "entered (newroot=$NEWROOT init=$INIT)"
# THE AGENT MUST LIVE IN $NEWROOT TO SURVIVE switch_root AND TO EXEC /system/bin/sh. /android is a
# read-only system.img, but $NEWROOT/data is our writable partition (bound by mount_data).
if [ -x "$NEWROOT/system/bin/sh" ]; then
    if cp "/mnt/$SRC/easyvm-agent" "$NEWROOT/data/easyvm-agent" 2>/dev/null; then
        chmod 0755 "$NEWROOT/data/easyvm-agent" 2>/dev/null
        # chroot so the agent's root IS the new root: after switch_root moves this vfsmount to `/`, the
        # agent's /system/bin/sh resolves and its defaultShell() picks it (not the deleted /bin/sh).
        ( chroot "$NEWROOT" /data/easyvm-agent -connect __AGENT_HOST__ \
              >"$NEWROOT/data/easyvm-agent.log" 2>&1 & ) 
        say "started agent chrooted into $NEWROOT (binary at /data/easyvm-agent)"
    else
        say "could not copy the agent into $NEWROOT/data"
    fi
else
    say "no $NEWROOT/system/bin/sh; starting un-chrooted (exec may fail)"
    ( "/mnt/$SRC/easyvm-agent" -connect __AGENT_HOST__ >"/mnt/$SRC/easyvm-agent.log" 2>&1 & )
fi
# DO THE REAL SWITCH, exactly as android-x86's init would have.
say "exec switch_root $NEWROOT $INIT"
exec switch_root "$NEWROOT" "$INIT"
"""


def die(msg: str) -> None:
    raise SystemExit("android-disk-config: " + msg)


def partition_offset(disk: str) -> tuple[int, int]:
    """Return (byte offset, byte size) of the Android (Linux) partition, from the GPT.

    Parsed directly (no sgdisk/parted dependency): the GPT header is at LBA 1; its partition-entry
    array follows, and each entry is 128 bytes with the first LBA at offset 32 and the last at 40
    (both 64-bit little-endian). The Android partition is the one whose type GUID is the Linux
    filesystem GUID (...3B... no: the Linux data GUID is 0FC63DAF-...); we take the LARGEST non-ESP
    partition, which on this disk is unambiguously the Android system partition.
    """
    with open(disk, "rb") as f:
        f.seek(512)
        hdr = f.read(512)
        if hdr[0:8] != b"EFI PART":
            die("no GPT header at LBA 1 (is this a GPT disk?)")
        entries_lba = struct.unpack_from("<Q", hdr, 72)[0]
        num_entries = struct.unpack_from("<I", hdr, 80)[0]
        entry_size = struct.unpack_from("<I", hdr, 84)[0]
        f.seek(entries_lba * 512)
        best = None
        for i in range(num_entries):
            e = f.read(entry_size)
            if len(e) < 128:
                break
            type_guid = e[0:16]
            if type_guid == b"\x00" * 16:
                continue
            first_lba = struct.unpack_from("<Q", e, 32)[0]
            last_lba = struct.unpack_from("<Q", e, 40)[0]
            size = (last_lba - first_lba + 1) * 512
            if best is None or size > best[0]:
                best = (size, first_lba)
        if best is None:
            die("no partitions found in the GPT")
        return best[1] * 512, best[0]


def extract_partition(work_path: str, off: int, size: int) -> str:
    """Copy the partition out to its OWN file, so tools see it at offset 0.

    WHY NOT `?offset=`: `debugfs` accepts `<disk>?offset=N`, but `e2fsck`'s JOURNAL RECOVERY re-opens
    the filesystem BY LABEL and loses the offset - MEASURED: on a dirty fs it dies with `Bad magic
    number in super-block while trying to re-open <label>`. Since replaying that journal is the WHOLE
    POINT, the partition is extracted to a standalone sparse file (offset 0), fsck'd and edited there,
    then written back. `conv=sparse` keeps the extract/writeback fast and hole-preserving.
    """
    part = work_path + ".part"
    bs = 1048576 if off % 1048576 == 0 else 4096
    if off % bs != 0:
        die("partition offset %d is not %d-aligned" % (off, bs))
    subprocess.run(["dd", "if=%s" % work_path, "of=%s" % part,
                    "bs=%d" % bs, "skip=%d" % (off // bs),
                    "count=%d" % ((size + bs - 1) // bs),
                    "conv=sparse", "status=none"], check=True)
    return part


def writeback_partition(work_path: str, part: str, off: int) -> None:
    """Copy the edited partition file back into the disk at `off`, sparse, then remove it."""
    bs = 1048576 if off % 1048576 == 0 else 4096
    subprocess.run(["dd", "if=%s" % part, "of=%s" % work_path,
                    "bs=%d" % bs, "seek=%d" % (off // bs),
                    "conv=notrunc,sparse", "status=none"], check=True)
    os.unlink(part)



def fsck(target: str, label: str) -> str:
    """REPLAY THE JOURNAL (e2fsck -fy) on the unmounted partition, then print the summary.

    THIS IS WHY THE HOOK USED TO VANISH (MEASURED). The installer ends with `stop kill`, and every
    boot in the pipeline is hard-killed, so the ext4 partition is almost always DIRTY with a pending
    journal. `debugfs` writes straight to the filesystem, BEHIND that journal. On the next boot the
    guest kernel REPLAYS the stale journal, which overwrites the very blocks/inodes debugfs placed -
    so the injected hook is gone (MEASURED: the probe read back the SAME inode numbers we wrote, but
    with an older size/owner/type, i.e. a journal/data mismatch). Running `e2fsck -fy` first commits
    the pending journal and marks the fs clean, so (a) our writes land on settled metadata and (b) the
    boot sees a clean fs and does NOT replay over them. `e2fsck` accepts the same `?offset=` form.
    """
    r = subprocess.run(["e2fsck", "-fy", target], capture_output=True, text=True)
    out = (r.stdout or "") + (r.stderr or "")
    # e2fsck exit codes: 0 clean, 1 corrected, 2 corrected+reboot; >2 is a real error.
    if r.returncode not in (0, 1, 2):
        die("e2fsck failed (%s) on the %s partition:\n%s" % (r.returncode, label, out[-2000:]))
    return out


def debugfs(disk_with_offset: str, *cmds: str) -> str:
    """Run debugfs in write mode, one -R per command, and return its combined output."""
    out = []
    for c in cmds:
        r = subprocess.run(["debugfs", "-w", "-R", c, disk_with_offset],
                           capture_output=True, text=True)
        out.append(r.stdout + r.stderr)
        if "File not found" in (r.stderr or "") and c.startswith("rm"):
            continue  # deleting a file that does not exist is fine
    return "".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="android-disk-config.py")
    ap.add_argument("disk", help="the installed Android disk (raw or qcow2 -> converted to raw)")
    ap.add_argument("--agent", default="", help="the static linux/amd64 easyvm-agent binary (install)")
    ap.add_argument("--agent-host", default="172.30.0.1:47590",
                    help="the bridge:port the agent dials (default the daemon's reverse listener)")
    ap.add_argument("--root-path", default="/android-2024-10-11",
                    help="the installed Android dir on the ext4 partition (kdir= in GRUB)")
    ap.add_argument("--dry-run", action="store_true")
    # --probe: DO NOT EDIT. Print what is on the partition now (system.img size/mtime/ctime, whether
    # scripts/ and the agent survived) so a two-boot test can compare before/after. This is the
    # diagnosis for "does the disk re-provision on every boot".
    ap.add_argument("--probe", action="store_true",
                    help="print system.img stat + scripts/agent presence, change nothing")
    # --logs: cat the hook's and the agent's own logs (from the partition) into stdout. Used by the
    # stage on every probe so the check-run shows whether the initrd hook ran and what the agent said.
    ap.add_argument("--logs", action="store_true",
                    help="cat easyvm-hook.log + easyvm-agent.log, change nothing")
    a = ap.parse_args(argv)

    if not a.probe and not a.logs and not os.path.isfile(a.agent):
        die("no agent at %s" % a.agent)
    disk = a.disk
    tmp_raw = None
    # debugfs needs a plain file, so a qcow2 is converted to a sparse raw first. THE RAW IS A SIBLING
    # OF THE DISK, not /tmp: a CI job's /tmp can be small, and the raw is 128 GiB sparse.
    work_path = disk
    if disk.endswith(".qcow2"):
        tmp_raw = disk[:-len(".qcow2")] + ".edit.raw"
        # `-S 4096` KEEPS THE RAW SPARSE. Without it `convert` writes every zero byte and a 128 GiB
        # virtual disk becomes a 128 GiB file - which would fill a CI runner. The disk is mostly holes.
        subprocess.run(["qemu-img", "convert", "-S", "4096", "-O", "raw", disk, tmp_raw], check=True)
        work_path = tmp_raw
    else:
        work_path = disk

    off, psize = partition_offset(work_path)
    # EXTRACT TO A STANDALONE FILE (offset 0). e2fsck's journal replay re-opens by label and loses a
    # `?offset=`, so it can only fsck a real partition device/file - see extract_partition(). We edit
    # that file, then write it back below. `target` is just its path.
    part = extract_partition(work_path, off, psize)
    target = part
    # From here on: `part` is the partition, and MUST be written back (even on --probe, because the
    # extraction is a copy; but --probe only READS after fsck, so a writeback is optional there).

    rp = a.root_path.rstrip("/")
    hook_path = rp + "/scripts/easyvm-boot.sh"
    agent_path = rp + "/easyvm-agent"

    if a.probe:
        # REPORT, DON'T EDIT (beyond settling the journal). system.img's size+mtime and whether
        # scripts/ + the agent survived tell a two-boot test whether the disk re-provisions. The fsck
        # FIRST is essential: without it this reads a dirty fs whose journal has not been replayed, so
        # the inodes/sizes it prints are not what the guest will see on the next (replaying) mount.
        print("PROBE target=%s" % target)
        print("PROBE fsck: %s" % fsck(target, "probe").strip().replace("\n", " | ")[-400:])
        for p in ("%s/system.img" % rp, "%s/scripts/easyvm-boot.sh" % rp, "%s/easyvm-agent" % rp,
                  rp + "/scripts"):
            out = subprocess.run(["debugfs", "-R", "stat %s" % p, target],
                                 capture_output=True, text=True)
            txt = out.stdout or out.stderr or ""
            if "Inode:" in txt and "not found" not in txt.lower():
                # keep the size/mtime/ctime lines
                keep = [ln.strip() for ln in txt.splitlines()
                        if any(k in ln for k in ("Inode:", "Size:", "mtime", "ctime", "crtime"))]
                print("PROBE %s: present | %s" % (p, " ; ".join(keep)))
            else:
                print("PROBE %s: ABSENT" % p)
        os.unlink(part)
        if tmp_raw:
            os.unlink(tmp_raw)
        return 0

    if a.logs:
        # SETTLE THE JOURNAL FIRST (a dirty fs hides the logs behind un-replayed metadata), then cat.
        print("LOGS fsck: %s" % fsck(target, "logs").strip().replace("\n", " | ")[-300:])
        for logp in ("%s/easyvm-hook.log" % rp, "%s/easyvm-agent.log" % rp,
                     "%s/data/easyvm-agent.log" % rp):
            out = subprocess.run(["debugfs", "-R", "cat %s" % logp, target],
                                 capture_output=True, text=True)
            body = (out.stdout or "").strip()
            print("LOGS %s:\n%s" % (logp, body[-1500:] if body else "(empty/absent)"))
        os.unlink(part)
        if tmp_raw:
            os.unlink(tmp_raw)
        return 0

    print("partition offset: %d bytes; editing %s" % (off, target))
    # SETTLE THE JOURNAL BEFORE TOUCHING ANYTHING. See fsck(): a dirty fs (installer/boot hard-kill)
    # would replay over our debugfs writes on the next mount and erase the hook. This also makes the
    # read-back verification below trustworthy.
    print("fsck: %s" % fsck(target, "inject").strip().replace("\n", " | ")[-400:])
    hook = HOOK.replace("__AGENT_HOST__", a.agent_host)

    hook_tmp = tempfile.mktemp()
    with open(hook_tmp, "w") as f:
        f.write(hook)

    if a.dry_run:
        print("would write (dry run):\n  %s\n  %s" % (hook_path, agent_path))
        print("hook:\n" + hook)
        os.unlink(part)
        if tmp_raw:
            os.unlink(tmp_raw)
        return 0

    # 1) the directories, EACH COMPONENT IN ORDER (debugfs mkdir needs the parent to exist). mkdir
    #    on an existing dir prints "already exists", which is fine.
    rp_parts = [p for p in rp.split("/") if p]
    cur = ""
    for comp in rp_parts:
        cur += "/" + comp
        debugfs(target, "mkdir %s" % cur)
    for sub in ("/scripts",):
        debugfs(target, "mkdir %s%s" % (rp, sub))
    # 2) the hook: rm (ignore missing) then write, then chmod
    debugfs(target, "rm %s" % hook_path)
    debugfs(target, "write %s %s" % (hook_tmp, hook_path))
    debugfs(target, "sif %s mode 0100755" % hook_path)
    # 2b) the SWITCH wrapper the hook points android-x86's init at. It starts the agent INSIDE /android
    #     (so it can exec /system/bin/sh) and then does the normal switch_root. AT THE TOP LEVEL, NOT IN
    #     scripts/: the initrd SOURCES scripts/* - a wrapper there would run at load time with no args.
    switch_path = rp + "/easyvm-switch.sh"
    switch_tmp = tempfile.mktemp()
    with open(switch_tmp, "w") as f:
        f.write(SWITCH_SH.replace("__AGENT_HOST__", a.agent_host))
    debugfs(target, "rm %s" % switch_path)
    debugfs(target, "write %s %s" % (switch_tmp, switch_path))
    debugfs(target, "sif %s mode 0100755" % switch_path)
    # 3) the agent binary (small enough to keep counters sane; ~4 MB)
    debugfs(target, "rm %s" % agent_path)
    debugfs(target, "write %s %s" % (a.agent, agent_path))
    debugfs(target, "sif %s mode 0100755" % agent_path)

    # SETTLE AGAIN, SO THE INJECTED STATE IS COMMITTED CLEAN. debugfs edits metadata/data directly; an
    # e2fsck -fy now writes the superblock's clean state and a coherent summary, so the guest's first
    # mount does NOT replay a journal over our files (the mechanism that erased the hook - MEASURED).
    print("fsck after inject: %s"
          % fsck(target, "after-inject").strip().replace("\n", " | ")[-400:])

    # VERIFY BY READING BACK - a failed `write` (e.g. a missing directory) prints to stderr but debugfs
    # still exits 0, so a listing that NAMES every file is the only proof they are there. The switch is
    # at the TOP LEVEL (never sourced), the hook+agent under scripts/ and the root.
    listing = debugfs(target, "ls -l %s/scripts" % rp, "ls -l %s" % rp)
    print(listing)
    if ("easyvm-boot.sh" not in listing or "easyvm-agent" not in listing
            or "easyvm-switch.sh" not in listing):
        die("the files did not land (write failed):\n" + listing)
    print("INSTALLED-OK")

    # WRITE THE EDITED PARTITION BACK INTO THE DISK at its offset, dropping the standalone copy.
    writeback_partition(work_path, part, off)

    if tmp_raw:
        # qcow2 in, qcow2 out: convert the edited raw back over the original.
        subprocess.run(["qemu-img", "convert", "-O", "qcow2", tmp_raw, disk], check=True)
        os.unlink(tmp_raw)
        print("rewrote %s" % disk)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
