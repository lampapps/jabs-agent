#!/bin/sh
# JABS wrapper for @APP_DIR@ (written by deploy/install.sh; edit the template, not this file)
# Runs `python -m app ARGS` as root, through sudo when you are not root. Without arguments on a terminal the
# agent opens the admin console.
APP_DIR="@APP_DIR@"

if [ "$(id -u)" -ne 0 ]; then
    exec sudo -H -- "@COMMAND@" "$@"
fi
cd "$APP_DIR" || exit 1
exec "$APP_DIR/.venv/bin/python" -m app "$@"
