#!/usr/bin/env bash
# Autonomous daily run: discover → process → upload (with jitter).
# Call from crontab once daily. Example:
#   0 6 * * * /home/manan/ytAuto/scripts/run_daily.sh
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONPATH="${PWD}/src"
exec python3 -m ytauto.cli auto
