import http.client
import json
import subprocess
import urllib.error
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest

from follow_through import config, healthcheck

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)


class FakeResponse:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return b"{}"


class FakeOpener:
    """Maps a URL fragment to a status code (>= 400 raises HTTPError) or an exception to raise."""

    def __init__(self, mapping):
        self.mapping = mapping
        self.requests = []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        url = request.full_url
        for fragment, outcome in self.mapping.items():
            if fragment in url:
                if isinstance(outcome, Exception):
                    raise outcome
                if outcome >= 400:
                    raise urllib.error.HTTPError(url, outcome, "error", {}, None)
                return FakeResponse(outcome)
        raise AssertionError(f"unexpected request: {url}")

    def sent_messages(self):
        return [r for r in self.requests if "sendMessage" in r.full_url]


def fake_run(states):
    def run(cmd, **kwargs):
        unit = cmd[-1]
        return SimpleNamespace(stdout=states[unit], returncode=0)

    return run


ALL_ACTIVE = {"follow-through-bot": "active\n", "follow-through-scheduler": "active\n"}


# --- check_services ---------------------------------------------------------

def test_check_services_passes_when_all_active():
    assert healthcheck.check_services(run=fake_run(ALL_ACTIVE)) == []


def test_check_services_reports_a_crash_looping_unit():
    states = {"follow-through-bot": "active\n", "follow-through-scheduler": "activating\n"}
    assert healthcheck.check_services(run=fake_run(states)) == [
        "service follow-through-scheduler is not active (activating)"
    ]


def test_check_services_survives_a_missing_systemctl():
    def run(*args, **kwargs):
        raise FileNotFoundError("systemctl")

    assert len(healthcheck.check_services(run=run)) == 2


def test_check_services_gives_systemctl_a_timeout_and_reports_a_hang():
    seen = []

    def run(cmd, **kwargs):
        seen.append(kwargs.get("timeout"))
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    out = healthcheck.check_services(run=run)
    assert seen == [10, 10]
    assert out == [
        "service follow-through-bot is not active (systemctl timed out)",
        "service follow-through-scheduler is not active (systemctl timed out)",
    ]


# --- check_anthropic / check_telegram ---------------------------------------

def test_check_anthropic_ok():
    assert healthcheck.check_anthropic("k", opener=FakeOpener({"api.anthropic.com": 200})) == []


def test_check_anthropic_sends_the_key_and_version_headers():
    opener = FakeOpener({"api.anthropic.com": 200})
    healthcheck.check_anthropic("the-key", opener=opener)
    request = opener.requests[0]
    assert request.full_url == "https://api.anthropic.com/v1/models"
    assert request.get_header("X-api-key") == "the-key"
    assert request.get_header("Anthropic-version") == "2023-06-01"


@pytest.mark.parametrize("code", [401, 403])
def test_check_anthropic_rejected_key(code):
    out = healthcheck.check_anthropic("k", opener=FakeOpener({"api.anthropic.com": code}))
    assert out == [f"Anthropic API key was rejected (HTTP {code})"]


def test_check_anthropic_other_status():
    out = healthcheck.check_anthropic("k", opener=FakeOpener({"api.anthropic.com": 500}))
    assert out == ["Anthropic API returned HTTP 500"]


def test_check_anthropic_unreachable_does_not_crash():
    out = healthcheck.check_anthropic("k", opener=FakeOpener({"api.anthropic.com": OSError("timed out")}))
    assert out == ["Anthropic API unreachable: timed out"]


def test_check_telegram_ok():
    assert healthcheck.check_telegram("tok", opener=FakeOpener({"getMe": 200})) == []


def test_check_telegram_rejected_token_never_leaks_the_token():
    out = healthcheck.check_telegram("SECRET123", opener=FakeOpener({"getMe": 401}))
    assert out == ["Telegram bot token was rejected (HTTP 401)"]
    assert "SECRET123" not in "".join(out)


def test_check_telegram_unreachable_never_leaks_the_token():
    err = OSError("failed to reach https://api.telegram.org/botSECRET123/getMe")
    out = healthcheck.check_telegram("SECRET123", opener=FakeOpener({"getMe": err}))
    assert len(out) == 1 and out[0].startswith("Telegram API unreachable:")
    assert "SECRET123" not in out[0]


def test_check_anthropic_survives_a_non_oserror_http_failure():
    err = http.client.BadStatusLine("captive portal")
    out = healthcheck.check_anthropic("k", opener=FakeOpener({"api.anthropic.com": err}))
    assert out == ["Anthropic API check failed (BadStatusLine)"]


def test_check_anthropic_never_leaks_the_key_from_a_malformed_header_error():
    err = ValueError("Invalid header value 'SECRETKEY'")
    out = healthcheck.check_anthropic("SECRETKEY", opener=FakeOpener({"api.anthropic.com": err}))
    assert out == ["Anthropic API check failed (ValueError)"]
    assert "SECRETKEY" not in "".join(out)


def test_check_telegram_never_leaks_the_token_from_an_invalid_url_error():
    err = http.client.InvalidURL("URL can't contain control characters. '/botSEC RET/getMe'")
    out = healthcheck.check_telegram("SEC RET", opener=FakeOpener({"getMe": err}))
    assert out == ["Telegram API check failed (InvalidURL)"]
    assert "SEC" not in "".join(out)


# --- should_alert / record_alert / clear_state ------------------------------

def test_should_alert_first_failure(tmp_path):
    assert healthcheck.should_alert(tmp_path / "s.json", ["x"], NOW) is True


def test_should_alert_suppresses_an_identical_alert_within_six_hours(tmp_path):
    path = tmp_path / "s.json"
    healthcheck.record_alert(path, ["x"], NOW)
    assert healthcheck.should_alert(path, ["x"], NOW + timedelta(hours=5)) is False


def test_should_alert_repeats_after_six_hours(tmp_path):
    path = tmp_path / "s.json"
    healthcheck.record_alert(path, ["x"], NOW)
    assert healthcheck.should_alert(path, ["x"], NOW + timedelta(hours=6)) is True


def test_should_alert_immediately_when_the_failure_changes(tmp_path):
    path = tmp_path / "s.json"
    healthcheck.record_alert(path, ["x"], NOW)
    assert healthcheck.should_alert(path, ["y"], NOW + timedelta(minutes=5)) is True


def test_should_alert_treats_a_corrupt_state_file_as_no_prior_alert(tmp_path):
    path = tmp_path / "s.json"
    path.write_text("{not json")
    assert healthcheck.should_alert(path, ["x"], NOW) is True


def test_should_alert_ignores_a_change_in_the_detail_of_the_same_failure(tmp_path):
    # A crash-looping service flips between "activating" and "failed"; that is one problem.
    path = tmp_path / "s.json"
    healthcheck.record_alert(path, ["service follow-through-bot is not active (activating)"], NOW)
    changed = ["service follow-through-bot is not active (failed)"]
    assert healthcheck.should_alert(path, changed, NOW + timedelta(hours=1)) is False


def test_should_alert_ignores_a_change_in_unreachable_error_text(tmp_path):
    path = tmp_path / "s.json"
    healthcheck.record_alert(path, ["Anthropic API unreachable: timed out"], NOW)
    changed = ["Anthropic API unreachable: [Errno -3] Temporary failure in name resolution"]
    assert healthcheck.should_alert(path, changed, NOW + timedelta(hours=1)) is False


def test_no_failures_means_no_alert_and_clear_state_removes_the_file(tmp_path):
    path = tmp_path / "s.json"
    healthcheck.record_alert(path, ["x"], NOW)
    assert healthcheck.should_alert(path, [], NOW) is False
    healthcheck.clear_state(path)
    assert not path.exists()


def test_clear_state_is_fine_when_there_is_no_file(tmp_path):
    healthcheck.clear_state(tmp_path / "missing.json")


# --- send_alert -------------------------------------------------------------

def test_send_alert_posts_the_text_to_the_chat():
    opener = FakeOpener({"sendMessage": 200})
    healthcheck.send_alert("tok", "42", "it is broken", opener=opener)
    request = opener.requests[0]
    assert request.full_url == "https://api.telegram.org/bottok/sendMessage"
    assert request.get_method() == "POST"
    assert parse_qs(request.data.decode()) == {"chat_id": ["42"], "text": ["it is broken"]}


# --- main -------------------------------------------------------------------

@pytest.fixture
def configured(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "ft.db"))
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "anthropic-key")
    monkeypatch.setattr(config, "TELEGRAM_BOT_TOKEN", "bot-token")
    monkeypatch.setattr(config, "TELEGRAM_CHAT_ID", "42")
    return tmp_path


def test_main_sends_one_message_listing_the_failure(configured):
    opener = FakeOpener({"api.anthropic.com": 401, "getMe": 200, "sendMessage": 200})
    code = healthcheck.main(opener=opener, run=fake_run(ALL_ACTIVE), now=NOW)
    assert code == 1
    messages = opener.sent_messages()
    assert len(messages) == 1
    assert "Anthropic API key was rejected (HTTP 401)" in parse_qs(messages[0].data.decode())["text"][0]


def test_main_does_not_repeat_an_identical_alert_within_six_hours(configured):
    opener = FakeOpener({"api.anthropic.com": 401, "getMe": 200, "sendMessage": 200})
    healthcheck.main(opener=opener, run=fake_run(ALL_ACTIVE), now=NOW)
    code = healthcheck.main(opener=opener, run=fake_run(ALL_ACTIVE), now=NOW + timedelta(hours=1))
    assert code == 1
    assert len(opener.sent_messages()) == 1


def test_main_stays_quiet_and_returns_zero_when_healthy(configured):
    opener = FakeOpener({"api.anthropic.com": 200, "getMe": 200})
    assert healthcheck.main(opener=opener, run=fake_run(ALL_ACTIVE), now=NOW) == 0
    assert opener.sent_messages() == []


def test_main_survives_a_failing_alert_send_and_retries_next_run(configured, capsys):
    broken = FakeOpener({"api.anthropic.com": 401, "getMe": 200, "sendMessage": OSError("no route")})
    assert healthcheck.main(opener=broken, run=fake_run(ALL_ACTIVE), now=NOW) == 1
    assert "bot-token" not in capsys.readouterr().err
    working = FakeOpener({"api.anthropic.com": 401, "getMe": 200, "sendMessage": 200})
    healthcheck.main(opener=working, run=fake_run(ALL_ACTIVE), now=NOW + timedelta(minutes=5))
    assert len(working.sent_messages()) == 1


def test_main_clears_the_state_once_healthy_so_a_new_failure_alerts_at_once(configured):
    bad = FakeOpener({"api.anthropic.com": 401, "getMe": 200, "sendMessage": 200})
    healthcheck.main(opener=bad, run=fake_run(ALL_ACTIVE), now=NOW)
    good = FakeOpener({"api.anthropic.com": 200, "getMe": 200})
    healthcheck.main(opener=good, run=fake_run(ALL_ACTIVE), now=NOW + timedelta(hours=1))
    bad_again = FakeOpener({"api.anthropic.com": 401, "getMe": 200, "sendMessage": 200})
    healthcheck.main(opener=bad_again, run=fake_run(ALL_ACTIVE), now=NOW + timedelta(hours=2))
    assert len(bad_again.sent_messages()) == 1


# --- main: hardening from the code review -------------------------------------

def test_main_does_not_alert_on_a_single_transient_anthropic_error(configured):
    opener = FakeOpener({"api.anthropic.com": 529, "getMe": 200, "sendMessage": 200})
    assert healthcheck.main(opener=opener, run=fake_run(ALL_ACTIVE), now=NOW) == 0
    assert opener.sent_messages() == []


def test_main_alerts_when_a_transient_error_persists_for_two_runs(configured):
    opener = FakeOpener({"api.anthropic.com": 529, "getMe": 200, "sendMessage": 200})
    healthcheck.main(opener=opener, run=fake_run(ALL_ACTIVE), now=NOW)
    assert opener.sent_messages() == []
    code = healthcheck.main(opener=opener, run=fake_run(ALL_ACTIVE), now=NOW + timedelta(hours=1))
    assert code == 1
    assert len(opener.sent_messages()) == 1


def test_main_forgets_a_transient_error_that_cleared(configured):
    flaky = FakeOpener({"api.anthropic.com": 429, "getMe": 200, "sendMessage": 200})
    healthy = FakeOpener({"api.anthropic.com": 200, "getMe": 200})
    healthcheck.main(opener=flaky, run=fake_run(ALL_ACTIVE), now=NOW)
    healthcheck.main(opener=healthy, run=fake_run(ALL_ACTIVE), now=NOW + timedelta(hours=1))
    healthcheck.main(opener=flaky, run=fake_run(ALL_ACTIVE), now=NOW + timedelta(hours=2))
    assert flaky.sent_messages() == []


def test_main_still_alerts_at_once_for_a_rejected_key_even_with_a_transient_error_pending(configured):
    healthcheck.main(opener=FakeOpener({"api.anthropic.com": 529, "getMe": 200}),
                     run=fake_run(ALL_ACTIVE), now=NOW)
    opener = FakeOpener({"api.anthropic.com": 401, "getMe": 200, "sendMessage": 200})
    assert healthcheck.main(opener=opener, run=fake_run(ALL_ACTIVE), now=NOW + timedelta(hours=1)) == 1
    assert len(opener.sent_messages()) == 1


def test_main_refuses_to_run_without_credentials_and_says_why(configured, monkeypatch, capsys):
    monkeypatch.setattr(config, "TELEGRAM_BOT_TOKEN", "")
    opener = FakeOpener({})
    assert healthcheck.main(opener=opener, run=fake_run(ALL_ACTIVE), now=NOW) == 2
    err = capsys.readouterr().err
    assert "TELEGRAM_BOT_TOKEN" in err and ".env" in err
    assert opener.requests == []


def test_main_reports_a_state_write_failure_separately_from_a_send_failure(configured, monkeypatch, capsys):
    def boom(*args, **kwargs):
        raise PermissionError("read-only")

    monkeypatch.setattr(healthcheck, "record_alert", boom)
    opener = FakeOpener({"api.anthropic.com": 401, "getMe": 200, "sendMessage": 200})
    assert healthcheck.main(opener=opener, run=fake_run(ALL_ACTIVE), now=NOW) == 1
    assert len(opener.sent_messages()) == 1
    err = capsys.readouterr().err
    assert "alert was sent but the state file could not be saved" in err
    assert "could not send" not in err


def test_main_survives_a_state_file_that_cannot_be_cleared(configured, monkeypatch):
    def boom(*args, **kwargs):
        raise PermissionError("not yours")

    monkeypatch.setattr(healthcheck, "clear_state", boom)
    opener = FakeOpener({"api.anthropic.com": 200, "getMe": 200})
    assert healthcheck.main(opener=opener, run=fake_run(ALL_ACTIVE), now=NOW) == 0
