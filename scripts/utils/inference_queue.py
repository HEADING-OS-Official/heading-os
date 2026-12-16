"""inference_queue - one local queue in front of the Lemonade server (HOS-438).

Every local model on this machine runs on one Lemonade server. It loads a model
on the first request to it and nothing in this workspace ever unloaded one, so a
benchmark left three models resident on 2026-11-27 (HELM read `/api/v1/health`
at 02:05 that day: bge-m3 pinned, gemma4-it-12b-FLM and two Qwen models not
pinned). This module is the one place that decides when a model is loaded, which
request it serves next, and when it is unloaded again.

The store is one SQLite file, `queue.sqlite3`, in
`data_write_dir("runtime:inference-queue/state")`, in WAL mode, beside the drain
lock `drain.lock`. One worker serves at a time: whoever holds the exclusive
`fcntl` lock on `drain.lock`.

Two ways in:

* `drain()`, run by the `inference-queue.timer` every minute, serves every
  queued row, model by model, the model with the earliest deadline first,
  and then runs the idle sweep; a model stays loaded after its rows; loading
  another model first unloads it.
* `submit_and_wait()`, called by a job that needs its answer now (chronicle),
  takes the lock when it is free, serves every queued row of any model whose
  deadline sorts before its own row's, then its own model's rows up to its
  own, then, before it lets the lock go, every row that was queued at that
  moment; a model stays loaded after its rows; loading another model first
  unloads it. Else it waits for the
  drain that holds the lock. So a long batch of one model cannot starve an
  earlier row of another (HOS-454, 2026-11-28), and a caller with a long series
  of rows cannot hold the server against another caller: a row of caller B is
  served after at most one more row of caller A, whatever the deadlines
  (HOS-467, 2026-12-01).

A row whose caller gave up waiting is marked `abandoned` and is never served;
no row is ever deleted.

The server holds at most one model besides those in keep_loaded (unless one is
busy when another is needed, in which case the new one is loaded beside it), and
none that has been idle for five minutes (operator decision 2026-11-27, HOS-447;
amended 2026-12-01, HOS-469: no unload between one caller's consecutive rows,
because a reload before every call cost a median 17 s against 10 s of serving).
Two rules carry it out: loading a model first unloads every other loaded model
that is not busy and not in keep_loaded; and the idle sweep below.

Models named in keep_loaded in config/inference-hosts.yaml are exempt from both
rules (HOS-459).

* Idle sweep (`unload_idle`). Every loaded model, whether or not it ever had a
  row here, is unloaded once it has been idle for five minutes, is not busy and
  has no queued or running row. Idle start is the later of the last time this
  queue saw the server's `last_use` for it change (table `seen`) and its last
  finished row here. `last_use` is monotonic with no server clock beside it,
  so it is compared only with its own value at the previous sweep.

Deadlines only order the work; nothing is pre-loaded ahead of one.

Lemonade only. Under another `generate_provider` every entry point refuses with
`QueueRefused`, and chronicle keeps its direct call.

Usage (through the CLI, `scripts/inference-queue.py`):
    python scripts/inference-queue.py submit <model> <request-body.json> --deadline now
    python scripts/inference-queue.py drain
    python scripts/inference-queue.py unload-idle
    python scripts/inference-queue.py status
    python scripts/inference-queue.py abandon --created-before <ISO 8601 with offset>
"""

from __future__ import annotations

import fcntl
import http.client
import json
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

# ============================================================
# Contract
# ============================================================

# CONTRACT (read 2026-11-27 from
# https://raw.githubusercontent.com/lemonade-sdk/lemonade/v2026.47.1/docs/api/lemonade.md
# and docs/api/README.md at the same tag, describes Lemonade v2026.47.1)
#
# Every route below requires `Authorization: Bearer <LEMONADE_API_KEY>` when the
# server has a key set. The docs spell the routes under `/v1/`; the server also
# answers them under `/api/v1/` (README.md, Errors table: "/v0/, /v1/, /api/v0/
# or /api/v1/"), and this workspace uses `/api/v1/` throughout because `/v1/` is
# also another server's convention (see `_COMPLETION_PATH` in scripts/chronicle.py)
# and HELM read `/api/v1/health` on the live server 2026-11-27.
#
# Load:   POST /api/v1/load   body {"model_name": "<name>"}
#         200 {"status": "success", "model_name", "checkpoint", "recipe"}
#         Errors: 400 invalid_json / missing_argument / model_load_refused,
#         404 model_not_found / model_not_supported, 409 slots_pinned_error,
#         500 model_load_error. Loading an already loaded model with the same
#         options does nothing.
# Unload: POST /api/v1/unload body {"model_name": "<name>"}
#         200 {"status": "success", "message", "model_name"}
#         404 when the named model is not loaded. OMITTING model_name UNLOADS
#         EVERY MODEL, pinned ones included by the docs' wording, so `unload`
#         below refuses an empty name rather than ever sending that body.
# Health: GET /api/v1/health, no body.
#         200 {"status": "ok", "version", "model_loaded",
#              "all_models_loaded": [{"model_name", "pinned" (bool, exempt from
#              auto-eviction), "loaded" (always true for a listed model),
#              "is_busy" (active requests or maintenance), "last_use", "type",
#              ...}], ...}
#         `last_use`: "Monotonic timestamp of last access (load or inference),
#         in milliseconds" (DOCUMENTED: health section of Lemonade's
#         docs/api/lemonade.md as HELM saved it 2026-11-27 for HOS-447). No
#         server "now" comes with it, so `unload_idle` compares it only with
#         its own earlier value.
# Chat:   POST /api/v1/chat/completions, OpenAI chat body
#         {"model", "messages": [...], "max_tokens", "temperature", "stream": false}
#         200 {"choices": [{"message": {"content": "..."}}], ...}
#         The first chat request to a model that is not loaded loads it.
#         An error answers {"error": {"message": "...", ...}} (as HELM reported the
#         server's HTTP 400 answer, HOS-454 brief 2026-11-28); `serve_one` stores
#         that message beside the code.
# Models: GET /api/v1/models, no body.
#         200 {"data": [{"id": "<model>", "context_length": <int>, ...}], ...}
#         (as HELM read it in the server's answer 2026-11-28, HOS-454 brief);
#         scripts/chronicle.py reads the window its generate model is served with.

HEALTH_PATH = "/api/v1/health"
MODELS_PATH = "/api/v1/models"
LOAD_PATH = "/api/v1/load"
UNLOAD_PATH = "/api/v1/unload"
# The one record of Lemonade's chat completion path; scripts/chronicle.py's
# `_COMPLETION_PATH` table reads its Lemonade row from here.
CHAT_PATH = "/api/v1/chat/completions"

# HTTP timeouts, seconds (HELM's decision under the approved plan, HOS-438).
HEALTH_TIMEOUT = 10
# Raised from 300 to 900 under HOS-529. MEASURED 2026-12-08: after a machine
# restart two loads of the main local model in a row each timed out at 300 s.
# Warm loads of the same model were MEASURED 2026-12-07 at 78 s and 92 s. How
# long a cold load needs was not measured: 900 is a choice, not a measurement.
# A caller's timeout_s does not cut a load short; it is checked between requests.
LOAD_TIMEOUT = 900
UNLOAD_TIMEOUT = 60
# Raised from 300 to 900 under HOS-523. MEASURED 2026-12-07: a 20656-token
# request to the main local model was answered in 404 s. The largest chronicle
# input, about 35000 tokens, is estimated at about 700 s (an estimate, not a
# measurement).
CHAT_TIMEOUT = 900

# ============================================================
# Configuration
# ============================================================

DB_FILE = "queue.sqlite3"
LOCK_FILE = "drain.lock"

STALE_RUNNING = timedelta(minutes=30)
IDLE_BEFORE_UNLOAD = timedelta(minutes=5)
POLL_SECONDS = 2.0

# Host health (HOS-480). A drain that finds the host silent defers with exit 0
# and fails only past one of the two alert thresholds; a gap longer than
# OBSERVATION_GAP between two probes means the machine slept or was off, which
# is not measured downtime, so the streak restarts.
OBSERVATION_GAP = timedelta(minutes=3)
WAIT_ALERT = timedelta(minutes=15)
OUTAGE_ALERT = timedelta(minutes=60)

STATES = ("queued", "running", "done", "failed", "abandoned")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    model TEXT NOT NULL,
    request_body TEXT NOT NULL,
    deadline TEXT NOT NULL,
    state TEXT NOT NULL,
    answer TEXT,
    error TEXT,
    created TEXT NOT NULL,
    started TEXT,
    finished TEXT
);
CREATE INDEX IF NOT EXISTS requests_state_model ON requests (state, model, deadline);
CREATE TABLE IF NOT EXISTS seen (model TEXT PRIMARY KEY, last_use INTEGER, changed TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS health (id INTEGER PRIMARY KEY CHECK (id = 1), last_probe TEXT, unreachable_since TEXT);
"""


class QueueRefused(RuntimeError):
    """The queue does not serve this machine's generation provider."""


class ServerError(RuntimeError):
    """A load, unload or health call to the server failed."""


# ============================================================
# Time
# ============================================================

def _iso(moment: datetime) -> str:
    """ISO 8601 in UTC with seconds. One format, so text order is time order."""
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def now_iso() -> str:
    return _iso(datetime.now(timezone.utc))


def parse_deadline(text: str) -> str:
    """`now`, or ISO 8601 WITH an offset, as the stored UTC form.

    A deadline without an offset is refused: read as local time or as UTC, one
    of the two readings is wrong by four hours on this machine.
    """
    if text.strip().lower() == "now":
        return now_iso()
    try:
        moment = datetime.fromisoformat(text.strip())
    except ValueError as exc:
        raise ValueError(f"deadline {text!r} is not ISO 8601 or 'now'") from exc
    if moment.tzinfo is None:
        raise ValueError(f"deadline {text!r} carries no offset; write e.g. 2026-11-27T09:00:00+04:00")
    return _iso(moment)


# ============================================================
# Store
# ============================================================

def store_dir() -> Path:
    from scripts.utils.data_path import data_write_dir

    return data_write_dir("runtime:inference-queue/state")


def connect(directory: Path | None = None) -> sqlite3.Connection:
    directory = directory or store_dir()
    conn = sqlite3.connect(directory / DB_FILE, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.executescript(_SCHEMA)
    return conn


@contextmanager
def drain_lock(directory: Path | None = None):
    """Yield True when this process holds the drain lock, False when another does."""
    directory = directory or store_dir()
    with open(directory / LOCK_FILE, "a", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def insert(conn: sqlite3.Connection, model: str, body: dict, deadline: str) -> int:
    cur = conn.execute(
        "INSERT INTO requests (model, request_body, deadline, state, created) "
        "VALUES (?, ?, ?, 'queued', ?)",
        (model, json.dumps(body, ensure_ascii=False), deadline, now_iso()),
    )
    return int(cur.lastrowid)


def abandon_before(conn: sqlite3.Connection, moment_iso: str) -> list[int]:
    """Mark every `queued` row created before `moment_iso` as `abandoned`, in one transaction.

    Returns their ids in ascending order. Takes no drain lock and resolves no
    server: it only writes the store. Nothing is deleted.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        ids = [r["id"] for r in conn.execute(
            "SELECT id FROM requests WHERE state='queued' AND created < ? ORDER BY id", (moment_iso,))]
        conn.executemany("UPDATE requests SET state='abandoned' WHERE id=? AND state='queued'",
                         [(i,) for i in ids])
    except sqlite3.Error:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
    return ids


def recover_stale(conn: sqlite3.Connection) -> int:
    """A row left `running` for over 30 minutes goes back to `queued`."""
    cutoff = _iso(datetime.now(timezone.utc) - STALE_RUNNING)
    cur = conn.execute(
        "UPDATE requests SET state='queued', started=NULL "
        "WHERE state='running' AND (started IS NULL OR started < ?)",
        (cutoff,),
    )
    return cur.rowcount


def _next_row(conn: sqlite3.Connection, model: str):
    return conn.execute(
        "SELECT * FROM requests WHERE state='queued' AND model=? ORDER BY deadline, id LIMIT 1",
        (model,),
    ).fetchone()


def _next_model(conn: sqlite3.Connection, skip: list[str] | tuple[str, ...] = ()) -> str | None:
    """The model of the earliest queued row whose model is not in `skip`."""
    rows = conn.execute("SELECT model FROM requests WHERE state='queued' ORDER BY deadline, id")
    return next((row["model"] for row in rows if row["model"] not in skip), None)


def status(conn: sqlite3.Connection) -> dict:
    counts = [dict(r) for r in conn.execute(
        "SELECT model, state, COUNT(*) AS n FROM requests GROUP BY model, state ORDER BY model, state")]
    last = conn.execute(
        "SELECT id, model, error, finished FROM requests WHERE error IS NOT NULL "
        "ORDER BY finished DESC, id DESC LIMIT 1").fetchone()
    return {"counts": counts, "last_error": dict(last) if last else None}


# ============================================================
# Host health (HOS-480)
# ============================================================

_HEALTH_UPSERT = (
    "INSERT INTO health (id, last_probe, unreachable_since) VALUES (1, ?, ?) "
    "ON CONFLICT(id) DO UPDATE SET last_probe = excluded.last_probe, "
    "unreachable_since = excluded.unreachable_since")


def read_health(conn: sqlite3.Connection):
    """The one `health` row, or None before the first probe was recorded."""
    return conn.execute("SELECT last_probe, unreachable_since FROM health WHERE id = 1").fetchone()


def note_unreachable(conn: sqlite3.Connection, now: datetime) -> str:
    """Record a probe that found the host silent; return the streak start (stored form).

    The streak restarts at `now` when none is open, when no probe was recorded,
    or when the last probe is more than OBSERVATION_GAP old: the machine slept
    or was off, and that is not measured downtime.
    """
    row = read_health(conn)
    since = row["unreachable_since"] if row else None
    last = row["last_probe"] if row else None
    if since is None or last is None or now - datetime.fromisoformat(last) > OBSERVATION_GAP:
        since = _iso(now)
    conn.execute(_HEALTH_UPSERT, (_iso(now), since))
    return since


def note_reachable(conn: sqlite3.Connection, now: datetime) -> None:
    """Record a probe that reached the host: no open streak."""
    conn.execute(_HEALTH_UPSERT, (_iso(now), None))


def oldest_queued(conn: sqlite3.Connection) -> str | None:
    return conn.execute("SELECT MIN(created) FROM requests WHERE state = 'queued'").fetchone()[0]


def queued_count(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM requests WHERE state = 'queued'").fetchone()[0])


def whole_minutes(delta: timedelta) -> int:
    """Whole minutes, floored."""
    return int(delta.total_seconds() // 60)


# ============================================================
# Server
# ============================================================

class Server:
    """The Lemonade server, resolved through scripts/utils/inference_host.py."""

    def __init__(self, host: str, headers: dict, *, keep_loaded: frozenset[str] = frozenset()):
        self.host = host.rstrip("/")
        self.headers = {"Content-Type": "application/json", **headers}
        self.keep_loaded = keep_loaded

    @classmethod
    def resolve(cls) -> "Server":
        """Refuses unless the generation provider is lemonade; probes the host."""
        from scripts.utils.inference_host import (
            PROVIDER_LEMONADE,
            generation_auth_headers,
            generation_host,
            generation_provider,
            machine_list_setting,
        )

        provider = generation_provider()
        if provider != PROVIDER_LEMONADE:
            raise QueueRefused(
                f"the inference queue serves Lemonade only; generate_provider is {provider!r} "
                f"in config/inference-hosts.yaml")
        return cls(generation_host(), generation_auth_headers(),
                   keep_loaded=frozenset(machine_list_setting("keep_loaded")))

    def _call(self, method: str, path: str, body: dict | None, timeout: float) -> dict:
        from scripts.utils.user_agent import user_agent

        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(  # noqa: S310 - scheme checked by inference_host.is_http_url
            f"{self.host}{path}", data=data, method=method,
            headers={**self.headers, "User-Agent": user_agent()})
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            parsed = json.loads(resp.read().decode())
        if not isinstance(parsed, dict):
            raise ValueError(f"{path} answered {type(parsed).__name__}, not a JSON object")
        return parsed

    def _control(self, method: str, path: str, body: dict | None, timeout: float) -> dict:
        try:
            return self._call(method, path, body, timeout)
        except urllib.error.HTTPError as exc:
            raise ServerError(f"{method} {path} {body or ''}: HTTP {exc.code}") from exc
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise ServerError(f"{method} {path} {body or ''}: {exc}") from exc

    def loaded(self) -> list[dict]:
        """`all_models_loaded` of the health answer: one dict per loaded model."""
        answer = self._control("GET", HEALTH_PATH, None, HEALTH_TIMEOUT)
        models = answer.get("all_models_loaded")
        if not isinstance(models, list):
            raise ServerError(f"GET {HEALTH_PATH}: no all_models_loaded list in the answer")
        return [m for m in models if isinstance(m, dict) and m.get("loaded") is True
                and isinstance(m.get("model_name"), str)]

    def load(self, model: str) -> None:
        self._control("POST", LOAD_PATH, {"model_name": model}, LOAD_TIMEOUT)

    def unload(self, model: str) -> None:
        if not model:
            # An unload without a name unloads every model (CONTRACT above).
            raise ServerError("refusing an unload with no model name")
        self._control("POST", UNLOAD_PATH, {"model_name": model}, UNLOAD_TIMEOUT)

    def chat(self, body: dict) -> str:
        """The raw response JSON as text. Raises on any failure; the caller records it."""
        return json.dumps(self._call("POST", CHAT_PATH, body, CHAT_TIMEOUT), ensure_ascii=False)


# ============================================================
# Serving
# ============================================================

def ensure_loaded(server: Server, model: str) -> None:
    """Load `model` once when health does not list it as loaded. Raises ServerError.

    Before loading, every other loaded model is unloaded, except those in
    keep_loaded and those the server reports busy; a busy one stays and the
    new model is loaded beside it (printed). A failed unload raises
    ServerError as a failed load does. A model that is already loaded is left
    as it is, with whatever else is loaded beside it.
    """
    loaded = server.loaded()
    if any(m["model_name"] == model for m in loaded):
        return
    for entry in loaded:
        other = entry["model_name"]
        if other in server.keep_loaded:
            continue
        if entry.get("is_busy") is True:
            print(f"inference-queue: {other} is busy; loading {model} beside it", file=sys.stderr)
            continue
        server.unload(other)
    server.load(model)


def _http_error_text(exc: urllib.error.HTTPError) -> str:
    """The server's own message from an error answer, at most 300 characters.

    Lemonade answers an error as {"error": {"message": "..."}} (as HELM reported the
    server's 400 answer in the HOS-454 brief, 2026-11-28); anything else is kept as raw
    text. Never raises: an unreadable body gives a placeholder.
    """
    try:
        raw = exc.read(1000).decode("utf-8", errors="replace")
    except (OSError, http.client.HTTPException, ValueError) as read_exc:
        return f"(error body unreadable: {read_exc})"
    text = raw
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
        message = parsed["error"].get("message")
        if isinstance(message, str):
            text = message
    text = " ".join(text.split())
    return text[:300] if text else "(empty error body)"


def serve_one(conn: sqlite3.Connection, server: Server, row) -> None:
    """Send one queued row; mark it done or failed. A failed chat never raises.

    The claim is atomic: a row no longer `queued` (served by another process, or
    marked `abandoned` by its own caller) is left alone and the server is not called.
    """
    claimed = conn.execute("UPDATE requests SET state='running', started=? WHERE id=? AND state='queued'",
                           (now_iso(), row["id"])).rowcount
    if not claimed:
        return
    try:
        answer = server.chat(json.loads(row["request_body"]))
    except urllib.error.HTTPError as exc:
        error = f"chat HTTP {exc.code}: {_http_error_text(exc)}"
        _finish(conn, row["id"], "failed", None, error)
        print(f"inference-queue: row {row['id']} ({row['model']}) failed: {error}",
              file=sys.stderr)
        return
    except (OSError, http.client.HTTPException, ValueError) as exc:
        _finish(conn, row["id"], "failed", None, f"chat: {exc}")
        print(f"inference-queue: row {row['id']} ({row['model']}) failed: {exc}", file=sys.stderr)
        return
    _finish(conn, row["id"], "done", answer, None)


def _finish(conn, row_id: int, state: str, answer: str | None, error: str | None) -> None:
    conn.execute("UPDATE requests SET state=?, answer=?, error=?, finished=? WHERE id=?",
                 (state, answer, error, now_iso(), row_id))


def serve_model(conn: sqlite3.Connection, server: Server, model: str) -> None:
    """Every queued row of `model`, in deadline order. Raises ServerError on a failed load."""
    ensure_loaded(server, model)
    while (row := _next_row(conn, model)) is not None:
        serve_one(conn, server, row)


def _last_use(entry: dict) -> int | None:
    value = entry.get("last_use")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def unload_idle(conn: sqlite3.Connection, server: Server) -> list[str]:
    """One pass of the idle sweep. Returns the models unloaded. Raises ServerError.

    For every loaded model, pinned or not, first record what the server says:
    a model with no `seen` row gets one with `changed` now; a busy one, or one
    whose `last_use` differs from the stored value, has its row rewritten with
    `changed` now; an entry with no `last_use` counts as changed only when busy.
    Then it is unloaded when it is not busy, has no queued or running row here,
    and its idle start, the later of `seen.changed` and its last finished row
    here, is five minutes old or more. `seen` rows of models no longer loaded
    are deleted. Models named in keep_loaded in config/inference-hosts.yaml are
    exempt from both rules (HOS-459).
    """
    now = now_iso()
    cutoff = _iso(datetime.now(timezone.utc) - IDLE_BEFORE_UNLOAD)
    unloaded = []
    still_loaded = set()
    for entry in server.loaded():
        model = entry["model_name"]
        still_loaded.add(model)
        busy = entry.get("is_busy") is True
        last_use = _last_use(entry)
        seen = conn.execute("SELECT last_use, changed FROM seen WHERE model=?",
                            (model,)).fetchone()
        if seen is None or busy or (last_use is not None and last_use != seen["last_use"]):
            conn.execute(
                "INSERT INTO seen (model, last_use, changed) VALUES (?, ?, ?) "
                "ON CONFLICT(model) DO UPDATE SET last_use=excluded.last_use, "
                "changed=excluded.changed",
                (model, last_use, now))
            changed = now
        else:
            changed = seen["changed"]
        if busy or model in server.keep_loaded:
            continue
        pending = conn.execute(
            "SELECT COUNT(*) FROM requests WHERE model=? AND state IN ('queued', 'running')",
            (model,)).fetchone()[0]
        if pending:
            continue
        last = conn.execute("SELECT MAX(finished) FROM requests WHERE model=?",
                            (model,)).fetchone()[0]
        idle_start = max(changed, last) if last is not None else changed
        if idle_start > cutoff:
            continue
        server.unload(model)
        unloaded.append(model)
        still_loaded.discard(model)
    gone = [r["model"] for r in conn.execute("SELECT model FROM seen")
            if r["model"] not in still_loaded]
    conn.executemany("DELETE FROM seen WHERE model=?", [(m,) for m in gone])
    return unloaded


def drain(conn: sqlite3.Connection, server: Server) -> list[str]:
    """Serve every queued row, earliest deadline's model first, then run the idle sweep.

    A model stays loaded after its rows; loading the next model first unloads
    it (`ensure_loaded`). A model whose load fails (a failed health or unload
    call before the load counts as one) is printed and skipped for the rest
    of this pass: its rows stay queued, the rows of the other models are
    served and the idle sweep runs. After the sweep ServerError is raised,
    naming every such model, so the pass still ends non-zero (HOS-529).
    Returns the models the sweep unloaded when every load succeeded.
    """
    recover_stale(conn)
    failed: list[str] = []
    while (model := _next_model(conn, failed)) is not None:
        try:
            serve_model(conn, server, model)
        except ServerError as exc:
            print(f"inference-queue: load of {model} failed: {exc}; its rows stay queued",
                  file=sys.stderr)
            failed.append(model)
    unloaded = unload_idle(conn, server)
    if failed:
        if unloaded:
            print(f"inference-queue: unloaded {', '.join(unloaded)}", file=sys.stderr)
        raise ServerError(f"{len(failed)} model(s) could not be loaded: {', '.join(failed)}")
    return unloaded


# ============================================================
# Waiting caller
# ============================================================

def _row_state(conn, row_id: int):
    return conn.execute("SELECT state, answer, error FROM requests WHERE id=?",
                        (row_id,)).fetchone()


def _next_before(conn, deadline: str, row_id: int, skip: set[str]):
    """The earliest queued row whose (deadline, id) sorts before the given one, any model not in `skip`."""
    rows = conn.execute(
        "SELECT * FROM requests WHERE state='queued' AND (deadline < ? OR (deadline = ? AND id < ?)) "
        "ORDER BY deadline, id",
        (deadline, deadline, row_id),
    )
    return next((row for row in rows if row["model"] not in skip), None)


def _serve_up_to_own(conn, server: Server, model: str, row_id: int, give_up: float) -> bool:
    """Under the drain lock: every earlier queued row of any model, then `model`'s rows up to row `row_id`.

    Rows are taken in (deadline, id) order across models while any sorts before
    row `row_id`; after that only `model`'s rows, which reach `row_id` next.
    Each model is loaded when it is first needed (`ensure_loaded`, which first
    unloads the model loaded before it); a model stays loaded after its rows. A
    failed load of ANOTHER model is printed and its rows stay queued for the
    timer, as the drain leaves them; this call skips that model and goes on.
    False only when `model`'s own load fails (printed), so the caller returns
    None.
    """
    own = conn.execute("SELECT deadline FROM requests WHERE id=?", (row_id,)).fetchone()
    current = None
    skip: set[str] = set()
    while time.monotonic() < give_up and _row_state(conn, row_id)["state"] == "queued":
        row = _next_before(conn, own["deadline"], row_id, skip) or _next_row(conn, model)
        if row is None:
            break
        if row["model"] != current:
            current = None
            try:
                ensure_loaded(server, row["model"])
            except ServerError as exc:
                if row["model"] == model:
                    print(f"inference-queue: load of {model} failed: {exc}", file=sys.stderr)
                    return False
                print(f"inference-queue: load of {row['model']} failed: {exc}; "
                      f"its rows stay queued for the timer", file=sys.stderr)
                skip.add(row["model"])
                continue
            current = row["model"]
        serve_one(conn, server, row)
    return True


def _serve_waiting(conn, server: Server, model: str, timeout_s: float) -> None:
    """Under the drain lock, after this caller's own row: every row queued at this moment.

    Their ids are taken once in (deadline, id) order and served one by one; a row
    no longer `queued` is skipped (the claim in `serve_one` is guarded too). Each
    model is loaded as `_serve_up_to_own` does; a failed load is printed and that
    model's rows stay queued for the timer. A model stays loaded after its
    rows; loading another model first unloads it, so rows of the same model
    are not unloaded and reloaded between them. Stops at `timeout_s` from now.
    """
    bound = time.monotonic() + timeout_s
    ids = [r["id"] for r in conn.execute(
        "SELECT id FROM requests WHERE state='queued' ORDER BY deadline, id")]
    current = model  # the caller's own model, which its row just used
    checked = False
    skip: set[str] = set()
    for row_id in ids:
        if time.monotonic() >= bound:
            break
        row = conn.execute("SELECT * FROM requests WHERE id=?", (row_id,)).fetchone()
        if row is None or row["state"] != "queued" or row["model"] in skip:
            continue
        if row["model"] != current or not checked:
            current = None
            try:
                ensure_loaded(server, row["model"])
            except ServerError as exc:
                print(f"inference-queue: load of {row['model']} failed: {exc}; "
                      f"its rows stay queued for the timer", file=sys.stderr)
                skip.add(row["model"])
                continue
            current = row["model"]
            checked = True
        serve_one(conn, server, row)


def submit_and_wait(model: str, request_body: dict, deadline: str, timeout_s: float) -> dict | None:
    """Queue one request and return its answer JSON, or None.

    None on a timeout, a failed row or a failed load, each printed to stderr.
    On a timeout the call marks its own row `abandoned` if it is still queued, so
    no server time is spent on an answer nobody reads; after a failed load of its
    own model the row stays `queued` for the timer. Never raises for those. Raises QueueRefused
    when the provider is not Lemonade.

    When the drain lock is free this call takes it and first serves every
    queued row of ANY model whose (deadline, id) sorts before its own, in that
    order, loading each model as needed (a model stays loaded after its rows;
    loading another model first unloads it); then its own model's rows in deadline order,
    stopping once its own row is finished; no idle sweep (`_serve_up_to_own`).
    A failed load of another model leaves that model's rows queued for the
    timer and does not fail this call (MEASURED 2026-11-28, HOS-454: before
    this, a gemma4-it-12b-FLM row with an earlier deadline waited over 15
    minutes behind one caller's batch of Qwen rows). Once its own row is no longer
    queued, and before it lets the lock go, it serves every other row that was
    queued at that moment, in (deadline, id) order, with a fresh bound of
    `timeout_s` (`_serve_waiting`). A caller that holds the lock for a long
    series inserts its next row only after that, so a waiting caller's row is
    served after at most one more of its rows, whatever the deadlines (HOS-467:
    on 2026-11-30 a daily run's series held the server while another caller
    waited, gave up and left its row queued). Nothing is unloaded when its
    rows end: the model stays loaded for the caller's next row, and the
    timer's idle sweep unloads any model idle for five minutes (HOS-469). A
    failed unload before loading another model counts as a failed load of
    that model. When the lock is held it polls its row every two seconds and
    unloads nothing. `timeout_s` bounds the whole call, checked between
    requests.
    """
    # The deadline starts here, so resolving the host and a write waiting on a
    # busy store count against `timeout_s` like everything after them.
    give_up = time.monotonic() + timeout_s
    server = Server.resolve()
    directory = store_dir()
    conn = connect(directory)
    try:
        row_id = insert(conn, model, dict(request_body, model=model), parse_deadline(deadline))
        while True:
            state = _row_state(conn, row_id)
            if state["state"] == "done":
                return json.loads(state["answer"])
            if state["state"] == "failed":
                print(f"inference-queue: row {row_id} failed: {state['error']}", file=sys.stderr)
                return None
            if time.monotonic() >= give_up:
                marked = conn.execute("UPDATE requests SET state='abandoned' WHERE id=? AND state='queued'",
                                      (row_id,)).rowcount
                print(f"inference-queue: row {row_id} not answered within {timeout_s:.0f} s; "
                      + ("it is marked abandoned" if marked
                         else f"it is {_row_state(conn, row_id)['state']} and left as it is"),
                      file=sys.stderr)
                return None
            with drain_lock(directory) as held:
                if held:
                    if not _serve_up_to_own(conn, server, model, row_id, give_up):
                        return None
                    if _row_state(conn, row_id)["state"] != "queued":
                        _serve_waiting(conn, server, model, timeout_s)
                    continue
            time.sleep(POLL_SECONDS)
    finally:
        conn.close()
