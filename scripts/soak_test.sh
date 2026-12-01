#!/usr/bin/env bash
#
# MailBrief accelerated v3 soak. NOT the real 7-day production soak.
#
# Repeats the real Pipeline + Storage against local in-memory mock sources, a
# local OpenAI-compatible LLM double and a local Telegram Bot API double. Each
# cycle uses a fresh temporary state directory and checks: exactly one committed
# briefing, unique briefing ids, no email body in stdout/stderr or under the
# state directory, the flock being released, and peak RSS.
#
# Usage:
#   scripts/soak_test.sh [CYCLES] [MAILS_PER_CYCLE]
# Defaults: 50 cycles, 10 mails each.
#
# The required real 7-day soak runs against production credentials and is
# tracked outside this repository.
set -Eeuo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
CYCLES="${1:-50}"
MAILS="${2:-10}"

cd -- "$ROOT/vps"
exec uv run --frozen python tests/soak_cycles.py --cycles "$CYCLES" --mails-per-cycle "$MAILS"
