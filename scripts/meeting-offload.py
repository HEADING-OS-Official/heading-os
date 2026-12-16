#!/usr/bin/env python3
"""The laptop side of the meeting offload (HOS-463): audio extracted here, transcription and
analysis on the AI server, results written here.

`run` lists the OBS recordings in MEETING_RECORDINGS_DIR exactly as
`scripts/meeting-loop.py process` does, READ ONLY (a recording is never moved,
renamed, written or deleted), matches each to its calendar event, copies it to
the cache, extracts its audio with ffmpeg, uploads the audio and a job.json to
the server's spool, and asks the server worker (`scripts/meeting-offload-worker.py`)
to accept it; after the candidates it kicks the worker once. In the same and
later runs it collects every finished job, checks its manifest, and writes the
same records the meeting loop writes: the transcript into the cache, a meeting
folder under `deliverables` (transcript.md, summary.md, crm-log-proposal.md),
the follow-up draft under `drafts`, and a line in the meeting loop's
processed.jsonl; then `scripts/commitments.py extract --source meeting` once.
`status` prints the ledger.

After the commitments extract, every collected job not yet purged is removed from the server with the worker's purge; a failure is retried by a later run. Nothing on the server is removed before the job is collected here, and a failed job keeps its server folder.

Nothing is sent to anyone. Nothing on the server is deleted except by the purge of a collected job; failed/ and leftover incoming/ directories on the server are KEPT.

Usage:
    meeting-offload.py run [--dry-run]
    meeting-offload.py status

Settings (.env or environment):
    MEETING_RECORDINGS_DIR      the recordings folder; unset: nothing to do
    MEETING_OFFLOAD_SSH_HOST    the ssh destination of the server; `local` runs the
                                worker on this machine; unset: nothing to do
    MEETING_OFFLOAD_SPOOL       the server spool (default /var/spool/meeting-offload)
    MEETING_OFFLOAD_WORKER      the worker command (default
                                /opt/fw-venv/bin/python /opt/meeting-offload/meeting-offload-worker.py)
    MEETING_OFFLOAD_AUDIO       opus (default) or copy
    MEETING_OFFLOAD_ENGINE      faster-whisper (default) or lemonade
    MEETING_OFFLOAD_ANALYSIS    server (default: summary on the server) or laptop
                                (summary through the local inference queue, by the
                                model in slot 1 of the models file `local-models`)
    MEETING_OFFLOAD_MODEL       the server's language model (default: slot 1 of the models file
                                `local-models`; with both empty the run stops with exit 2)
    MEETING_OFFLOAD_TRANSCRIPT_CAP  characters of transcript given to the model (default 24000)

Ledger: SQLite `offload.db` under `runtime:meeting-loop/state`, one row per
attempt; a recording's key is (path, size, mtime) and its current row is the
one with the highest attempt. Statuses: unknown_meeting, extracted, submitted,
collected, failed, gave_up (after 3 failed attempts; never retried by itself).
A finished job whose summary or follow-up is missing files no meeting folder
and no draft on attempts 1 and 2; attempt 3 files them once, with a placeholder
for what is missing (HOS-535).
A failed row whose event no longer matches becomes unknown_meeting with its
attempt and its error kept; the next attempt, with a new job id, starts only
once an event matches.
Local files (the recording copy while extracting, the audio, job.json, the
collected result) live under `runtime:meeting-loop/cache`.

Exit codes: 0 the run finished (a recording that failed is retried next run);
1 the recordings folder is set but missing, or in laptop analysis the inference
queue refused or slot 1 of the models file is empty; 2 a bad argument or setting.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.utils.api import load_api_key  # noqa: E402
from scripts.utils.atomic import atomic_write_text  # noqa: E402
from scripts.utils.data_path import data_path, data_write_dir  # noqa: E402
from scripts.utils import local_models as LM  # noqa: E402
from scripts.utils.workspace import get_default_tz  # noqa: E402

_spec = importlib.util.spec_from_file_location("meeting_loop", ROOT / "scripts" / "meeting-loop.py")
ML = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ML)

# ============================================================
# Configuration
# ============================================================

DEFAULT_SPOOL = "/var/spool/meeting-offload"
DEFAULT_WORKER = "/opt/fw-venv/bin/python /opt/meeting-offload/meeting-offload-worker.py"
# Models file slots (`local-models`, HOS-485): the analysis model and the
# Lemonade transcription model, the latter handed to the worker in job.json.
MODEL_SLOT = 1  # the main LLM, shared with commitments (HOS-488)
TRANSCRIBE_MODEL_SLOT = 4
DEFAULT_CAP = 24_000
LANGUAGES = ["ru", "en", "he", "az"]
CHOICES = {"MEETING_OFFLOAD_AUDIO": ("opus", "copy"),
           "MEETING_OFFLOAD_ENGINE": ("faster-whisper", "lemonade"),
           "MEETING_OFFLOAD_ANALYSIS": ("server", "laptop")}
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=20", "-o", "ServerAliveInterval=15"]
SSH_TIMEOUT_S = 300
RSYNC_TIMEOUT_S = 3600
FFMPEG_TIMEOUT_S = 3600
UPLOAD_TRIES = 5
UPLOAD_WAIT_S = 10
MAX_ATTEMPTS = 3
COLUMNS = ("job_id TEXT PRIMARY KEY, path TEXT, size INTEGER, mtime REAL, status TEXT, event_start TEXT, "
           "subject TEXT, audio_name TEXT, audio_sha256 TEXT, created_at TEXT, updated_at TEXT, error TEXT, "
           "deliverable_folder TEXT, attempt INTEGER NOT NULL, purged_at TEXT")


def setting(name: str) -> str:
    return (load_api_key(name, required=False) or "").strip()


def read_settings():
    """The settings as a dict, or an exit code (2) after naming the bad one."""
    cfg = {"spool": setting("MEETING_OFFLOAD_SPOOL") or DEFAULT_SPOOL,
           "worker": shlex.split(setting("MEETING_OFFLOAD_WORKER") or DEFAULT_WORKER),
           "model": setting("MEETING_OFFLOAD_MODEL") or LM.model(MODEL_SLOT),
           "lemonade_whisper_model": LM.model(TRANSCRIBE_MODEL_SLOT),
           # Slot 1's `thinking` follows slot 1's model only, never an override.
           "model_thinking": None if setting("MEETING_OFFLOAD_MODEL") else LM.thinking(MODEL_SLOT)}
    for name, allowed in CHOICES.items():
        value = setting(name) or allowed[0]
        if value not in allowed:
            print(f"meeting-offload: {name} must be one of {', '.join(allowed)}", file=sys.stderr)
            return 2
        cfg[name.rpartition("_")[2].lower()] = value
    if not cfg["model"]:
        print("meeting-offload: no language model; fill slot 1 of `local-models` or set MEETING_OFFLOAD_MODEL",
              file=sys.stderr)
        return 2
    if cfg["engine"] == "lemonade" and not cfg["lemonade_whisper_model"]:
        print("meeting-offload: MEETING_OFFLOAD_ENGINE is lemonade and slot 4 of `local-models` is empty",
              file=sys.stderr)
        return 2
    raw = setting("MEETING_OFFLOAD_TRANSCRIPT_CAP")
    try:
        cfg["cap"] = int(raw) if raw else DEFAULT_CAP
    except ValueError:
        cfg["cap"] = 0
    if cfg["cap"] <= 0:
        print("meeting-offload: MEETING_OFFLOAD_TRANSCRIPT_CAP must be a positive integer", file=sys.stderr)
        return 2
    if not cfg["worker"]:
        print("meeting-offload: MEETING_OFFLOAD_WORKER is empty", file=sys.stderr)
        return 2
    return cfg


def local_now() -> str:
    return datetime.now(get_default_tz()).isoformat(timespec="seconds")


def last_line(text: str | None) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return lines[-1][:300] if lines else "no output"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def cap(text: str, limit: int) -> str:
    """The shape of ML.cap_transcript, with MEETING_OFFLOAD_TRANSCRIPT_CAP as the limit."""
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]}\n(cut)\n{text[-half:]}"


# ============================================================
# Transport
# ============================================================

class Transport:
    """Worker commands and file copies, over ssh and rsync, or locally for `local`.

    The host and the spool travel only as argv elements; no shell runs on this side.
    """

    def __init__(self, host: str, spool: str, worker: list[str]):
        self.host, self.spool, self.worker = host, spool, worker
        self.local = host == "local"

    def _run(self, argv: list[str], timeout: int):
        """The CompletedProcess, or None after one stderr line when it could not run."""
        try:
            return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f"meeting-offload: {argv[0]} failed: {type(exc).__name__}", file=sys.stderr)
            return None

    def command(self, argv: list[str]):
        if self.local:
            return self._run(argv, SSH_TIMEOUT_S)
        return self._run(["ssh", *SSH_OPTS, self.host, shlex.join(argv)], SSH_TIMEOUT_S)

    def worker_cmd(self, args: list[str]):
        return self.command([*self.worker, *args, "--spool", self.spool])

    def make_incoming(self, job: str):
        """None when <spool>/incoming/<job> now exists, else the error line."""
        done = self.command(["mkdir", "-m", "700", f"{self.spool}/incoming/{job}"])
        if done is None:
            return "mkdir could not run"
        if done.returncode == 0 or (done.returncode == 1 and "File exists" in (done.stderr or "")):
            return None
        return last_line(done.stderr)

    def _rsync(self, src: str, dst: str, recursive: bool = False):
        argv = ["rsync", *(["-r"] if recursive else []), "--partial", "--timeout=120"]
        if not self.local:
            argv += ["-e", "ssh " + " ".join(SSH_OPTS)]
        return self._run([*argv, src, dst], RSYNC_TIMEOUT_S)

    def upload(self, src: Path, dst: str):
        """None when copied, else the last error line; up to UPLOAD_TRIES attempts, --partial resumes."""
        error = "rsync could not run"
        for n in range(UPLOAD_TRIES):
            if n:
                time.sleep(UPLOAD_WAIT_S)
            done = self._rsync(str(src), dst if self.local else f"{self.host}:{dst}")
            if done is not None and done.returncode == 0:
                return None
            if done is not None:
                error = last_line(done.stderr)
        return error

    def collect(self, src_dir: str, dest: Path):
        src = src_dir.rstrip("/") + "/"
        done = self._rsync(src if self.local else f"{self.host}:{src}", str(dest) + "/", recursive=True)
        if done is None:
            return "rsync could not run"
        return None if done.returncode == 0 else last_line(done.stderr)


# ============================================================
# Ledger
# ============================================================

def open_ledger(write: bool):
    """The ledger connection; for a dry run read-only, or None when there is none yet."""
    if write:
        conn = sqlite3.connect(data_write_dir("runtime:meeting-loop/state") / "offload.db", timeout=30)
        conn.execute(f"CREATE TABLE IF NOT EXISTS jobs({COLUMNS})")
        if "purged_at" not in {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}:
            conn.execute("ALTER TABLE jobs ADD COLUMN purged_at TEXT")  # a ledger from before HOS-465
        conn.commit()
    else:
        path = data_path("runtime:meeting-loop/state") / "offload.db"
        if not path.is_file():
            return None
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def current_row(conn, key: tuple):
    if conn is None:
        return None
    try:
        return conn.execute("SELECT * FROM jobs WHERE path = ? AND size = ? AND mtime = ? "
                            "ORDER BY attempt DESC LIMIT 1", key).fetchone()
    except sqlite3.OperationalError as exc:  # a read-only ledger without the table yet
        print(f"meeting-offload: ledger unreadable: {exc}", file=sys.stderr)
        return None


def job_id_for(key: tuple, attempt: int) -> str:
    path, size, mtime = key
    return hashlib.sha256(f"{path}\0{size}\0{mtime!r}\0{attempt}".encode("utf-8")).hexdigest()[:16]


def insert(conn, key: tuple, attempt: int, status: str, event: dict | None) -> str:
    job = job_id_for(key, attempt)
    now = local_now()
    conn.execute("INSERT INTO jobs(job_id, path, size, mtime, status, event_start, subject, created_at, "
                 "updated_at, attempt) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (job, *key, status, event["start"].isoformat() if event else None,
                  event["subject"] if event else None, now, now, attempt))
    conn.commit()
    return job


OPTIONAL_COLUMNS = ("audio_name", "audio_sha256", "subject", "event_start", "deliverable_folder")
UPDATE_SQL = ("UPDATE jobs SET status = ?, error = ?, updated_at = ?, "  # the order of OPTIONAL_COLUMNS
              "audio_name = CASE WHEN ? THEN ? ELSE audio_name END, "
              "audio_sha256 = CASE WHEN ? THEN ? ELSE audio_sha256 END, "
              "subject = CASE WHEN ? THEN ? ELSE subject END, "
              "event_start = CASE WHEN ? THEN ? ELSE event_start END, "
              "deliverable_folder = CASE WHEN ? THEN ? ELSE deliverable_folder END "
              "WHERE job_id = ?")


def update(conn, job: str, status: str, error: str | None = None, **cols) -> None:
    """Every write of a row: the status, the error (cleared unless given), updated_at, and the
    optional columns named in `cols` (None writes NULL); any other name is a TypeError."""
    unknown = set(cols) - set(OPTIONAL_COLUMNS)
    if unknown:
        raise TypeError(f"not a ledger column: {sorted(unknown)}")
    params = [status, error, local_now()]
    for c in OPTIONAL_COLUMNS:
        params += [c in cols, cols.get(c)]
    conn.execute(UPDATE_SQL, (*params, job))
    conn.commit()


def drop_local(cache: Path, job: str, audio_name: str | None) -> None:
    """This attempt's own copies: the audio and the job file. Never a recording."""
    if audio_name:
        (cache / audio_name).unlink(missing_ok=True)
    (cache / f"{job}.job.json").unlink(missing_ok=True)


# ============================================================
# Extract and submit
# ============================================================

def ffmpeg_exe() -> str | None:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    fallback = Path.home() / ".local" / "bin" / "ffmpeg"
    return str(fallback) if fallback.is_file() else None


def extract(path: Path, job: str, audio: str, cache: Path):
    """(audio file, sha256) or (None, error text). The recording is only read, through a local copy."""
    exe = ffmpeg_exe()
    if exe is None:
        return None, "ffmpeg not found"
    copy = cache / f"{job}.recording{path.suffix}"
    out = cache / (f"{job}.audio.opus" if audio == "opus" else f"{job}.audio.mka")
    codec = ["-c:a", "libopus", "-b:a", "24k"] if audio == "opus" else ["-c:a", "copy"]
    try:
        try:
            ML.local_copy(path, copy)
        except OSError as exc:
            return None, f"copy failed: {type(exc).__name__}: {exc}"
        try:
            done = subprocess.run([exe, "-nostdin", "-v", "error", "-y", "-i", str(copy), "-vn", "-map", "0:a:0",
                                   "-ac", "1", "-ar", "16000", *codec, str(out)],
                                  capture_output=True, text=True, timeout=FFMPEG_TIMEOUT_S, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            out.unlink(missing_ok=True)
            return None, "ffmpeg timed out"
        except OSError as exc:
            out.unlink(missing_ok=True)
            return None, f"ffmpeg failed: {type(exc).__name__}"
        if done.returncode != 0:
            out.unlink(missing_ok=True)
            return None, f"ffmpeg exited {done.returncode}: {(done.stderr or '').strip()[-300:]}"
        try:
            return out, sha256_file(out)
        except OSError as exc:
            out.unlink(missing_ok=True)
            return None, f"audio unreadable: {type(exc).__name__}"
    finally:
        copy.unlink(missing_ok=True)  # our own copy; the recording itself is untouched


def submit(tp: Transport, cfg: dict, row, event: dict, cache: Path, ready: dict) -> str | None:
    """None when the worker accepted the job, else the last error line."""
    job, audio_name = row["job_id"], row["audio_name"]
    spec = {"job_id": job, "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "audio_name": audio_name, "audio_sha256": row["audio_sha256"], "engine": cfg["engine"],
            "languages": LANGUAGES, "analysis": "server" if cfg["analysis"] == "server" else "none",
            "model": cfg["model"], "event_text": ML.event_text(event),
            "lemonade_whisper_model": cfg["lemonade_whisper_model"],
            "model_thinking": cfg["model_thinking"],
            "summary_template": ML.SUMMARY_PROMPT.read_text(encoding="utf-8"),
            "followup_template": ML.FOLLOWUP_PROMPT.read_text(encoding="utf-8"),
            "transcript_cap": cfg["cap"], "max_tokens": ML.MAX_TOKENS}
    job_file = cache / f"{job}.job.json"
    atomic_write_text(job_file, json.dumps(spec, ensure_ascii=False, indent=2) + "\n", mode=0o600)
    if not ready.get("spool"):  # any worker subcommand creates and tightens the spool
        done = tp.worker_cmd(["status"])
        if done is None or done.returncode != 0:
            return "worker status: " + (last_line(done.stderr) if done else "could not run")
        ready["spool"] = True
    error = tp.make_incoming(job)
    if error:
        return f"mkdir: {error}"
    incoming = f"{tp.spool}/incoming/{job}"
    error = tp.upload(cache / audio_name, f"{incoming}/{audio_name}") or tp.upload(job_file, f"{incoming}/job.json")
    if error:
        return f"upload: {error}"
    done = tp.worker_cmd(["accept", job, "--sha256", row["audio_sha256"]])
    if done is None:
        return "accept could not run"
    if done.returncode != 0:
        return f"accept: {last_line(done.stderr or done.stdout)}"
    return None


# ============================================================
# Collect
# ============================================================

def verify_manifest(result: Path) -> bool:
    try:
        lines = (result / "manifest.sha256").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return False
    if not lines:
        return False
    for line in lines:
        digest, sep, name = line.partition("  ")
        if not sep or not name or "/" in name or name in (".", ".."):
            return False
        try:
            if sha256_file(result / name) != digest:
                return False
        except OSError:
            return False
    return True


def collect_one(tp: Transport, cfg: dict, conn, row, cache: Path, tz, own, deadline) -> str:
    """The row's new status, or "" when it stays submitted. Raises ML.Stop."""
    job = row["job_id"]
    done = tp.worker_cmd(["status", job, "--json"])
    if done is None or done.returncode != 0:
        return ""
    try:
        reply = json.loads(done.stdout)
        state = reply["state"]
    except (ValueError, KeyError, TypeError):
        return ""
    if state in ("queued", "running"):
        return ""
    if state != "done":
        error = (str(reply.get("error") or "the worker failed the job") if state == "failed"
                 else "worker has no record of the job")
        update(conn, job, "failed", error=error)
        drop_local(cache, job, row["audio_name"])
        return "failed"
    dest = cache / f"{job}.result"
    dest.mkdir(mode=0o700, exist_ok=True)
    if tp.collect(f"{tp.spool}/done/{job}/result", dest):
        return ""
    if not verify_manifest(dest):
        update(conn, job, "failed", error="manifest mismatch")
        drop_local(cache, job, row["audio_name"])
        return "failed"
    path = Path(row["path"])
    start = ML.recording_start(path, row["mtime"], tz)
    event = ML.match_event(start, tz)
    if event is None:
        update(conn, job, "failed", error="event no longer matches")
        drop_local(cache, job, row["audio_name"])
        return "failed"
    try:  # a result that cannot be read is a failed attempt, never a crash of the run
        meta = json.loads((dest / "meta.json").read_text(encoding="utf-8"))
        text = (dest / "transcript.txt").read_text(encoding="utf-8")
        analysis = meta.get("analysis") if isinstance(meta, dict) else None
        if analysis == "server":
            summary = (dest / "summary.md").read_text(encoding="utf-8") if (dest / "summary.md").is_file() else None
            followup = (dest / "followup.md").read_text(encoding="utf-8") if (dest / "followup.md").is_file() else None
    except (OSError, ValueError) as exc:
        update(conn, job, "failed", error=f"result unreadable: {type(exc).__name__}")
        drop_local(cache, job, row["audio_name"])
        return "failed"
    ev = ML.event_text(event)
    if analysis != "server":
        # HOS-539: `ML.ask` takes the model as its third argument and the two calls below gave
        # two, so this branch raised TypeError. The local queue gets slot 1 of the models file,
        # as the meeting loop does and as the request body's `thinking` already follows;
        # MEETING_OFFLOAD_MODEL names the server's model and is not used here.
        local_model = LM.model(MODEL_SLOT)
        if not local_model:
            raise ML.Stop("slot 1 of the models file `local-models` is empty; laptop analysis cannot run")
        summary = ML.ask(ML.fill(ML.SUMMARY_PROMPT.read_text(encoding="utf-8"),
                                 {"event": ev, "transcript": cap(text, cfg["cap"])}), deadline, local_model)
        followup = ML.ask(ML.fill(ML.FOLLOWUP_PROMPT.read_text(encoding="utf-8"),
                                  {"event": ev, "summary": summary or ML.NO_ANSWER}), deadline,
                          local_model) if summary else None
    event_start = event["start"].isoformat()
    atomic_write_text(data_write_dir("runtime:meeting-loop/cache") / f"{path.stem}.txt",
                      f"Subject: {event['subject'] or 'unknown'}\nEvent-Start: {event_start or 'unknown'}\n"
                      f"Recording: {path.name}\n\n{text}", mode=0o600)
    complete = bool(summary and followup)
    if not complete and row["attempt"] < MAX_ATTEMPTS:
        # HOS-535: an attempt that will be repeated files nothing. Before it, every failed
        # attempt filed its own meeting folder and draft, so one recording left up to three
        # copies. The transcript is already in the cache file written above.
        print(f"meeting-offload: job {job}: summary or follow-up missing on attempt {row['attempt']} of "
              f"{MAX_ATTEMPTS}; nothing filed, retried by a later run", file=sys.stderr)
        update(conn, job, "failed", error="summary or follow-up missing",
               subject=event["subject"], event_start=event_start)
        drop_local(cache, job, row["audio_name"])
        return "failed"
    # Complete, or the last attempt: filed once. On the last attempt the folder carries the
    # placeholder for what is missing, the row is failed, and the next run marks it gave_up.
    name = f"{start:%Y-%m-%d-%H%M}_meeting-{ML.slug(event['subject'])}"
    folder = ML.new_folder(data_write_dir("deliverables"), name)
    atomic_write_text(folder / "transcript.md", f"# Transcript: {event['subject']}\n\nRecording: {path.name}\n"
                                                f"Event start: {event_start}\n\n{text}")
    atomic_write_text(folder / "summary.md", f"# Summary: {event['subject']}\n\n{summary or ML.NO_ANSWER}\n")
    atomic_write_text(folder / "crm-log-proposal.md", ML._crm_proposal(event, start, own))
    draft = ML.new_folder(data_write_dir("drafts"), f"{name}-followup")
    atomic_write_text(draft / "followup.md", f"# Follow-up draft (not sent): {event['subject']}\n\n"
                                            f"{followup or ML.NO_ANSWER}\n")
    ML.append_state({"path": row["path"], "size": row["size"], "mtime": row["mtime"],
                     "status": "done" if complete else "failed", "subject": event["subject"],
                     "event_start": event_start, "processed_at": datetime.now(tz).isoformat(timespec="seconds"),
                     "deliverable_folder": folder.name})
    status = "collected" if complete else "failed"
    update(conn, job, status, error=None if complete else "summary or follow-up missing",
           deliverable_folder=folder.name, subject=event["subject"], event_start=event_start)
    drop_local(cache, job, row["audio_name"])
    return status


# ============================================================
# run, status
# ============================================================

def purge_collected(tp: Transport, conn) -> None:
    """Ask the worker to remove each collected job's server folder; a failure is retried next run.

    The only place this tool asks the server to delete anything. purged_at has its own
    statement: status, error and updated_at stay as they are.
    """
    for row in conn.execute("SELECT job_id FROM jobs WHERE status = 'collected' AND purged_at IS NULL "
                            "ORDER BY created_at, job_id").fetchall():
        job = row["job_id"]
        done = tp.worker_cmd(["purge", job])
        if done is None:
            print(f"offload: {job}: purge failed: transport error", file=sys.stderr)
            continue
        if done.returncode != 0:
            print(f"offload: {job}: purge failed: {last_line(done.stderr)}", file=sys.stderr)
            continue
        conn.execute("UPDATE jobs SET purged_at = ? WHERE job_id = ?", (local_now(), job))
        conn.commit()
        print(f"offload: {job}: purged on the server")


def cmd_run(args) -> int:
    folder = setting("MEETING_RECORDINGS_DIR")
    if not folder:
        print("meeting-offload: MEETING_RECORDINGS_DIR not set")
        return 0
    rec_dir = Path(folder)
    link = ML.symlinked_component(rec_dir)
    if link is not None:
        print(f"meeting-offload: MEETING_RECORDINGS_DIR has a symlinked component ({link}); refused", file=sys.stderr)
        return 1
    if not rec_dir.is_dir():
        print(f"meeting-offload: MEETING_RECORDINGS_DIR is not an existing directory: {rec_dir}", file=sys.stderr)
        return 1
    host = setting("MEETING_OFFLOAD_SSH_HOST")
    if not host:
        print("meeting-offload: MEETING_OFFLOAD_SSH_HOST not set")
        return 0
    if host.startswith("-"):
        print("meeting-offload: MEETING_OFFLOAD_SSH_HOST must not start with '-'", file=sys.stderr)
        return 2
    cfg = read_settings()
    if isinstance(cfg, int):
        return cfg
    root = rec_dir.resolve()
    tz = get_default_tz()
    now = datetime.now(timezone.utc)
    state = ML.read_state()
    conn = open_ledger(write=not args.dry_run)
    cache = None if args.dry_run else data_write_dir("runtime:meeting-loop/cache")
    pending, young = [], 0
    for path in sorted(rec_dir.iterdir()):
        if path.suffix.lower() not in ML.RECORDING_EXTS:
            continue
        st = ML.safe_recording(path, root)
        if st is None:
            continue
        if now - datetime.fromtimestamp(st.st_mtime, tz=timezone.utc) < ML.SETTLE:
            young += 1
            continue
        key = (str(path), st.st_size, st.st_mtime)
        if not ML.is_pending(state.get(key), st.st_mtime, now):
            continue
        cur = current_row(conn, key)
        status = cur["status"] if cur else None
        if status == "failed" and cur["attempt"] >= MAX_ATTEMPTS:
            if not args.dry_run:
                update(conn, cur["job_id"], "gave_up", error=f"gave up after {cur['attempt']} attempts: {cur['error']}")
                drop_local(cache, cur["job_id"], cur["audio_name"])
                print(f"offload: {path.name}: gave_up")
            continue
        if (status in (None, "extracted", "failed")
                or (status == "unknown_meeting" and ML.is_pending({"status": "unknown_meeting"}, st.st_mtime, now))):
            pending.append((path, st.st_size, st.st_mtime))
    print(f"offload: {len(pending)} recording(s) to process, {young} still too young")
    if args.dry_run:
        for path, _size, mtime in pending:
            start = ML.recording_start(path, mtime, tz)
            event = ML.match_event(start, tz)
            print(f"  would process a recording starting {start:%Y-%m-%d %H:%M}: "
                  f"{'matched an event' if event else 'no event matched'}")
        return 0
    tp = Transport(host, cfg["spool"], cfg["worker"])
    ready: dict = {}
    submitted = 0
    for path, size, mtime in pending:
        st = ML.safe_recording(path, root)  # again just before the file is opened
        if st is None or (st.st_size, st.st_mtime) != (size, mtime):
            continue  # changed since the listing: the next run sees it afresh
        key = (str(path), size, mtime)
        start = ML.recording_start(path, mtime, tz)
        event = ML.match_event(start, tz)
        cur = current_row(conn, key)
        status = cur["status"] if cur else None
        if event is None:
            if cur is None:
                insert(conn, key, 1, "unknown_meeting", None)
            else:
                # The current row waits for the calendar with its attempt unchanged. A row that
                # FAILED keeps its error: that marks its job id as possibly known to the worker,
                # so a new attempt is inserted once an event matches (below), never a reuse.
                update(conn, cur["job_id"], "unknown_meeting", error=cur["error"] if status != "extracted" else None,
                       subject=None, event_start=None)
            print(f"offload: {path.name}: unknown_meeting")
            continue
        ev_cols = {"subject": event["subject"], "event_start": event["start"].isoformat()}
        if cur is None or status == "failed" or (status == "unknown_meeting" and cur["error"]):
            # Inserted as `extracted` with no audio yet: a run that dies before step 3 finishes
            # resumes this same job id (the audio check below finds nothing and extracts).
            job = insert(conn, key, cur["attempt"] + 1 if cur else 1, "extracted", event)
        else:
            job = cur["job_id"]
            update(conn, job, status, **ev_cols)
        row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job,)).fetchone()
        reuse = False
        if row["status"] == "extracted" and row["audio_name"] and row["audio_sha256"]:
            try:
                reuse = sha256_file(cache / row["audio_name"]) == row["audio_sha256"]
            except OSError:
                reuse = False
        if not reuse:
            out, result = extract(path, job, cfg["audio"], cache)
            if out is None:
                print(f"meeting-offload: {path.name}: {result}", file=sys.stderr)
                update(conn, job, "failed", error=result, audio_name=None, audio_sha256=None)
                drop_local(cache, job, None)
                print(f"offload: {path.name}: failed")
                continue
            update(conn, job, "extracted", audio_name=out.name, audio_sha256=result)
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job,)).fetchone()
        error = submit(tp, cfg, row, event, cache, ready)
        if error:
            print(f"meeting-offload: {path.name}: submit failed: {error}", file=sys.stderr)
            update(conn, job, "failed", error=error)
            drop_local(cache, job, row["audio_name"])
            print(f"offload: {path.name}: failed")
            continue
        update(conn, job, "submitted")
        submitted += 1
        print(f"offload: {path.name}: submitted")
    if submitted:
        done = tp.worker_cmd(["kick"])
        print(f"offload: kick: {last_line(done.stdout) if done and done.returncode == 0 else 'failed'}")
    own = ML.own_domains()
    deadline = ML._deadline(tz)
    collected, code = 0, 0
    for row in conn.execute("SELECT * FROM jobs WHERE status = 'submitted' ORDER BY created_at, job_id").fetchall():
        try:
            status = collect_one(tp, cfg, conn, row, cache, tz, own, deadline)
        except ML.Stop as exc:
            print(f"meeting-offload: {exc}", file=sys.stderr)
            code = 1
            break
        if status:
            print(f"offload: job {row['job_id']}: {status}")
        collected += status == "collected"
    if collected:
        ML.run_extract()
    purge_collected(tp, conn)
    conn.close()
    return code


def cmd_status(args) -> int:
    conn = open_ledger(write=False)
    if conn is None:
        return 0
    try:
        cur = conn.execute("SELECT * FROM jobs ORDER BY created_at, job_id")
        rows = cur.fetchall()
        has_purged = "purged_at" in {d[0] for d in cur.description}  # False on a ledger from before HOS-465
    except sqlite3.OperationalError as exc:
        print(f"meeting-offload: ledger unreadable: {exc}", file=sys.stderr)
        return 0
    for r in rows:
        purged_at = r["purged_at"] if has_purged else None
        print(" ".join("-" if v is None else str(v)
                       for v in (r["job_id"], r["attempt"], r["status"], r["subject"], r["updated_at"], purged_at,
                                 r["error"])))
    conn.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run", help="submit new recordings and collect finished jobs")
    p.add_argument("--dry-run", action="store_true", help="list the candidates; contact nothing, write nothing")
    sub.add_parser("status", help="print the ledger")
    return ap


def main(argv=None) -> int:
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:  # argparse exits 2 on a bad argument; keep its code
        return int(exc.code or 0)
    return {"run": cmd_run, "status": cmd_status}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
