"""Start a ChargeID (EVStart) charging session.

A headless browser handles the passwordless login (and keeps the login
tokens fresh); charger state is then read and the session started through
the same JSON API the charge.id web app uses. Everything reported to the
user comes from what ChargeID returns — nothing is guessed about the car.
"""

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime

from playwright.sync_api import sync_playwright

import emailer

log = logging.getLogger("charger")

BASE_URL = os.environ["CHARGEID_BASE_URL"].rstrip("/")
CHARGER_ID = os.environ["CHARGEID_CHARGER_ID"]
CHARGER_NAME = CHARGER_ID.upper()
CHARGER_URL = f"{BASE_URL}/{CHARGER_ID}"
LOGIN_URL = f"{BASE_URL}/login?charger={CHARGER_NAME}"
LOGIN_EMAIL = os.environ["CHARGEID_LOGIN_EMAIL"]
API_URL = os.environ.get("CHARGEID_API_URL",
                         "https://api.chargelab.io").rstrip("/")

STATE_PATH = os.environ.get("BROWSER_STATE_PATH", "/data/browser_state.json")
SCREENSHOT_PATH = os.path.join(os.path.dirname(STATE_PATH) or ".",
                               "last_failure.png")

# Attempts for the whole flow; only failures marked retryable are retried.
MAX_ATTEMPTS = 2
# The site gives 90 s to plug in; allow extra time for the charger to report.
SESSION_START_TIMEOUT = 180
# How long to wait for an old, non-charging session to close after stopping.
OLD_SESSION_CLOSE_TIMEOUT = 20

# Error codes used by the ChargeID web app.
ERR_SESSION_PENDING = "ERR-CS-0008"
ERR_PAYMENT = "ERR-BP-0022"
FAILED_NO_VEHICLE = "FAILED_TO_RECEIVE_START_TRANSACTION_REQUEST"

# Charger support number, filled from the charger's ChargeID listing.
SUPPORT_PHONE = ""

# Headless Chromium advertises itself as "HeadlessChrome/...", which sites
# can flag as a bot. Present a regular Chrome UA instead.
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36")


@dataclass
class Result:
    status: str              # "started" or "already_charging"
    summary: str             # plain-language sentence(s) for the email
    session_id: str = ""

    @property
    def session_url(self):
        return f"{CHARGER_URL}?sessionId={self.session_id}" \
            if self.session_id else ""


class ChargeError(Exception):
    """A failure explained in plain language for the notification email."""

    def __init__(self, reason, advice="", retryable=False, key=None):
        super().__init__(reason)
        self.reason = reason
        self.advice = advice
        self.retryable = retryable
        # Stable identifier used to recognise repeats of the same problem.
        self.key = key or reason
        self.screenshot = None
        self.attempts = 1
        # True when ChargeID shows the car is verifiably not charging, so
        # the failure must be emailed even shortly after a successful start.
        self.car_not_charging = False


class ApiError(Exception):
    def __init__(self, status, code, message):
        super().__init__(f"HTTP {status} {code or ''} {message or ''}".strip())
        self.status = status
        self.code = code
        self.message = message


# ---------------------------------------------------------------- helpers

def _parse_time(value):
    try:
        return datetime.fromisoformat(re.sub(r"\[.*\]$", "", value or ""))
    except ValueError:
        return None


def _clock(value):
    t = _parse_time(value)
    return t.strftime("%-I:%M %p on %b %-d") if t else "an unknown time"


def _energy(session):
    return (session.get("runningTotals") or {}).get(
        "consumedEnergyKilowattHours") or 0.0


def _is_idle(session):
    """Mirrors the web app: the session exists but is no longer charging
    (a stop was requested, or the vehicle stopped drawing power)."""
    return (session.get("stopInitiated") is True
            or session.get("idleFeeStatus") in ("GRACE_PERIOD", "IMPOSED"))


def _page_text(page):
    try:
        return page.evaluate("() => document.body.innerText") or ""
    except Exception:
        return ""


def _visible(locator):
    try:
        return locator.first.is_visible()
    except Exception:
        return False


# ---------------------------------------------------------------- browser

def _access_token(context):
    for c in context.cookies():
        if c["name"].startswith("CognitoIdentityServiceProvider.") \
                and c["name"].endswith(".accessToken"):
            return c["value"]
    return None


def _needs_login(page):
    if "/login" in page.url:
        return True
    if "You must be logged in" in _page_text(page):
        return True
    return _visible(page.get_by_role("link", name="Log in", exact=True)) or \
        _visible(page.get_by_role("button", name="Log in", exact=True))


def _open_charger(page):
    """Load the charger page; this also lets the app refresh login tokens."""
    log.info("Opening %s", CHARGER_URL)
    page.goto(CHARGER_URL, wait_until="domcontentloaded", timeout=60000)
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass
    page.wait_for_timeout(2000)


def _save_state(context):
    """Persist cookies/localStorage so future runs can skip the login."""
    try:
        os.makedirs(os.path.dirname(STATE_PATH) or ".", exist_ok=True)
        context.storage_state(path=STATE_PATH)
    except Exception:
        log.warning("Could not persist browser state", exc_info=True)


def _login(page):
    """Perform the passwordless email-code login."""
    log.info("Logging in as %s", LOGIN_EMAIL)
    baseline = emailer.get_inbox_baseline()

    page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
    email_box = page.locator("#email-or-phone").or_(
        page.get_by_placeholder(re.compile("email", re.I)))
    email_box.first.fill(LOGIN_EMAIL, timeout=20000)
    page.get_by_role("button", name="Next", exact=True).click()

    code_box = page.locator("#verification-code").or_(
        page.get_by_placeholder(re.compile("code", re.I)))
    try:
        code_box.first.wait_for(timeout=30000)
    except Exception:
        raise ChargeError(
            "The ChargeID login page did not ask for a verification code.",
            "This is usually a temporary glitch on the ChargeID site. "
            "Trigger again in a few minutes.",
            retryable=True, key="login_no_code_prompt")

    log.info("Verification code requested, polling inbox...")
    code = emailer.wait_for_code(baseline, timeout=180)
    if not code:
        raise ChargeError(
            "The login verification code email never arrived (waited 3 "
            "minutes).",
            "Check that the mailbox is receiving ChargeID emails and that "
            "the IMAP settings are correct.",
            retryable=True, key="login_code_missing")
    log.info("Got verification code")

    code_box.first.fill(code)
    # The form submits by itself once a full-length code is typed; press
    # Verify only if it is still waiting.
    page.wait_for_timeout(2000)
    verify = page.get_by_role("button", name=re.compile(r"^(Verify|Sign in)$"))
    if _visible(code_box) and _visible(verify) and verify.first.is_enabled():
        try:
            verify.first.click(timeout=5000)
        except Exception:
            pass

    try:
        code_box.first.wait_for(state="detached", timeout=30000)
    except Exception:
        if "Invalid one time password" in _page_text(page):
            raise ChargeError(
                "ChargeID rejected the login verification code.",
                "Trigger again to request a fresh code.",
                retryable=True, key="login_code_rejected")
        raise ChargeError(
            "Sign-in did not finish after the verification code was entered.",
            "Trigger again; if it keeps happening, the ChargeID login page "
            "may have changed.",
            retryable=True, key="login_incomplete")
    page.wait_for_timeout(2000)
    log.info("Login successful")


# ---------------------------------------------------------------- API

class _Api:
    def __init__(self, context):
        self.context = context

    def call(self, method, path, body=None):
        token = _access_token(self.context)
        if not token:
            raise ApiError(401, None, "not logged in")
        resp = self.context.request.fetch(
            API_URL + path, method=method, timeout=30000,
            headers={"Authorization": f"Bearer {token}",
                     "Accept": "application/json",
                     "Content-Type": "application/json"},
            data=json.dumps(body) if body is not None else None)
        try:
            data = resp.json()
        except Exception:
            data = None
        if not resp.ok:
            data = data if isinstance(data, dict) else {}
            raise ApiError(resp.status,
                           data.get("code") or data.get("errorCode"),
                           data.get("message"))
        return data

    def charger(self):
        data = self.call(
            "GET", f"/core/v1/chargers?filter_eq[name]={CHARGER_NAME}"
                   "&role=DRIVER")
        for entity in data.get("entities") or []:
            if entity.get("name", "").upper() == CHARGER_NAME:
                return entity
        raise ChargeError(
            f"ChargeID has no charger named {CHARGER_NAME} for this account.",
            "Check CHARGEID_CHARGER_ID in the configuration.",
            key="charger_not_found")

    def open_sessions(self):
        data = self.call(
            "GET", "/core/v1/sessions?filter_eq[status]=CHARGING&role=DRIVER")
        return data.get("entities") or []

    def session(self, session_id):
        return self.call("GET", f"/core/v1/sessions/{session_id}?role=DRIVER")

    def start(self, charger_id, port_id):
        return self.call("POST", "/core/v1/sessions?role=DRIVER",
                         {"chargerId": charger_id, "portId": port_id})

    def stop(self, session_id):
        self.call("POST", f"/core/v1/sessions/{session_id}/stop?role=DRIVER")


# ---------------------------------------------------------------- flow

def _start_refused(err, old_session):
    """Turn a rejected start request into a plain explanation."""
    said = f' ChargeID said: "{err.message}"' if err.message else ""
    if err.code == ERR_SESSION_PENDING:
        return ChargeError(
            "ChargeID says a session start is already pending on this "
            "charger.",
            "Wait about 2 minutes and trigger again.",
            key="start_pending")
    if err.code == ERR_PAYMENT:
        return ChargeError(
            "ChargeID could not authorise the account's payment method."
            + said,
            "Check the payment method in the ChargeID account.",
            key="payment_failed")
    if old_session:
        e = ChargeError(
            "ChargeID refused to start a new session: the charger is still "
            "held by the previous session (started "
            f"{_clock(old_session.get('createTime'))}, "
            f"{_energy(old_session):.2f} kWh recorded), which is no longer "
            "charging. The automation asked ChargeID to end that session, "
            "but ChargeID did not release the charger." + said,
            "Unplug the connector from the car and plug it back in — that "
            "ends the stuck session on the charger itself — then trigger "
            "again. If it still fails, call charger support"
            + (f" at {SUPPORT_PHONE}" if SUPPORT_PHONE else "")
            + " and ask them to reset the charger.",
            key=f"start_refused_old_session:{err.code}")
        e.car_not_charging = True
        return e
    return ChargeError(
        "ChargeID refused to start a session." + said,
        "Try again in a few minutes.",
        retryable=err.status >= 500, key=f"start_refused:{err.code}")


def _close_old_session(api, session):
    """Stop a session that is no longer charging so a new one can start."""
    sid = session["sessionId"]
    log.info("Stopping non-charging session %s", sid)
    try:
        api.stop(sid)
    except ApiError as err:
        log.warning("ChargeID could not stop old session: %s", err)
    deadline = time.time() + OLD_SESSION_CLOSE_TIMEOUT
    while time.time() < deadline:
        try:
            current = api.session(sid)
        except ApiError:
            return
        if (current or {}).get("status", "").upper() != "CHARGING":
            log.info("Old session %s closed", sid)
            return
        time.sleep(5)
    log.info("Old session %s is still open; trying to start anyway", sid)


def _wait_for_session(api, session_id):
    log.info("Waiting for the charger to accept session %s...", session_id)
    deadline = time.time() + SESSION_START_TIMEOUT
    session = {}
    while time.time() < deadline:
        time.sleep(5)
        try:
            session = api.session(session_id) or {}
        except ApiError as err:
            log.warning("Polling session failed: %s", err)
            continue
        status = (session.get("status") or "").upper()
        if status == "CHARGING":
            log.info("Session %s is charging", session_id)
            return Result(
                "started",
                "ChargeID confirmed the new charging session is running.",
                session_id)
        if status == "FAILED":
            if session.get("failureCode") == FAILED_NO_VEHICLE:
                raise ChargeError(
                    "The charger could not connect to the vehicle within the "
                    "90-second plug-in window, so the session was cancelled.",
                    "Make sure the connector is pushed in all the way, then "
                    "trigger again.",
                    key="no_vehicle")
            raise ChargeError(
                "ChargeID reported that the session failed to start"
                + (f" ({session['failureCode']})."
                   if session.get("failureCode") else "."),
                "Try again in a few minutes.",
                key=f"session_failed:{session.get('failureCode')}")
        if status == "SUCCESSFUL":
            raise ChargeError(
                "The new session ended right after it started.",
                "Check that the connector is seated properly, then trigger "
                "again.",
                key="ended_immediately")
    raise ChargeError(
        f"The charger did not confirm the session within "
        f"{SESSION_START_TIMEOUT // 60} minutes (last status: "
        f"{session.get('status') or 'unknown'}).",
        "Check the charger, then trigger again.",
        key="start_unconfirmed")


def _run(page, context):
    _open_charger(page)
    if _needs_login(page) or not _access_token(context):
        log.info("Not logged in, performing email-code login")
        _login(page)
        _open_charger(page)
    else:
        log.info("Reusing saved login session")

    api = _Api(context)
    try:
        charger = api.charger()
    except ApiError as err:
        if err.status not in (401, 403):
            raise
        log.info("Saved login rejected by the API, logging in again")
        _login(page)
        _open_charger(page)
        charger = api.charger()
    # Save state on every run: Cognito refreshes tokens silently, and
    # persisting the refreshed ones keeps the saved session valid.
    _save_state(context)

    if charger.get("userHasAccess") is False:
        raise ChargeError(
            "This ChargeID account does not have access to the charger.",
            "Contact the site host to restore access.", key="no_access")
    if charger.get("maintenanceFlag"):
        raise ChargeError(
            "ChargeID lists the charger as out of service.",
            "Nothing can be started until the site host fixes it.",
            key="out_of_service")

    global SUPPORT_PHONE
    SUPPORT_PHONE = charger.get("contactInfo") or SUPPORT_PHONE
    charger_id = charger["chargerId"]
    sessions = api.open_sessions()
    here = [s for s in sessions if s.get("chargerId") == charger_id]
    elsewhere = [s for s in sessions if s.get("chargerId") != charger_id]

    running = [s for s in here if not _is_idle(s)]
    if running:
        s = running[0]
        log.info("Session %s is already charging", s["sessionId"])
        return Result(
            "already_charging",
            "ChargeID shows a session already charging on this charger "
            f"(started {_clock(s.get('createTime'))}, "
            f"{_energy(s):.2f} kWh delivered so far), so no new session "
            "was needed.",
            s["sessionId"])
    if elsewhere and not here:
        raise ChargeError(
            "The account already has an open session on a different charger, "
            "and ChargeID allows only one at a time.",
            "End that session in the ChargeID app, then trigger again.",
            key="active_elsewhere")

    old = here[0] if here else None
    if old:
        log.info("Session %s is open but not charging; replacing it",
                 old["sessionId"])
        _close_old_session(api, old)

    ports = charger.get("ports") or []
    if not ports:
        raise ChargeError("ChargeID lists no ports for this charger.",
                          "Check the charger in the ChargeID app.",
                          key="no_ports")
    port = next((p for p in ports
                 if (p.get("status") or "").lower() == "available"), None)
    if port is None and not old:
        statuses = ", ".join(sorted({p.get("status") or "unknown"
                                     for p in ports}))
        raise ChargeError(
            f"The charger is not available (ChargeID status: {statuses}). "
            "It may be in use by another driver or offline.",
            "Check the charger, then trigger again.",
            key=f"unavailable:{statuses}")
    port = port or ports[0]

    log.info("Starting session on %s port %s", CHARGER_NAME, port["portId"])
    try:
        started = api.start(charger_id, port["portId"])
    except ApiError as err:
        raise _start_refused(err, old) from err
    return _wait_for_session(api, started["sessionId"])


def _short(exc):
    first = (str(exc).strip().splitlines() or [""])[0]
    return f"{type(exc).__name__}: {first}"[:200]


def _attempt(use_saved_state):
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            context_args = {"user_agent": USER_AGENT, "locale": "en-US"}
            if use_saved_state and os.path.exists(STATE_PATH):
                context_args["storage_state"] = STATE_PATH
                log.info("Loaded saved login state from %s", STATE_PATH)
            context = browser.new_context(**context_args)
            page = context.new_page()
            try:
                return _run(page, context)
            except Exception as exc:
                if isinstance(exc, ChargeError):
                    err = exc
                elif isinstance(exc, ApiError):
                    log.error("ChargeID API error: %s", exc)
                    err = ChargeError(
                        "ChargeID returned an error while checking the "
                        "charger" + (f': "{exc.message}"' if exc.message
                                     else f" (HTTP {exc.status})."),
                        "Trigger again in a few minutes.",
                        retryable=True, key=f"api:{exc.status}:{exc.code}")
                else:
                    log.exception("Unexpected error during charging flow")
                    err = ChargeError(
                        "The automation hit an unexpected error "
                        f"({_short(exc)}).",
                        "Trigger again. If it keeps happening, check the "
                        "server logs.",
                        retryable=True, key=f"unexpected:{type(exc).__name__}")
                try:
                    page.screenshot(path=SCREENSHOT_PATH, full_page=True)
                    err.screenshot = SCREENSHOT_PATH
                except Exception:
                    log.warning("Could not save failure screenshot")
                if err is exc:
                    raise
                raise err from exc
            finally:
                context.close()
        finally:
            browser.close()


def start_charging_session():
    """Run the full flow, retrying transient failures.

    Returns a Result; raises ChargeError with a plain-language explanation.
    """
    use_saved_state = True
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            return _attempt(use_saved_state)
        except ChargeError as err:
            err.attempts = attempt
            if not err.retryable or attempt == MAX_ATTEMPTS:
                raise
            log.warning("Attempt %d failed (%s); retrying with a fresh login",
                        attempt, err.reason)
            use_saved_state = False
            time.sleep(10)
