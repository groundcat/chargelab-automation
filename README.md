# ChargeID Charging Webhook

A webhook service that starts an EV charging session on a ChargeID (EVStart)
charger. On a GET request with the correct secret it:

1. Opens `CHARGEID_BASE_URL/CHARGEID_CHARGER_ID` (e.g. `https://charge.id/<charger-id>`)
   in a headless Chrome browser
2. Logs in if needed with the passwordless email flow — enters the login
   email, polls the inbox over IMAP for the one-time verification code (5–6
   digits, parsed from the email body regardless of wording), and submits it.
   The code email is deleted afterwards so they don't accumulate.
3. Reads the charger and the account's open sessions from the same ChargeID
   API the web app uses, and **starts a session whenever one is not actually
   charging** (see below). It then waits until ChargeID confirms the session
   is charging (the charger gives ~90 s to detect the vehicle).
4. Emails a short plain-language result via SMTP: session started, session
   already running, or what went wrong and what to do about it. Failure
   emails include a screenshot of the charger page instead of raw page text
   or Python tracebacks; technical details stay in the server log.

The emails only report what ChargeID itself says. The service has no access
to the vehicle, so it never claims anything about the battery (e.g. "fully
charged").

Transient failures (login hiccups, ChargeID server errors) are retried once
automatically with a fresh login.

## Fewer repeat emails

Phone automations (e.g. an iOS Shortcut on joining Wi-Fi or arriving at a
location) can fire repeatedly. To avoid spam without hiding anything new:

- **Each charging session is reported once.** Re-triggering while the same
  session is still charging sends no further email; a new session always does.
- If a session **started successfully within the last 6 hours**, later
  failures are not emailed.
- The **same failure** (same reason) is emailed at most once per hour.

Both windows are configurable, and the bookkeeping is kept in
`notify_state.json` next to the browser state, so it survives restarts.

## Login session reuse

The email-code login is only performed when necessary. After each run the
browser's login state (AWS Cognito tokens in cookies/localStorage) is saved
to `BROWSER_STATE_PATH` (default `/data/browser_state.json`, kept on a Docker
volume so it survives container restarts). Every run loads that state first
and checks whether the site still asks to log in:

- **Still logged in** → the whole email round-trip is skipped and the flow
  takes only a few seconds.
- **Session expired / first run** → the full email-code login runs once, and
  the fresh state is saved for next time.

The state is re-saved after every run — including login-skipped ones — so
silently refreshed Cognito tokens are captured and the saved session stays
valid indefinitely with regular use.

## Endpoints

| Endpoint | Description |
|---|---|
| `GET /webhook?secret=...` (also `GET /?secret=...`) | Trigger the charging flow. Returns `202` immediately; the result arrives by email. `401` on bad secret, `409` if a run is already in progress, `429` if within the configured cooldown window. |
| `GET /health` | Liveness check. |

## Charger states handled

- **Available** → starts a session and waits for ChargeID to confirm it
- **Session actively charging on this charger** → reports it (once), starts
  nothing
- **Session open but no longer charging** (the web app's "Time to move your
  vehicle" screen, e.g. after an interruption) → stops that stale session and
  starts a new one. If ChargeID refuses, the email says so and quotes its
  reason.
- **Vehicle not detected** within the plug-in window → reported
- **Out of service, no access, payment problems, charger in use, open session
  on another charger** → reported with a plain explanation

## Configuration

All settings come from `.env` (see the file in this repo):

- `WEBHOOK_PORT`, `WEBHOOK_SECRET`
- `WEBHOOK_COOLDOWN_MINUTES` (optional, default 0 = off) — repeat requests
  within this many minutes of the last successful trigger are ignored with a
  `429`, protecting against accidental double clicks. A failed run resets the
  cooldown so you can retry immediately.
- `CHARGEID_BASE_URL`, `CHARGEID_CHARGER_ID`, `CHARGEID_LOGIN_EMAIL`
- `LOGIN_EMAIL_HOST`, `LOGIN_EMAIL_USERNAME`, `LOGIN_EMAIL`,
  `LOGIN_EMAIL_PASSWORD`, `LOGIN_EMAIL_SECURE_IMAP_PORT` (993),
  `LOGIN_EMAIL_SECURE_SMTP_PORT` (587)
- `TIMEZONE` (used for timestamps in result emails)
- `BROWSER_STATE_PATH` (optional, default `/data/browser_state.json`) — where
  the reusable login session is stored
- `EMAIL_SUPPRESS_AFTER_SUCCESS_HOURS` (optional, default 6) — don't email
  failures this soon after a successful start
- `EMAIL_REPEAT_MINUTES` (optional, default 60) — minimum gap between
  identical emails

## Deploy (VPS)

```bash
docker compose up -d --build
```

or with plain Docker:

```bash
docker build -t chargeid-webhook .
docker run -d --name chargeid-webhook --restart unless-stopped \
  --env-file .env -p 80:80 -v chargeid-data:/data chargeid-webhook
```

Then trigger with:

```bash
curl "http://YOUR_VPS/webhook?secret=YOUR_WEBHOOK_SECRET"
```

## Local development

```bash
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
./venv/bin/playwright install chromium
BROWSER_STATE_PATH=/tmp/chargeid_state.json WEBHOOK_PORT=8080 ./venv/bin/python app.py
```

## Files

- [app.py](app.py) — Flask webhook server (secret check, single-run lock,
  background thread, result email dispatch)
- [charger.py](charger.py) — Playwright automation of the EVStart flow
- [emailer.py](emailer.py) — IMAP code polling (only reads messages that
  arrived after the code was requested) and SMTP result notifications
