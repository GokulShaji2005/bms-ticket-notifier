"""
Control panel for the BMS ticket checker (Aashirvad Cineplexx, Thodupuzha).

Pick a movie and dates, press "Start notifying", and the GitHub Actions
checker emails you when booking opens for those dates (and about new shows
or returning seats after that). Settings live in GitHub repo variables;
the app never talks to BookMyShow itself.

Run locally:   uv run streamlit run ui/app.py
Secrets (.streamlit/secrets.toml locally, or the app's Secrets on
Streamlit Community Cloud):
    GITHUB_TOKEN  = "github_pat_..."              # fine-grained, this repo only
    GITHUB_REPO   = "owner/bms-ticket-notifier"
    GITHUB_BRANCH = "main"                        # optional
    WORKFLOW_FILE = "bms-checker.yml"             # optional
"""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import streamlit as st  # noqa: E402

import main as checker  # noqa: E402
from ui import github_api  # noqa: E402

DATE_WINDOW_DAYS = 30
PERIOD_LABELS = {
    "morning": "Morning (6 AM – 12 PM)",
    "afternoon": "Afternoon (12 – 4 PM)",
    "evening": "Evening (4 – 7 PM)",
    "night": "Night (7 PM – 6 AM)",
}
RESULT_LABELS = {
    "success": "✅ OK",
    "failure": "❌ Failed",
    "cancelled": "⛔ Cancelled",
    "timed_out": "⌛ Timed out",
    "in_progress": "🔄 Running",
    "queued": "⏳ Queued",
}
SETUP_HELP = """
Add these secrets (Streamlit Cloud: **App settings → Secrets**; locally:
`.streamlit/secrets.toml`):

```toml
GITHUB_TOKEN = "github_pat_..."
GITHUB_REPO  = "your-user/bms-ticket-notifier"
```

The token must be a **fine-grained** token limited to this repository with
**Variables: read and write**, **Actions: read and write** and
**Contents: read-only**. See the README for step-by-step instructions.
"""


# ──────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────
def secret(name, default=None):
    try:
        value = st.secrets.get(name, default)
    except Exception:  # no secrets file at all
        value = default
    return str(value).strip() if value else default


def fmt_utc(stamp):
    """GitHub's '2026-12-17T04:00:00Z' -> '17 Dec, 09:30 AM' (IST)."""
    try:
        dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        return dt.astimezone(checker.IST).strftime("%d %b, %I:%M %p")
    except (AttributeError, ValueError):
        return stamp or "?"


def fmt_local(stamp):
    """The checker's '2026-12-17T10:00+05:30' -> '17 Dec, 10:00 AM'."""
    try:
        dt = datetime.fromisoformat(stamp)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(checker.IST).strftime("%d %b, %I:%M %p")
    except (TypeError, ValueError):
        return stamp or "?"


def event_code_of(url):
    try:
        return checker.validate_bms_url(url)
    except ValueError:
        return ""


def get_client():
    token, repo = secret("GITHUB_TOKEN"), secret("GITHUB_REPO")
    if not token or not repo:
        st.error("Setup needed: the GITHUB_TOKEN and GITHUB_REPO secrets are missing.")
        st.markdown(SETUP_HELP)
        st.stop()
    try:
        return github_api.GitHubClient(
            token, repo,
            workflow_file=secret("WORKFLOW_FILE", "bms-checker.yml"),
            branch=secret("GITHUB_BRANCH", "main"),
        )
    except github_api.GitHubError as e:
        st.error(f"Setup problem: {e}")
        st.stop()


@st.cache_data(ttl=60, show_spinner="Loading from GitHub…")
def load_overview(_client, repo):
    """Everything the page shows, cached for 60 s. `repo` is the cache key;
    the client itself is not hashed."""
    return {
        "workflow": _client.get_workflow_state(),
        "vars": _client.get_variables(),
        "runs": _client.recent_runs(5),
        "state": _client.read_state_file(),
    }


def run_action(fn, success_message):
    try:
        fn()
    except github_api.GitHubError as e:
        st.session_state["flash"] = ("error", f"Could not finish: {e}")
    else:
        st.session_state["flash"] = ("success", success_message)
    load_overview.clear()
    st.rerun()


# ──────────────────────────────────────────────────────────────────────
# Page
# ──────────────────────────────────────────────────────────────────────
st.set_page_config(page_title="Ticket alerts · Aashirvad Thodupuzha", page_icon="🎟️")
st.title("🎟️ Ticket alerts")
st.caption(checker.THEATRE_NAME)

client = get_client()
try:
    overview = load_overview(client, client.repo)
except github_api.GitHubError as e:
    st.error(f"Could not load from GitHub. {e}")
    st.stop()

flash = st.session_state.pop("flash", None)
if flash:
    getattr(st, flash[0])(flash[1])

variables = overview["vars"]
workflow = overview["workflow"]
active = workflow == "active"
today = checker.today_ist()
saved_dates = [d for d in variables.get("BMS_DATES", "").split(",") if d.strip()]
future_dates, _ = checker.parse_watch_dates(variables.get("BMS_DATES", ""), today)
saved_periods = [p.strip() for p in variables.get("BMS_TIME", "").split(",")
                 if p.strip() in checker.TIME_PERIODS]

# ── Status ────────────────────────────────────────────────────────────
if active:
    st.success("🟢 **Notifying** — checking every 30 minutes")
elif workflow == "disabled_inactivity":
    st.warning("⚠️ **Turned off by GitHub** after 60 days without repository "
               "activity. Press **Start notifying** to turn it back on.")
elif saved_dates and not future_dates:
    st.info("⏹️ **Stopped: all dates have passed.** Pick new dates and press "
            "**Start notifying**.")
else:
    st.info("⏸️ **Stopped**")

if active:
    stop_col, run_col, _ = st.columns([1, 1, 2])
    if stop_col.button("Stop notifying", key="stop"):
        run_action(client.disable_workflow, "Stopped. No more checks or emails until you start again.")
    if run_col.button("Run check now", key="run_now"):
        run_action(client.run_now, "Check started. It usually finishes within a couple of minutes.")

# ── What to watch ─────────────────────────────────────────────────────
st.subheader("What to watch")
start = datetime.strptime(today, "%Y%m%d")
date_options = sorted(
    {(start + timedelta(days=i)).strftime("%Y%m%d") for i in range(DATE_WINDOW_DAYS)}
    | set(future_dates)
)

with st.form("watch"):
    url = st.text_input(
        "Movie page on BookMyShow (Thodupuzha)",
        value=variables.get("BMS_URL", ""),
        key="url",
        placeholder="https://in.bookmyshow.com/movies/thodupuzha/<movie>/buytickets/ET00…",
    )
    dates = st.multiselect(
        f"Dates (up to {checker.MAX_DATES})",
        date_options,
        default=future_dates,
        key="dates",
        format_func=checker.fmt_date,
        max_selections=checker.MAX_DATES,
        placeholder="Click the dates you want alerts for",
    )
    periods = st.multiselect(
        "Show times (leave empty for any time)",
        list(checker.TIME_PERIODS),
        default=saved_periods,
        key="periods",
        format_func=PERIOD_LABELS.get,
    )
    st.caption("You get an email when a date opens for booking at Aashirvad "
               "(or right away if it's already open), then for new shows and "
               "returning seats. Changing the movie starts fresh.")
    submitted = st.form_submit_button(
        "Save changes" if active else "Start notifying", type="primary", key="submit")

if submitted:
    errors = []
    try:
        checker.validate_bms_url(url)
    except ValueError as e:
        errors.append(f"Movie page: {e}.")
    if not dates:
        errors.append("Pick at least one date. To stop alerts, use **Stop notifying**.")
    if errors:
        for message in errors:
            st.error(message)
    else:
        starting = not active

        def apply():
            client.set_variable("BMS_URL", checker.strip_url_date(url))
            client.set_variable("BMS_DATES", ",".join(sorted(dates)))
            if periods:
                client.set_variable("BMS_TIME", ",".join(periods))
            else:
                client.delete_variable("BMS_TIME")  # GitHub rejects empty values
            if starting:
                client.enable_workflow()
                client.run_now()

        run_action(apply,
                   "Started. The first check is running now; you'll get an email "
                   "for any date that is already open." if starting else
                   "Saved. The next check uses these settings.")

# ── Date status ───────────────────────────────────────────────────────
st.subheader("Watched dates")
state = overview["state"]
current_event = event_code_of(variables.get("BMS_URL", ""))
state_ok = (state.get("version") == checker.STATE_VERSION
            and bool(current_event) and state.get("event_code") == current_event)
date_states = state.get("dates", {}) if state_ok else {}
shows_by_date = checker.group_shows(state.get("shows", {})) if state_ok else {}

last_ok = next((r for r in overview["runs"] if r["conclusion"] == "success"), None)
if state_ok:
    st.caption(f"{state.get('movie', current_event)} · as of the last successful "
               f"check{', ' + fmt_utc(last_ok['created_at']) if last_ok else ''}")
    if state.get("notice"):
        st.caption(f"BookMyShow says: {state['notice']}")

if not future_dates:
    st.caption("No upcoming dates selected.")
for d in future_dates:
    entry = date_states.get(d)
    if not entry:
        st.markdown(f"**{checker.fmt_date(d)}** — ⏳ Not checked yet")
    elif entry.get("status") == "open":
        st.markdown(f"**{checker.fmt_date(d)}** — ✅ Open since "
                    f"{fmt_local(entry.get('opened_at'))}")
    else:
        reason = checker.CITY_STATUS_TEXT.get(entry.get("city"), "")
        st.markdown(f"**{checker.fmt_date(d)}** — 🕒 Waiting for booking"
                    + (f" ({reason})" if reason else ""))

    rows = [
        {
            "Time": show["time"],
            "Screen": show["screen"],
            "Seats": c.get("cat"),
            "Price (₹)": c.get("price"),
            "Availability": checker.status_label(c.get("status"))[0].title(),
            "In your times": "Yes" if checker.in_periods(show["hhmm"], saved_periods) else "No",
        }
        for show in shows_by_date.get(d, [])
        for c in show["cats"]
    ]
    if rows:
        st.dataframe(rows, hide_index=True)

# ── Recent checks ─────────────────────────────────────────────────────
st.subheader("Recent checks")
if overview["runs"]:
    st.dataframe(
        [
            {
                "Started (IST)": fmt_utc(r["created_at"]),
                "Trigger": {"schedule": "Scheduled", "workflow_dispatch": "Manual"}.get(
                    r["event"], r["event"]),
                "Result": RESULT_LABELS.get(r["conclusion"] or r["status"],
                                            r["conclusion"] or r["status"]),
                "Log": r["url"],
            }
            for r in overview["runs"]
        ],
        hide_index=True,
        column_config={"Log": st.column_config.LinkColumn("Log", display_text="Open")},
    )
else:
    st.caption("No checks have run yet.")

if st.button("Refresh", key="refresh"):
    load_overview.clear()
    st.rerun()
