# BMS Ticket Notifier: Aashirvad Cineplexx, Thodupuzha

Emails you through [Resend](https://resend.com) when booking opens at **Aashirvad Cineplexx, Thodupuzha** for the
dates you pick, then about new shows and returning seats. A checker runs every 30 minutes on GitHub Actions.
A private [Streamlit](https://streamlit.io) control panel lets you pick the movie and dates and start or stop alerts.

The region (Thodupuzha, `THOD`) and the theatre (venue code `ASCT`) are fixed in `main.py`.

## How it works

```
Control panel (Streamlit) ──GitHub API──► repo variables + workflow on/off
                                                   │
                          every 30 min ◄───────────┘
Checker (GitHub Actions) ──► BookMyShow ──► email (Resend) ──► bms_state.json committed
```

For each selected date, the checker:

| Situation | Email |
|-----------|-------|
| The date already has shows the first time it's checked | **Already open**, with the shows |
| A date with no shows gets its first show | **Booking open**, with the shows |
| An open date gets a new show | **New show** |
| A sold-out seat category on an open date has seats again | **Seats back** |

- If you pick time periods, only shows in those periods count.
- Changing the movie starts fresh. Dates that already have shows then get an "Already open" email.
- When every selected date has passed, the checker turns itself off.

GitHub starts scheduled runs on a best-effort basis, so an email can arrive 30+ minutes after booking opens.

## When a run fails

A run fails (and GitHub emails you, if failure notifications are on) when:
- the settings are invalid,
- BookMyShow can't be reached or blocks the request, or
- the email can't be sent.

On failure nothing is saved, so the next run retries.
Turn on failure emails under **your GitHub profile → Settings → Notifications → Actions**.

## Setup

### 1. Resend secrets for the checker

In the repo, open **Settings → Secrets and variables → Actions → Secrets** and add:

| Secret | Description |
|--------|-------------|
| `RESEND_API_KEY` | API key from [resend.com](https://resend.com) |
| `RESEND_TO_EMAIL` | One address that receives alerts |
| `RESEND_FROM_EMAIL` | Optional. An address on a domain you verified in Resend. Without it, `onboarding@resend.dev` is used, which Resend only delivers to your own Resend account email. |

You don't need to set any variables by hand. The control panel manages `BMS_URL`, `BMS_DATES` and `BMS_TIME`.
Delete any of these older variables if they exist: `BMS_THEATRE`, `BMS_VENUE_CODE`, `BMS_REGION_CODE`, `BMS_LAT`,
`BMS_LON`, `BMS_GEOHASH`.

### 2. A GitHub token for the control panel

1. Go to **GitHub → your profile → Settings → Developer settings → Personal access tokens → Fine-grained tokens →
   Generate new token**.
2. Set **Expiration** to, for example, 90 days. When it expires, the panel shows "token expired or invalid". Create a
   new token and replace it in the Streamlit secrets.
3. Under **Repository access**, choose **Only select repositories** and select this repo.
4. Under **Repository permissions**, set exactly these:
   - **Actions:** Read and write (turn the checker on and off, start a check, read run results)
   - **Variables:** Read and write (save the movie, dates and times)
   - **Contents:** Read-only (read `bms_state.json`)
5. Generate the token and copy it. It can't read your Resend secret.

### 3. Deploy the control panel on Streamlit Community Cloud

1. Sign in at [share.streamlit.io](https://share.streamlit.io) with GitHub and choose **Create app → Deploy a public
   app from GitHub** (you'll make it private below).
2. Set **Repository** to this repo, **Branch** to `main`, and **Main file path** to `ui/app.py`.
3. Open **Advanced settings**. Pick Python 3.12 or newer, and paste into **Secrets**:
   ```toml
   GITHUB_TOKEN = "github_pat_..."
   GITHUB_REPO  = "your-user/bms-ticket-notifier"
   ```
4. Deploy. Streamlit installs `ui/requirements.txt`.
5. **Make the app private right away.** An app deployed from a public repo is public by default, and anyone with the
   link could change or stop your alerts. Open **App settings → Sharing**, choose
   **Only specific people can view this app**, and invite only your own email. Free accounts can have one private app.
6. Check: open the app link in a private browser window. Streamlit should ask you to sign in.

Streamlit puts apps to sleep after a period without visits. Opening the link wakes the app. The checker keeps running
on GitHub either way.

### 4. Use it

1. Paste the movie's **Thodupuzha** page, e.g. `https://in.bookmyshow.com/movies/thodupuzha/<movie>/buytickets/ET00123456`.
2. Click the dates you want (up to 7 in the next 30 days) and optionally the show times.
3. Press **Start notifying**. This saves your choices, turns the checker on and runs a check right away.
   - For a date that is already open, the "Already open" email arrives within a few minutes.
   - Other dates show **Waiting for booking** until their first show appears.
4. **Save changes** updates the choices while the checker is on.
5. **Stop notifying** turns the checker off.
6. **Run check now** starts a check without waiting for the schedule.

## Local development

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync                 # includes dev tools: pytest, responses, streamlit
uv run pytest           # all tests; no real network calls

# Checker: fetch and print without emailing or touching bms_state.json
export BMS_URL="https://in.bookmyshow.com/movies/thodupuzha/<movie>/buytickets/ET00123456"
export BMS_DATES="20261219,20261220"
uv run main.py --dry-run

# Control panel: put GITHUB_TOKEN and GITHUB_REPO in .streamlit/secrets.toml (git-ignored)
uv run streamlit run ui/app.py

# GitHub API check from the terminal
GITHUB_TOKEN=... GITHUB_REPO=your-user/bms-ticket-notifier uv run python -m ui.github_api status
```

`tests/fixtures` holds real BookMyShow responses captured on 17 Dec 2026, and the tests pin "today" to that date.

## Caveats

- This uses BookMyShow's internal website API. It is undocumented and can change, or block automated clients, without
  notice. Automated access may be against BookMyShow's terms of use.
- `bms_state.json` is committed to the repo. In a public repo, the watched movie and its showtimes are visible to
  anyone.
- In a private repo, every run counts toward GitHub's free 2,000 Actions minutes a month, at a minimum of 1 minute per
  run. Checking every 30 minutes uses about 1,440 minutes a month.
