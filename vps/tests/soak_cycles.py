"""Accelerated repeated-cycle soak driver used by scripts/soak_test.sh.

This is not a substitute for the required 7-day production soak. It repeatedly
runs the real CLI entrypoint in fresh child processes against local mocks and
checks: one ack per cycle, unique briefing ids, body destruction, no body text
leaking to stdout/stderr or the state directory, lock release between cycles,
and child peak RSS.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

VPS_ROOT = Path(__file__).resolve().parents[1]
if str(VPS_ROOT) not in sys.path:
    sys.path.insert(0, str(VPS_ROOT))

from tests.support.mock_servers import MockLLM, MockTelegramAPI, MockWorkerAPI  # noqa: E402


def child_env(worker: MockWorkerAPI, llm: MockLLM, telegram: MockTelegramAPI, state: Path) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "PYTHONPATH": str(VPS_ROOT / "src"),
            "MAILBRIEF_API_BASE_URL": worker.base_url,
            "API_TOKEN": "test-api-token",
            "OPENAI_BASE_URL": f"{llm.base_url}/v1",
            "OPENAI_API_KEY": "test-llm-key",
            "OPENAI_MODEL": "mock-model",
            "MAILBRIEF_RULES_PATH": str(VPS_ROOT / "rules.yaml"),
            "TELEGRAM_BOT_TOKEN": "test-bot-token",
            "TELEGRAM_CHAT_ID": "42",
            "MAILBRIEF_TELEGRAM_API_BASE": telegram.base_url,
            "MAILBRIEF_LOCK_PATH": str(state / "mailbrief.lock"),
            "MAILBRIEF_STATE_DIR": str(state),
        }
    )
    return env


CHILD_CODE = (
    "import json\n"
    "from mailbrief.cli import main\n"
    "rc=main(['--once'])\n"
    "hwm=open('/proc/self/status').read().split('VmHWM:')[1].splitlines()[0].split()[0]\n"
    "print(json.dumps({'rc':rc,'peak_rss_kb':int(hwm)}))\n"
)


def make_rows(cycle: int, count: int) -> list[dict]:
    rows = []
    for index in range(count):
        marker = f"SOAK_SECRET_{cycle}_{index}_END"
        rows.append(
            {
                "id": f"soak-{cycle}-{index}",
                "message_id": f"<soak-{cycle}-{index}@example>",
                "source_account": "gmail",
                "from_addr": "soak@example.com",
                "from_name": "Soak",
                "to_addr": "gmail@mailbrief.example",
                "subject": f"Soak cycle {cycle} item {index}",
                "body_text": f"body {marker}",
                "body_format": "text",
                "is_truncated": 0,
                "has_attachments": 0,
                "attachment_names": None,
                "received_at": 1_764_500_000 + cycle * 1000 + index,
                "status": "pending",
                "retry_count": 0,
            }
        )
    return rows


def state_bytes(state: Path) -> int:
    total = 0
    for path in state.rglob("*"):
        if path.is_file():
            total += path.stat().st_size
    return total


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cycles", type=int, default=50)
    parser.add_argument("--mails-per-cycle", type=int, default=10)
    args = parser.parse_args(argv)

    worker = MockWorkerAPI([])
    llm = MockLLM(delay=0.0)
    telegram = MockTelegramAPI()
    state = Path(tempfile.mkdtemp(prefix="mailbrief-soak-"))
    env = child_env(worker, llm, telegram, state)
    body_markers: list[str] = []
    briefing_ids: list[str] = []
    ack_before = 0
    max_rss = 0
    failures: list[str] = []
    try:
        for cycle in range(args.cycles):
            rows = make_rows(cycle, args.mails_per_cycle)
            for row in rows:
                worker.add_row(row)
                body_markers.append(str(row["body_text"]))
            result = subprocess.run(
                [sys.executable, "-c", CHILD_CODE],
                cwd=str(VPS_ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            if result.returncode != 0:
                failures.append(f"cycle {cycle}: child rc={result.returncode}")
                break
            try:
                marker = json.loads(result.stdout.strip().splitlines()[-1])
            except (IndexError, ValueError):
                failures.append(f"cycle {cycle}: child output missing marker")
                break
            if marker.get("rc") != 0:
                failures.append(f"cycle {cycle}: CLI rc={marker.get('rc')}")
                break
            max_rss = max(max_rss, int(marker.get("peak_rss_kb", 0)))
            if worker.ack_count != ack_before + 1:
                failures.append(
                    f"cycle {cycle}: ack_count {worker.ack_count} != {ack_before + 1}"
                )
                break
            ack_before = worker.ack_count
            new_ids = [item["id"] for item in worker.briefings]
            briefing_ids = new_ids
            if len(new_ids) != len(set(new_ids)):
                failures.append(f"cycle {cycle}: duplicate briefing ids")
                break
            for row in rows:
                after = worker.row(row["id"])
                if after.get("body_text") is not None:
                    failures.append(f"cycle {cycle}: body not destroyed for {row['id']}")
                    break
            if failures:
                break
            for output in (result.stdout, result.stderr):
                for body in body_markers:
                    if body and body in output:
                         failures.append(f"cycle {cycle}: body marker in child output")
                         break
                if failures:
                    break
            if failures:
                break

        leak_hits = 0
        for path in state.rglob("*"):
            if not path.is_file():
                continue
            data = path.read_bytes()
            for body in body_markers:
                if body.encode("utf-8") in data:
                    leak_hits += 1
                    break
        if leak_hits:
            failures.append(f"state directory contains {leak_hits} body leak(s)")
        for briefing_id in briefing_ids:
            if not re.fullmatch(r"\d{8}_\d{6}_[0-9a-f]{4}", briefing_id):
                failures.append(f"bad briefing id: {briefing_id}")
                break

        summary = {
            "cycles": args.cycles,
            "mails_per_cycle": args.mails_per_cycle,
            "acks": worker.ack_count,
            "briefings": len(worker.briefings),
            "duplicate_briefing_ids": len(briefing_ids) - len(set(briefing_ids)),
            "max_peak_rss_kb": max_rss,
            "state_bytes": state_bytes(state),
            "body_markers": len(body_markers),
            "leak_hits": leak_hits,
            "telegram_calls": telegram.call_count,
            "failures": failures,
            "status": "PASS" if not failures else "FAIL",
        }
        print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
        return 0 if not failures else 1
    finally:
        worker.close()
        llm.close()
        telegram.close()


if __name__ == "__main__":
    raise SystemExit(main())
