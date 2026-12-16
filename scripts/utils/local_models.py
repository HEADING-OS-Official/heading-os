#!/usr/bin/env python3
"""The workspace's local models, read from ONE YAML file of numbered slots (HOS-485, HOS-486).

The file sits in the data repository under the registry name `local-models`;
its shape ships as `scripts/local-models.example.yaml`. Trying another model is
an edit to that file and never to code.

Shape:

    slots:
      1:
        id: Some-Model-Name     # the model name exactly as the inference server lists it
        role: Main LLM          # the short label `show` prints
        thinking: false         # optional: YAML true or false only
        note: history, trials   # optional, never read by code
      ...
      13:
        id: ""
        role: ""

`slots` is a map keyed by the integers 1 to 13. A key written as string digits
("3") is accepted too; when one slot is given both ways, the integer key wins.
The file is parsed with `yaml.safe_load` on every call, so an edit takes effect
on the next run of a job with no restart.

`request_fields(slot)` gives a chat builder the slot's thinking switch and, on
every request that does not switch thinking off, `reasoning_effort` "low"
(HOS-559). The effort is fixed in this file and is not a setting.

Nothing here raises to a caller. A missing or unreadable file (a public clone
with no data repository), a YAML syntax error, a wrong shape, a missing or
empty `id`, or a `thinking` that is not a YAML boolean each log one line, once
per process per problem and file, and the caller gets None. There is no
fallback model: an entry point that needs the slot stops with exit 2 and names
it, and a health probe reports it as a finding (HOS-491).

Usage:
    .venv/bin/python scripts/utils/local_models.py          # every slot, id and role
    .venv/bin/python scripts/utils/local_models.py show [--file PATH]
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import yaml

from scripts.utils.data_path import DataPathError, data_path

SLOTS = 13
REGISTRY_NAME = "local-models"

log = logging.getLogger("local_models")
_reported: set[tuple[str, str]] = set()


def _once(key: str, where: str, message: str) -> None:
    if (key, where) not in _reported:
        _reported.add((key, where))
        log.warning(message)


def models_file() -> Path | None:
    """The models file's address, or None when the registry cannot name it."""
    try:
        return data_path("local-models")
    except DataPathError as exc:
        _once("registry", REGISTRY_NAME, f"local_models: registry name {REGISTRY_NAME!r} "
                                         f"unresolved ({type(exc).__name__}: {exc})")
        return None


def _slot_number(key: object) -> int | None:
    """1 to 13 for an int key or a string of digits; None for anything else."""
    if isinstance(key, bool):
        return None
    if isinstance(key, int):
        n = key
    elif isinstance(key, str) and key.strip().isascii() and key.strip().isdigit():
        # isascii() first: "²" and other Unicode digits pass isdigit() but int() refuses them.
        n = int(key.strip())
    else:
        return None
    return n if 1 <= n <= SLOTS else None


# Marks a slot whose problem was already logged, so a reader adds no second line.
_BAD = object()


def _parse(path: Path) -> dict[int, object] | None:
    """Slot number -> slot map (or _BAD). None when the file is absent or unusable,
    which has been logged already."""
    where = str(path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        _once("file", where, f"local_models: models file not found: {path}")
        return None
    except (OSError, UnicodeDecodeError) as exc:
        _once("file", where, f"local_models: models file unreadable: {path} ({exc})")
        return None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        detail = " ".join(str(exc).split())
        _once("yaml", where, f"local_models: {path}: YAML syntax error, file ignored ({detail})")
        return None
    except Exception as exc:  # noqa: BLE001 - the reader never raises to a caller; logged, None
        # A constructor can raise outside YAMLError, e.g. ValueError for `note: 2026-99-99`.
        detail = " ".join(str(exc).split())
        _once("yaml", where, f"local_models: {path}: YAML value cannot be read, file ignored "
                             f"({type(exc).__name__}: {detail})")
        return None
    if not isinstance(data, dict):
        _once("top", where, f"local_models: {path}: the top level is not a map, file ignored")
        return None
    slots = data.get("slots")
    if not isinstance(slots, dict):
        _once("slots", where, f"local_models: {path}: `slots` is missing or not a map, file ignored")
        return None
    # Integer keys first, so a slot given both as 3 and as "3" keeps the integer one.
    ordered = sorted(slots.items(), key=lambda kv: not (isinstance(kv[0], int)
                                                        and not isinstance(kv[0], bool)))
    out: dict[int, object] = {}
    seen: set[int] = set()
    for key, entry in ordered:
        n = _slot_number(key)
        if n is None:
            _once(f"slotkey:{key!r}", where,
                  f"local_models: {path}: slot key {key!r} is not a number from 1 to {SLOTS}, ignored")
            continue
        if n in seen:
            _once(f"dupslot{n}", where,
                  f"local_models: {path}: slot {n} is given twice, as {n} and as \"{n}\"; "
                  f"the number key wins")
            continue
        seen.add(n)
        if not isinstance(entry, dict):
            _once(f"slot{n}", where, f"local_models: {path}: slot {n} is not a map, ignored")
            out[n] = _BAD
            continue
        out[n] = entry
    return out


def _slot(slot: int, path: Path | None) -> tuple[object, Path | None]:
    """(the slot's map, None when absent, or _BAD when already reported; the file).
    The file is None when the registry cannot name it or the file is unusable,
    both already reported."""
    where = path if path is not None else models_file()
    if where is None:
        return None, None
    slots = _parse(where)
    if slots is None:
        return None, None
    return slots.get(slot), where


def model(slot: int, *, path: Path | None = None) -> str | None:
    """The model id in slot <slot>, or None (logged once) when absent, empty or not a string."""
    key = f"MODEL{slot}"
    entry, where = _slot(slot, path)
    if where is None or entry is _BAD:
        return None
    value = (entry or {}).get("id")
    if value is not None and not isinstance(value, str):
        _once(key, str(where), f"local_models: slot {slot} `id` in {where} is not a string "
                               f"({value!r}); the caller stops or reports it")
        return None
    value = (value or "").strip()
    if not value:
        _once(key, str(where), f"local_models: slot {slot} `id` is empty or missing in {where}; "
                               f"the caller stops or reports it")
        return None
    return value


def thinking(slot: int, *, path: Path | None = None) -> bool | None:
    """The slot's `thinking` as True or False; None when absent or not a YAML boolean."""
    entry, where = _slot(slot, path)
    if entry is None or entry is _BAD or "thinking" not in entry:
        return None
    value = entry["thinking"]
    if isinstance(value, bool):
        return value
    _once(f"MODEL{slot}_THINKING", str(where),
          f"local_models: slot {slot} `thinking` in {where} is {value!r}, not true or false; ignored")
    return None


# The one reasoning effort the workspace asks a local model for (HOS-559, operator
# requirement 2026-12-08). Fixed here; never a setting. `reasoning_effort` is the
# request field the llama.cpp server documents for its chat endpoint: the value is
# handed to the model's chat template.
REASONING_EFFORT = "low"


def request_fields(slot: int, *, unset: bool | None = None, path: Path | None = None) -> dict:
    """The thinking fields of a chat request for slot <slot>, to merge into its body.

    `unset` is what the caller sends for a slot that has no `thinking`: False for a
    builder that has always switched thinking off, None for one that sends no switch.
    The switch is `chat_template_kwargs.enable_thinking`; it is left out when None.
    Every request that does not switch thinking off also carries `reasoning_effort`
    at REASONING_EFFORT. A request that switches thinking off carries no effort.
    """
    think = thinking(slot, path=path)
    if think is None:
        think = unset
    fields: dict = {}
    if think is not None:
        fields["chat_template_kwargs"] = {"enable_thinking": think}
    if think is not False:
        fields["reasoning_effort"] = REASONING_EFFORT
    return fields


def show(path: Path | None = None) -> int:
    where = path if path is not None else models_file()
    print(f"models file: {where}")
    entries = (_parse(where) if where is not None else None) or {}
    for slot in range(1, SLOTS + 1):
        entry = entries.get(slot)
        entry = entry if isinstance(entry, dict) else {}
        value = entry.get("id")
        value = value.strip() if isinstance(value, str) else ""
        role = entry.get("role")
        role = role if isinstance(role, str) else ""
        think = entry.get("thinking")
        extra = f"  [thinking {'on' if think else 'off'}]" if isinstance(think, bool) else ""
        print(f"MODEL{slot:<2} {value or '(empty)':<40} {role}{extra}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Show the local model slots.")
    ap.add_argument("cmd", nargs="?", default="show", choices=["show"])
    ap.add_argument("--file", type=Path, default=None, help="read this file instead of `local-models`")
    args = ap.parse_args(argv)
    return show(args.file)


if __name__ == "__main__":
    sys.exit(main())
