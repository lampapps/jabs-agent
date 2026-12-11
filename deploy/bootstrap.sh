#!/usr/bin/env bash
# One-command install of the JABS agent on a host: prerequisites, a clone at the latest release tag, the virtual
# environment, the systemd timer and the command that opens the admin console. Run as root, safe to re-run.
#
#   sudo bash bootstrap.sh [--dir DIR] [--ref TAG] [--yes] [--no-deps] [--no-units] [--python CMD] [--dry-run]
#
# The agent runs as root (as it would under cron), hardened by its systemd units, so no account is created.
# Python 3.11 or newer is looked up as python3, then python3.14 ... python3.11, so a newer interpreter that is
# installed but not the default is used; --python CMD chooses one explicitly.
# It never starts a backup. The timer it installs only runs the tick (heartbeat, due jobs): until a job file has
# an enabled schedule nothing runs. --no-units installs the command only.
# To reuse this script for another JABS component, change only the block below.
set -euo pipefail

# ---- this agent's identity -------------------------------------------------------------------------------
NAME=jabs-agent
REPO_URL=https://github.com/lampapps/jabs-agent.git
APT_PACKAGES_TOOLS=(git restic rsync)   # command -> apt package, same name; python is handled separately
# ----------------------------------------------------------------------------------------------------------

DIR=""
REF=""
YES=0
DEPS=1
UNITS=1
DRY=0
PYTHON_CMD=""   # interpreter handed to setup.sh (--python, else found by find_python); empty = setup.sh's python3

die() { echo "error: $*" >&2; exit 1; }
say() { echo "==> $*"; }

usage() {
    echo "Usage: sudo bash bootstrap.sh [--dir DIR] [--ref TAG] [--yes] [--no-deps] [--no-units] [--python CMD] [--dry-run]" >&2
    exit 2
}

while (($#)); do
    case "$1" in
        --dir) [[ $# -ge 2 ]] || usage; DIR=$2; shift 2 ;;
        --ref) [[ $# -ge 2 ]] || usage; REF=$2; shift 2 ;;
        --yes) YES=1; shift ;;
        --no-deps) DEPS=0; shift ;;
        --no-units) UNITS=0; shift ;;
        --python) [[ $# -ge 2 ]] || usage; PYTHON_CMD=$2; shift 2 ;;
        --dry-run) DRY=1; shift ;;
        -h|--help) usage ;;
        *) usage ;;
    esac
done

DIR=${DIR:-/opt/$NAME}
[[ $DIR =~ ^/[A-Za-z0-9_./-]*[A-Za-z0-9_-]$ ]] || die "--dir must be an absolute path of letters, digits and _ . / -"
[[ -z $REF || $REF =~ ^[A-Za-z0-9._/-]+$ ]] || die "unsupported characters in --ref"
if [[ -n $PYTHON_CMD ]]; then
    PYTHON_CMD=$(command -v "$PYTHON_CMD" 2>/dev/null) || die "--python: $PYTHON_CMD was not found"
fi
((DRY)) || [[ $EUID -eq 0 ]] || die "run as root: sudo bash $0 ..."
cd /

run() {  # run a command, or only show it with --dry-run
    if ((DRY)); then echo "+ $*"; else "$@"; fi
}

have_tty() { ( : </dev/tty ) 2>/dev/null; }

confirm() {  # confirm QUESTION: yes with --yes, else ask on the terminal
    ((YES)) && return 0
    have_tty || die "$1 needs a confirmation but there is no terminal; run again with --yes"
    local answer
    read -r -p "$1 [y/N] " answer </dev/tty
    [[ $answer == [yY]* ]]
}

python_ok() { "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; }

find_python() {  # set PYTHON_CMD to the first Python 3.11+ on PATH: python3, then the newest versioned one
    local cand path
    for cand in python3 python3.14 python3.13 python3.12 python3.11; do
        path=$(command -v "$cand" 2>/dev/null) || continue
        if python_ok "$path"; then PYTHON_CMD=$path; return 0; fi
    done
    return 1
}

ensure_dependencies() {
    local packages=() tool
    for tool in "${APT_PACKAGES_TOOLS[@]}"; do
        command -v "$tool" >/dev/null 2>&1 || packages+=("$tool")
    done
    if [[ -n $PYTHON_CMD ]]; then
        python_ok "$PYTHON_CMD" || die "--python: $PYTHON_CMD is not Python 3.11 or newer ($("$PYTHON_CMD" --version 2>&1))"
    elif ! find_python; then
        if command -v python3 >/dev/null 2>&1; then
            die "Python 3.11 or newer is required ($(python3 --version 2>&1) is the default and no python3.11 or newer is on PATH); install one, or use --python CMD"
        fi
        packages+=(python3 python3-venv)
    fi
    if [[ -n $PYTHON_CMD ]]; then
        say "using $PYTHON_CMD ($("$PYTHON_CMD" --version 2>&1))"
        "$PYTHON_CMD" -c 'import ensurepip, venv' 2>/dev/null || packages+=("$(basename "$PYTHON_CMD")-venv")
    fi
    ((${#packages[@]})) || { say "prerequisites present"; return; }
    command -v apt-get >/dev/null 2>&1 \
        || die "missing: ${packages[*]}. Install them with your package manager and run this again."
    say "missing prerequisites: ${packages[*]}"
    if ((DRY)); then echo "+ apt-get install -y ${packages[*]}"; return; fi
    confirm "Install ${packages[*]} with apt-get?" || die "prerequisites are required"
    apt-get update -qq
    apt-get install -y "${packages[@]}"
}

latest_tag() {
    git ls-remote --tags --refs "$REPO_URL" 'v*' 2>/dev/null | sed 's|.*refs/tags/||' \
        | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | sort -V | tail -n 1
}

ensure_clone() {
    if [[ -d $DIR/.git ]]; then
        say "$DIR is already a clone; to move to a newer release run: $NAME update"
        return
    fi
    if [[ -e $DIR ]] && [[ -n $(ls -A "$DIR" 2>/dev/null) ]]; then
        die "$DIR exists and is not empty; choose another --dir"
    fi
    local ref=$REF
    if [[ -z $ref ]] && command -v git >/dev/null 2>&1; then
        ref=$(latest_tag || true)
        [[ -n $ref ]] || { echo "warning: no release tag found at $REPO_URL; using the main branch" >&2; ref=main; }
    fi
    ref=${ref:-"<latest release tag>"}
    say "cloning $REPO_URL ($ref) into $DIR"
    run git -c advice.detachedHead=false clone --quiet --branch "$ref" "$REPO_URL" "$DIR"
}

((DEPS)) && ensure_dependencies
ensure_clone

say "setting up the virtual environment and the config files"
if ((DRY)); then
    echo "+ ${PYTHON_CMD:+PYTHON=$PYTHON_CMD }$DIR/setup.sh --quiet"
else
    env PYTHON="$PYTHON_CMD" "$DIR/setup.sh" --quiet
fi
if ((UNITS)); then
    say "installing the systemd timer and the command /usr/local/bin/$NAME"
    run "$DIR/deploy/install.sh"
else
    say "installing the command /usr/local/bin/$NAME"
    run "$DIR/deploy/install.sh" --wrapper-only
fi

cat <<EOF

Done. Next:
  1. Edit $DIR/.env: the restic password (or password file) and, to report to a dashboard, its URL and key.
  2. Edit $DIR/config/config.yaml: repo_path, retention, email.
  3. Create a job:  sudo $NAME job new NAME --template restic-minimal   (templates: ls $DIR/config/templates)
     Edit config/jobs/NAME.yaml, create the repository (sudo $NAME init-repo), then try it: sudo $NAME run NAME --dry-run
  4. Enable a schedule in the job file. The timer$( ((UNITS)) || echo " (not installed: sudo $DIR/deploy/install.sh)" ) runs it.
Open the admin console with:  sudo $NAME
Later, to move to a newer release:  sudo $NAME update
EOF
