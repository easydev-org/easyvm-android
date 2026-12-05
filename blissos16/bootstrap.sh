#!/system/bin/sh
# easyvm android boot hook - start the easyvm-agent on an Android-x86 guest (blissos16).
#
# MEASURED on the real installed disk: Android-x86's INITRD sources /scripts/* and /src/scripts/*
# before switch_root, and /src/scripts = /android-2024-10-11/scripts/ on the ext4 partition. A static
# agent in /data started here with setsid SURVIVES switch_root (the initramfs does not). adbd on this
# image is USB-only (5555 closed), so the agent dials OUT to the daemon; there is no inbound channel.
set -u
D=/mnt/android-2024-10-11/data/local/tmp
AGENT="$D/easyvm-agent"
LOG="$D/easyvm-agent.log"
AGENT_HOST="__AGENT_HOST__"
mkdir -p "$D" 2>/dev/null || true
echo "easyvm android hook ran at $(date) (host=$AGENT_HOST)" >>"$D/easyvm-hook.log" 2>/dev/null || true
if [ -x "$AGENT" ]; then
    pkill -f "easyvm-agent -connect" >/dev/null 2>&1 || true
    setsid "$AGENT" -connect "$AGENT_HOST" </dev/null >>"$LOG" 2>&1 &
    echo "easyvm android hook spawned the agent (pid $!)" >>"$D/easyvm-hook.log" 2>/dev/null || true
else
    echo "easyvm android hook: $AGENT missing/not executable" >>"$D/easyvm-hook.log" 2>/dev/null || true
fi
