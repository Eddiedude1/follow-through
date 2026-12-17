# Reliability and Alerting Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the bot say what is wrong when Claude rejects a call, answer messages it can't read, keep sending reminders when one fails, and notify the owner within an hour when the bot is broken.

**Architecture:** Three small changes inside the existing bot and scheduler (specific error replies, a catch-all reply for non-text messages, per-reminder error handling), plus one new standalone module, `follow_through/healthcheck.py`, run hourly by cron on the Pi. The health check uses no app code except `config` and talks to Telegram directly, so it still works when the bot process is stuck.

**Tech Stack:** Python 3.11+, python-telegram-bot, anthropic SDK, pytest + pytest-asyncio, `urllib` (stdlib only, no new dependencies), systemd and cron on a Raspberry Pi.

**Spec:** `docs/superpowers/specs/2026-12-16-reliability-and-alerting-design.md`

## Global Constraints

- Build on `master`: create `feat/reliability-alerting` from `master` (commit `b0dbe96` or later). The deployed `fix/dogfooding-feedback` branch was merged into `master` on 2026-12-16 and the Pi now runs `master`.
- No new dependencies. The health check uses `urllib` and `subprocess` only.
- Only the chat in `TELEGRAM_CHAT_ID` ever gets a reply; other chats stay ignored (existing `_is_authorized_chat`).
- The health check must not repeat an identical alert more often than every 6 hours.
- Health check uses free endpoints only: `GET https://api.anthropic.com/v1/models` and `GET https://api.telegram.org/bot<token>/getMe`.
- Never print or log the API key or bot token, in messages, exceptions or tests.
- Keep the Claude call off the Telegram polling path (existing `asyncio.to_thread`); do not add blocking calls to async handlers.

## Review Focus

- A Telegram photo with a caption: `filters.TEXT` does not match captions, so it must get the "text only" reply, not crash or be treated as a note. (Task 2)
- A photo from an unauthorized chat: no reply at all. (Task 2)
- An Anthropic `BadRequestError` that is not about credit (for example `messages: field required`) must keep the generic reply, never be labelled a billing problem. (Task 1)
- Every reminder in the batch fails to send: nothing is marked sent, no exception escapes, the return count is 0. (Task 3)
- Health check with `systemctl` missing, a network timeout, or a corrupt state file: each reports a failure or is treated as "no prior alert"; none crash the script. (Task 4)

---

### Task 1: Specific Claude error replies (and branch setup)

**Files:**
- Modify: `follow_through/bot.py` (`handle_error`, add `_claude_failure_message`)
- Modify: `tests/conftest.py` (`FakeChat` gains `send_message`; add `make_anthropic_error`)
- Test: `tests/test_bot.py`

**Interfaces:**
- Produces: `_claude_failure_message(error: BaseException | None) -> str | None` in `follow_through/bot.py`. Returns the key-rejected text for `anthropic.AuthenticationError` and `anthropic.PermissionDeniedError`; the no-credit text for `anthropic.BadRequestError` whose message contains `"credit balance"` (case-insensitive); otherwise `None`.
- Produces: `make_anthropic_error(cls, status: int, message: str)` in `tests/conftest.py`, building an SDK error from an `httpx.Response(status, request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"))` with `body=None`.
- Produces: `FakeChat.send_message(text)` appending to `FakeChat.sent` (list), so tests can see what `handle_error` sent.

- [ ] **Step 1: Create the branch and get a green baseline**

```bash
git fetch origin
git switch -c feat/reliability-alerting master
uv run pytest -q
```
Expected: all existing tests pass (97 at the merge). Untracked `docs/superpowers/` files carry over; do not commit anything not listed in a task.

- [ ] **Step 2: Write the failing tests** in `tests/test_bot.py`, using `make_anthropic_error` and setting `fake_context.error`:

```python
@pytest.mark.asyncio
async def test_handle_error_says_the_claude_key_was_rejected(fake_update, fake_context):
    fake_context.error = make_anthropic_error(anthropic.AuthenticationError, 401, "invalid x-api-key")
    await bot.handle_error(fake_update, fake_context)
    sent = fake_update.effective_chat.sent
    assert len(sent) == 1
    assert "API key was rejected" in sent[0] and "ANTHROPIC_API_KEY" in sent[0]

@pytest.mark.asyncio
async def test_handle_error_treats_permission_denied_as_a_key_problem(fake_update, fake_context):
    fake_context.error = make_anthropic_error(anthropic.PermissionDeniedError, 403, "forbidden")
    await bot.handle_error(fake_update, fake_context)
    assert "API key was rejected" in fake_update.effective_chat.sent[0]

@pytest.mark.asyncio
async def test_handle_error_says_when_credit_ran_out(fake_update, fake_context):
    fake_context.error = make_anthropic_error(
        anthropic.BadRequestError, 400, "Your credit balance is too low to access the Anthropic API")
    await bot.handle_error(fake_update, fake_context)
    assert "no credit" in fake_update.effective_chat.sent[0]

@pytest.mark.asyncio
async def test_handle_error_does_not_call_other_bad_requests_billing(fake_update, fake_context):
    fake_context.error = make_anthropic_error(anthropic.BadRequestError, 400, "messages: field required")
    await bot.handle_error(fake_update, fake_context)
    assert fake_update.effective_chat.sent == ["Something went wrong handling that. Try again?"]

@pytest.mark.asyncio
async def test_handle_error_keeps_the_generic_reply_for_other_errors(fake_update, fake_context):
    fake_context.error = RuntimeError("boom")
    await bot.handle_error(fake_update, fake_context)
    assert fake_update.effective_chat.sent == ["Something went wrong handling that. Try again?"]
```

- [ ] **Step 3: Run them to confirm they fail**

Run: `uv run pytest tests/test_bot.py -k handle_error -v`
Expected: the five new tests FAIL (key/credit messages missing); the existing `test_handle_error_logs_the_exception` still passes.

- [ ] **Step 4: Implement** `_claude_failure_message` and use it in `handle_error` in `follow_through/bot.py`. Message constants (exact text):
  - key rejected: `"I can't reach Claude: my API key was rejected (expired or revoked). Replace ANTHROPIC_API_KEY in .env on the Pi and restart follow-through-bot."`
  - no credit: `"I can't reach Claude: the Anthropic account has no credit left. Add credit in the Anthropic console."`
  
  `handle_error` keeps logging the exception first (existing behaviour, existing test), then sends the specific message if `_claude_failure_message(context.error)` is not `None`, else the existing generic message. The send stays inside the existing `try/except Exception: pass`.

- [ ] **Step 5: Run the full suite**

Run: `uv run pytest -q`
Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add follow_through/bot.py tests/conftest.py tests/test_bot.py docs/superpowers/specs/2026-12-16-reliability-and-alerting-design.md docs/superpowers/plans/2026-12-16-reliability-and-alerting.md
git commit -m "feat: tell the owner when Claude rejects the key or credit runs out"
```

---

### Task 2: Reply to messages the bot can't read

**Files:**
- Modify: `follow_through/bot.py` (add `handle_unsupported`, register it in `build_app`)
- Test: `tests/test_bot.py`

**Interfaces:**
- Consumes: `_is_authorized_chat` from `follow_through/bot.py`.
- Produces: `async def handle_unsupported(update, context) -> None`, replying `"I only read text messages for now. Type it out and I'll capture it."` to the authorized chat only.

- [ ] **Step 1: Write the failing tests** in `tests/test_bot.py`:

```python
@pytest.mark.asyncio
async def test_handle_unsupported_replies_in_the_authorized_chat(fake_update, fake_context):
    await bot.handle_unsupported(fake_update, fake_context)
    assert fake_update.message.replies == [
        "I only read text messages for now. Type it out and I'll capture it."]

@pytest.mark.asyncio
async def test_handle_unsupported_stays_silent_for_other_chats(fake_context):
    update = FakeUpdate()
    update.effective_chat = FakeChat(id=999)
    await bot.handle_unsupported(update, fake_context)
    assert update.message.replies == []
```
Plus a registration test following `test_build_app_registers_an_error_handler`: build the app the same way and assert some registered `MessageHandler` has `callback is bot.handle_unsupported`.

- [ ] **Step 2: Run to confirm failure**

Run: `uv run pytest tests/test_bot.py -k unsupported -v`
Expected: FAIL (`handle_unsupported` not defined).

- [ ] **Step 3: Implement** `handle_unsupported` and register `MessageHandler(filters.ALL & ~filters.TEXT & ~filters.COMMAND & ~filters.StatusUpdate.ALL, handle_unsupported)` in `build_app`, after the text handler.

- [ ] **Step 4: Run the full suite**

Run: `uv run pytest -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add follow_through/bot.py tests/test_bot.py
git commit -m "feat: reply to photos and other non-text messages instead of staying silent"
```

---

### Task 3: Scheduler survives a failed reminder

**Files:**
- Modify: `follow_through/scheduler.py` (`fire_due_reminders`)
- Test: `tests/test_scheduler.py`

**Interfaces:**
- Produces: `fire_due_reminders(conn, now: str, send_fn) -> int` now returns the number of reminders actually sent and marked sent. A reminder whose `send_fn` raises is logged with `logger.exception(...)`, left unsent, and does not stop the others.

- [ ] **Step 1: Write the failing tests** in `tests/test_scheduler.py`:

```python
def _two_due_reminders(conn):
    note_id = db.insert_note(conn, "x", "ask", "2026-10-30")
    first = db.insert_commitment(conn, note_id, "a", "2026-11-02")
    second = db.insert_commitment(conn, note_id, "b", "2026-11-02")
    db.insert_reminder(conn, first, "2026-11-02T09:00:00", "first")
    db.insert_reminder(conn, second, "2026-11-02T09:00:00", "second")

def test_one_failing_reminder_does_not_block_the_others(tmp_db_conn):
    _two_due_reminders(tmp_db_conn)
    sent = []
    def send(reminder):
        if reminder["text"] == "first":
            raise RuntimeError("telegram down")
        sent.append(reminder["text"])
    assert scheduler.fire_due_reminders(tmp_db_conn, "2026-11-02T09:00:00", send) == 1
    assert sent == ["second"]

def test_a_failed_reminder_stays_unsent_and_retries_next_cycle(tmp_db_conn):
    _two_due_reminders(tmp_db_conn)
    def always_fail(reminder):
        raise RuntimeError("telegram down")
    assert scheduler.fire_due_reminders(tmp_db_conn, "2026-11-02T09:00:00", always_fail) == 0
    retried = []
    assert scheduler.fire_due_reminders(tmp_db_conn, "2026-11-02T09:00:00", retried.append) == 2

def test_a_failed_send_is_logged(tmp_db_conn, caplog):
    _two_due_reminders(tmp_db_conn)
    with caplog.at_level(logging.ERROR):
        scheduler.fire_due_reminders(tmp_db_conn, "2026-11-02T09:00:00",
                                     lambda r: (_ for _ in ()).throw(RuntimeError("telegram down")))
    assert "telegram down" in caplog.text
```
(import `logging` at the top of the test file.)

- [ ] **Step 2: Run to confirm failure**

Run: `uv run pytest tests/test_scheduler.py -v`
Expected: the three new tests FAIL (exception escapes).

- [ ] **Step 3: Implement** in `follow_through/scheduler.py`: add `logger = logging.getLogger(__name__)`; wrap `send_fn(reminder)` and `mark_reminder_sent` per reminder in `try/except Exception`, logging with `logger.exception`, counting only successes. Leave `run_forever` unchanged.

- [ ] **Step 4: Run the full suite**

Run: `uv run pytest -q`
Expected: PASS (existing scheduler tests still pass; the `count == 1` test is unchanged).

- [ ] **Step 5: Commit**

```bash
git add follow_through/scheduler.py tests/test_scheduler.py
git commit -m "fix: keep sending reminders when one send fails, and log the failure"
```

---

### Task 4: Hourly health check

**Files:**
- Create: `follow_through/healthcheck.py`
- Test: `tests/test_healthcheck.py`
- Modify: `.gitignore` (add `healthcheck_state.json`)

**Interfaces:**
- Consumes: `config.ANTHROPIC_API_KEY`, `config.TELEGRAM_BOT_TOKEN`, `config.TELEGRAM_CHAT_ID`, `config.DB_PATH` from `follow_through/config.py`.
- Produces, all in `follow_through/healthcheck.py`:
  - `SERVICES = ("follow-through-bot", "follow-through-scheduler")`, `REPEAT_HOURS = 6`
  - `check_services(units=SERVICES, run=subprocess.run) -> list[str]`: runs `systemctl is-active <unit>` per unit; a unit whose stdout is not `active`, or where `run` raises `OSError`, yields `"service <unit> is not active (<state or error>)"`.
  - `_http_status(url: str, headers: dict[str, str], opener=urllib.request.urlopen, timeout: float = 15.0) -> int`: returns the HTTP status; an `HTTPError` returns its code; other `OSError`s propagate.
  - `check_anthropic(api_key: str, opener=urllib.request.urlopen) -> list[str]`: `GET /v1/models` with headers `x-api-key` and `anthropic-version: 2023-06-01`. Status 200 gives `[]`; 401 or 403 gives `["Anthropic API key was rejected (HTTP <code>)"]`; other statuses give `["Anthropic API returned HTTP <code>"]`; an `OSError` gives `["Anthropic API unreachable: <error>"]`.
  - `check_telegram(token: str, opener=urllib.request.urlopen) -> list[str]`: same shape against `getMe`, with `"Telegram bot token was rejected (HTTP <code>)"` and `"Telegram API unreachable: <error>"`. The token must never appear in any returned string.
  - `should_alert(state_path: Path, failures: list[str], now: datetime) -> bool`: `True` if `failures` is non-empty and no state file exists, the file is unreadable or corrupt, the failures differ from the recorded ones, or the recorded alert is `REPEAT_HOURS` or more old. `False` for empty `failures`.
  - `record_alert(state_path: Path, failures: list[str], now: datetime) -> None`; and when `failures` is empty, `clear_state(state_path)` removes the file so a later failure alerts immediately.
  - `send_alert(token: str, chat_id: str, text: str, opener=urllib.request.urlopen) -> None`: POST to `sendMessage`.
  - `main() -> int`: runs all checks, applies `should_alert`, sends one message listing the failures, returns `1` if there were failures, else `0`. If sending the alert fails, print to stderr and still return `1`.

- [ ] **Step 1: Write the failing tests** in `tests/test_healthcheck.py` using a `FakeOpener` that maps a URL substring to a status int or an exception, and a fake `run` returning an object with `.stdout`:

```python
def test_check_services_passes_when_all_active():
    run = fake_run({"follow-through-bot": "active\n", "follow-through-scheduler": "active\n"})
    assert healthcheck.check_services(run=run) == []

def test_check_services_reports_a_crash_looping_unit():
    run = fake_run({"follow-through-bot": "active\n", "follow-through-scheduler": "activating\n"})
    assert healthcheck.check_services(run=run) == [
        "service follow-through-scheduler is not active (activating)"]

def test_check_services_survives_a_missing_systemctl():
    def run(*a, **k): raise FileNotFoundError("systemctl")
    assert len(healthcheck.check_services(run=run)) == 2

def test_check_anthropic_ok():
    assert healthcheck.check_anthropic("k", opener=FakeOpener({"api.anthropic.com": 200})) == []

def test_check_anthropic_rejected_key():
    out = healthcheck.check_anthropic("k", opener=FakeOpener({"api.anthropic.com": 401}))
    assert out == ["Anthropic API key was rejected (HTTP 401)"]

def test_check_anthropic_unreachable_does_not_crash():
    out = healthcheck.check_anthropic("k", opener=FakeOpener({"api.anthropic.com": OSError("timed out")}))
    assert out == ["Anthropic API unreachable: timed out"]

def test_check_telegram_rejected_token_never_leaks_the_token():
    out = healthcheck.check_telegram("SECRET123", opener=FakeOpener({"api.telegram.org": 401}))
    assert out == ["Telegram bot token was rejected (HTTP 401)"]
    assert "SECRET123" not in "".join(out)

def test_should_alert_first_failure(tmp_path):
    assert healthcheck.should_alert(tmp_path / "s.json", ["x"], NOW) is True

def test_should_alert_suppresses_an_identical_alert_within_six_hours(tmp_path):
    p = tmp_path / "s.json"; healthcheck.record_alert(p, ["x"], NOW)
    assert healthcheck.should_alert(p, ["x"], NOW + timedelta(hours=5)) is False

def test_should_alert_repeats_after_six_hours(tmp_path):
    p = tmp_path / "s.json"; healthcheck.record_alert(p, ["x"], NOW)
    assert healthcheck.should_alert(p, ["x"], NOW + timedelta(hours=6)) is True

def test_should_alert_immediately_when_the_failure_changes(tmp_path):
    p = tmp_path / "s.json"; healthcheck.record_alert(p, ["x"], NOW)
    assert healthcheck.should_alert(p, ["y"], NOW + timedelta(minutes=5)) is True

def test_should_alert_treats_a_corrupt_state_file_as_no_prior_alert(tmp_path):
    p = tmp_path / "s.json"; p.write_text("{not json")
    assert healthcheck.should_alert(p, ["x"], NOW) is True

def test_no_failures_means_no_alert_and_clears_state(tmp_path):
    p = tmp_path / "s.json"; healthcheck.record_alert(p, ["x"], NOW)
    assert healthcheck.should_alert(p, [], NOW) is False
    healthcheck.clear_state(p)
    assert not p.exists()
```
Plus a `main()` test with monkeypatched checks and a `FakeOpener` for `sendMessage`: one failure sends exactly one message containing the failure text and returns `1`; a failing `send_alert` still returns `1` without raising.

- [ ] **Step 2: Run to confirm failure**

Run: `uv run pytest tests/test_healthcheck.py -v`
Expected: FAIL (module not found).

- [ ] **Step 3: Implement** `follow_through/healthcheck.py` per the interfaces above. State file path: `Path(config.DB_PATH).with_name("healthcheck_state.json")`. Store `{"failures": [...], "alerted_at": "<iso>"}`. Add `if __name__ == "__main__": sys.exit(main())`. Add `healthcheck_state.json` to `.gitignore`.

- [ ] **Step 4: Run the full suite**

Run: `uv run pytest -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add follow_through/healthcheck.py tests/test_healthcheck.py .gitignore
git commit -m "feat: hourly health check that messages the owner when the bot is broken"
```

---

### Task 5: Docs, deploy to the Pi, verify

**Files:**
- Modify: `deploy/README.md` (new section after "9. Verify it's actually working": **10. Health check and key rotation**; a Troubleshooting entry)
- Modify: `README.md` (top level; see Step 1b)

**Interfaces:**
- Consumes: `follow_through.healthcheck` from Task 4 (`python -m follow_through.healthcheck`).

- [ ] **Step 1: Document in `deploy/README.md`:**
  - the cron entry (type it directly, per the README's own warning about pasted long lines): `0 * * * * cd /home/eddiedude/follow-through && .venv/bin/python -m follow_through.healthcheck >> healthcheck.log 2>&1`
  - the Anthropic key: pick an expiration deliberately, note the date, set a spend limit in the console, rotate with `chmod 600 .env` kept, and restart `follow-through-bot` after editing
  - what a health-check message means and how to fix each one
  - Troubleshooting: "bot silent on photos" is expected ("I only read text"), and where the specific error replies come from.

- [ ] **Step 1b: Update the top-level `README.md`:**
  - In the architecture bullets, add that the hourly health check runs from cron, outside the three services and the app code, so it still works when the bot is stuck.
  - Replace the hard-coded "61 tests" comment on `uv run pytest` with no count.
  - Add a short "When something breaks" subsection: the bot names the problem when Claude rejects its key or credit runs out, replies "I only read text messages for now" to photos and other non-text messages, and the health check messages you on Telegram. Link to `deploy/README.md` for setup.
  - Do not touch the architecture PNG diagrams; if the health check should appear there, note it as a follow-up.

- [ ] **Step 2: Run the full suite and commit**

```bash
uv run pytest -q
git add deploy/README.md README.md
git commit -m "docs: health check setup, API key expiry and rotation, and a when-something-breaks note"
```

- [ ] **Step 3: Push and ask the owner before touching the Pi.** Push `feat/reliability-alerting`. Deploying means switching the Pi from `fix/dogfooding-feedback` to this branch, which is the owner's call. Stop here and ask.

- [ ] **Step 4: On the Pi (after the owner agrees):**

```bash
cd ~/follow-through && git fetch && git switch feat/reliability-alerting
sudo systemctl restart follow-through-bot follow-through-scheduler
systemctl is-active follow-through-bot follow-through-scheduler
```
Expected: `active` twice.

- [ ] **Step 5: Verify the health check really alerts**, using a deliberately bad key for one run (the real `.env` is untouched because `load_dotenv` does not override existing environment variables):

```bash
ANTHROPIC_API_KEY=invalid .venv/bin/python -m follow_through.healthcheck; echo "exit=$?"
```
Expected: a Telegram message "Anthropic API key was rejected (HTTP 401)" and `exit=1`. Run it again within 6 hours and confirm no second message. Then run it normally: `exit=0` and no message.

- [ ] **Step 6: Verify the in-chat behaviour:** send a photo to the bot and expect "I only read text messages for now."; send a normal note and expect a normal reply.

- [ ] **Step 7: Add the cron entry** (`crontab -e`) from Step 1, and confirm `healthcheck.log` appears after the next hour.
