#!/usr/bin/env python3
"""blissos16 (android 13) - configure the VM and prove it, OVER THE easyvm-agent reverse channel.

= WHAT THIS REPLACES ====================================================================

`blissos16/steps/vm-configure.walk` drove every step over **adb** (`adb_connect`, `adb_privileged`,
`adb "<cmd>"`). This does the SAME steps over the **easyvm-agent** reverse channel the 12 Linux legs use
(`vm.agent("/exec", {"sh": ...})`), so there is ONE control path across every guest.

= WHY adb CANNOT BE THE CHANNEL (MEASURED) =============================================

The installed disk's adbd is USB-ONLY: `172.30.0.2:5555` stays closed for minutes after boot. The old
walk's `adb_connect` premise was wrong, and the stage never had a green run. Nothing here uses adb.

= HOW THE AGENT GETS STARTED (MEASURED END TO END) =====================================

Android-x86's INITRD (`/init`) runs, before it hands off to Android:

    for s in `ls /scripts/* /src/scripts/*`; do test -e "$s" && source $s; done

`/src = /mnt/$SRC` and the installed GRUB entry sets `SRC=/android-2024-10-11`, so `/src/scripts` is
`/android-2024-10-11/scripts/` ON THE EXT4 PARTITION - a plain small file, NOT inside system.img (an
edit to system.img, even one comment, reboot-loops the disk - MEASURED). This stage writes, before it
boots:

    <root>/scripts/easyvm-boot.sh          `setsid <root>/data/local/tmp/easyvm-agent -connect ...`
    <root>/data/local/tmp/easyvm-agent      the static linux/amd64 agent (no libc -> runs on bionic)

The hook runs in the initrd, starts the STATIC agent from /data with `setsid`; that process SURVIVES
`switch_root` (a static binary in /data does; a process needing initramfs binaries does not - MEASURED),
comes up on the network when Android's DHCP runs, and dials the daemon's reverse listener with backoff.
The disk edits are two SMALL files (a 4 KB script, a 4 MB binary) - safe, unlike the 4.4 GB system.img.
The writing is `tools/android-disk-config.py`, run here against the pulled disk before boot.

= THE STEPS, THE SAME AS THE WALK =====================================================

  * make Taskbar the HOME app (appops + set-home-activity), prove it resolves;
  * screens never off, hostname, timezone, locale - setprop/settings, each read back;
  * prove Taskbar is the focused/resumed window (dumpsys ... | grep com.farmerbb.taskbar).

Each `adb "X"` in the old walk is now `agent("/exec", {"sh": "X"})`; the commands are unchanged.
"""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys

from easyvm.progress import say
from easyvm.asyncvm import budget

# THE SAME qemu ARGV THE WALK USED, MINUS the qga virtserialport (there is no qemu-guest-agent any
# more - the channel is the agent dialing out). virtio-vga stays: Android needs a DRM node. The disk's
# format is substituted per what was pulled (the install disk is published as a qcow2).
BOOT_ARGS = [
    "-machine", "q35,accel=kvm,vmport=off",
    "-cpu", "Skylake-Client-v4",
    "-smp", "4",
    "-serial", "file:console.log",
    "-drive", "if=pflash,format=raw,readonly=on,file=/usr/share/OVMF/OVMF_CODE_4M.fd",
    "-drive", "if=pflash,format=raw,file=OVMF_VARS.fd",
    "-m", "4096",
    "-device", "virtio-vga,xres=1920,yres=1080",
    "-device", "qemu-xhci,id=xhci",
    "-device", "usb-tablet,bus=xhci.0",
    "-device", "usb-kbd,bus=xhci.0",
    "-drive", "file={disk},if=none,format={fmt},discard=unmap,id=target",
    "-device", "virtio-blk-pci,drive=target,bootindex=0",
    "-audiodev", "none,id=snd0",
    "-device", "ich9-intel-hda",
    "-device", "hda-duplex,audiodev=snd0",
    "-netdev", "tap,id=net0,ifname=qemutap0,script=no,downscript=no",
    "-device", "virtio-net-pci,netdev=net0,mac=52:54:00:56:4d:01,romfile=,host_mtu=1450",
]

BOOT_BUDGET = 6 * 60
AGENT_BUDGET = 5 * 60
PROVE_BUDGET = 4 * 60
STOP_BUDGET = 2 * 60

# THE AGENT THE GUEST RUNS, and the bridge it dials. A static linux/amd64 Go binary (no libc) runs on
# Android-x86's bionic exactly as on Alpine/musl. v0.0.9 is the first with the runtime shell/PATH
# detection Android needs (`/system/bin/sh`, and a PATH when started by a bare `setsid ... &`).
AGENT_URL = os.environ.get(
    "agent_url",
    "https://github.com/easydev-org/easyvm-agent/releases/download/v0.0.9/easyvm-agent-linux-amd64")
AGENT_HOST = "172.30.0.1:47590"

# THE REPO ROOT, so the TOOL and nothing else writes the disk. `parents[2]` from
# `<repo>/blissos16/steps/vm-configure.py`.
REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]


async def _agent(vm, line: str, timeout: float = 60.0):
    return await vm.agent("/exec", body={"sh": line}, timeout=timeout)


def _probe(disk: pathlib.Path, label: str) -> None:
    """Print system.img stat + hook/agent presence (the tool's --probe), for the two-boot diagnosis.

    THIS IS THE MEASUREMENT: if system.img's mtime/size changes across boot #2 and scripts/ + the agent
    are gone, the disk re-provisions on EVERY boot; if boot #2 keeps them, the wipe was FIRST-boot-only
    (Android's initial /data setup) and injecting after a provisioning boot is the fix.
    """
    tool = REPO_ROOT / "tools/android-disk-config.py"
    r = subprocess.run([sys.executable, str(tool), str(disk), "--probe"],
                       capture_output=True, text=True)
    out = (r.stdout or "") + (r.stderr or "")
    say("=== PROBE %s (%s) ===\n%s" % (label, disk.name, out[-1600:]))


def _install_hook(disk: pathlib.Path, agent: pathlib.Path) -> None:
    """Write the boot hook + the static agent into the disk's ext4 partition, in place.

    This is a SYNCHRONOUS step (debugfs + qemu-img, no await), so it runs to completion before the
    boot. `tools/android-disk-config.py` owns the exact bytes and paths; see its docstring and the
    design doc for why system.img is never touched.
    """
    tool = REPO_ROOT / "tools/android-disk-config.py"
    r = subprocess.run([sys.executable, str(tool), str(disk), "--agent", str(agent),
                        "--agent-host", AGENT_HOST], capture_output=True, text=True)
    out = (r.stdout or "") + (r.stderr or "")
    if r.returncode != 0 or "INSTALLED-OK" not in out:
        raise SystemExit("android-disk-config failed (%d):\n%s" % (r.returncode, out[-2000:]))
    say("boot hook installed into the disk")


def _download_agent(work: pathlib.Path) -> pathlib.Path:
    """Fetch the static agent ONCE into the work dir (this container has network)."""
    import urllib.request
    dst = work / "easyvm-agent"
    if dst.exists() and dst.stat().st_size > 1_000_000:
        return dst
    try:
        with urllib.request.urlopen(AGENT_URL, timeout=120) as r:
            body = r.read()
    except Exception as e:  # noqa: BLE001 - the URL is a fact the caller pins; name it on failure
        raise SystemExit("could not download the agent from %s: %s" % (AGENT_URL, e))
    if len(body) < 1_000_000:
        raise SystemExit("the agent from %s is only %d bytes - not a binary" % (AGENT_URL, len(body)))
    dst.write_bytes(body)
    dst.chmod(0o755)
    say("downloaded the agent (%d bytes)" % len(body))
    return dst


async def _wait_agent(vm, step) -> None:
    while True:
        try:
            r = await vm.agent("/healthz", timeout=20)
            # `/healthz` answers 200 with {"ok":true}; read the body, not r.ok (which means exit 0).
            if '"ok":true' in (r.output or ""):
                step.note("the guest agent answers: %r" % (r.output or "").strip())
                return
        except Exception as e:  # noqa: BLE001
            step.note("agent not answering yet (%s)" % str(e)[:120])
        await step.sleep(10)


def _diagnose(disk: pathlib.Path) -> None:
    """Dump what the boot did to the disk, with debugfs, into the live log.

    THE AGENT NOT CONNECTING IS THE ONLY FAILURE THIS STAGE HAS HAD, and the disk itself says why:
    whether the initrd hook's log was written, whether Android kept the files, and what the agent's
    own log shows. Printing it here means the answer is in the check-run text, not a lost artifact.
    """
    tool_off = None
    try:
        import struct
        raw = disk
        conv = None
        if disk.suffix == ".qcow2":
            conv = disk.with_suffix(".diag.raw")
            subprocess.run(["qemu-img", "convert", "-S", "4096", "-O", "raw", str(disk), str(conv)],
                           check=True)
            raw = conv
        with open(raw, "rb") as f:
            f.seek(512)
            hdr = f.read(512)
            if hdr[0:8] != b"EFI PART":
                say("diagnose: not a GPT disk")
                return
            elba = struct.unpack_from("<Q", hdr, 72)[0]
            num = struct.unpack_from("<I", hdr, 80)[0]
            esz = struct.unpack_from("<I", hdr, 84)[0]
            f.seek(elba * 512)
            best = None
            for _ in range(num):
                e = f.read(esz)
                if len(e) < 128 or e[0:16] == b"\x00" * 16:
                    continue
                first = struct.unpack_from("<Q", e, 32)[0]
                last = struct.unpack_from("<Q", e, 40)[0]
                sz = (last - first + 1) * 512
                if best is None or sz > best[0]:
                    best = (sz, first)
            tool_off = best[1] * 512
        target = "%s?offset=%d" % (raw, tool_off)
        for path in ("/android-2024-10-11/scripts",
                     "/android-2024-10-11"):
            out = subprocess.run(["debugfs", "-R", "ls -l %s" % path, target],
                                 capture_output=True, text=True)
            say("diagnose %s:\n%s" % (path, (out.stdout or out.stderr)[:800]))
        for logp in ("/android-2024-10-11/easyvm-hook.log",
                     "/android-2024-10-11/easyvm-agent.log"):
            out = subprocess.run(["debugfs", "-R", "cat %s" % logp, target],
                                 capture_output=True, text=True)
            body = (out.stdout or "")[:1200]
            if body.strip():
                say("diagnose %s:\n%s" % (logp, body))
        if conv:
            os.unlink(conv)
    except Exception as e:  # noqa: BLE001 - a diagnostic must never mask the real error
        say("diagnose failed: %s" % e)


async def _run(vm, work: pathlib.Path) -> None:
    disk = work / "disk.qcow2"
    if not disk.exists():
        disk = work / "disk.raw"
    if not disk.exists():
        raise SystemExit("no disk at %s (disk.qcow2 or disk.raw)" % work)
    fmt = "qcow2" if disk.suffix == ".qcow2" else "raw"
    out = work / os.environ.get("out", "android-blissos-vm.qcow2")
    hostname = os.environ.get("hostname", "easyvm-bliss")
    timezone = os.environ.get("timezone", "America/Los_Angeles")

    # = A TWO-BOOT PROVISIONING EXPERIMENT (MEASURED, not assumed) ======================
    # The install disk was observed to rewrite system.img and drop an injected /scripts on boot. The
    # question: is that FIRST-boot-only (Android's initial /data setup) or EVERY boot? So:
    #   1. probe the disk as pulled              (before any boot)
    #   2. boot #1 - a plain provisioning boot, NO hook injected; let it settle; stop
    #   3. probe                                (did system.img change? did /data appear?)
    #   4. inject the hook + agent
    #   5. probe                                (the files are on the disk)
    #   6. boot #2 - the hook should start the agent and dial the daemon
    #   7. probe after boot #2 (only on failure)  (did the hook/agent survive THIS boot?)
    # If boot #2 keeps the files and the agent connects, injecting AFTER a provisioning boot is the fix.
    # If boot #2 again wipes them, the disk re-provisions on every boot and the hook must live somewhere
    # Android does not touch.
    agent = _download_agent(work)

    _probe(disk, "0-pulled")

    async with budget(BOOT_BUDGET, "boot #1: a plain provisioning boot (no hook yet)") as step:
        await vm.launch(disk=str(disk),
                        args=[a.format(disk=str(disk), fmt=fmt) for a in BOOT_ARGS],
                        overlay=False, timeout_sec=900)
        step.note("qemu answered; letting Android finish its first-boot /data setup")
        # Give Android time to create/populate /data and finish its initial setup. There is no agent on
        # this boot, so a fixed settle is the only signal; 120 s is generous for a local kvm boot.
        await step.sleep(120)
    try:
        await vm.stop()
    except Exception:  # noqa: BLE001
        pass
    _probe(disk, "1-after-boot")

    # NOW inject, on the (hopefully provisioned) disk.
    _install_hook(disk, agent)
    _probe(disk, "2-injected")

    async with budget(BOOT_BUDGET, "boot #2: the provisioned disk, with the hook") as step:
        await vm.launch(disk=str(disk),
                        args=[a.format(disk=str(disk), fmt=fmt) for a in BOOT_ARGS],
                        overlay=False, timeout_sec=900)
        step.note("qemu answered")

    try:
        async with budget(AGENT_BUDGET, "wait for the agent to dial the daemon") as step:
            await _wait_agent(vm, step)
    except Exception:
        # THE AGENT DID NOT CONNECT: stop, then read the disk and say what boot #2 actually did.
        try:
            await vm.stop()
        except Exception:  # noqa: BLE001
            pass
        _probe(disk, "3-after-boot2")
        _diagnose(disk)
        raise

    async with budget(PROVE_BUDGET, "configure and prove over the agent") as step:
        async def sh(cmd: str, expect: str | None = None, timeout: float = 60.0) -> str:
            r = await _agent(vm, cmd, timeout=timeout)
            got = (r.output or "").strip()
            step.note("%s -> %r" % (cmd[:60], got[:120]))
            if expect is not None and expect not in got:
                raise SystemExit("%r is wrong: expected %r in %r" % (cmd[:60], expect, got[:200]))
            return got

        # Taskbar the home app + its permission, and PROVE the resolution.
        await sh("appops set com.farmerbb.taskbar SYSTEM_ALERT_WINDOW allow")
        await sh("appops get com.farmerbb.taskbar SYSTEM_ALERT_WINDOW")
        await sh("cmd package set-home-activity com.farmerbb.taskbar.support/.BlissHomeActivity")
        await sh("cmd package resolve-activity --brief -a android.intent.action.MAIN "
                 "-c android.intent.category.HOME | tail -1", "taskbar")
        await sh("am start -n com.farmerbb.taskbar.support/.BlissHomeActivity", timeout=120)
        # Never turn the screen off; name the machine; zone; locale - each read back.
        await sh("settings put system screen_off_timeout 2147483647")
        await sh("settings get system screen_off_timeout", "2147483647")
        await sh("setprop net.hostname %s" % hostname)
        await sh("getprop net.hostname", hostname)
        await sh("setprop persist.sys.timezone %s" % timezone)
        await sh("getprop persist.sys.timezone", timezone)
        await sh("setprop persist.sys.locale en-US")
        await sh("getprop persist.sys.locale", "en-US")
        # Let the launcher come to the front, then prove Taskbar is the focused/resumed window.
        await step.sleep(20)
        await sh("dumpsys window | grep mCurrentFocus | grep com.farmerbb.taskbar", "taskbar")
        await sh("dumpsys activity activities | grep ResumedActivity | grep com.farmerbb.taskbar",
                 "taskbar")

    async with budget(STOP_BUDGET, "stop the machine") as step:
        await vm.stop()

    say("compressing %s -> %s" % (disk, out))
    await vm.compress(str(disk), str(out), fmt=fmt)


async def run(vm, work: pathlib.Path) -> None:
    """The async runner's entry: `easyvm-run-async` requires `async def run(vm, work)`."""
    await _run(vm, work)


if __name__ == "__main__":
    raise SystemExit("this is a stage: run it with the easyvm runner")
