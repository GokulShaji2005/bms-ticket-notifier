"""Tests for the checker (main.py). No real network calls are made:
BookMyShow and Resend are mocked with `responses`, using real API
responses captured on 17 Dec 2026 (tests/fixtures)."""

import json

import pytest
import responses
from responses import matchers

import main
from conftest import MOVIE_URL, TODAY, load_fixture


# ──────────────────────────────────────────────────────────────────────
# Config rules (Task 1)
# ──────────────────────────────────────────────────────────────────────
class TestValidateUrl:
    def test_valid_url_returns_event_code(self):
        assert main.validate_bms_url(MOVIE_URL) == "ET00526356"

    def test_lowercase_event_code_and_trailing_date(self):
        url = "https://in.bookmyshow.com/movies/thodupuzha/x/buytickets/et00526356/20261219"
        assert main.validate_bms_url(url) == "ET00526356"

    @pytest.mark.parametrize("url, message", [
        ("", "empty"),
        ("https://in.bookmyshow.com/movies/chennai/x/buytickets/ET00526356", "got region 'chennai'"),
        ("http://in.bookmyshow.com/movies/thodupuzha/x/buytickets/ET00526356", "https://in.bookmyshow.com/"),
        ("https://evil.example.com/movies/thodupuzha/x/buytickets/ET00526356", "https://in.bookmyshow.com/"),
        ("https://in.bookmyshow.com/movies/thodupuzha/x/buytickets/", "no event code"),
    ])
    def test_invalid_urls_are_rejected(self, url, message):
        with pytest.raises(ValueError, match=message):
            main.validate_bms_url(url)


def test_strip_url_date():
    assert main.strip_url_date(MOVIE_URL + "/20261219") == MOVIE_URL
    assert main.strip_url_date(MOVIE_URL + "/20261219/") == MOVIE_URL
    assert main.strip_url_date(MOVIE_URL) == MOVIE_URL


class TestParseWatchDates:
    def test_past_dates_dropped_and_sorted_unique(self):
        dates, errors = main.parse_watch_dates("20261220, 20261201,20261218,20261220", TODAY)
        assert dates == ["20261218", "20261220"] and errors == []

    def test_today_is_kept(self):
        assert main.parse_watch_dates(TODAY, TODAY) == ([TODAY], [])

    def test_invalid_date_is_an_error(self):
        _, errors = main.parse_watch_dates("2026-12-20,20261332", TODAY)
        assert len(errors) == 2

    def test_too_many_dates(self):
        raw = ",".join(f"202612{d}" for d in range(18, 26))
        _, errors = main.parse_watch_dates(raw, TODAY)
        assert any("at most 7" in e for e in errors)


@pytest.mark.parametrize("dates", ["", "20261201,20261216"])
@responses.activate
def test_no_dates_left_signals_stop_without_fetching(checker_env, monkeypatch, dates):
    monkeypatch.setenv("BMS_DATES", dates)
    assert main.main([]) == 0
    assert len(responses.calls) == 0
    assert "stop=true" in checker_env["output"].read_text(encoding="utf-8")
    assert not checker_env["state"].exists()


@responses.activate
def test_url_date_is_ignored(checker_env, monkeypatch):
    monkeypatch.setenv("BMS_URL", MOVIE_URL + "/20261218")
    monkeypatch.setenv("BMS_DATES", "")
    assert main.main([]) == 0
    assert "stop=true" in checker_env["output"].read_text(encoding="utf-8")


def test_invalid_config_exits_1(checker_env, monkeypatch):
    monkeypatch.setenv("BMS_URL", "https://in.bookmyshow.com/movies/chennai/x/buytickets/ET00526356")
    monkeypatch.setenv("BMS_TIME", "midnight")
    with pytest.raises(SystemExit) as exc:
        main.main([])
    assert exc.value.code == 1


def test_missing_email_secrets_fail_unless_dry_run(checker_env, monkeypatch):
    monkeypatch.setenv("RESEND_API_KEY", "")
    with pytest.raises(SystemExit):
        main.load_config(dry_run=False)
    assert main.load_config(dry_run=True) is not None


# ──────────────────────────────────────────────────────────────────────
# Parsing real responses
# ──────────────────────────────────────────────────────────────────────
def test_parse_open_fixture():
    data = load_fixture("open_20261217")["data"]
    assert main.parse_movie_info(data)["name"] == "Hail Mary"
    assert main.selected_date(data) == "20261217"
    city = main.parse_dates(data)
    assert city["20261218"] == "AVAILABLE" and city["20261219"] == "NOT_OPEN"
    shows = [s for s in main.parse_shows(data, "") if s.venue_code == "ASCT"]
    assert shows and {s.date_code for s in shows} == {"20261217"}


def test_not_open_date_returns_another_dates_shows():
    """Asking for a not-open date returns the first open date's shows. This
    is why collect() never fetches not-open dates and keys shows by date."""
    data = load_fixture("not_open_20261219")["data"]
    assert main.selected_date(data) == "20261217"
    assert {s.date_code for s in main.parse_shows(data, "")} == {"20261217"}


def test_malformed_payload_does_not_crash():
    data = {"topStickyWidgets": "x", "showtimeWidgets": [None, 3, {"type": "groupList", "data": "bad"}]}
    assert main.parse_shows(data, "") == []
    assert main.parse_dates(data) == {}
    assert main.parse_movie_info(data)["name"] == ""


def test_show_hhmm():
    mk = lambda code, title: main.ShowInfo("A", "", "1", TODAY, title, code, "")
    assert main.show_hhmm(mk("1915", "")) == 1915
    assert main.show_hhmm(mk("", "12:30 AM")) == 30
    assert main.show_hhmm(mk("x", "soon")) is None


def test_night_period_wraps_past_midnight():
    assert main.in_periods(30, ["night"]) and main.in_periods(2130, ["night"])
    assert not main.in_periods(1830, ["night"])
    assert main.in_periods(None, ["morning"])  # unknown time always counts


# ──────────────────────────────────────────────────────────────────────
# Date status and alerts (Task 3), on synthetic show data
# ──────────────────────────────────────────────────────────────────────
FP = main.config_fingerprint("ET00526356")
D1, D2 = "20261218", "20261219"


def cfg(dates=(D1,), periods=()):
    return main.Config("ET00526356", list(dates), list(periods), "", "", "")


def show(date, sid, hhmm, cats=(("GOLD", "0"), ("SILVER", "3"))):
    time = f"{hhmm // 100:02d}:{hhmm % 100:02d}"
    s = main.ShowInfo("ASCT", "Aashirvad Cineplexx: Thodupuzha", sid, date, time,
                      f"{hhmm:04d}", "2K", [main.CatInfo(n, "150", st) for n, st in cats])
    return s


def run(old, c, shows, city=None):
    new_shows = main.build_show_state(shows)
    city = city or {d: "OPEN" for d in c.dates}
    dates, seen, events = main.evaluate(old, FP, c, new_shows, city, "2026-12-17T10:00+05:30")
    state = {"version": main.STATE_VERSION, "fingerprint": FP,
             "dates": dates, "shows": new_shows, "seen": seen}
    return state, [e.kind for e in events], events


def test_already_open_sent_once():
    state, kinds, events = run({}, cfg(), [show(D1, "1", 1900)])
    assert kinds == ["already_open"]
    assert state["dates"][D1]["status"] == "open"
    assert "19:00" in events[0].text
    _, kinds, _ = run(state, cfg(), [show(D1, "1", 1900)])
    assert kinds == []


def test_waiting_until_first_show_then_booking_open():
    state, kinds, _ = run({}, cfg(), [], {D1: "NOT_OPEN"})
    assert kinds == [] and state["dates"][D1] == {"status": "waiting", "opened_at": None, "city": "NOT_OPEN"}
    state, kinds, _ = run(state, cfg(), [], {D1: "OPEN"})
    assert kinds == [] and state["dates"][D1]["city"] == "OPEN"
    state, kinds, _ = run(state, cfg(), [show(D1, "1", 1900)])
    assert kinds == ["booking_open"]
    assert state["dates"][D1]["opened_at"] == "2026-12-17T10:00+05:30"
    state2, kinds, _ = run(state, cfg(), [show(D1, "1", 1900)])
    assert kinds == [] and state2["dates"][D1]["opened_at"] == state["dates"][D1]["opened_at"]


def test_open_date_new_show_and_seats_back():
    state, _, _ = run({}, cfg(), [show(D1, "1", 1900)])
    _, kinds, events = run(state, cfg(), [
        show(D1, "1", 1900, (("GOLD", "2"), ("SILVER", "3"))),  # GOLD sold out -> back
        show(D1, "2", 2200),                                    # new show
    ])
    assert sorted(kinds) == ["new_show", "seats_back"]
    assert any("GOLD is now FILLING FAST" in e.text for e in events)


def test_one_new_show_event_per_show_not_per_category():
    state, _, _ = run({}, cfg(), [show(D1, "1", 1900)])
    _, kinds, _ = run(state, cfg(), [show(D1, "1", 1900), show(D1, "2", 2200)])
    assert kinds == ["new_show"]


def test_periods_decide_when_a_date_opens():
    morning_only = [show(D1, "1", 1000)]
    state, kinds, _ = run({}, cfg(periods=["evening"]), morning_only)
    assert kinds == [] and state["dates"][D1]["status"] == "waiting"
    state, kinds, _ = run(state, cfg(periods=["evening"]), morning_only)
    assert kinds == []
    _, kinds, _ = run(state, cfg(periods=["evening", "morning"]), morning_only)
    assert kinds == ["booking_open"]


def test_changing_periods_does_not_flood_new_show_alerts():
    shows = [show(D1, "1", 1000), show(D1, "2", 1800)]
    state, kinds, _ = run({}, cfg(periods=["evening"]), shows)
    assert kinds == ["already_open"]
    state, kinds, _ = run(state, cfg(periods=["evening", "morning"]), shows)
    assert kinds == []  # the 10:00 show was already seen while filtered out
    _, kinds, _ = run(state, cfg(periods=["morning"]), shows)
    assert kinds == []


def test_new_show_outside_periods_is_not_alerted():
    state, kinds, _ = run({}, cfg(periods=["evening"]), [show(D1, "1", 1800)])
    assert kinds == ["already_open"]
    _, kinds, _ = run(state, cfg(periods=["evening"]), [show(D1, "1", 1800), show(D1, "2", 1000)])
    assert kinds == []


def test_show_that_briefly_disappears_is_not_new_again():
    state, _, _ = run({}, cfg(), [show(D1, "1", 1900), show(D1, "2", 2200)])
    state, kinds, _ = run(state, cfg(), [show(D1, "1", 1900)])
    assert kinds == []
    _, kinds, _ = run(state, cfg(), [show(D1, "1", 1900), show(D1, "2", 2200)])
    assert kinds == []


def test_added_date_is_independent_of_existing_dates():
    state, _, _ = run({}, cfg([D1]), [show(D1, "1", 1900)])
    state, kinds, _ = run(state, cfg([D1, D2]), [show(D1, "1", 1900)], {D1: "OPEN", D2: "NOT_OPEN"})
    assert kinds == [] and state["dates"][D2]["status"] == "waiting"
    assert state["dates"][D1]["status"] == "open"


def test_removed_date_is_dropped_from_state():
    state, _, _ = run({}, cfg([D1, D2]), [show(D1, "1", 1900), show(D2, "2", 1900)])
    state, _, _ = run(state, cfg([D1]), [show(D1, "1", 1900)])
    assert list(state["dates"]) == [D1]
    assert set(state["seen"].values()) == {D1}


def test_old_state_version_treats_every_date_as_new():
    v2 = {"version": 2, "fingerprint": "abc", "shows": {}, "seen": {}}
    _, kinds, _ = run(v2, cfg([D1, D2]), [show(D1, "1", 1900)], {D1: "OPEN", D2: "NOT_OPEN"})
    assert kinds == ["already_open"]


def test_new_movie_starts_fresh():
    state, _, _ = run({}, cfg(), [show(D1, "1", 1900)])
    state["fingerprint"] = "other-movie"
    _, kinds, _ = run(state, cfg(), [show(D1, "1", 1900)])
    assert kinds == ["already_open"]


def test_subject_names_the_most_important_change():
    ev = [main.Event("new_show", D1, 1900, "x"), main.Event("booking_open", D2, -1, "y")]
    subject = main.make_subject("Hail Mary", ev)
    assert subject.startswith("Booking open: Sat 19 Dec (+ more)")


# ──────────────────────────────────────────────────────────────────────
# Full runs with mocked HTTP
# ──────────────────────────────────────────────────────────────────────
def mock_bms(default="open_20261217"):
    body = load_fixture(default)
    responses.add(responses.GET, main.API_URL, json=body,
                  match=[matchers.query_param_matcher({"dateCode": ""}, strict_match=False)])


@responses.activate
def test_first_run_emails_already_open_and_saves_state(checker_env, monkeypatch):
    monkeypatch.setenv("BMS_DATES", f"{TODAY},{D2}")
    mock_bms()
    responses.add(responses.POST, main.RESEND_URL, json={"id": "1"}, status=200)

    assert main.main([]) == 0

    # Only the default page was fetched: 17 Dec is in it, 19 Dec is not open.
    assert len([c for c in responses.calls if c.request.method == "GET"]) == 1
    email = next(c.request for c in responses.calls if c.request.method == "POST")
    assert email.headers["Idempotency-Key"]
    body = json.loads(email.body)
    assert body["subject"].startswith("Already open: Thu 17 Dec")
    assert body["to"] == ["me@example.com"] and body["from"] == main.DEFAULT_FROM_EMAIL

    state = json.loads(checker_env["state"].read_text(encoding="utf-8"))
    assert state["dates"][TODAY]["status"] == "open"
    assert state["dates"][D2] == {"status": "waiting", "opened_at": None, "city": "NOT_OPEN"}
    assert state["movie"] == "Hail Mary"
    assert "stop=true" not in checker_env["output"].read_text(encoding="utf-8")


@responses.activate
def test_second_run_without_changes_sends_nothing(checker_env):
    mock_bms()
    responses.add(responses.POST, main.RESEND_URL, json={"id": "1"}, status=200)
    assert main.main([]) == 0
    assert main.main([]) == 0
    assert len([c for c in responses.calls if c.request.method == "POST"]) == 1


@responses.activate
def test_open_watched_date_is_fetched_separately(checker_env, monkeypatch):
    monkeypatch.setenv("BMS_DATES", "20261218")
    mock_bms()
    responses.add(responses.GET, main.API_URL, json=load_fixture("open_20261217"),
                  match=[matchers.query_param_matcher({"dateCode": "20261218"}, strict_match=False)])
    assert main.main(["--dry-run"]) == 0
    assert len(responses.calls) == 2


@responses.activate
def test_movie_not_listed_waits(checker_env):
    mock_bms("not_listed")
    assert main.main([]) == 0
    state = json.loads(checker_env["state"].read_text(encoding="utf-8"))
    assert state["dates"][TODAY]["city"] == "NOT_LISTED"
    assert "no shows available" in state["notice"]


@pytest.mark.parametrize("status", [403, 500])
@responses.activate
def test_fetch_failure_exits_1_without_saving(checker_env, status):
    responses.add(responses.GET, main.API_URL, status=status)
    assert main.main([]) == 1
    assert not checker_env["state"].exists()


@responses.activate
def test_bot_check_page_is_a_failure(checker_env):
    responses.add(responses.GET, main.API_URL, body="<html>checking your browser</html>")
    assert main.main([]) == 1


@responses.activate
def test_email_failure_exits_1_and_retries_next_run(checker_env):
    mock_bms()
    responses.add(responses.POST, main.RESEND_URL, json={"name": "validation_error",
                  "message": "send to me@example.com not allowed"}, status=422)
    assert main.main([]) == 1
    assert not checker_env["state"].exists()

    responses.replace(responses.POST, main.RESEND_URL, json={"id": "2"}, status=200)
    assert main.main([]) == 0
    assert checker_env["state"].exists()


@responses.activate
def test_email_error_log_hides_body(checker_env, capsys):
    mock_bms()
    responses.add(responses.POST, main.RESEND_URL, json={"name": "validation_error",
                  "message": "send to me@example.com not allowed"}, status=422)
    main.main([])
    out = capsys.readouterr().out
    assert "Resend HTTP 422 (validation_error)" in out
    assert "me@example.com" not in out


@responses.activate
def test_html_email_escapes_api_text(checker_env, monkeypatch):
    body = load_fixture("open_20261217")
    body["data"]["header"]["title"]["text"] = "<script>x</script>"
    responses.add(responses.GET, main.API_URL, json=body)
    responses.add(responses.POST, main.RESEND_URL, json={"id": "1"}, status=200)
    assert main.main([]) == 0
    html = json.loads(next(c.request.body for c in responses.calls if c.request.method == "POST"))["html"]
    assert "<script>" not in html and "&lt;script&gt;" in html


@responses.activate
def test_dry_run_neither_emails_nor_saves(checker_env, monkeypatch):
    monkeypatch.setenv("RESEND_API_KEY", "")
    mock_bms()
    assert main.main(["--dry-run"]) == 0
    assert all(c.request.method == "GET" for c in responses.calls)
    assert not checker_env["state"].exists()
