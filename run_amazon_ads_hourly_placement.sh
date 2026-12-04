#!/usr/bin/env bash
# Cron wrapper for the amazon_ads_hourly_placement job. Every run - scheduled or by hand - is
# recorded in logs/cron.log (written by the job itself, which also holds the run lock).
#
# Under cron there is no terminal: the screen UI is discarded and anything Python prints to
# stderr (a crash before logging starts) is appended to the same log.
set -Eeuo pipefail

JOB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$JOB_DIR"

# Cron has no locale; search terms carry non-ASCII.
export LANG="${LANG:-C.UTF-8}" LC_ALL="${LC_ALL:-C.UTF-8}" PYTHONIOENCODING="utf-8" PYTHONUNBUFFERED=1
umask 077   # the browser profile, downloads and log are readable by the cron user only

PYTHON_BIN="${PYTHON_BIN:-$JOB_DIR/.venv/bin/python}"
if [[ ! -x "$PYTHON_BIN" ]]; then
  mkdir -p logs
  echo "$(date '+%F %T') ERROR no Python at $PYTHON_BIN - run 'uv sync' in $JOB_DIR" | tee -a logs/cron.log >&2
  exit 2
fi
mkdir -p logs

if [[ -t 1 ]]; then
  exec "$PYTHON_BIN" update_hourly_placement.py "$@"
fi
exec "$PYTHON_BIN" update_hourly_placement.py "$@" >/dev/null 2>>logs/cron.log
