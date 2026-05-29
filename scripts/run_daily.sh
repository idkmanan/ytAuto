#!/usr/bin/env bash
# Daily cron wrapper. Call from crontab.
# Example: 0 6 * * * /home/manan/ytAuto/scripts/run_daily.sh
set -euo pipefail
cd "$(dirname "$0")/.."
source .venv/bin/activate
ytauto run
