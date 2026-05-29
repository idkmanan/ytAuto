#!/usr/bin/env bash
# Jittered upload wrapper for cron.
# Example: 15 9,14,19 * * * /home/manan/ytAuto/scripts/upload_jittered.sh
set -euo pipefail
cd "$(dirname "$0")/.."
source .venv/bin/activate
ytauto upload --jitter
