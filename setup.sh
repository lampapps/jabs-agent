#!/usr/bin/env bash
# First-time setup: venv, dependencies, folders and config files from the examples, with the permissions the agent
# insists on (config 0640 in a 0750 folder, .env and secrets/ private). Safe to re-run; never overwrites a file.
# Run it as root on a host (bootstrap.sh and `update` do), or as your own user for development.
# Usage: ./setup.sh [--dev] [--quiet]   (--dev also installs the test dependencies; --quiet skips the next-steps text)
#        PYTHON=python3.11 ./setup.sh   (use another interpreter than python3 to create the venv)
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"
DEV=0
QUIET=0
for arg in "$@"; do
    case "$arg" in
        --dev) DEV=1 ;;
        --quiet) QUIET=1 ;;
        *) echo "Usage: ./setup.sh [--dev] [--quiet]" >&2; exit 2 ;;
    esac
done

die() { echo "error: $*" >&2; exit 1; }

umask 027

if [[ -x .venv/bin/python ]]; then
    # The venv pins its interpreter, so an update works even when python3 is older than the one it was built with.
    .venv/bin/python -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' \
        || die "the virtual environment uses $(.venv/bin/python --version 2>&1), but Python 3.11 or newer is required; remove .venv and run again with PYTHON=python3.11 ./setup.sh"
else
    PYTHON=${PYTHON:-python3}
    command -v "$PYTHON" >/dev/null 2>&1 || die "$PYTHON was not found"
    "$PYTHON" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' \
        || die "Python 3.11 or newer is required (found $("$PYTHON" --version 2>&1); set PYTHON=python3.11 to choose another)"
    "$PYTHON" -c 'import ensurepip, venv' 2>/dev/null \
        || die "the venv module is missing for $PYTHON (sudo apt install $(basename "$PYTHON")-venv)"
    "$PYTHON" -m venv .venv
fi
command -v restic >/dev/null 2>&1 || [[ -n ${RESTIC_BIN:-} ]] \
    || echo "warning: restic was not found on PATH; install it or set RESTIC_BIN in .env (restic jobs need it)" >&2
command -v rsync >/dev/null 2>&1 || [[ -n ${RSYNC_BIN:-} ]] \
    || echo "warning: rsync was not found on PATH; install it or set RSYNC_BIN in .env (rsync jobs need it)" >&2

.venv/bin/pip install --quiet -r requirements.txt
if ((DEV)); then
    .venv/bin/pip install --quiet -r requirements-dev.txt
fi

install -d -m 0750 config config/jobs
install -d -m 0700 secrets data

copy_if_missing() {  # copy_if_missing SRC DEST MODE
    if [[ ! -e $2 ]]; then
        install -m "$3" "$1" "$2"
        echo "created $2 from $1"
    fi
}
copy_if_missing config/config.example.yaml config/config.yaml 0640
copy_if_missing config/common_exclude.example.yaml config/common_exclude.yaml 0640
copy_if_missing .env.example .env 0600

# Job files without a job id get one here. No job is created: `job new` offers the templates.
.venv/bin/python -m app job adopt || true

# Whatever was there before (an older install, a restored backup) gets the owner and modes the agent checks for.
.venv/bin/python -m app permissions --fix || true

.venv/bin/python -m app config

((QUIET)) && exit 0
cat <<EOT

Next steps:
  1. Edit .env: the restic password (or password file) and, to report to a dashboard, its URL and key.
  2. Edit config/config.yaml: repo_path, retention, email.
  3. Create a job:  .venv/bin/python -m app job new NAME --template restic-minimal   (templates: config/templates)
     then edit config/jobs/NAME.yaml, create the repository (init-repo) and try it with: run NAME --dry-run
  4. Install the timer:  sudo deploy/install.sh    (it also installs the command that opens the admin console)
EOT
