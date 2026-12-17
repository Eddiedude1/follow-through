"""Hourly health check, run from cron on the Pi.

Independent of the bot process on purpose: it checks the systemd services and
that the Anthropic key and Telegram token are accepted (free endpoints, no
tokens used), and messages the owner on Telegram when something is wrong. It
only uses `config`, so it still works when the bot itself is stuck.
"""

import json
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from follow_through import config

SERVICES = ("follow-through-bot", "follow-through-scheduler")
REPEAT_HOURS = 6
_TIMEOUT_SECONDS = 15.0


def check_services(units=SERVICES, run=subprocess.run) -> list[str]:
    failures = []
    for unit in units:
        try:
            result = run(["systemctl", "is-active", unit], capture_output=True, text=True)
        except OSError as e:
            failures.append(f"service {unit} is not active ({e})")
            continue
        state = result.stdout.strip()
        if state != "active":
            failures.append(f"service {unit} is not active ({state or 'unknown'})")
    return failures


def _http_status(url, headers, opener=urllib.request.urlopen, timeout=_TIMEOUT_SECONDS) -> int:
    request = urllib.request.Request(url, headers=headers)
    try:
        with opener(request, timeout=timeout) as response:
            return response.status
    except urllib.error.HTTPError as e:
        return e.code


def check_anthropic(api_key, opener=urllib.request.urlopen) -> list[str]:
    headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01"}
    try:
        status = _http_status("https://api.anthropic.com/v1/models", headers, opener)
    except OSError as e:
        return [f"Anthropic API unreachable: {str(e).replace(api_key, '<key>') if api_key else e}"]
    except Exception as e:
        # Not a plain network error (a captive portal's bad reply, a malformed key).
        # Report only the type: the message can contain the key.
        return [f"Anthropic API check failed ({type(e).__name__})"]
    if status == 200:
        return []
    if status in (401, 403):
        return [f"Anthropic API key was rejected (HTTP {status})"]
    return [f"Anthropic API returned HTTP {status}"]


def check_telegram(token, opener=urllib.request.urlopen) -> list[str]:
    try:
        status = _http_status(f"https://api.telegram.org/bot{token}/getMe", {}, opener)
    except OSError as e:
        return [f"Telegram API unreachable: {str(e).replace(token, '<token>') if token else e}"]
    except Exception as e:
        # Report only the type: the message can contain the request URL, which holds the token.
        return [f"Telegram API check failed ({type(e).__name__})"]
    if status == 200:
        return []
    if status in (401, 403, 404):
        return [f"Telegram bot token was rejected (HTTP {status})"]
    return [f"Telegram API returned HTTP {status}"]


def should_alert(state_path: Path, failures: list[str], now: datetime) -> bool:
    if not failures:
        return False
    try:
        state = json.loads(Path(state_path).read_text())
        last_failures = state["failures"]
        alerted_at = datetime.fromisoformat(state["alerted_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return True
    if last_failures != failures:
        return True
    return now - alerted_at >= timedelta(hours=REPEAT_HOURS)


def record_alert(state_path: Path, failures: list[str], now: datetime) -> None:
    Path(state_path).write_text(json.dumps({"failures": failures, "alerted_at": now.isoformat()}))


def clear_state(state_path: Path) -> None:
    Path(state_path).unlink(missing_ok=True)


def send_alert(token, chat_id, text, opener=urllib.request.urlopen) -> None:
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode()
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage", data=data, method="POST"
    )
    with opener(request, timeout=_TIMEOUT_SECONDS):
        pass


def _state_path() -> Path:
    return Path(config.DB_PATH).with_name("healthcheck_state.json")


def main(opener=urllib.request.urlopen, run=subprocess.run, now=None) -> int:
    now = now or datetime.now(timezone.utc)
    failures = (
        check_services(run=run)
        + check_anthropic(config.ANTHROPIC_API_KEY, opener=opener)
        + check_telegram(config.TELEGRAM_BOT_TOKEN, opener=opener)
    )
    state_path = _state_path()
    if not failures:
        clear_state(state_path)
        return 0

    if should_alert(state_path, failures, now):
        text = "Follow Through health check found problems:\n- " + "\n- ".join(failures)
        try:
            send_alert(config.TELEGRAM_BOT_TOKEN, config.TELEGRAM_CHAT_ID, text, opener=opener)
            record_alert(state_path, failures, now)
        except Exception as e:
            # Never print the exception text: it can carry the request URL, which holds the token.
            print(f"healthcheck: could not send the alert ({type(e).__name__})", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
