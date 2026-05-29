#!/usr/bin/env bash
# Autonomous daily loop: discover → process → mark-ready → upload.
# Caps at `upload.daily_limit` so it's safe to run multiple times.
#
# Example cron (single daily trigger; jitter is applied internally):
#   0 9 * * * /home/manan/ytAuto/scripts/run_auto.sh >> /home/manan/ytAuto/data/auto.log 2>&1
#
# Pair with metrics polling (run after most uploads have aged ~24h):
#   0 11 * * * /home/manan/ytAuto/scripts/run_auto.sh
#   30 11 * * * cd /home/manan/ytAuto && source .venv/bin/activate && ytauto pull-metrics
set -euo pipefail
cd "$(dirname "$0")/.."
source .venv/bin/activate
ytauto auto
