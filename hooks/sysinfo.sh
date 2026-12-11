#!/usr/bin/env bash
# Example pre_backup command: write a summary of this machine into a folder that a snapshot job then backs up, so a
# restore or an OS upgrade has the facts that are not files (installed packages, disk layout, enabled services).
#
# Usage: sysinfo.sh [FOLDER]      (default: the hook's `dir` (JABS_HOOK_DIR), else <this repository>/data/sysinfo)
#
# Runs as root (or the job's `user`), but uses only commands that need no privileges. Each part is best effort: a missing
# tool or a failing command is noted in that part's file and never fails the backup. Add or remove parts to suit
# the machine.

set -uo pipefail

DIR=${1:-${JABS_HOOK_DIR:-"$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/data/sysinfo"}}
mkdir -p "$DIR" || exit 1

capture() {  # capture FILE COMMAND [ARGS...]: the command's output (and errors) replace FILE
    local file=$1 tmp
    shift
    tmp=$(mktemp "$DIR/.tmp.XXXXXX") || return 0
    if command -v "$1" > /dev/null 2>&1; then
        "$@" > "$tmp" 2>&1 || echo "# $1 exited with status $?" >> "$tmp"
    else
        echo "# $1 is not installed" > "$tmp"
    fi
    mv -f "$tmp" "$DIR/$file"
}

capture os-release.txt cat /etc/os-release
capture uname.txt uname -a
capture packages-manual.txt apt-mark showmanual
capture packages-all.txt dpkg --get-selections
capture lsblk.txt lsblk -f
capture findmnt.txt findmnt --real
capture blkid.txt blkid
capture ip-addr.txt ip -brief addr
capture ip-route.txt ip route
capture services-enabled.txt systemctl list-unit-files --state=enabled --no-pager
capture timers.txt systemctl list-timers --all --no-pager
capture crontab.txt crontab -l
capture snap-list.txt snap list
capture flatpak-list.txt flatpak list --app

echo "Wrote the system summary to $DIR"
