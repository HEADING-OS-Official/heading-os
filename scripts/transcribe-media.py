#!/usr/bin/env python3
"""Transcribe speech in a local audio or video file to text, without it leaving the machine.

Two engines. The `lemonade` engine (the default) decodes the input with PyAV to
16 kHz mono WAV and sends it, with a bearer key, to the OpenAI-compatible
transcription endpoint of the configured Lemonade host (`generate:` in
config/inference-hosts.yaml, or HEADING_OS_INFERENCE_GENERATE_HOST). On this
machine that host is the Windows side of the same laptop, reached over the WSL
NAT gateway, where Whisper runs on the GPU. Nothing leaves the machine, and
this is not an outbound send. The `local` engine runs faster-whisper
(CTranslate2) on the CPU inside WSL; its model is downloaded once into the
HuggingFace cache (~/.cache/huggingface) and reused offline afterwards.

When Lemonade cannot be reached and --engine was not given, the script says so
in one stderr line and falls back to the local engine; under an explicit
--engine lemonade it exits 1 instead. It never falls back silently.

MEASURED 2026-11-18 on a 5:54 Hebrew recording (16 kHz mono WAV) through
Lemonade: Whisper-Large-v3 on the NPU 366 s, looping on one phrase from 240 s to
the end; on the GPU (vulkan) 199 s, with -fa 148 s and the same text;
Whisper-Large-v3-Turbo on the GPU with -fa 64 s and on the NPU 122 s, both
looping near the end; Whisper-Large-v3 on the GPU with "-fa -mc 0" 79 s and no
loop anywhere, the chosen setting; Whisper-Large-v3-Turbo with "-fa -mc 0" 52 s
and no loop, but it garbles the passage around 280 s. The Lemonade-side
settings (backend vulkan, args "-fa -mc 0") are stored in Lemonade for
Whisper-Large-v3, not in this script.

Container decoding goes through PyAV, so .mp4/.mkv/.mov/.webm are read directly
with no ffmpeg step.

Usage:
    python scripts/transcribe-media.py clip.mp4
    python scripts/transcribe-media.py clip.mp4 --format srt --out clip.srt
    python scripts/transcribe-media.py call.m4a --language ru --timestamps
    python scripts/transcribe-media.py talk.mp4 --engine local --model small --format json
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


from scripts.utils.venv_guard import ensure_venv  # noqa: E402

ensure_venv()
from scripts.utils.colors import BOLD, CYAN, GRAY, GREEN, RED, RESET  # noqa: E402

# `medium`, not large-v3, and the measurement is the reason. Over 120s of real
# speech on the batched path, large-v3 returned the transcript with ZERO commas,
# periods or capitals, while medium punctuated it properly (29/34/53) AND ran
# faster (0.94x vs 0.76x realtime). An unreadable wall of lowercase is not the
# higher-quality answer. large-v3 stays reachable via --model, where it is worth
# having on the --sequential path; batched it is the pathological one.
DEFAULT_MODEL = "medium"
# Models that lose punctuation under batched decoding (measured, see above).
UNPUNCTUATED_WHEN_BATCHED = ("large-v3",)
# int8 is the only quantisation this CPU reports beyond float32, and it is the
# standard speed/accuracy tradeoff for CTranslate2 on CPU.
DEFAULT_COMPUTE_TYPE = "int8"
DEFAULT_BATCH_SIZE = 8
FORMATS = ("txt", "srt", "vtt", "json")
# Batched inference is ~7x faster on this CPU (measured: large-v3 over 120s of
# speech, 0.11x -> 0.76x realtime), but it segments by VAD chunk, so 120s came
# back as 5 cues instead of 37. That is fine for prose and useless for
# subtitles, so the subtitle formats default to the sequential path.
FINE_GRAINED_FORMATS = ("srt", "vtt")
# Batching also costs punctuation unevenly: on an 86s Russian note, `medium`
# punctuated two of three chunks and returned the third as a bare lowercase run,
# where the sequential path punctuated all of it and split it into 12 sentences.
# Sequential is 2.6x slower (0.33x vs 0.87x realtime), which is nothing on a
# short note and hours on a long recording - so short files buy the quality and
# long ones buy the speed.
SEQUENTIAL_UNDER_SECONDS = 600
# A punctuated `initial_prompt` looks like the obvious cure for batched
# large-v3's unpunctuated output, and on a 30s clip it works. On the full 120s
# it DESTROYS CONTENT: two of five chunks came back as a verbatim echo of the
# prompt, and the speech they covered was simply gone from the transcript.
# Losing 40% of a recording is far worse than losing commas, so there is no
# default prompt. --prompt stays available as an explicit, eyes-open override.
PROMPT_ECHO_WARNING = (
    "a prompt can be echoed back in place of real speech; check the transcript covers the whole recording"
)

ENGINES = ("lemonade", "local")
DEFAULT_ENGINE = "lemonade"
# The Lemonade model, chosen by measurement (module docstring). Its backend and
# args ("-fa -mc 0") are stored in Lemonade, so a plain request uses them.
# Slot of the models file (`local-models`, HOS-485) naming the Lemonade model.
# There is no fallback model (HOS-491): with no --model and an empty slot,
# `--engine lemonade` stops with exit 2 and no engine choice falls back to local.
LEMONADE_MODEL_SLOT = 4
LEMONADE_TRANSCRIBE_PATH = "/api/v1/audio/transcriptions"
LEMONADE_SAMPLE_RATE = 16000
# Floor for the POST timeout; above it the timeout is the audio length, since
# MEASURED 2026-11-18 354 s of audio took 79 s on the GPU.
LEMONADE_MIN_TIMEOUT = 120
# Lemonade refuses a request of about 108 MB with HTTP 413 and accepted about 82 MB, so the audio is sent in pieces of at most 20 minutes (about 38 MB) (HOS-462).
LEMONADE_CHUNK_SECONDS = 1200
# Local-engine flags that mean nothing to Lemonade, by argparse dest.
LOCAL_ONLY_FLAGS = {
    "compute_type": "--compute-type",
    "threads": "--threads",
    "batch_size": "--batch-size",
    "batched": "--batched/--sequential",
    "no_vad": "--no-vad",
    "prompt": "--prompt",
    "word_timestamps": "--word-timestamps",
}


def lemonade_model() -> str:
    """Slot 4 of the models file, read at use, or "" when it names no model."""
    from scripts.utils import local_models
    return local_models.model(LEMONADE_MODEL_SLOT) or ""


# ============================================================
# Rendering (pure functions - no model, no I/O)
# ============================================================

def format_timestamp(seconds: float, separator: str = ",") -> str:
    """Render a second offset as an SRT/VTT timestamp, HH:MM:SS,mmm.

    SRT uses a comma before the milliseconds, WebVTT uses a dot.
    """
    total_ms = max(0, round(float(seconds) * 1000))
    hours, total_ms = divmod(total_ms, 3_600_000)
    minutes, total_ms = divmod(total_ms, 60_000)
    secs, millis = divmod(total_ms, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}{separator}{millis:03d}"


def render_txt(segments: list[dict], timestamps: bool = False) -> str:
    """Plain transcript, one segment per line, optionally time-prefixed."""
    lines = []
    for seg in segments:
        text = seg["text"].strip()
        if not text:
            continue
        if timestamps:
            lines.append(f"[{format_timestamp(seg['start'], '.')[:8]}] {text}")
        else:
            lines.append(text)
    return "\n".join(lines) + ("\n" if lines else "")


def render_srt(segments: list[dict]) -> str:
    """SubRip subtitles, 1-indexed cues."""
    # Filter FIRST, then number. Numbering before the empty-text skip left gaps
    # (1, 2, 4, ...) and SRT cues are required to be sequential -- some players
    # and validators reject or misbehave on a gap.
    blocks = []
    kept = [seg for seg in segments if seg["text"].strip()]
    for index, seg in enumerate(kept, start=1):
        start = format_timestamp(seg["start"], ",")
        end = format_timestamp(seg["end"], ",")
        blocks.append(f"{index}\n{start} --> {end}\n{seg['text'].strip()}\n")
    return "\n".join(blocks)


def render_vtt(segments: list[dict]) -> str:
    """WebVTT subtitles."""
    blocks = ["WEBVTT\n"]
    for seg in segments:
        text = seg["text"].strip()
        if not text:
            continue
        start = format_timestamp(seg["start"], ".")
        end = format_timestamp(seg["end"], ".")
        blocks.append(f"{start} --> {end}\n{text}\n")
    return "\n".join(blocks)


def render_json(segments: list[dict], meta: dict) -> str:
    """Machine-readable transcript: metadata plus every segment."""
    return json.dumps({**meta, "segments": segments}, ensure_ascii=False, indent=2) + "\n"


def render(segments: list[dict], meta: dict, fmt: str, timestamps: bool = False) -> str:
    """Dispatch to the renderer for `fmt`."""
    if fmt == "txt":
        return render_txt(segments, timestamps=timestamps)
    if fmt == "srt":
        return render_srt(segments)
    if fmt == "vtt":
        return render_vtt(segments)
    if fmt == "json":
        return render_json(segments, meta)
    raise ValueError(f"unknown format: {fmt!r}")


# ============================================================
# Transcription
# ============================================================

def probe_duration(media: Path) -> float | None:
    """Read the container's duration in seconds, or None if it does not say.

    Container metadata only - no decoding, no model, milliseconds of work.
    """
    from scripts.utils.optdeps import require

    require("av", extra="media")
    import av

    # `av.error.FFmpegError`: most PyAV errors subclass neither OSError nor
    # ValueError (av 18), and an unopenable container must not abort the run.
    try:
        with av.open(str(media)) as container:
            if container.duration is None:
                return None
            return float(container.duration) / av.time_base
    except (OSError, ValueError, av.error.FFmpegError) as exc:
        print(f"{GRAY}duration probe failed ({exc}); assuming a long file{RESET}", file=sys.stderr)
        return None


def resolve_batching(fmt: str, explicit: bool | None, duration: float | None = None) -> bool:
    """Decide whether to use batched inference.

    An explicit --batched/--sequential always wins. Otherwise batching is the
    fast path, declined in the two cases where it costs more than it saves:
    subtitle formats (it returns coarse cues) and short files (it drops
    punctuation on some chunks, and the sequential penalty is small there).
    An unknown duration is treated as long, so a huge file never lands on the
    slow path by accident.
    """
    if explicit is not None:
        return explicit
    if fmt in FINE_GRAINED_FORMATS:
        return False
    if duration is None:
        return True
    return duration >= SEQUENTIAL_UNDER_SECONDS


def resolve_prompt(explicit: str | None) -> str | None:
    """Return the initial prompt: whatever the operator passed, or none at all.

    There is deliberately no default. See PROMPT_ECHO_WARNING - an auto-filled
    prompt silently ate 40% of a measured 120s transcript.
    """
    return explicit or None


def punctuation_warning(model: str, batched: bool) -> str | None:
    """Warn before a model/mode pair that is known to drop all punctuation."""
    if batched and model in UNPUNCTUATED_WHEN_BATCHED:
        return f"{model} returns no punctuation or capitals when batched; use --sequential, or --model medium"
    return None


def load_model(name: str, compute_type: str, threads: int, batched: bool = False):
    """Load a faster-whisper model on CPU (downloads on first use).

    Returns either the model or a batched pipeline wrapping it; both expose the
    same ``.transcribe`` keyword interface, so callers do not branch.
    """
    from scripts.utils.optdeps import require

    require("faster_whisper", extra="media")
    from faster_whisper import BatchedInferencePipeline, WhisperModel

    model = WhisperModel(name, device="cpu", compute_type=compute_type, cpu_threads=threads)
    return BatchedInferencePipeline(model=model) if batched else model


def transcribe(
    model,
    media: Path,
    language: str | None,
    word_timestamps: bool,
    vad: bool,
    quiet: bool,
    batch_size: int | None = None,
    initial_prompt: str | None = None,
) -> tuple[list[dict], dict]:
    """Run the model over `media`, returning (segments, metadata).

    faster-whisper yields segments lazily, so decoding progress is reported to
    stderr as the generator is drained - stdout stays pure transcript.
    """
    extra = {"batch_size": batch_size} if batch_size else {}
    if initial_prompt:
        extra["initial_prompt"] = initial_prompt
    segment_iter, info = model.transcribe(
        str(media),
        language=language,
        vad_filter=vad,
        word_timestamps=word_timestamps,
        beam_size=5,
        **extra,
    )

    meta = {
        "source": media.name,
        "language": info.language,
        "language_probability": round(float(info.language_probability), 4),
        "duration_seconds": round(float(info.duration), 2),
    }
    if not quiet:
        detected = f"{info.language} (p={meta['language_probability']})"
        print(
            f"{CYAN}Language:{RESET} {detected}   "
            f"{CYAN}Audio:{RESET} {format_timestamp(info.duration, '.')[:8]}",
            file=sys.stderr,
        )

    segments: list[dict] = []
    for seg in segment_iter:
        entry = {"start": round(float(seg.start), 3), "end": round(float(seg.end), 3), "text": seg.text}
        if word_timestamps and seg.words:
            entry["words"] = [
                {"start": round(float(w.start), 3), "end": round(float(w.end), 3), "word": w.word}
                for w in seg.words
            ]
        segments.append(entry)
        if not quiet:
            done = format_timestamp(seg.end, ".")[:8]
            print(f"{GRAY}  {done} / {format_timestamp(info.duration, '.')[:8]}{RESET}", file=sys.stderr)

    return segments, meta


# ============================================================
# Lemonade engine
# ============================================================

class LemonadeUnavailable(Exception):
    """Lemonade could not produce a transcript. The message is the reason."""


def _reason(exc: BaseException) -> str:
    """Exception class name and message; never a header or a key."""
    return f"{type(exc).__name__}: {exc}"


def decode_pcm(media: Path) -> bytes:
    """Decode `media` to raw 16 kHz mono s16le PCM bytes."""
    from scripts.utils.optdeps import require

    require("av", extra="media")
    import av

    resampler = av.AudioResampler(format="s16", layout="mono", rate=LEMONADE_SAMPLE_RATE)
    chunks: list[bytes] = []
    with av.open(str(media)) as container:
        stream = container.streams.audio[0]
        for frame in container.decode(stream):
            for out in resampler.resample(frame):
                chunks.append(out.to_ndarray().tobytes())
    for out in resampler.resample(None):
        chunks.append(out.to_ndarray().tobytes())
    return b"".join(chunks)


def wav_bytes(pcm: bytes) -> bytes:
    """A WAV file (16 kHz mono s16le) holding `pcm`."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(LEMONADE_SAMPLE_RATE)
        wav.writeframes(pcm)
    return buffer.getvalue()


def decode_wav(media: Path) -> tuple[bytes, float]:
    """Decode `media` to an in-memory 16 kHz mono s16le WAV. Returns (bytes, seconds)."""
    pcm = decode_pcm(media)
    return wav_bytes(pcm), len(pcm) / 2 / LEMONADE_SAMPLE_RATE


def build_multipart(parts: list[tuple[str, str | bytes, str | None, str | None]]) -> tuple[bytes, str]:
    """multipart/form-data body from (name, value, filename, content_type) parts, in order."""
    boundary = uuid.uuid4().hex
    body = bytearray()
    for name, value, filename, content_type in parts:
        body += f"--{boundary}\r\n".encode()
        disposition = f'Content-Disposition: form-data; name="{name}"'
        if filename:
            disposition += f'; filename="{filename}"'
        body += f"{disposition}\r\n".encode()
        if content_type:
            body += f"Content-Type: {content_type}\r\n".encode()
        body += b"\r\n"
        body += value if isinstance(value, bytes) else value.encode("utf-8")
        body += b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    return bytes(body), f"multipart/form-data; boundary={boundary}"


def transcribe_lemonade(
    media: Path, model: str, language: str | None, quiet: bool, ignored: list[str] | None = None
) -> tuple[list[dict], dict]:
    """Transcribe through the configured Lemonade host.

    `ignored` names the local-only flags the user passed; they are reported
    once the host has resolved, so a run that falls back is not told its
    flags were ignored.

    The audio is sent in consecutive pieces of at most LEMONADE_CHUNK_SECONDS,
    one request each, and their segments are joined with each piece's offset
    added, because Lemonade refuses a whole long recording with HTTP 413 (HOS-462).

    Raises:
        LemonadeUnavailable: the host does not resolve, the request fails, or
            the answer carries no segment list.
    """
    from scripts.utils.inference_host import (
        InferenceHostUnavailable,
        generation_auth_headers,
        generation_host,
    )
    from scripts.utils.user_agent import user_agent

    try:
        host = generation_host(probe_timeout=3.0)
        headers = generation_auth_headers()
    except (InferenceHostUnavailable, ValueError) as exc:
        raise LemonadeUnavailable(_reason(exc)) from exc
    if ignored and not quiet:
        print(f"{RED}[WARN]{RESET} ignored on the lemonade engine: {', '.join(ignored)}", file=sys.stderr)

    pcm = decode_pcm(media)
    duration = len(pcm) / 2 / LEMONADE_SAMPLE_RATE
    piece_bytes = LEMONADE_CHUNK_SECONDS * LEMONADE_SAMPLE_RATE * 2
    pieces = [pcm[i:i + piece_bytes] for i in range(0, len(pcm), piece_bytes)] or [b""]
    n = len(pieces)

    if not quiet:
        print(f"{CYAN}Engine:{RESET} {BOLD}lemonade{RESET} ({model})", file=sys.stderr)
    segments: list[dict] = []
    first_language = None
    for index, piece in enumerate(pieces):
        offset = index * LEMONADE_CHUNK_SECONDS
        piece_seconds = len(piece) / 2 / LEMONADE_SAMPLE_RATE
        parts: list[tuple[str, str | bytes, str | None, str | None]] = [
            ("model", model, None, None),
            ("file", wav_bytes(piece), "audio.wav", "audio/wav"),
        ]
        if language:
            parts.append(("language", language, None, None))
        parts.append(("response_format", "verbose_json", None, None))
        body, content_type = build_multipart(parts)

        request = urllib.request.Request(  # noqa: S310 - http(s) scheme checked in inference_host
            host.rstrip("/") + LEMONADE_TRANSCRIBE_PATH,
            data=body,
            method="POST",
            headers={**headers, "Content-Type": content_type, "User-Agent": user_agent()},
        )
        if n > 1 and not quiet:
            print(f"{CYAN}Piece:{RESET} {BOLD}piece {index + 1}/{n}{RESET}", file=sys.stderr)
        started = time.monotonic()
        try:
            with urllib.request.urlopen(  # noqa: S310 - http(s) scheme checked in inference_host
                request, timeout=max(LEMONADE_MIN_TIMEOUT, piece_seconds)
            ) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raise LemonadeUnavailable(_reason(exc)) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise LemonadeUnavailable(_reason(exc)) from exc
        elapsed = time.monotonic() - started

        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise LemonadeUnavailable(_reason(exc)) from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("segments"), list):
            raise LemonadeUnavailable("ValueError: the response carries no 'segments' list")
        if not quiet:
            print(f"{GRAY}Lemonade answered in {elapsed:.1f} s{RESET}", file=sys.stderr)
        if index == 0:
            first_language = payload.get("language")

        for seg in payload["segments"]:
            entry = {
                "start": round(float(seg["start"]) + offset, 3),
                "end": round(float(seg["end"]) + offset, 3),
                "text": str(seg.get("text", "")).strip(),
            }
            if seg.get("words"):
                if offset == 0:
                    entry["words"] = [dict(w) for w in seg["words"]]
                else:
                    words = []
                    for w in seg["words"]:
                        word = dict(w)
                        for key in ("start", "end"):
                            value = word.get(key)
                            if isinstance(value, (int, float)):
                                word[key] = round(value + offset, 3)
                        words.append(word)
                    entry["words"] = words
            segments.append(entry)

    meta = {
        "source": media.name,
        "language": first_language or language,
        "language_probability": None,
        "duration_seconds": round(duration, 2),
        "engine": "lemonade",
        "model": model,
    }
    return segments, meta


def ignored_local_flags(args: argparse.Namespace, parser: argparse.ArgumentParser) -> list[str]:
    """The local-only flags the user actually passed (values differing from the defaults)."""
    return [
        flag for dest, flag in LOCAL_ONLY_FLAGS.items()
        if getattr(args, dest) != parser.get_default(dest)
    ]


# ============================================================
# CLI
# ============================================================

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Transcribe a local audio/video file to text without it leaving the machine: "
            "by default through the configured Lemonade host (the Windows side of this "
            "laptop, GPU), or with --engine local through faster-whisper on the CPU."
        ),
    )
    parser.add_argument("media", type=Path, help="path to the audio or video file")
    parser.add_argument(
        "--engine", choices=ENGINES, default=None,
        help=(
            f"transcription engine (default: {DEFAULT_ENGINE}; an unreachable Lemonade "
            "falls back to local, unless --engine lemonade is given explicitly)"
        ),
    )
    parser.add_argument(
        "--model", default=None,
        help=(f"Lemonade model id (default: slot {LEMONADE_MODEL_SLOT} of the models file local-models); "
              f"with --engine local, the faster-whisper model (default: {DEFAULT_MODEL})"),
    )
    parser.add_argument("--language", default=None, help="force a language code (default: auto-detect)")
    parser.add_argument("--format", dest="fmt", choices=FORMATS, default="txt", help="output format (default: txt)")
    parser.add_argument("--out", type=Path, default=None, help="write to this path (default: stdout)")
    parser.add_argument("--timestamps", action="store_true", help="prefix each txt line with its start time")
    parser.add_argument("--word-timestamps", action="store_true", help="include per-word times; ONLY --format json emits them")
    parser.add_argument("--no-vad", action="store_true", help="disable voice-activity filtering")
    parser.add_argument(
        "--compute-type",
        default=DEFAULT_COMPUTE_TYPE,
        help=f"CTranslate2 quantisation (default: {DEFAULT_COMPUTE_TYPE})",
    )
    parser.add_argument("--threads", type=int, default=0, help="CPU threads (default: all cores)")
    parser.add_argument("--quiet", action="store_true", help="suppress progress on stderr")
    parser.add_argument(
        "--batch-size", type=int, default=DEFAULT_BATCH_SIZE, help=f"batched chunks (default: {DEFAULT_BATCH_SIZE})"
    )
    parser.add_argument(
        "--prompt", default=None,
        help="optional style/vocabulary prompt (off by default: it can be echoed over real speech)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--batched", dest="batched", action="store_const", const=True, default=None,
        help="force the fast batched path (~7x, coarser segments)",
    )
    mode.add_argument(
        "--sequential", dest="batched", action="store_const", const=False,
        help="force the slow path (fine segments; the default for srt/vtt)",
    )
    return parser


def run_local(args: argparse.Namespace, media: Path, model_name: str) -> tuple[list[dict], dict]:
    """The faster-whisper CPU engine; behaviour unchanged from before --engine existed."""
    threads = args.threads if args.threads > 0 else (os.cpu_count() or 4)
    batched = resolve_batching(args.fmt, args.batched, probe_duration(media))

    if not args.quiet:
        mode = f"batched x{args.batch_size}" if batched else "sequential"
        print(
            f"{CYAN}Model:{RESET} {BOLD}{model_name}{RESET} "
            f"({args.compute_type}, {threads} threads, {mode}){GRAY} - first run downloads it{RESET}",
            file=sys.stderr,
        )

    if args.word_timestamps and args.fmt != "json" and not args.quiet:
        # Word timing is real decode work, and only render_json reads it back.
        # Paying for it and then dropping it silently was the whole complaint;
        # this does not refuse the combination, it just stops it being invisible.
        print(
            f"{RED}[WARN]{RESET} --word-timestamps costs decode time but only "
            f"--format json emits the words; --format {args.fmt} discards them.",
            file=sys.stderr,
        )

    warning = punctuation_warning(model_name, batched)
    if warning and not args.quiet:
        print(f"{RED}[WARN]{RESET} {warning}", file=sys.stderr)

    model = load_model(model_name, args.compute_type, threads, batched=batched)
    segments, meta = transcribe(
        model,
        media,
        language=args.language,
        word_timestamps=args.word_timestamps,
        vad=not args.no_vad,
        quiet=args.quiet,
        batch_size=args.batch_size if batched else None,
        initial_prompt=resolve_prompt(args.prompt),
    )
    if args.prompt and not args.quiet:
        print(f"{RED}[WARN]{RESET} {PROMPT_ECHO_WARNING}", file=sys.stderr)
    meta["engine"] = "local"
    meta["model"] = model_name
    meta["batched"] = batched
    return segments, meta


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    engine = args.engine or DEFAULT_ENGINE
    lemonade_id = (args.model or lemonade_model()) if engine == "lemonade" else ""
    # Checked before the input file, so an empty slot is named first.
    if engine == "lemonade" and not lemonade_id and args.engine == "lemonade":
        print(f"transcribe-media: slot {LEMONADE_MODEL_SLOT} of the models file `local-models` "
              f"is empty; fill it", file=sys.stderr)
        return 2

    media = args.media.expanduser().resolve()
    if not media.is_file():
        print(f"{RED}[ERROR]{RESET} not a file: {media}", file=sys.stderr)
        return 1

    if engine == "lemonade" and not lemonade_id:
        # No engine chosen: an empty slot 4 is treated like an unavailable Lemonade.
        print(f"{RED}[WARN]{RESET} lemonade unavailable (slot {LEMONADE_MODEL_SLOT} of the models "
              f"file is empty); falling back to the local engine", file=sys.stderr)
        engine = "local"
    if engine == "lemonade":
        try:
            segments, meta = transcribe_lemonade(
                media, lemonade_id, args.language, args.quiet,
                ignored=ignored_local_flags(args, parser),
            )
        except LemonadeUnavailable as exc:
            if args.engine == "lemonade":
                print(f"{RED}[ERROR]{RESET} lemonade unavailable ({exc})", file=sys.stderr)
                return 1
            print(
                f"{RED}[WARN]{RESET} lemonade unavailable ({exc}); falling back to the local engine",
                file=sys.stderr,
            )
            segments, meta = run_local(args, media, args.model or DEFAULT_MODEL)
    else:
        segments, meta = run_local(args, media, args.model or DEFAULT_MODEL)

    output = render(segments, meta, args.fmt, timestamps=args.timestamps)

    if args.out is None:
        sys.stdout.write(output)
    else:
        out_path = args.out.expanduser()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(output, encoding="utf-8")
        if not args.quiet:
            print(f"{GREEN}Wrote{RESET} {out_path} ({len(segments)} segments)", file=sys.stderr)

    return 0


if __name__ == "__main__":
    sys.exit(main())
