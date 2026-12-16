#!/usr/bin/env python3
"""The server side of the meeting offload (HOS-463): transcription and analysis on the server GPU.

The laptop tool (`scripts/meeting-offload.py`) extracts each recording's audio,
uploads it with a `job.json` into this spool, and asks this worker to accept,
run and report the job. This file runs on the server with
`/opt/fw-venv/bin/python`; it imports only the standard library, plus `numpy`
and `faster_whisper` inside the functions that need them, and nothing from the
engine.

Subcommands (all take `--spool`, default /var/spool/meeting-offload):
    accept <job> --sha256 <hex>   check incoming/<job> and move it to queued/
    kick                          start run-pending in the background, detached
    run-pending [--device cuda] [--compute-type float16] [--whisper-model large-v3]
                [--batch-size 4] [--lemonade-url http://127.0.0.1:13305]
                [--env-file /etc/default/lemond]
                                  work every queued job, oldest first, under worker.lock
    purge <job>                   remove done/<job> of a done job; the row becomes purged
    status [<job>] [--json]       the ledger, or one job

Spool layout (every directory mode 0o700, tightened at the start of every
subcommand): incoming/<job>/, queued/<job>/, running/<job>/, done/<job>/,
failed/<job>/, the SQLite ledger jobs.db, the lock worker.lock and the log
worker.log. A job directory holds job.json and the audio file it names; a
finished one also holds result/ (transcript.txt, summary.md, followup.md,
meta.json, and manifest.sha256, written last). A job id is 16 lowercase hex
characters.

Nothing on the server is deleted except through purge, and only for a job in state done; purge then sets the job's state to purged. failed/ and leftover incoming/ directories are KEPT. A result/ left by a run that died is renamed result.stale-<time>, never removed.

The Lemonade key is LEMONADE_API_KEY from the environment, else the
LEMONADE_API_KEY= line of --env-file; it is never printed or logged.

Exit codes: 0 done (run-pending also when another run holds the lock, or when a
job failed: the failure is in the ledger); 1 accept refused (mismatch, missing file, or a job already failed), or purge refused (the job is not done, an unsafe path, or the deletion failed); 2 a bad argument or job id.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
import uuid
import wave
from datetime import datetime, timezone
from pathlib import Path

# ============================================================
# Configuration
# ============================================================

DEFAULT_SPOOL = "/var/spool/meeting-offload"
SUBDIRS = ("incoming", "queued", "running", "done", "failed")
JOB_ID = re.compile(r"^[0-9a-f]{16}$")
SAMPLE_RATE = 16000
LANG_WINDOW_SECONDS = 120
LEMONADE_CHUNK_SECONDS = 1200
CHAT_TIMEOUT_S = 1800
ERROR_CAP = 500
CALL_ERROR_CAP = 300
ENGINES = ("faster-whisper", "lemonade")
ANALYSES = ("server", "none")


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ============================================================
# Spool and ledger
# ============================================================

def prepare_spool(spool: Path) -> sqlite3.Connection:
    """Create the spool and its five directories (0o700), tighten them, open the ledger."""
    spool.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(spool, 0o700)
    for name in SUBDIRS:
        (spool / name).mkdir(mode=0o700, exist_ok=True)
        os.chmod(spool / name, 0o700)
    conn = sqlite3.connect(spool / "jobs.db", timeout=30)
    conn.execute("CREATE TABLE IF NOT EXISTS jobs(job_id TEXT PRIMARY KEY, state TEXT NOT NULL, "
                 "accepted_at TEXT, started_at TEXT, finished_at TEXT, error TEXT)")
    conn.commit()
    try:
        os.chmod(spool / "jobs.db", 0o600)
    except OSError as exc:
        print(f"meeting-offload-worker: cannot tighten jobs.db: {type(exc).__name__}", file=sys.stderr)
    return conn


def job_row(conn: sqlite3.Connection, job: str):
    return conn.execute("SELECT job_id, state, accepted_at, started_at, finished_at, error FROM jobs "
                        "WHERE job_id = ?", (job,)).fetchone()


def set_state(conn: sqlite3.Connection, job: str, state: str, started_at: str | None = None,
              finished_at: str | None = None, error: str | None = None) -> None:
    """The new state and error (cleared unless given); a time is changed only when given."""
    conn.execute("UPDATE jobs SET state = ?, started_at = COALESCE(?, started_at), "
                 "finished_at = COALESCE(?, finished_at), error = ? WHERE job_id = ?",
                 (state, started_at, finished_at, error, job))
    conn.commit()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def write_atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


# ============================================================
# accept, kick, status
# ============================================================

def cmd_accept(args, spool: Path, conn) -> int:
    job = args.job
    row = job_row(conn, job)
    if row is not None and row[1] in ("queued", "running", "done", "purged"):
        print(row[1])
        return 0
    if row is not None and row[1] == "failed":
        print("failed")
        return 1
    jobdir = spool / "incoming" / job
    try:
        meta = json.loads((jobdir / "job.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"accept {job}: job.json unreadable: {type(exc).__name__}", file=sys.stderr)
        return 1
    if not isinstance(meta, dict) or meta.get("job_id") != job:
        print(f"accept {job}: job.json does not name this job", file=sys.stderr)
        return 1
    name = meta.get("audio_name")
    if not isinstance(name, str) or not name or "/" in name or name in (".", ".."):
        print(f"accept {job}: audio_name is not a bare file name", file=sys.stderr)
        return 1
    audio = jobdir / name
    if not audio.is_file() or audio.is_symlink():
        print(f"accept {job}: the audio file is missing", file=sys.stderr)
        return 1
    try:
        digest = sha256_file(audio)
    except OSError as exc:
        print(f"accept {job}: the audio file is unreadable: {type(exc).__name__}", file=sys.stderr)
        return 1
    if digest != args.sha256.lower() or digest != str(meta.get("audio_sha256", "")).lower():
        print(f"accept {job}: sha256 mismatch", file=sys.stderr)
        return 1
    try:
        os.rename(jobdir, spool / "queued" / job)
    except OSError as exc:
        print(f"accept {job}: cannot queue: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    conn.execute("INSERT OR REPLACE INTO jobs(job_id, state, accepted_at, started_at, finished_at, error) "
                 "VALUES (?, 'queued', ?, NULL, NULL, NULL)", (job, now_utc()))
    conn.commit()
    print(f"accepted {job}")
    return 0


def cmd_kick(args, spool: Path, conn) -> int:
    fd = os.open(spool / "worker.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "run-pending", "--spool", str(spool)],
                         start_new_session=True, stdin=subprocess.DEVNULL, stdout=fd, stderr=fd)
    finally:
        os.close(fd)
    print("started")
    return 0


def _line(row) -> str:
    return " ".join("-" if v is None else str(v) for v in (row[0], row[1], row[2], row[4], row[5]))


def cmd_status(args, spool: Path, conn) -> int:
    if args.job is None:
        for row in conn.execute("SELECT job_id, state, accepted_at, started_at, finished_at, error FROM jobs "
                                "ORDER BY accepted_at, job_id"):
            print(_line(row))
        return 0
    row = job_row(conn, args.job)
    if args.json:
        print(json.dumps({"job_id": args.job, "state": row[1] if row else "unknown",
                          "error": row[5] if row else None}))
    else:
        print(_line(row) if row else f"{args.job} unknown")
    return 0


# ============================================================
# Lemonade
# ============================================================

def read_key(env_file: Path) -> str | None:
    """LEMONADE_API_KEY from the environment, else from the env file; never printed."""
    key = os.environ.get("LEMONADE_API_KEY", "").strip()
    if key:
        return key
    try:
        text = env_file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        print(f"meeting-offload-worker: env file unreadable: {type(exc).__name__}", file=sys.stderr)
        return None
    for line in text.splitlines():
        name, sep, value = line.strip().partition("=")
        if sep and name.strip() == "LEMONADE_API_KEY":
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            return value or None
    return None


def _post(url: str, key: str | None, data: bytes, content_type: str, timeout: float) -> dict:
    if not key:
        raise RuntimeError("no LEMONADE_API_KEY")
    req = urllib.request.Request(url, data=data, method="POST",  # noqa: S310 - scheme checked in cmd_run_pending
                                 headers={"Authorization": f"Bearer {key}", "Content-Type": content_type})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - scheme checked in cmd_run_pending
        return json.loads(resp.read().decode("utf-8"))


def wav_bytes(pcm: bytes) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm)
    return buf.getvalue()


def multipart(fields: dict[str, str], file_bytes: bytes) -> tuple[bytes, str]:
    boundary = uuid.uuid4().hex
    out = io.BytesIO()
    for name, value in fields.items():
        out.write(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    out.write(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="audio.wav"\r\n'
              f"Content-Type: audio/wav\r\n\r\n".encode())
    out.write(file_bytes)
    out.write(f"\r\n--{boundary}--\r\n".encode())
    return out.getvalue(), f"multipart/form-data; boundary={boundary}"


def chat(opts, key: str | None, model: str, prompt: str, max_tokens: int,
         thinking: bool | None = None) -> str | None:
    """The model's answer without <think> blocks, or None when empty. Raises on HTTP or JSON failure.

    `thinking` is job.json's `model_thinking` (slot 1's `thinking` on the laptop,
    HOS-485, HOS-488): True or False sets enable_thinking; None sends no switch.
    Every request that does not switch thinking off also carries `reasoning_effort`
    "low" (HOS-559). That is the rule of `request_fields` in scripts/utils/local_models.py,
    repeated here because this file imports nothing from the engine.
    """
    request = {"model": model, "messages": [{"role": "user", "content": prompt}], "max_tokens": max_tokens}
    if isinstance(thinking, bool):
        request["chat_template_kwargs"] = {"enable_thinking": thinking}
    if thinking is not False:
        request["reasoning_effort"] = "low"
    body = json.dumps(request).encode("utf-8")
    data = _post(f"{opts.lemonade_url}/api/v1/chat/completions", key, body, "application/json", CHAT_TIMEOUT_S)
    try:
        text = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return None
    if not isinstance(text, str):
        return None
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    return text or None


# ============================================================
# Transcription
# ============================================================

def transcribe_faster_whisper(audio, languages: list[str], opts, cache: dict):
    """Segments and language runs; the language is chosen per 120 s window among `languages`."""
    from faster_whisper import BatchedInferencePipeline, WhisperModel
    if cache.get("model") is None:
        model = WhisperModel(opts.whisper_model, device=opts.device, compute_type=opts.compute_type)
        cache["model"] = model
        cache["pipeline"] = BatchedInferencePipeline(model=model)
    model, pipeline = cache["model"], cache["pipeline"]
    win = LANG_WINDOW_SECONDS * SAMPLE_RATE
    runs: list[list] = []  # [start sample, end sample, language]
    for off in range(0, len(audio), win):
        end = min(len(audio), off + win)
        _lang, _prob, probs = model.detect_language(audio=audio[off:end])
        best = None
        for code, p in probs:
            if code in languages and (best is None or p > best[1]):
                best = (code, p)
        lang = best[0] if best else languages[0]
        if runs and runs[-1][2] == lang:
            runs[-1][1] = end
        else:
            runs.append([off, end, lang])
    segments, records = [], []
    for s, e, lang in runs:
        offset = s / SAMPLE_RATE
        segs, _info = pipeline.transcribe(audio[s:e], language=lang, batch_size=opts.batch_size, vad_filter=True)
        for seg in segs:
            segments.append({"start": seg.start + offset, "end": seg.end + offset, "text": seg.text})
        records.append({"start": offset, "end": e / SAMPLE_RATE, "language": lang})
    return segments, records


def transcribe_lemonade(audio, languages: list[str], opts, key: str | None, model: str):
    """Segments and per-piece records; pieces of at most 1200 s to Lemonade's Whisper, no restriction."""
    import numpy as np
    pcm = (np.clip(audio, -1, 1) * 32767).astype("<i2").tobytes()
    piece = LEMONADE_CHUNK_SECONDS * SAMPLE_RATE * 2  # bytes
    segments, records = [], []
    for off in range(0, len(pcm), piece):
        chunk = pcm[off:off + piece]
        start = off / 2 / SAMPLE_RATE
        seconds = len(chunk) / 2 / SAMPLE_RATE
        body, ctype = multipart({"model": model, "response_format": "verbose_json"},
                                wav_bytes(chunk))
        data = _post(f"{opts.lemonade_url}/api/v1/audio/transcriptions", key, body, ctype, max(120, seconds))
        if not isinstance(data, dict) or not isinstance(data.get("segments"), list):
            raise ValueError("the response carries no 'segments' list")
        for seg in data["segments"]:
            segments.append({"start": float(seg["start"]) + start, "end": float(seg["end"]) + start,
                             "text": str(seg.get("text", ""))})
        lang = data.get("language")
        rec = {"start": start, "end": start + seconds, "language": lang}
        if lang not in languages:
            rec["outside_languages"] = True
        records.append(rec)
    return segments, records


def transcript_text(segments: list[dict]) -> str:
    lines = []
    for seg in sorted(segments, key=lambda s: s["start"]):
        text = seg["text"].strip()
        if not text:
            continue
        sec = int(seg["start"])
        lines.append(f"[{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}] {text}")
    return "\n".join(lines) + "\n" if lines else ""


def cap(text: str, limit: int) -> str:
    """The shape of cap_transcript in scripts/meeting-loop.py."""
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]}\n(cut)\n{text[-half:]}"


def fill(template: str, values: dict[str, str]) -> str:
    """One pass, so a value (a transcript) cannot carry a placeholder in (copied from scripts/meeting-loop.py)."""
    return re.sub(r"\{(" + "|".join(map(re.escape, values)) + r")\}", lambda m: values[m.group(1)], template)


# ============================================================
# One job
# ============================================================

def process(jobdir: Path, opts, key: str | None, cache: dict) -> None:
    job = json.loads((jobdir / "job.json").read_text(encoding="utf-8"))
    engine, analysis = job["engine"], job["analysis"]
    if engine not in ENGINES or analysis not in ANALYSES:
        raise ValueError(f"unknown engine or analysis: {engine!r}, {analysis!r}")
    name = job["audio_name"]
    if not isinstance(name, str) or "/" in name or name in ("", ".", ".."):
        raise ValueError("audio_name is not a bare file name")
    languages = list(job["languages"])
    from faster_whisper import decode_audio
    t0 = time.monotonic()
    audio = decode_audio(str(jobdir / name), sampling_rate=SAMPLE_RATE)
    if engine == "faster-whisper":
        segments, runs = transcribe_faster_whisper(audio, languages, opts, cache)
    else:
        # The Lemonade Whisper model comes from job.json only (slot 4 of the
        # laptop's models file, HOS-485): this worker has no models file of its own.
        whisper = job.get("lemonade_whisper_model")
        if not isinstance(whisper, str) or not whisper:
            raise ValueError("job.json carries no lemonade_whisper_model")
        segments, runs = transcribe_lemonade(audio, languages, opts, key, whisper)
    meta = {"job_id": job["job_id"], "engine": engine, "whisper_model": opts.whisper_model,
            "device": opts.device, "compute_type": opts.compute_type, "batch_size": opts.batch_size,
            "duration_seconds": len(audio) / SAMPLE_RATE, "language_runs": runs,
            "transcribe_seconds": round(time.monotonic() - t0, 1), "analysis": analysis, "model": job["model"]}
    text = transcript_text(segments)
    outputs = {"transcript.txt": text}
    if analysis == "server":
        limit = int(job["transcript_cap"])
        max_tokens = int(job["max_tokens"])
        summary = None
        t1 = time.monotonic()
        try:
            summary = chat(opts, key, job["model"], fill(job["summary_template"],
                                                         {"event": job["event_text"], "transcript": cap(text, limit)}),
                           max_tokens, job.get("model_thinking"))
        except Exception as exc:  # noqa: BLE001 - any failure of one chat call is that call's error, never the job's
            meta["summary_error"] = f"{type(exc).__name__}: {exc}"[:CALL_ERROR_CAP]
        meta["summary_seconds"] = round(time.monotonic() - t1, 1)
        if summary:
            outputs["summary.md"] = summary
            t2 = time.monotonic()
            try:
                followup = chat(opts, key, job["model"], fill(job["followup_template"],
                                                              {"event": job["event_text"], "summary": summary}),
                                max_tokens, job.get("model_thinking"))
                if followup:
                    outputs["followup.md"] = followup
            except Exception as exc:  # noqa: BLE001 - any failure of one chat call is that call's error, never the job's
                meta["followup_error"] = f"{type(exc).__name__}: {exc}"[:CALL_ERROR_CAP]
            meta["followup_seconds"] = round(time.monotonic() - t2, 1)
    outputs["meta.json"] = json.dumps(meta, ensure_ascii=False, indent=2) + "\n"
    result = jobdir / "result"
    if result.exists():  # left by a run that died: kept aside, never deleted
        os.rename(result, jobdir / f"result.stale-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}")
    result.mkdir(mode=0o700)
    lines = []
    for fname in sorted(outputs):
        data = outputs[fname].encode("utf-8")
        write_atomic(result / fname, data)
        lines.append(f"{hashlib.sha256(data).hexdigest()}  {fname}")
    write_atomic(result / "manifest.sha256", ("\n".join(lines) + "\n").encode("utf-8"))


def recover(spool: Path, conn) -> None:
    """Reconcile every `running` or `queued` row with where its directory actually is.

    A run can die between a rename and the ledger write that follows it, so the
    directory, not the ledger, says how far the job got: done/ with a manifest is
    done, running/ goes back to queued/, queued/ stays queued, none of them fails.
    """
    rows = conn.execute("SELECT job_id, state FROM jobs WHERE state IN ('running', 'queued')").fetchall()
    for job, state in rows:
        if (spool / "done" / job / "result" / "manifest.sha256").is_file():
            set_state(conn, job, "done", finished_at=now_utc())
            print(f"{job}: recovered as done", flush=True)
        elif (spool / "running" / job).is_dir():
            try:
                os.rename(spool / "running" / job, spool / "queued" / job)
            except OSError as exc:
                error = f"cannot requeue: {type(exc).__name__}: {exc}"[:ERROR_CAP]
                set_state(conn, job, "failed", finished_at=now_utc(), error=error)
                print(f"{job}: failed: {error}", flush=True)
                continue
            set_state(conn, job, "queued")
            print(f"{job}: recovered to queued", flush=True)
        elif (spool / "queued" / job).is_dir():
            if state != "queued":
                set_state(conn, job, "queued")
        else:
            set_state(conn, job, "failed", finished_at=now_utc(), error="job directory missing")
            print(f"{job}: failed: job directory missing", flush=True)


def cmd_run_pending(args, spool: Path, conn) -> int:
    if not args.lemonade_url.startswith(("http://", "https://")):
        print("meeting-offload-worker: --lemonade-url must be http:// or https://", file=sys.stderr)
        return 2
    args.lemonade_url = args.lemonade_url.rstrip("/")
    lock = os.open(spool / "worker.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("another run holds the lock")
            return 0
        recover(spool, conn)
        key = read_key(Path(args.env_file))
        cache: dict = {}
        while True:
            row = conn.execute("SELECT job_id FROM jobs WHERE state = 'queued' "
                               "ORDER BY accepted_at, job_id LIMIT 1").fetchone()
            if row is None:
                return 0
            job = row[0]
            t0 = time.monotonic()
            running = spool / "running" / job
            try:
                os.rename(spool / "queued" / job, running)
            except OSError as exc:
                error = f"{type(exc).__name__}: {exc}"[:ERROR_CAP]
                set_state(conn, job, "failed", finished_at=now_utc(), error=error)
                print(f"{job}: failed: {error}", flush=True)
                continue
            set_state(conn, job, "running", started_at=now_utc())
            try:
                process(running, args, key, cache)
            except Exception as exc:  # noqa: BLE001 - any failure fails this job only; recorded and printed
                error = f"{type(exc).__name__}: {exc}"[:ERROR_CAP]
                try:
                    os.rename(running, spool / "failed" / job)
                except OSError as mv:
                    print(f"{job}: cannot move to failed/: {type(mv).__name__}", file=sys.stderr)
                set_state(conn, job, "failed", finished_at=now_utc(), error=error)
                print(f"{job}: failed: {error}", flush=True)
                continue
            try:
                os.rename(running, spool / "done" / job)
            except OSError as exc:  # fails this job only, never the run
                error = f"cannot move to done/: {type(exc).__name__}: {exc}"[:ERROR_CAP]
                set_state(conn, job, "failed", finished_at=now_utc(), error=error)
                print(f"{job}: failed: {error}", flush=True)
                continue
            set_state(conn, job, "done", finished_at=now_utc(), error=None)
            print(f"{job}: done in {time.monotonic() - t0:.1f} s", flush=True)
    finally:
        os.close(lock)


def cmd_purge(args, spool: Path, conn) -> int:
    """Remove done/<job> of a done job and mark it purged; no lock, run-pending never touches a done row."""
    job = args.job
    row = job_row(conn, job)
    if row is None:
        print(f"{job} unknown")
        return 0
    if row[1] == "purged":
        print(f"purged {job}")
        return 0
    if row[1] != "done":
        print(f"{job} is {row[1]}; not purged", file=sys.stderr)
        return 1
    folder = spool / "done" / job
    if folder.is_symlink() or folder.resolve().parent != (spool / "done").resolve():
        print(f"purge of {job} refused: unsafe path", file=sys.stderr)
        return 1
    if folder.exists():
        try:
            shutil.rmtree(folder)
        except OSError as exc:
            print(f"purge of {job} failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        note = ""
    else:
        note = " (no folder)"
    set_state(conn, job, "purged", error=None)
    print(f"purged {job}{note}")
    return 0


# ============================================================
# CLI
# ============================================================

def job_id(value: str) -> str:
    if not JOB_ID.match(value):
        raise argparse.ArgumentTypeError("a job id is 16 lowercase hex characters")
    return value


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("accept", help="check an uploaded job and queue it")
    p.add_argument("job", type=job_id)
    p.add_argument("--sha256", required=True)
    sub.add_parser("kick", help="start run-pending in the background")
    p = sub.add_parser("run-pending", help="work every queued job")
    p.add_argument("--device", default="cuda")
    p.add_argument("--compute-type", default="float16")
    p.add_argument("--whisper-model", default="large-v3")
    p.add_argument("--batch-size", type=int, default=4)
    p.add_argument("--lemonade-url", default="http://127.0.0.1:13305")
    p.add_argument("--env-file", default="/etc/default/lemond")
    p = sub.add_parser("purge", help="remove done/<job> of a done job")
    p.add_argument("job", type=job_id)
    p = sub.add_parser("status", help="the ledger, or one job")
    p.add_argument("job", nargs="?", type=job_id)
    p.add_argument("--json", action="store_true")
    for p in sub.choices.values():
        p.add_argument("--spool", default=DEFAULT_SPOOL)
    return ap


def main(argv=None) -> int:
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:  # argparse exits 2 on a bad argument; keep its code
        return int(exc.code or 0)
    spool = Path(args.spool)
    conn = prepare_spool(spool)
    try:
        return {"accept": cmd_accept, "kick": cmd_kick, "run-pending": cmd_run_pending,
                "purge": cmd_purge, "status": cmd_status}[args.cmd](args, spool, conn)
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
