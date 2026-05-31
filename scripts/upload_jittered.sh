#!/usr/bin/env bash
# Standalone jittered upload — useful as a second cron slot if you
# want multiple upload windows in a day. Example:
#   15 9,14,19 * * * /home/manan/ytAuto/scripts/upload_jittered.sh
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONPATH="${PWD}/src"
exec python3 -m ytauto.cli upload --jitter
