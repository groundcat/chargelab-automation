"""Headless-browser automation of the ChargeID (EVStart) charging flow."""

import logging
import os
import re
import time
from dataclasses import dataclass

from playwright.sync_api import sync_playwright

import emailer

log = logging.getLogger("charger")

BASE_URL = os.environ["CHARGEID_BASE_URL"].rstrip("/")
CHARGER_ID = os.environ["CHARGEID_CHARGER_ID"]
CHARGER_URL = f"{BASE_URL}/{CHARGER_ID}"
LOGIN_URL = f"{BASE_URL}/login?charger={CHARGER_ID.upper()}"
LOGIN_EMAIL = os.environ["CHARGEID_LOGIN_EMAIL"]

STATE_PATH = os.environ.get("BROWSER_STATE_PATH", "/data/browser_state.json")
SCREENSHOT_PATH = os.path.join(os.path.dirname(STATE_PATH) or ".",
                               "last_failure.png")

# Attempts for the whole flow; only failures marked retryable are retried.
MAX_ATTEMPTS = 2
# The site gives 90 s to plug in; allow extra time for the charger to report.
SESSION_START_TIMEOUT = 180

# Headless Chromium advertises itself as "HeadlessChrome/...", which sites
# can flag as a bot. Present a regular Chrome UA instead.
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36")


@dataclass
class Result:
    status: str          # "started", "already_active" or "already_complete"
    summary: str         # one-line, human readable
    session_url: str = ""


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


# Page states, recognised from the (English) text the site renders.
_TEXT_STATES = [
    ("login_required", ("You must be logged in", "Log in to start charging")),
    ("idle", ("Time to move your vehicle", "Idle fees are in effect")),
    ("plug_in", ("Ensure your vehicle is plugged in",)),
    ("timed_out", ("Session timed out",)),
    ("pending_elsewhere", ("A session is already pending",)),
    ("start_failed", ("Unable to start session", "Session failed")),
    ("payment_failed", ("Transaction failed",)),
    ("session_complete", ("Session complete",)),
    ("active_elsewhere", ("You have an active session",)),
    ("needs_payment", ("Add a payment method to start charging",)),
    ("no_access", ("Access required",)),
    ("out_of_service", ("Charger out of service",)),
]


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


def _classify(page):
    """Return a short name for what the charger page currently shows."""
    if "/login" in page.url:
        return "login_required"
    if _visible(page.get_by_role("button", name="Stop", exact=True)):
        return "charging"
    text = _page_text(page)
    for state, markers in _TEXT_STATES:
        if any(m in text for m in markers):
            return state
    if "Running total" in text:
        return "charging"
    start = page.get_by_role("button", name="Start session", exact=True)
    if _visible(start):
        return "ready" if start.first.is_enabled() else "start_disabled"
    if "Select a port" in text:
        return "select_port"
    if "Out of order" in text:
        return "out_of_service"
    if _visible(page.get_by_role("link", name="Log in", exact=True)) or \
            _visible(page.get_by_role("button", name="Log in", exact=True)):
        return "login_required"
    return None


def _wait_for_state(page, timeout=30):
    """Poll until the page shows a recognisable state (or time runs out)."""
    deadline = time.time() + timeout
    while True:
        state = _classify(page)
        if state or time.time() > deadline:
            return state
        page.wait_for_timeout(1000)


def _open_charger(page):
    log.info("Opening %s", CHARGER_URL)
    page.goto(CHARGER_URL, wait_until="domcontentloaded", timeout=60000)
    return _wait_for_state(page)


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
            "The ChargeID login page did not ask for a verification code "
            "after the email address was entered.",
            "This is usually a temporary glitch on the ChargeID site. "
            "Trigger the webhook again in a few minutes.",
            retryable=True, key="login_no_code_prompt")

    log.info("Verification code requested, polling inbox...")
    code = emailer.wait_for_code(baseline, timeout=180)
    if not code:
        raise ChargeError(
            "The login verification code email never arrived (waited 3 "
            "minutes).",
            "Check that the mailbox is receiving ChargeID emails and that "
            "the IMAP settings in .env are correct.",
            retryable=True, key="login_code_missing")
    log.info("Got verification code %s", code)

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
                "Trigger the webhook again to request a fresh code.",
                retryable=True, key="login_code_rejected")
        raise ChargeError(
            "Sign-in did not finish after the verification code was entered.",
            "Trigger the webhook again; if it keeps happening, the ChargeID "
            "login page may have changed.",
            retryable=True, key="login_incomplete")
    page.wait_for_timeout(2000)
    log.info("Login successful")


def _wait_for_session(page):
    """After Start (or with a pending start), wait until charging begins."""
    log.info("Waiting for the charger to recognise the vehicle...")
    deadline = time.time() + SESSION_START_TIMEOUT
    while time.time() < deadline:
        state = _classify(page)
        if state == "charging":
            log.info("Session started: %s", page.url)
            return Result("started", "Charging session started.", page.url)
        if state == "idle":
            # Session started, but the car isn't drawing power (likely full).
            return Result("already_complete",
                          "A session started, but the vehicle is not drawing "
                          "power — it is probably already fully charged.",
                          page.url)
        if state in ("timed_out", "start_failed", "payment_failed",
                     "pending_elsewhere", "out_of_service", "session_complete"):
            raise _state_error(state)
        page.wait_for_timeout(3000)
    raise ChargeError(
        f"Charging did not begin within {SESSION_START_TIMEOUT // 60} minutes "
        "of pressing Start.",
        "Make sure the connector is pushed in all the way, then trigger "
        "the webhook again.",
        key="start_timeout")


def _state_error(state):
    messages = {
        "timed_out": (
            "The charger did not detect the vehicle within the 90-second "
            "plug-in window.",
            "Make sure the connector is pushed in all the way, then trigger "
            "the webhook again."),
        "start_failed": (
            "ChargeID reported that it was unable to start a session on "
            "this charger.",
            "This is often temporary. Try again in a few minutes; if it "
            "persists, the charger may need a reset by the site host."),
        "pending_elsewhere": (
            "ChargeID says a session start is already pending.",
            "Wait about 2 minutes and trigger the webhook again."),
        "payment_failed": (
            "ChargeID could not authorise the payment method on the account.",
            "Check the payment method in the ChargeID account."),
        "needs_payment": (
            "The ChargeID account has no payment method, so charging cannot "
            "start.",
            "Add a payment method at charge.id, then trigger again."),
        "no_access": (
            "This ChargeID account does not have access to the charger.",
            "Contact the site host to restore access."),
        "out_of_service": (
            "The charger is reported as out of service.",
            "Nothing to do on your side until the site host fixes it."),
        "active_elsewhere": (
            "The account already has an active session on a different "
            "charger.",
            "End that session first, then trigger again."),
        "start_disabled": (
            "The charger is not available to start a session right now (it "
            "may be in use by someone else or offline).",
            "Check the charger, then trigger again."),
        "select_port": (
            "The charger asks for a port to be selected, but no port is "
            "available.",
            "Check the charger, then trigger again."),
        "session_complete": (
            "The session ended right after it was started.",
            "Check the vehicle and connector, then trigger again."),
        "login_required": (
            "ChargeID still asked for a login after signing in.",
            "Trigger the webhook again; if it repeats, the login flow on "
            "the site may have changed."),
    }
    if state in messages:
        reason, advice = messages[state]
        retryable = state in ("start_failed", "login_required")
        return ChargeError(reason, advice, retryable=retryable, key=state)
    return ChargeError(
        "The charger page did not show anything recognisable (it may not "
        "have loaded, or the ChargeID site changed).",
        "Trigger the webhook again. If it keeps happening, the automation "
        "needs updating — see the attached screenshot.",
        retryable=True, key="unrecognised_page")


def _run(page, context):
    state = _open_charger(page)

    if state == "login_required":
        log.info("Not logged in, performing email-code login")
        _login(page)
        state = _open_charger(page)
        if state == "login_required":
            raise _state_error(state)
    else:
        log.info("Reusing saved login session")
    # Save state on every run: Cognito refreshes tokens silently, and
    # persisting the refreshed ones keeps the saved session valid.
    _save_state(context)

    # Leftover screens from a previous session: go back to the charger view.
    if state in ("session_complete", "timed_out", "start_failed",
                 "payment_failed"):
        log.info("Clearing leftover '%s' screen", state)
        for name in ("Back to charger", "Start over"):
            btn = page.get_by_role("button", name=name).or_(
                page.get_by_role("link", name=name))
            if _visible(btn):
                btn.first.click()
                page.wait_for_timeout(2000)
                break
        else:
            page.goto(CHARGER_URL, wait_until="domcontentloaded",
                      timeout=60000)
        state = _wait_for_state(page)

    if state == "charging":
        log.info("A charging session is already active")
        return Result("already_active",
                      "A charging session is already active — nothing new "
                      "was started.", page.url)
    if state == "idle":
        log.info("Charging already completed for the plugged-in vehicle")
        return Result("already_complete",
                      "Charging is already complete — the vehicle is fully "
                      "charged and still plugged in. No new session was "
                      "started.", page.url)
    if state == "plug_in":
        log.info("A session start is already pending")
        return _wait_for_session(page)

    if state == "select_port":
        port = page.locator("button[aria-pressed]:not([disabled])")
        if port.count():
            port.first.click()
            page.wait_for_timeout(1000)
            state = _classify(page)

    if state != "ready":
        raise _state_error(state)

    page.get_by_role("button", name="Start session", exact=True).click()
    log.info("Clicked Start session")
    return _wait_for_session(page)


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
                else:
                    log.exception("Unexpected error during charging flow")
                    err = ChargeError(
                        "The automation hit an unexpected error while using "
                        f"the ChargeID site ({_short(exc)}).",
                        "Trigger the webhook again. If it keeps happening, "
                        "check the server logs and the attached screenshot.",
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
            # A stale or corrupted saved session is a common cause of
            # trouble, so the retry starts from a clean login.
            use_saved_state = False
            time.sleep(10)
