#!/usr/bin/env bash
#
# MailBrief accelerated soak. NOT the real 7-day production soak.
#
# Repeats the real `mailbrief.cli --once` entrypoint in fresh processes against
# local mock Worker/LLM/Telegram servers. Checks one /ack per cycle, unique
# briefing ids, body destruction, no body text in child output or the state
# directory, lock release between cycles and peak child RSS.
#
# Usage:
#   scripts/soak_test.sh [CYCLES] [MAILS_PER_CYCLE]
# Defaults: 50 cycles, 10 mails each.
#
# The required real 7-day soak must be run against production credentials and
# is tracked as PENDING LONG-RUN in docs/phase3.md and the phase 3 report.
set -Eeuo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
CYCLES="${1:-50}"
MAILS="${2:-10}"

cd -- "$ROOT/vps"
exec uv run python tests/soak_cycles.py --cycles "$CYCLES" --mails-per-cycle "$MAILS"
