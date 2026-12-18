"""Webhook server: GET with the correct secret triggers the charging flow."""

import hmac
import json
import logging
import os
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("webhook")

from flask import Flask, jsonify, request  # noqa: E402

import charger  # noqa: E402
import emailer  # noqa: E402

WEBHOOK_PORT = int(os.environ.get("WEBHOOK_PORT", "80"))
WEBHOOK_SECRET = os.environ["WEBHOOK_SECRET"]
TZ = ZoneInfo(os.environ.get("TIMEZONE", "UTC"))
# Requests arriving within this many minutes of the last successful trigger
# are ignored, so an accidental double click can't start a duplicate flow.
# 0 (the default) disables the cooldown.
COOLDOWN_MINUTES = float(os.environ.get("WEBHOOK_COOLDOWN_MINUTES", "0"))
# No failure email is sent if a session started successfully within this
# many hours (the car is most likely charging or charged already).
SUPPRESS_AFTER_SUCCESS_HOURS = float(
    os.environ.get("EMAIL_SUPPRESS_AFTER_SUCCESS_HOURS", "6"))
# An identical result (same outcome/failure reason) is emailed at most once
# per this many minutes.
REPEAT_EMAIL_MINUTES = float(os.environ.get("EMAIL_REPEAT_MINUTES", "60"))
NOTIFY_STATE_PATH = os.environ.get(
    "NOTIFY_STATE_PATH",
    os.path.join(os.path.dirname(charger.STATE_PATH) or ".",
                 "notify_state.json"))

app = Flask(__name__)

# Only one charging flow at a time; repeated webhook calls while a run is in
# progress are rejected instead of piling up browser sessions.
_run_lock = threading.Lock()
_notify_lock = threading.Lock()
_last_trigger = 0.0


def _now():
    return datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S %Z")


def _load_notify_state():
    try:
        with open(NOTIFY_STATE_PATH) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except Exception:
        log.warning("Could not read %s, starting fresh", NOTIFY_STATE_PATH)
        return {}


def _save_notify_state(state):
    try:
        os.makedirs(os.path.dirname(NOTIFY_STATE_PATH) or ".", exist_ok=True)
        with open(NOTIFY_STATE_PATH, "w") as f:
            json.dump(state, f)
    except Exception:
        log.warning("Could not write %s", NOTIFY_STATE_PATH, exc_info=True)


def _fmt(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d %H:%M %Z")


def _should_email(state, key, is_failure, session_id, urgent=False):
    """Decide whether this outcome is worth an email; returns (bool, why)."""
    now = time.time()
    if session_id:
        # Session outcomes are deduplicated per session: a new session is
        # always news, the same session is never reported twice.
        if session_id in state.get("emailed_sessions", {}):
            return False, "this charging session was already reported"
        return True, ""
    last_success = state.get("last_success", 0)
    # The post-success quiet period only hides failures that could be
    # harmless; it never hides a confirmed "car is not charging".
    if (is_failure and not urgent
            and now - last_success < SUPPRESS_AFTER_SUCCESS_HOURS * 3600):
        return False, (f"a session already started successfully at "
                       f"{_fmt(last_success)}")
    if (state.get("last_email_key") == key
            and now - state.get("last_email_at", 0)
            < REPEAT_EMAIL_MINUTES * 60):
        return False, "the same result was already emailed recently"
    return True, ""


def _notify(key, subject, body, is_failure=False, attachment=None,
            session_id=None, urgent=False):
    with _notify_lock:
        state = _load_notify_state()
        send, why = _should_email(state, key, is_failure, session_id, urgent)
        if not send:
            log.info("Email suppressed (%s): %s", why, subject)
            return
        if emailer.send_result(subject, body, attachment=attachment):
            now = time.time()
            state["last_email_key"] = key
            state["last_email_at"] = now
            if session_id:
                # Each session is reported once; forget entries after a week.
                sessions = {sid: ts for sid, ts in
                            state.get("emailed_sessions", {}).items()
                            if now - ts < 7 * 86400}
                sessions[session_id] = now
                state["emailed_sessions"] = sessions
            _save_notify_state(state)


def _record_success():
    with _notify_lock:
        state = _load_notify_state()
        state["last_success"] = time.time()
        _save_notify_state(state)


def _run_flow():
    started = _now()
    try:
        result = charger.start_charging_session()
        log.info("Flow completed: %s", result.summary)
        if result.status == "started":
            _record_success()
        subjects = {
            "started": "Charging session started",
            "already_charging": "Charging session already running",
        }
        lines = [result.summary, "",
                 f"Charger: {charger.CHARGER_NAME}",
                 f"Requested: {started}",
                 f"Finished: {_now()}"]
        if result.session_url:
            lines.append(f"Session: {result.session_url}")
        _notify(result.status, f"[ChargeID] {subjects[result.status]}",
                "\n".join(lines), session_id=result.session_id)
    except Exception as exc:
        # A failed run should not hold the cooldown — allow immediate retry.
        global _last_trigger
        _last_trigger = 0.0
        if isinstance(exc, charger.ChargeError):
            log.error("Flow failed: %s", exc.reason)
            err = exc
        else:
            log.exception("Flow failed unexpectedly")
            err = charger.ChargeError(
                f"The automation crashed unexpectedly ({type(exc).__name__}).",
                "Check the server logs, then trigger the webhook again.",
                key=f"crash:{type(exc).__name__}")
        lines = ["Charging was NOT started.", "",
                 f"What happened: {err.reason}"]
        if err.advice:
            lines.append(f"What to do: {err.advice}")
        lines += ["",
                  f"Charger: {charger.CHARGER_NAME}",
                  f"Requested: {started}",
                  f"Failed: {_now()}"]
        if err.attempts > 1:
            lines.append(f"Attempts: {err.attempts}")
        if err.screenshot:
            lines += ["", "A screenshot of the charger page is attached."]
        _notify(f"failed:{err.key}",
                "[ChargeID] Could not start charging",
                "\n".join(lines), is_failure=True,
                attachment=err.screenshot,
                urgent=getattr(err, "car_not_charging", False))
    finally:
        _run_lock.release()


@app.route("/health")
def health():
    return jsonify(status="ok")


@app.route("/", methods=["GET"])
@app.route("/webhook", methods=["GET"])
def webhook():
    secret = request.args.get("secret", "")
    if not hmac.compare_digest(secret, WEBHOOK_SECRET):
        log.warning("Rejected request with bad secret from %s",
                    request.remote_addr)
        return jsonify(error="unauthorized"), 401

    global _last_trigger
    if COOLDOWN_MINUTES > 0 and _last_trigger:
        elapsed_min = (time.monotonic() - _last_trigger) / 60
        if elapsed_min < COOLDOWN_MINUTES:
            remaining = round(COOLDOWN_MINUTES - elapsed_min)
            log.info("Ignored request within cooldown (%.1f of %s min elapsed)",
                     elapsed_min, COOLDOWN_MINUTES)
            return jsonify(
                status="ignored",
                message=f"A charging flow was already triggered "
                        f"{round(elapsed_min)} min ago. Try again in "
                        f"~{remaining} min or adjust "
                        f"WEBHOOK_COOLDOWN_MINUTES."), 429

    if not _run_lock.acquire(blocking=False):
        return jsonify(status="busy",
                       message="A charging flow is already running."), 409

    _last_trigger = time.monotonic()
    threading.Thread(target=_run_flow, daemon=True).start()
    log.info("Charging flow triggered by %s", request.remote_addr)
    return jsonify(
        status="accepted",
        message="Charging flow started. Result will be emailed to "
                + os.environ["LOGIN_EMAIL"]), 202


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=WEBHOOK_PORT)
