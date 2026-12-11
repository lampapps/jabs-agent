#!/usr/bin/env bash
# Installs the systemd timer that runs the JABS agent's tick every minute and the command NAME in /usr/local/bin
# (a wrapper that runs `python -m app ARGS` as root, through sudo when you are not).
# Run after ./setup.sh, from any directory:
#   sudo deploy/install.sh [--no-start] [--bin-dir DIR] [--no-wrapper | --wrapper-only]
#   sudo deploy/install.sh --uninstall [--bin-dir DIR]
# Preview without touching the system:   deploy/install.sh --render-only DIR
#
# The tick (NAME-tick.service) only sends the heartbeat, finds due jobs and starts each in its own transient unit
# (NAME-job-<id>, created by systemd-run with ProtectSystem=strict and the folders that job writes); it never waits
# for a backup. The tick itself runs with ProtectSystem=full rather than strict: it has to start those units and
# create a job's missing folders, whose locations (a local repository, a mount point, a hook's folder) cannot be
# known when this script runs, so listing them here would go stale at every config change. Read-only /usr, /boot and
# /etc, a private /tmp and NoNewPrivileges still apply. /home stays writable for the same reason.
#
# --uninstall removes the timer, the units and the command. The directory, config, .env, secrets and data stay.
# Safe to run again at any time (an update does it when deploy/ changed).
# JABS_UNIT_DIR overrides /etc/systemd/system and makes the script skip systemctl and the root check (for tests).
set -euo pipefail

# ---- this component's identity ---------------------------------------------------------------------------
NAME=jabs-agent
# ----------------------------------------------------------------------------------------------------------

APP_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$APP_DIR"

START=1
RENDER_ONLY=""
WRAPPER=1
WRAPPER_ONLY=0
UNINSTALL=0
BIN_DIR=/usr/local/bin
UNIT_DIR=${JABS_UNIT_DIR:-/etc/systemd/system}
TEST_MODE=0
[[ -z ${JABS_UNIT_DIR:-} ]] || TEST_MODE=1

usage() {
    echo "Usage: sudo $0 [--no-start] [--bin-dir DIR] [--no-wrapper | --wrapper-only]   |   sudo $0 --uninstall [--bin-dir DIR]   |   $0 --render-only DIR" >&2
    exit 2
}

while (($#)); do
    case "$1" in
        --no-start) START=0; shift ;;
        --bin-dir) [[ $# -ge 2 ]] || usage; BIN_DIR=$2; shift 2 ;;
        --no-wrapper) WRAPPER=0; shift ;;
        --wrapper-only) WRAPPER_ONLY=1; shift ;;
        --uninstall) UNINSTALL=1; shift ;;
        --render-only) [[ $# -ge 2 ]] || usage; RENDER_ONLY=$2; shift 2 ;;
        *) usage ;;
    esac
done

die() { echo "error: $*" >&2; exit 1; }

[[ $APP_DIR =~ ^/[A-Za-z0-9_./-]+$ ]] || die "app directory path has unsupported characters: $APP_DIR"
[[ $BIN_DIR =~ ^/[A-Za-z0-9_./-]*$ ]] || die "unsupported characters in --bin-dir"
((WRAPPER_ONLY && WRAPPER == 0)) && die "--wrapper-only and --no-wrapper contradict each other"
((UNINSTALL && (WRAPPER_ONLY || ! WRAPPER))) && die "--uninstall takes no other install option"

TICK=$NAME-tick
COMMAND=$BIN_DIR/$NAME

service_unit() {
    cat <<EOF
[Unit]
Description=JABS agent tick (heartbeat, due jobs, storage report, update check)

[Service]
Type=oneshot
User=root
WorkingDirectory=$APP_DIR
ExecStart=$APP_DIR/.venv/bin/python -m app tick
TimeoutStartSec=10min
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=full
EOF
}

timer_unit() {
    cat <<EOF
[Unit]
Description=Run the JABS agent tick every minute

[Timer]
OnCalendar=minutely
AccuracySec=5s
Persistent=true
Unit=$TICK.service

[Install]
WantedBy=timers.target
EOF
}

render() {  # render SRC DEST: the command template with this install's paths
    sed -e "s|@APP_DIR@|$APP_DIR|g" -e "s|@NAME@|$NAME|g" -e "s|@COMMAND@|$COMMAND|g" "$1" > "$2"
}

root_install() {  # install -m MODE SRC DEST, owned by root when we are root
    local mode=$1 src=$2 dest=$3
    if ((TEST_MODE)); then install -m "$mode" "$src" "$dest"; else install -m "$mode" -o root -g root "$src" "$dest"; fi
}

sysctl() {  # systemctl, except in test mode
    if ((TEST_MODE)); then echo "(test mode: systemctl $*)"; else systemctl "$@"; fi
}

need_root() { ((TEST_MODE)) || [[ $EUID -eq 0 ]] || die "run with sudo"; }

# The command is ours to replace only if it points at this directory; never overwrite another program or install.
ours() { [[ -e $COMMAND ]] && grep -qF -e "# JABS wrapper for $APP_DIR (" "$COMMAND"; }

install_wrapper() {
    if [[ -e $COMMAND ]] && ! ours; then
        die "$COMMAND exists and is not the command of this install; use --bin-dir or --no-wrapper"
    fi
    local tmp
    tmp=$(mktemp)
    render "$APP_DIR/deploy/command.sh" "$tmp"
    root_install 0755 "$tmp" "$COMMAND"
    rm -f "$tmp"
    echo "Installed $COMMAND"
}

if [[ -n $RENDER_ONLY ]]; then
    mkdir -p "$RENDER_ONLY"
    service_unit > "$RENDER_ONLY/$TICK.service"
    timer_unit > "$RENDER_ONLY/$TICK.timer"
    render "$APP_DIR/deploy/command.sh" "$RENDER_ONLY/$NAME.command"
    echo "Rendered units into $RENDER_ONLY"
    exit 0
fi

# Never take over the units of another install (for example a development clone next to production).
INSTALLED_UNIT=$UNIT_DIR/$TICK.service
if [[ -r $INSTALLED_UNIT ]]; then
    OTHER=$(sed -n 's/^WorkingDirectory=//p' "$INSTALLED_UNIT" | head -n 1)
    [[ -z $OTHER || $OTHER == "$APP_DIR" ]] \
        || die "$INSTALLED_UNIT belongs to the install in $OTHER, not $APP_DIR"
fi

if ((UNINSTALL)); then
    need_root
    if [[ -e $UNIT_DIR/$TICK.timer || -e $INSTALLED_UNIT ]]; then
        if ((! TEST_MODE)); then
            systemctl disable --now "$TICK.timer" >/dev/null 2>&1 || true
            systemctl stop "$TICK.service" >/dev/null 2>&1 || true
        fi
        rm -f "$UNIT_DIR/$TICK.timer" "$INSTALLED_UNIT"
        sysctl daemon-reload
        echo "Removed $TICK.timer and $TICK.service"
    else
        echo "No units of this install found in $UNIT_DIR"
    fi
    if ours; then
        rm -f "$COMMAND"
        echo "Removed $COMMAND"
    fi
    cat <<EOF

Jobs that are running keep going until they finish (see: systemctl list-units '$NAME-job-*').
Left in place: $APP_DIR (code, config/, secrets/, .env, data/). To remove everything: rm -rf $APP_DIR
EOF
    exit 0
fi

if ((WRAPPER_ONLY)); then
    need_root
    install_wrapper
    exit 0
fi

need_root
[[ -x $APP_DIR/.venv/bin/python ]] || die "no .venv found; run ./setup.sh first"
[[ -f $APP_DIR/config/config.yaml ]] || die "config/config.yaml missing; run ./setup.sh first"

# The tick's unit lists this folder as writable, and a missing one would stop the unit from starting.
install -d -m 0700 "$APP_DIR/data"
"$APP_DIR/.venv/bin/python" -m app config >/dev/null \
    || echo "warning: the configuration has problems; run: $APP_DIR/.venv/bin/python -m app config" >&2

tmp=$(mktemp)
trap 'rm -f "${tmp:-}"' EXIT
service_unit > "$tmp"
root_install 0644 "$tmp" "$UNIT_DIR/$TICK.service"
echo "Installed $UNIT_DIR/$TICK.service"
timer_unit > "$tmp"
root_install 0644 "$tmp" "$UNIT_DIR/$TICK.timer"
echo "Installed $UNIT_DIR/$TICK.timer"
sysctl daemon-reload

if ((START)); then
    sysctl enable --now "$TICK.timer"
else
    sysctl enable "$TICK.timer"
fi

((WRAPPER)) && install_wrapper

cat <<EOF

Done.
  Status:  systemctl status $TICK.timer
  Logs:    journalctl -u $TICK -f          (a job's log: journalctl -u '$NAME-job-*')
  Timer:   systemctl list-timers $TICK.timer
  Console: sudo $NAME            (any command: sudo $NAME jobs, sudo $NAME update --check)
EOF
