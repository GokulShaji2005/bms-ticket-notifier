import json
from pathlib import Path

import pytest

import main

FIXTURES = Path(__file__).with_name("fixtures")
TODAY = "20261217"  # the date the fixtures were captured
MOVIE_URL = "https://in.bookmyshow.com/movies/thodupuzha/hail-mary/buytickets/ET00526356"


def load_fixture(name):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


@pytest.fixture
def checker_env(monkeypatch, tmp_path):
    """Isolated environment for main.main(): temp state file, fixed 'today',
    a $GITHUB_OUTPUT file, and valid config that tests can override."""
    monkeypatch.setattr(main, "STATE_FILE", tmp_path / "bms_state.json")
    monkeypatch.setattr(main, "today_ist", lambda: TODAY)
    output = tmp_path / "github_output"
    output.write_text("", encoding="utf-8")
    env = {
        "BMS_URL": MOVIE_URL,
        "BMS_DATES": TODAY,
        "BMS_TIME": "",
        "RESEND_API_KEY": "re_test_key",
        "RESEND_TO_EMAIL": "me@example.com",
        "RESEND_FROM_EMAIL": "",
        "GITHUB_OUTPUT": str(output),
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return {"state": tmp_path / "bms_state.json", "output": output}
