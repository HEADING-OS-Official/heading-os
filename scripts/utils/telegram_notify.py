"""Entry points for HEADING OS system notifications: notify(target, message)
and notify_file(target, path, caption).

Sends via the dedicated notifications bot (TELEGRAM_NOTIFY_BOT_TOKEN), not the
userbot client - a Bot API sendMessage always push-notifies reliably, unlike a
message the userbot sends to a chat/channel it already owns.

This transport is SELF-NOTIFICATION ONLY. It may reach the operator's own
notification sink and nothing else. Six timer-driven callers (ops-radar-notify,
council-models-notify, reminders-notify, sentinel, alert, odin-cadence-notify)
plus the checkpoint-offer hook drive it with no human in the loop, so a
recipient it accepts is a recipient that leaves the machine unreviewed. That is
the third leg of the lethal trifecta, and the workspace closes it by construction
here rather than by asking every caller to behave: see
`.claude/rules/lethal-trifecta.md` under self-notification.

The allowlist and its resolution order live in `own_targets()` below. Both
senders, notify() for text and notify_file() for a document, are self-only and
both pass through the one check in `_own_sink()`; notify_file() additionally
refuses a relative path, a non-file, anything over the Bot API's 50 MB upload
limit, and a record whose frontmatter forbids it leaving the machine.

Send journal (HOS-478, bot audit 2026-12-04, rec 8): every call of either
sender appends one JSONL line to `sends.jsonl` under the git-ignored runtime
address `runtime:telegram-notify/logs`: when, which function, the outcome
(`sent`, `failed` or `refused`), the caller, whether the target was an own
sink, the length of the text and the text cut to 300 characters, and for a
file its basename. The target, the token and any credential are never written.
A journal that cannot be written costs a warning in the log, never the send.

Neither sender raises. notify() degrades to False (with a clear, distinct log
hint) on: a missing token, an empty/falsy target, Telegram's own "me"/"self"/"saved"
(Saved Messages) sentinels - which have no Bot API equivalent, since a bot
cannot resolve its caller's own account - or a target that is not on the
allowlist. Nothing in HEADING OS may ever send a notification to Saved Messages,
so that rejection is deliberate and permanent, not a placeholder for a future
fix.

Usage::

    from scripts.utils import telegram_notify
    ok = telegram_notify.notify(os.environ.get("ODIN_CADENCE_TELEGRAM_TARGET", ""), "text")
    ok = telegram_notify.notify_file(target, "/abs/path/report.html", "caption")
"""
from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from scripts.utils.paths import load_env
from scripts.utils.sensitivity import publish_refusal
from scripts.utils.telegram_bot import TelegramAPIError, TelegramBot

logger = logging.getLogger("telegram_notify")

_UNRESOLVABLE_TARGETS = {"me", "self", "saved"}

# The one variable that PINS the sink. When it carries a value, it is the whole
# allowlist and every other target is refused, however it was configured.
SELF_TARGET_ENV_VAR = "HEADING_OS_SELF_TELEGRAM_TARGET"

# The per-feature target variables the callers actually read, measured
# 2026-08-30 by reading every call site. Each caller resolves its own chain and
# hands the result here. Ordered as the callers fall back, most specific first.
#
# Six of the seven bottom out in ODIN_CADENCE_TELEGRAM_TARGET. YARD_WATCH does
# NOT, and that is its whole design rather than an oversight: it arms the Stop
# hook that reports the yard fleet (`.claude/hooks/yard-watch.py`), and a
# fallback chain would put a new stream of messages on the operator's phone as a
# side effect of installing a hook he never asked to be notified by. Setting the
# variable is how he turns it on, and it is unset by default.
_FEATURE_TARGET_ENV_VARS = (
    "SENTINEL_TELEGRAM_TARGET",
    "COUNCIL_MODELS_TELEGRAM_TARGET",
    "OPS_RADAR_TELEGRAM_TARGET",
    "REMINDERS_TELEGRAM_TARGET",
    "CHECKPOINT_TELEGRAM_TARGET",
    "YARD_WATCH_TELEGRAM_TARGET",
    "ODIN_CADENCE_TELEGRAM_TARGET",
)

# Both source groups end in _TELEGRAM_TARGET on purpose. tests/conftest.py blanks
# every environment name with that suffix at session start so a test run cannot
# message the operator; a declaration variable spelled any other way would walk
# straight through that containment.


def _normalise(target: object) -> str:
    """Fold one target to the form the allowlist is compared in.

    Whitespace and case are stripped, and a leading "@" is dropped, so
    "@My_Alerts" and "my_alerts" resolve to the same chat rather than to two
    entries the operator has to remember to keep in step. A numeric chat id is
    unaffected. A non-string (None is the one the callers can produce) folds to
    the empty string, which every check below already refuses.

    Comparison is exact set membership after this fold, never a prefix or
    substring test: "@my_alerts_public" must not pass because "@my_alerts" is
    allowed.
    """
    if not isinstance(target, str):
        return ""
    value = target.strip().lower()
    return value[1:] if value.startswith("@") else value


def _split_declared(raw: str) -> list[str]:
    """Split one environment value into candidate targets.

    Commas and semicolons both separate, because an operator writing a list of
    channels in a .env line reaches for either.
    """
    return raw.replace(";", ",").split(",")


def own_targets() -> set[str]:
    """The operator's own notification sinks, normalised. May be empty.

    Resolution order, and why it is this order:

    1. ``HEADING_OS_SELF_TELEGRAM_TARGET``, when set, IS the allowlist. It is
       the operator declaring "this, and only this, is my sink". A per-feature
       variable that disagrees with it is then refused rather than obeyed, so
       one designated value governs all seven callers.
    2. Otherwise the allowlist is the union of the six per-feature
       ``*_TELEGRAM_TARGET`` variables the callers read. Those values are the
       operator's own routing, normally edited by hand into a gitignored
       ``.env``. Accepting them keeps a working install working while refusing
       the recipients a caller can produce WITHOUT touching the environment: a
       literal in a caller, a value derived from fetched content, an argument
       handed in by a skill. Those are the shapes this guard closes.

       **What it does not close, stated because the sentence here used to claim
       it did.** The read is ``os.environ``, not the ``.env`` FILE, so a value
       the running process assigned to one of these names is indistinguishable
       from one the operator typed. MEASURED 2026-09-01: with the six names
       cleared, ``os.environ["OPS_RADAR_TELEGRAM_TARGET"] = "@example_stranger"``
       followed by ``notify("@example_stranger", ...)`` returned True and reached
       the transport.

       Reading the file instead would be a worse trade, not a better one, and
       that is why the seam is here: ``tests/conftest.py`` contains the whole
       suite by BLANKING these names in ``os.environ``, so a resolver that went
       to the file would let a test run message the operator, and a systemd unit
       that passes the target via ``Environment=`` would go dark. An adversary
       who can assign to ``os.environ`` in this process can also call
       ``TelegramBot`` directly and skip this module entirely, so the boundary
       buys nothing against that one. Do not "harden" this to a file read
       without settling both of those first.
    3. Nothing set means an empty set, and an empty set refuses everything.
       Absent configuration must not resolve to "send anyway, somewhere".

    The read is per call, not cached at import: the callers run under systemd
    timers that call ``load_env`` after this module is imported, so a snapshot
    taken at import would be empty for exactly the processes this guards.
    """
    pinned = os.environ.get(SELF_TARGET_ENV_VAR) or ""
    sources = [pinned] if pinned.strip() else [
        os.environ.get(name) or "" for name in _FEATURE_TARGET_ENV_VARS
    ]

    allowed: set[str] = set()
    for raw in sources:
        for candidate in _split_declared(raw):
            normalised = _normalise(candidate)
            # A sentinel declared in .env is still unreachable for a bot, so it
            # never becomes an allowlist entry that a caller could then match.
            if normalised and normalised not in _UNRESOLVABLE_TARGETS:
                allowed.add(normalised)
    return allowed


def _own_sink(target: str) -> tuple[str, TelegramBot] | None:
    """The token and allowlist checks both senders run before a send.

    Returns the caller's ORIGINAL ``target`` (never the normalised form, which
    drops the "@" a channel username needs) and a bot, or None after logging
    why nothing may be sent. One copy on purpose: a second transcription of the
    allowlist check is the one that stops being fixed.
    """
    try:
        load_env()
    except (OSError, UnicodeDecodeError) as exc:
        # Both senders promise never to raise: an unreadable .env sends nothing.
        logger.warning("telegram_notify: .env unreadable (%s) - no notification sent", exc)
        return None
    token = os.environ.get("TELEGRAM_NOTIFY_BOT_TOKEN")
    if not token:
        logger.warning(
            "telegram_notify: TELEGRAM_NOTIFY_BOT_TOKEN not set in .env - "
            "no notification sent. See TELEGRAM-AND-ALERTS.md in the data repository "
            "(registry name spec-docs) for one-time setup."
        )
        return None

    wanted = _normalise(target)
    if not wanted or wanted in _UNRESOLVABLE_TARGETS:
        logger.warning(
            "telegram_notify: target %r is not bot-resolvable (a bot cannot target "
            "Telegram's own-account sentinel 'me'/'self'/'saved') - no notification "
            "sent. Configure a real channel id/@username via the relevant "
            "*_TELEGRAM_TARGET env var.",
            target,
        )
        return None

    allowed = own_targets()
    if wanted not in allowed:
        # ERROR, not WARNING, and the word REFUSED: the sibling degradations
        # above are ordinary "not configured yet" states, while this one means
        # something asked this transport to reach a recipient the operator never
        # declared. That is the case a reader must be able to find in a log.
        logger.error(
            "telegram_notify: REFUSED - target %r is not one of the operator's own "
            "notification sinks, so nothing was sent. This transport reaches the "
            "operator and no one else; an outbound message to anyone else is "
            "human-gated (.claude/rules/lethal-trifecta.md). Declare the sink in "
            "%s, or in one of %s, in the gitignored .env. Currently declared: %d "
            "target(s).",
            target,
            SELF_TARGET_ENV_VAR,
            ", ".join(_FEATURE_TARGET_ENV_VARS),
            len(allowed),
        )
        return None

    return target, TelegramBot(token)


JOURNAL_NAME = "sends.jsonl"
_JOURNAL_TEXT_CHARS = 300


def _caller(source: str | None, frame_globals: dict) -> str:
    """The journal's `caller`: `source` when given, else the calling file's basename."""
    if source:
        return str(source)
    caller_file = frame_globals.get("__file__")
    return os.path.basename(caller_file) if caller_file else "unknown"


def _journal(fn: str, outcome: str, caller: str, target_ok: bool | None,
             text: str, file_name: str | None) -> None:
    """Append one line to the send journal. Raises on a write failure; the caller handles it."""
    from scripts.utils.data_path import data_write_dir

    text = text if isinstance(text, str) else str(text or "")
    line = {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "fn": fn,
        "outcome": outcome,
        "caller": caller,
        "target_ok": target_ok,
        "chars": len(text),
        "text": text[:_JOURNAL_TEXT_CHARS],
        "file": file_name,
    }
    path = data_write_dir("runtime:telegram-notify/logs") / JOURNAL_NAME
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(line, ensure_ascii=False) + "\n")


def notify(target: str, message: str, *, source: str | None = None) -> bool:
    """Send a system notification to the operator's own sink via the bot.

    Returns True on a clean send, False on any failure (missing token,
    unresolvable target, a target that is not an own sink, transport/API
    error). NEVER raises. NEVER sends to a target outside ``own_targets()``.
    Every call writes one line to the send journal; ``source`` names the
    caller there, else the calling file's basename is used.
    """
    caller = _caller(source, sys._getframe(1).f_globals)
    outcome, target_ok = _notify(target, message)
    try:
        _journal("notify", outcome, caller, target_ok, message, None)
    except Exception as exc:  # noqa: BLE001 - a lost journal line never stops a notification
        logger.warning("telegram_notify: send journal not written: %s: %s",
                       type(exc).__name__, exc)
    return outcome == "sent"


def _notify(target: str, message: str) -> tuple[str, bool | None]:
    """(outcome, target_ok) of one text send; see ``notify``."""
    sink = _own_sink(target)
    if sink is None:
        return "refused", False
    target, bot = sink
    try:
        # Plain text (parse_mode=None): system notifications are literal lines
        # that routinely contain Markdown-special chars (_ in file paths,
        # access_count, etc.). Markdown parsing would 400 on an unbalanced token.
        bot.send_message(target, message, parse_mode=None, disable_web_page_preview=True)
    except TelegramAPIError as exc:
        logger.warning("telegram_notify: send failed: %s", exc)
        return "failed", True
    return "sent", True


# The Bot API's own limits: 50 MB per uploaded file, 1024 characters per caption.
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
_MAX_CAPTION_CHARS = 1024


def notify_file(target: str, path, caption: str = "", *, source: str | None = None) -> bool:
    """Send one file to the operator's own sink via the bot, as a document.

    Same boundary as ``notify()``: the target goes through ``_own_sink``, so a
    file can reach no recipient a text notification could not. The path must be
    absolute (a relative one would resolve against whatever directory the
    caller happens to run in, so the operator could receive a different file
    than the one named), an existing regular file, at most ``MAX_UPLOAD_BYTES``, and
    not a record whose frontmatter forbids it leaving the machine
    (``publish_refusal``, the same check the Telegram client makes before an
    upload). A caption over 1024 characters is cut to 1024.

    Returns True on a clean send, False on any refusal or failure. NEVER raises.
    NEVER sends to a target outside ``own_targets()``. Every call writes one
    line to the send journal, as ``notify`` does.
    """
    caller = _caller(source, sys._getframe(1).f_globals)
    outcome, target_ok = _notify_file(target, path, caption)
    try:
        file_name = (os.path.basename(os.fspath(path))
                     if isinstance(path, (str, os.PathLike)) else None)
        _journal("notify_file", outcome, caller, target_ok, caption, file_name or None)
    except Exception as exc:  # noqa: BLE001 - a lost journal line never stops a notification
        logger.warning("telegram_notify: send journal not written: %s: %s",
                       type(exc).__name__, exc)
    return outcome == "sent"


def _notify_file(target: str, path, caption: str) -> tuple[str, bool | None]:
    """(outcome, target_ok) of one file send; see ``notify_file``."""
    if not isinstance(path, (str, os.PathLike)) or not Path(path).is_absolute():
        logger.warning(
            "telegram_notify: file path %r is not absolute - nothing sent.", path,
        )
        return "refused", None
    # Every filesystem call before the send sits in this one handler: a
    # directory the process cannot traverse makes resolve, is_file or stat
    # raise PermissionError, and this function must not raise.
    try:
        file_path = Path(path).resolve()
        is_file = file_path.is_file()
        size = file_path.stat().st_size if is_file else 0
        # The sensitivity check reads the whole file, so only one within the limit.
        refusal = (publish_refusal(file_path)
                   if is_file and size <= MAX_UPLOAD_BYTES else None)
    except OSError as exc:
        logger.warning("telegram_notify: cannot read %s: %s - nothing sent.", path, exc)
        return "refused", None
    if not is_file:
        logger.warning(
            "telegram_notify: %s is not an existing regular file - nothing sent.",
            file_path,
        )
        return "refused", None
    if size > MAX_UPLOAD_BYTES:
        logger.warning(
            "telegram_notify: %s is %d bytes, over the Bot API upload limit of %d "
            "- nothing sent.",
            file_path, size, MAX_UPLOAD_BYTES,
        )
        return "refused", None
    if refusal:
        logger.warning(
            "telegram_notify: refusing to send %s: %s - nothing sent.",
            file_path.name, refusal,
        )
        return "refused", None

    sink = _own_sink(target)
    if sink is None:
        return "refused", False
    target, bot = sink
    try:
        bot.send_document(target, file_path, caption=caption[:_MAX_CAPTION_CHARS] or None)
    except (TelegramAPIError, OSError) as exc:
        logger.warning("telegram_notify: send failed: %s", exc)
        return "failed", True
    return "sent", True
