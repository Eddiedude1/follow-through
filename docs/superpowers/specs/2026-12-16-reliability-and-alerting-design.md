# Reliability and alerting — design

**Status:** approved by Guillermo in conversation, 2026-12-16. Short design for a small change.

## Intent and why

The bot was silently broken for about three weeks (roughly Nov 27 to Dec 16, 2026). The Anthropic API key
on the Pi expired, every message failed at the Claude call, and nothing told anyone. The app exists to
make sure small things are followed through, so a failure nobody notices defeats its purpose.

**Goal:** never go more than about an hour without knowing the bot is broken.

## Goals

- A clear, specific message when Claude rejects a call (auth or billing), instead of a generic error.
- A reply to messages the bot can't handle (photos, stickers, voice) instead of silence.
- The scheduler keeps sending reminders when one send fails, and leaves a trace.
- An independent hourly health check that finds failures before a message does.

## Non-goals

- Photo or image capture (parked; see the notes saved in the conversation: save locally, `rclone copy`
  to a private Drive folder, Claude's description stored in the notes).
- An outside monitoring service for the case where Telegram or the whole Pi is down. Can be added later.
- The self-improving agent (below). A separate project.

## Anti-goals

- Alert spam: the health check must not repeat an identical alert more often than every 6 hours.
- Any change that makes the app hold new credentials or open inbound network access.
- Replying to chats other than the configured `TELEGRAM_CHAT_ID`. Unauthorized chats stay ignored.

## Constraints

- The deployed code is the `fix/dogfooding-feedback` branch (Pi at `d836988`), not `master`. Build on
  that branch. Merging it into `master` is a follow-up the owner should decide.
- Raspberry Pi 3, slow network; keep new work off the Telegram polling path (existing `asyncio.to_thread`).
- Bot and scheduler are separate systemd services sharing one SQLite file.

## Approaches considered

- **A. Alerts inside the app.** Clear, but only fires when a message arrives or a job runs.
- **B. Health check on cron on the Pi.** Checks service state and credential validity with free endpoints,
  and finds failures proactively, but doesn't improve the in-use experience.
- **Chosen: both.** A for clear in-use messages, B for proactive detection. (Owner approved.)

## Design

1. **Clear error replies.** On Anthropic auth/billing errors the bot says so plainly ("my Claude key was
   rejected") in its reply, instead of the generic message. Other errors keep the existing generic reply.
   *Revised while planning:* the original draft also sent a separate once-per-day Telegram alert. Every
   Claude call in the bot is triggered by a message from the owner, so the in-chat reply already is the
   alert, and a second message to the same chat would duplicate it. The hourly health check (item 4)
   covers the case where nobody is sending messages.
2. **Non-text messages.** A handler for non-text, non-command messages replies "I only read text for now",
   for the authorized chat only.
3. **Scheduler.** Wrap each reminder send in its own error handling. On failure: log it, skip to the next
   reminder, leave the failed one unsent so it retries on the next cycle. The process stays up.
4. **Health check.** An hourly cron script checks `systemctl is-active` for the bot and scheduler,
   `GET /v1/models` (valid Anthropic key, no tokens used) and Telegram `getMe`. On any failure it sends a
   Telegram message directly. It uses no app code.
5. **Tests first** for items 1–3. **Docs** in `deploy/README.md`: API key expiry and rotation, a spend
   limit, and the health check setup.

## Left to the builder

- Exact alert wording, the cron entry, and the log format for the scheduler.
- Health check repeat suppression (a state file next to the database) is the builder's choice of format.

## Future project: a self-improving agent (not part of this change)

Idea from the owner: an agent that uses the `/feedback` flags and error logs to propose fixes on a test
branch and alerts the owner to try the new version. Depends on this change, because it needs reliable
failure signals. To be brainstormed separately.
