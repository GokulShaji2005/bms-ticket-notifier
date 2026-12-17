"""Streamlit AppTest tests for ui/app.py with a fake GitHub client."""

from pathlib import Path

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

import main as checker
from conftest import MOVIE_URL, TODAY
from ui import github_api

APP = str(Path(__file__).resolve().parents[1] / "ui" / "app.py")


class World:
    def __init__(self):
        self.workflow = "disabled_manually"
        self.vars = {}
        self.runs = []
        self.state = {}
        self.calls = []
        self.fail = None  # method name that should raise


class FakeClient:
    world = World()

    def __init__(self, token, repo, workflow_file="bms-checker.yml", branch="main", session=None):
        self.repo = repo

    def _do(self, name, *args):
        w = FakeClient.world
        if w.fail == name:
            raise github_api.GitHubError("GitHub 403: token lacks a permission")
        w.calls.append((name, *args))

    def get_workflow_state(self):
        if FakeClient.world.fail == "load":
            raise github_api.GitHubError("GitHub 401: token expired or invalid")
        return FakeClient.world.workflow

    def get_variables(self):
        return dict(FakeClient.world.vars)

    def recent_runs(self, n=5):
        return FakeClient.world.runs

    def read_state_file(self):
        return FakeClient.world.state

    def set_variable(self, name, value):
        self._do("set", name, value)
        FakeClient.world.vars[name] = value

    def delete_variable(self, name):
        self._do("delete", name)
        FakeClient.world.vars.pop(name, None)

    def enable_workflow(self):
        self._do("enable")
        FakeClient.world.workflow = "active"

    def disable_workflow(self):
        self._do("disable")
        FakeClient.world.workflow = "disabled_manually"

    def run_now(self):
        self._do("run_now")


@pytest.fixture
def world(monkeypatch):
    FakeClient.world = World()
    monkeypatch.setattr(github_api, "GitHubClient", FakeClient)
    monkeypatch.setattr(checker, "today_ist", lambda: TODAY)
    st.cache_data.clear()
    return FakeClient.world


def make_app(secrets=True):
    at = AppTest.from_file(APP, default_timeout=30)
    if secrets:
        at.secrets["GITHUB_TOKEN"] = "github_pat_test"
        at.secrets["GITHUB_REPO"] = "owner/bms"
    return at.run()


def texts(elements):
    return " | ".join(str(e.value) for e in elements)


def submit(at, url=None, dates=None, periods=None):
    if url is not None:
        at.text_input(key="url").input(url)
    if dates is not None:
        at.multiselect(key="dates").set_value(dates)
    if periods is not None:
        at.multiselect(key="periods").set_value(periods)
    return at.button(key="submit").click().run()


# ── setup ─────────────────────────────────────────────────────────────
def test_missing_secrets_show_setup_help(world):
    at = make_app(secrets=False)
    assert "Setup needed" in texts(at.error)
    assert "fine-grained" in texts(at.markdown)


def test_github_error_while_loading(world):
    world.fail = "load"
    at = make_app()
    assert "token expired or invalid" in texts(at.error)


# ── status header ─────────────────────────────────────────────────────
def test_stopped(world):
    at = make_app()
    assert "Stopped" in texts(at.info)
    assert at.button(key="submit").label == "Start notifying"
    assert not [b for b in at.button if b.key == "stop"]


def test_notifying(world):
    world.workflow = "active"
    world.vars = {"BMS_URL": MOVIE_URL, "BMS_DATES": "20261219"}
    at = make_app()
    assert "Notifying" in texts(at.success)
    assert at.button(key="submit").label == "Save changes"


def test_disabled_by_github_for_inactivity(world):
    world.workflow = "disabled_inactivity"
    assert "Turned off by GitHub" in texts(make_app().warning)


def test_stopped_because_all_dates_passed(world):
    world.vars = {"BMS_URL": MOVIE_URL, "BMS_DATES": "20261201,20261210"}
    assert "all dates have passed" in texts(make_app().info)


# ── start / save / stop / run now ─────────────────────────────────────
def test_start_without_dates_changes_nothing(world):
    at = submit(make_app(), url=MOVIE_URL)
    assert "Pick at least one date" in texts(at.error)
    assert world.calls == []


def test_start_with_invalid_url_changes_nothing(world):
    bad = "https://in.bookmyshow.com/movies/kochi/x/buytickets/ET00526356"
    at = submit(make_app(), url=bad, dates=["20261219"])
    assert "Thodupuzha page" in texts(at.error)
    assert world.calls == []


def test_start_writes_settings_enables_and_runs(world):
    at = submit(make_app(), url=MOVIE_URL + "/20261219", dates=["20261220", "20261219"])
    assert world.calls == [
        ("set", "BMS_URL", MOVIE_URL),           # trailing date removed
        ("set", "BMS_DATES", "20261219,20261220"),
        ("delete", "BMS_TIME"),
        ("enable",),
        ("run_now",),
    ]
    assert "Started" in texts(at.success)
    assert "Notifying" in texts(at.success)


def test_save_while_notifying_does_not_enable(world):
    world.workflow = "active"
    world.vars = {"BMS_URL": MOVIE_URL, "BMS_DATES": "20261219"}
    at = submit(make_app(), periods=["evening", "night"])
    assert world.calls == [
        ("set", "BMS_URL", MOVIE_URL),
        ("set", "BMS_DATES", "20261219"),
        ("set", "BMS_TIME", "evening,night"),
    ]
    assert "Saved" in texts(at.success)


def test_form_is_prefilled_and_hides_past_dates(world):
    world.vars = {"BMS_URL": MOVIE_URL, "BMS_DATES": "20261201,20261219", "BMS_TIME": "night"}
    at = make_app()
    assert at.text_input(key="url").value == MOVIE_URL
    assert at.multiselect(key="dates").value == ["20261219"]
    assert "20261201" not in at.multiselect(key="dates").options
    assert at.multiselect(key="periods").value == ["night"]


def test_stop_and_run_now(world):
    world.workflow = "active"
    world.vars = {"BMS_URL": MOVIE_URL, "BMS_DATES": "20261219"}
    at = make_app()
    at = at.button(key="run_now").click().run()
    assert ("run_now",) in world.calls
    at = at.button(key="stop").click().run()
    assert ("disable",) in world.calls
    assert "Stopped" in texts(at.info)


def test_action_error_is_shown(world):
    world.fail = "enable"
    at = submit(make_app(), url=MOVIE_URL, dates=["20261219"])
    assert "Could not finish: GitHub 403" in texts(at.error)


# ── date status view ──────────────────────────────────────────────────
def v3_state(event="ET00526356"):
    return {
        "version": checker.STATE_VERSION, "event_code": event, "movie": "Hail Mary",
        "notice": "",
        "dates": {
            "20261218": {"status": "open", "opened_at": "2026-12-17T09:30+05:30", "city": "OPEN"},
            "20261219": {"status": "waiting", "opened_at": None, "city": "NOT_OPEN"},
        },
        "shows": {
            "k1": {"date": "20261218", "time": "01:30 PM", "hhmm": 1330, "screen": "2K",
                   "cat": "GOLD", "price": "200.00", "status": "3"},
            "k2": {"date": "20261218", "time": "09:30 PM", "hhmm": 2130, "screen": "2K",
                   "cat": "GOLD", "price": "200.00", "status": "0"},
        },
        "seen": {},
    }


def test_date_statuses_and_show_table(world):
    world.vars = {"BMS_URL": MOVIE_URL, "BMS_DATES": "20261218,20261219,20261220", "BMS_TIME": "night"}
    world.state = v3_state()
    world.runs = [{"created_at": "2026-12-17T04:00:00Z", "event": "schedule",
                   "status": "completed", "conclusion": "success", "url": "https://x/1"}]
    at = make_app()
    md = texts(at.markdown)
    assert "Fri 18 Dec** — ✅ Open since 17 Dec, 09:30 AM" in md
    assert "Sat 19 Dec** — 🕒 Waiting for booking (booking not open in Thodupuzha yet)" in md
    assert "Sun 20 Dec** — ⏳ Not checked yet" in md
    assert "as of the last successful check, 17 Dec, 09:30 AM" in texts(at.caption)
    table = at.dataframe[0].value
    assert list(table["In your times"]) == ["No", "Yes"]
    assert list(table["Availability"]) == ["Available", "Sold Out"]


def test_state_for_another_movie_is_ignored(world):
    world.vars = {"BMS_URL": MOVIE_URL, "BMS_DATES": "20261218"}
    world.state = v3_state(event="ET00000001")
    at = make_app()
    assert "Not checked yet" in texts(at.markdown)
    assert len(at.dataframe) == 0


def test_empty_state_and_no_runs(world):
    world.vars = {"BMS_URL": MOVIE_URL, "BMS_DATES": "20261218"}
    at = make_app()
    assert "Not checked yet" in texts(at.markdown)
    assert "No checks have run yet" in texts(at.caption)
