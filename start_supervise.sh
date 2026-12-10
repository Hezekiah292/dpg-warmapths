#!/bin/sh
# Starts the wpe3 supervisor in the background, once per --out folder. Nothing installs this
# file: to have the supervisor start again by itself, put it where start-up commands go.
#
# The crontab line (crontab -e), with the same five values the run was started with:
#   @reboot MONID_API_KEY=<key> /home/user/dpg-warmapths/start_supervise.sh FILE 50 ISO DIR DIR
# FILE: the buyer list (decision makers: .json, .csv or .xlsx); 50: the budget cap in dollars; ISO: the bell with its time zone;
# DIR DIR: the --out folder, then the --calls folder. Any further options (e.g. --agents 20,
# --sites a.com,b.com) are passed on. As a session start command, the same line without
# "@reboot ".
#
# The run asks no question: it starts its own agents, restarts its own tools, stays inside the
# budget and writes its file by itself. Progress lines and the end go to DIR/supervise.log.
if [ "$#" -lt 5 ]; then
    echo "usage: MONID_API_KEY=<key> $0 BUYERS_FILE BUDGET BELL_ISO OUT_DIR CALLS_DIR [options]" >&2
    exit 2
fi
if [ -z "$MONID_API_KEY" ]; then
    echo "MONID_API_KEY is not set." >&2
    exit 2
fi
# every path is made absolute first: the engine starts in this file's folder, not in the caller's
absolute() {
    case "$1" in
        /*) printf '%s\n' "$1" ;;
        *) printf '%s\n' "$PWD/$1" ;;
    esac
}
BUYERS=$(absolute "$1")
BUDGET=$2
BELL=$3
OUT=$(absolute "$4")
CALLS=$(absolute "$5")
shift 5
mkdir -p "$OUT" || exit 1
cd "$(dirname "$0")" || exit 1
# flock -n: a second start for the same --out folder ends at once while the first one runs
nohup flock -n "$OUT/supervise.lock" python3 -m wpe3 supervise --buyers "$BUYERS" --budget "$BUDGET" \
    --bell "$BELL" --out "$OUT" --calls "$CALLS" "$@" >> "$OUT/supervise.log" 2>&1 < /dev/null &
