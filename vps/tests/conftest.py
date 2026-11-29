from __future__ import annotations

import sys
from pathlib import Path

import pytest

VPS_ROOT = Path(__file__).resolve().parents[1]
if str(VPS_ROOT) not in sys.path:
    sys.path.insert(0, str(VPS_ROOT))

from mailbrief.config import Settings  # noqa: E402


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        api_base_url="http://127.0.0.1:1",
        api_token="test-api-token",
        llm_base_url="http://127.0.0.1:1/v1",
        llm_api_key="test-llm-key",
        llm_model="mock-model",
        rules_path=VPS_ROOT / "rules.yaml",
        imap_cursor_path=tmp_path / "imap_cursor.json",
        llm_backoff_base=0.005,
        llm_max_attempts=3,
    )


def pytest_configure(config):
    # No test may hit a real service: no network provider credentials exist.
    config.addinivalue_line("markers", "local_mock: uses only 127.0.0.1 mocks")
