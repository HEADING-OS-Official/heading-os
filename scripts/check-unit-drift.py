#!/usr/bin/env python3
"""Guard: an installed systemd user unit that was rendered from an OLDER template.

Usage:
    python scripts/check-unit-drift.py                  # report every installed unit
    python scripts/check-unit-drift.py --check          # exit 1 on directive drift
    python scripts/check-unit-drift.py --json
    python scripts/check-unit-drift.py --unit nightly-refresh.service   # repeatable

The question this asks, and the one it replaces
-----------------------------------------------
`install-nightly-refresh-timer.sh --check` asks whether the timer is ARMED: three
reboot-survival mechanisms, plus a grep for a `{{TOKEN}}` that survived
substitution. Every one of those can answer yes over a unit file that is weeks
older than the template it came from, because none of them compares the two. The
question here is the other one: **was this file on disk produced by THIS
template?**

Why it exists: an installed `nightly-refresh.service` was rendered hours before
`Environment=PATH={{TOOLPATH}}` entered its template (`355e3927`), the installer
was not re-run, and the nightly failed every night for sixteen days for a cause
the repository already fixed (measured 2026-09-21).

Comment drift is REPORTED and does not fail
--------------------------------------------
A `#` line in a unit changes nothing systemd does. It is still proof the
installer has not been re-run since the template changed, so it is printed as
`[stale]` and counted; it is not what `--check` exits non-zero for. Two reasons
to draw the line there rather than one step earlier. Re-rendering a unit is a
machine action, which in this workspace belongs to HELM and to the operator's own
word, so a red line demands one for a change that alters nothing. And a check
that goes red over a reworded comment is a check people learn to scroll past,
which costs the directive findings their audience. `--json` and the
report both carry comment drift in full, so nothing is hidden by the choice.

What it compares, exactly
-------------------------
The template's text and the unit's text, line by line, aligned by longest common
subsequence, where a template line containing `{{TOKEN}}` matches any disk line
that agrees on everything OUTSIDE the token. So every byte of the template that
is not a placeholder is compared, in order: directives, their order, blank lines
and comments alike. What is deliberately ignored is the substituted VALUE.

What it does NOT catch, each on its own line because each is a real hole
-----------------------------------------------------------------------
A wrong value inside a correctly shaped unit: `{{WORKSPACE}}` pointing at a yard
worktree deleted two days ago, `{{PYTHON}}` pointing at the system interpreter
instead of the pinned `.venv`, a `{{TOOLPATH}}` that no longer resolves `node`.
The placeholder is a wildcard and any value passes it.

A drop-in (`<unit>.d/*.conf`) that overrides a directive this check just
verified. Drop-ins are read only to find a template directive they supply: a
template line missing from the unit is not drift when a drop-in carries a
matching line under the same `[Section]` header, after the last empty reset of
that key in reading order (HOS-404). Nothing else in them is compared, and the
report keeps naming every drop-in so the rest of the blindness stays visible.

systemd's loaded state. A unit file can match its template perfectly and still
not be what is running, because the file was written after the last
`daemon-reload`. Only `systemctl --user cat` answers that, and asking it is a
read this check deliberately does not need.

A template with no unit installed, which is the "not installed" question each
installer's own `--check` already owns.

A template line carrying the SAME token twice, where the two occurrences resolved
to different values on disk. Each `{{TOKEN}}` becomes an independent wildcard, so
that line matches.

A unit with no template at all is neither passed nor failed: it is an installed
program this workspace talks to rather than a thing it renders, and it is listed
as out of scope. The report prints how many there are on the machine it runs on.

A unit the service layer ADOPTS is neither passed nor failed either: one listed
by a family in `scripts/utils/schedule.py` that the installer leaves as it is
(`is_adopted_unit`: no installer script, no service-layer marker), reported as
`[adopted]` with no directive comparison, because re-running the installer, the
advice for drift, does not touch it. A unit whose first line is exactly that marker is compared without it, because the service layer writes it and no template does.

Tests: none live since the 2026-09-21 test-suite split. The case that mattered
was an installed unit still carrying a template the repository had since fixed,
which is what this script exists to surface; the detection is unchanged, and the
proof that it catches that case is what left.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.utils.schedule import (  # noqa: E402
    SERVICE_LAYER_MARKER, _skip_reason, _target, conflict_reason, family_of_unit, is_adopted_unit,
    systemd_user_dir)

DEFAULT_TEMPLATES = ROOT / "scripts" / "templates" / "systemd"
UNIT_SUFFIXES = (".service", ".timer", ".path", ".socket")
TOKEN_RE = re.compile(r"\{\{[A-Z_]+\}\}")

EXIT_OK = 0
EXIT_DRIFT = 1
EXIT_ERROR = 2

_RX_CACHE: dict[str, re.Pattern[str]] = {}


def default_units_dir() -> Path:
    """`${XDG_CONFIG_HOME:-~/.config}/systemd/user`, by `systemd_user_dir`.

    Never a literal: this repository is public, and a test must be able to point
    the whole check at a `tmp_path` tree (`--units-dir`) rather than reading the
    operator's real units, which answer differently on a machine that has none.
    HOS-614, item 12: the home-only form ignored XDG_CONFIG_HOME, so with it set
    the default survey read another directory than systemd does, and the live
    test of `installer_for`, which compares with `systemd_user_dir()`, read the
    default survey as not live. HOS-617: the default survey reads this AND
    `default_units_dirs()`'s other directory; see `survey_default`.
    """
    return systemd_user_dir()


def _skip_line(d: Path, exc: BaseException) -> str:
    """The one stderr line for a unit directory the default survey skips, printed, and returned."""
    line = f"skipped unit directory {d}: {type(exc).__name__}: {exc}"
    print(f"check-unit-drift: {line}", file=sys.stderr)
    return line


def default_units_dirs() -> tuple[list[Path], list[str]]:
    """`(directories, skipped)`: what the default survey reads, of `default_units_dir()` then `~/.config/systemd/user`.

    HOS-617: the installers write `$HOME/.config/systemd/user` (their `DEST_DIR`)
    whatever XDG_CONFIG_HOME says, while systemd reads
    `$XDG_CONFIG_HOME/systemd/user`. When the two differ, a unit an installer
    wrote sat outside the survey. Both are read then, once each, compared by
    their resolved path, and only a directory that exists and can be listed
    takes its place in that comparison. `directories` holds each such one. Every filesystem call on a candidate (resolve, is_dir, iterdir)
    sits in one try: a RuntimeError (a symlink loop) or an OSError (a parent
    the user cannot search, which Python 3.11's `resolve()` passes over and
    `is_dir()` raises) skips that directory with one stderr line, kept in
    `skipped` (HOS-617 review round 1, 1:1; /code-review max of cad7fab9, 0).
    """
    dirs: list[Path] = []
    skipped: list[str] = []
    seen: set[Path] = set()
    failed: set[Path] = set()
    for d in (default_units_dir(), Path.home() / ".config" / "systemd" / "user"):
        key = d
        try:
            key = d.resolve()
            if not d.is_dir():
                continue
            next(d.iterdir(), None)
        except (RuntimeError, OSError) as exc:
            # One skip line per resolved place: XDG unset names home's directory twice.
            if key not in failed:
                failed.add(key)
                skipped.append(_skip_line(d, exc))
            continue
        # HOS-617 review round 4 (4:1): only a usable candidate is recorded, so an unusable path that
        # resolves to the same place (`$HOME/absent/../.config`) cannot knock the usable one out.
        if key in seen:
            continue
        seen.add(key)
        dirs.append(d)
    return dirs, skipped


def _line_pattern(template_line: str) -> re.Pattern[str]:
    cached = _RX_CACHE.get(template_line)
    if cached is not None:
        return cached
    parts = TOKEN_RE.split(template_line)
    source = "".join(
        re.escape(part) + (".*" if i < len(parts) - 1 else "")
        for i, part in enumerate(parts)
    )
    pattern = re.compile(source)
    _RX_CACHE[template_line] = pattern
    return pattern


def line_matches(template_line: str, disk_line: str) -> bool:
    """True when `disk_line` could have been rendered from `template_line`."""
    return _line_pattern(template_line).fullmatch(disk_line) is not None


def is_directive(line: str) -> bool:
    """A line systemd acts on, as opposed to a comment or a blank."""
    stripped = line.strip()
    return bool(stripped) and not stripped.startswith(("#", ";"))


def align(template_lines: list[str], disk_lines: list[str]) -> list[tuple[str, int | None, int | None]]:
    """Longest-common-subsequence alignment under `line_matches`.

    `difflib` cannot do this: it decides equality by hashing, and a template line
    is equal to its rendered form only under a regex. The corpus is one unit file
    against one template, tens of lines each, so the quadratic table is free.

    Returns operations in file order: ("same", t, d), ("missing", t, None) for a
    template line absent from the unit, ("extra", None, d) for a unit line the
    template does not account for.
    """
    n, m = len(template_lines), len(disk_lines)
    table = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        row, nxt = table[i], table[i + 1]
        t_line = template_lines[i]
        for j in range(m - 1, -1, -1):
            if line_matches(t_line, disk_lines[j]):
                row[j] = nxt[j + 1] + 1
            else:
                row[j] = max(nxt[j], row[j + 1])

    ops: list[tuple[str, int | None, int | None]] = []
    i = j = 0
    while i < n and j < m:
        if line_matches(template_lines[i], disk_lines[j]):
            ops.append(("same", i, j))
            i += 1
            j += 1
        elif table[i + 1][j] >= table[i][j + 1]:
            ops.append(("missing", i, None))
            i += 1
        else:
            ops.append(("extra", None, j))
            j += 1
    while i < n:
        ops.append(("missing", i, None))
        i += 1
    while j < m:
        ops.append(("extra", None, j))
        j += 1
    return ops


def compare(template_text: str, disk_text: str) -> dict[str, Any]:
    """Classify one unit against one template.

    verdict is `match`, `comment-drift` or `directive-drift`; `findings` names
    every line that differs, so the report can say WHAT is missing rather than
    that something is.
    """
    template_lines = template_text.splitlines()
    disk_lines = disk_text.splitlines()
    findings: list[dict[str, Any]] = []
    for kind, t_index, d_index in align(template_lines, disk_lines):
        if kind == "same":
            continue
        if kind == "missing":
            line = template_lines[t_index]  # type: ignore[index]
            findings.append({
                "kind": "missing_from_unit",
                "template_line": t_index + 1,  # type: ignore[operator]
                "text": line,
                "directive": is_directive(line),
            })
        else:
            line = disk_lines[d_index]  # type: ignore[index]
            findings.append({
                "kind": "absent_from_template",
                "unit_line": d_index + 1,  # type: ignore[operator]
                "text": line,
                "directive": is_directive(line),
            })
    if not findings:
        verdict = "match"
    elif any(f["directive"] for f in findings):
        verdict = "directive-drift"
    else:
        verdict = "comment-drift"
    return {"verdict": verdict, "findings": findings}


def dropins_for(unit_path: Path) -> list[str]:
    """Names of the drop-in fragments that override this unit, if any."""
    d = unit_path.with_name(unit_path.name + ".d")
    if not d.is_dir():
        return []
    return sorted(p.name for p in d.iterdir() if p.suffix == ".conf")


def _section_of(lines: list[str], index: int) -> str | None:
    """The last `[...]` header at or above `lines[index]`, or None."""
    for line in reversed(lines[:index + 1]):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            return stripped
    return None


def dropin_supplier(template_line: str, section: str | None,
                    dropin_dir: Path, dropins: list[str]) -> str | None:
    """Name of the drop-in that supplies `template_line` under `section`.

    Reading order is the drop-ins in name order, each top to bottom. A matching
    line counts only when no empty reset of its key (`Key=`) follows it in that
    section; a later reset cancels the supply. Returns None when nothing
    supplies the line. A read failure propagates to the caller, which reports
    it as an error and leaves the directive as drift.
    """
    if section is None or "=" not in template_line:
        return None
    key = template_line.split("=", 1)[0].strip()
    if not key:
        return None
    pattern = _line_pattern(template_line.strip())
    supplier: str | None = None
    for name in dropins:
        lines = (dropin_dir / name).read_text(encoding="utf-8").splitlines()
        current: str | None = None
        for raw in lines:
            stripped = raw.strip()
            if not stripped or stripped.startswith(("#", ";")):
                continue
            if stripped.startswith("[") and stripped.endswith("]"):
                current = stripped
                continue
            if current != section:
                continue
            if "=" not in stripped:
                # systemd ignores a line with no `=` as an invalid assignment,
                # so it is neither a supply nor a reset (HOS-404 review).
                continue
            line_key, _, value = stripped.partition("=")
            if line_key.strip() != key:
                continue
            if pattern.fullmatch(stripped) is not None:
                supplier = name
            elif not value.strip():
                supplier = None
    return supplier


def apply_dropins(entry: dict[str, Any], template_text: str, unit_path: Path) -> None:
    """Move each missing directive a drop-in supplies into `supplied_by`."""
    entry["supplied_by"] = []
    if not entry["dropins"]:
        return
    template_lines = template_text.splitlines()
    dropin_dir = unit_path.with_name(unit_path.name + ".d")
    kept: list[dict[str, Any]] = []
    supplied: list[dict[str, str]] = []
    for finding in entry["findings"]:
        if finding["kind"] == "missing_from_unit" and finding["directive"]:
            section = _section_of(template_lines, finding["template_line"] - 1)
            supplier = dropin_supplier(finding["text"], section, dropin_dir, entry["dropins"])
            if supplier is not None:
                supplied.append({"line": finding["text"], "dropin": supplier})
                continue
        kept.append(finding)
    entry["findings"] = kept
    entry["supplied_by"] = supplied
    if not kept:
        entry["verdict"] = "match"
    elif any(f["directive"] for f in kept):
        entry["verdict"] = "directive-drift"
    else:
        entry["verdict"] = "comment-drift"


def survey(units_dir: Path, templates_dir: Path,
           only: list[str] | None = None) -> dict[str, Any]:
    """Compare every installed unit (or the named ones) against its template."""
    results: list[dict[str, Any]] = []
    errors: list[str] = []

    if not units_dir.is_dir():
        return {"units_dir": str(units_dir), "templates_dir": str(templates_dir),
                "results": [], "errors": [f"no unit directory: {units_dir}"]}
    if not templates_dir.is_dir():
        return {"units_dir": str(units_dir), "templates_dir": str(templates_dir),
                "results": [], "errors": [f"no template directory: {templates_dir}"]}

    if only:
        paths = []
        for name in only:
            candidate = units_dir / name
            if not candidate.is_file():
                # An absent unit REFUSES. A check asked about a specific unit and
                # answering "fine" because the file is not there is the shape
                # this whole script exists against.
                errors.append(f"not installed: {candidate}")
                continue
            paths.append(candidate)
    else:
        paths = sorted(p for p in units_dir.iterdir()
                       if p.is_file() and p.suffix in UNIT_SUFFIXES)

    for path in paths:
        template = templates_dir / path.name
        entry: dict[str, Any] = {"unit": path.name, "path": str(path),
                                 "dropins": dropins_for(path), "supplied_by": []}
        if not template.is_file():
            entry["verdict"] = "no-template"
            entry["findings"] = []
            results.append(entry)
            continue
        try:
            disk_text = path.read_text(encoding="utf-8")
            template_text = template.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            # Read failures REFUSE rather than pass. Reported per unit and
            # counted as an error, never as a match.
            entry["verdict"] = "unreadable"
            entry["findings"] = []
            entry["error"] = f"{type(exc).__name__}: {exc}"
            errors.append(f"unreadable: {path}: {exc}")
            results.append(entry)
            continue
        family = family_of_unit(path.name)
        if family is not None and is_adopted_unit(family, path):
            # The installer leaves an adopted unit as it is (HOS-354), so its
            # differences from the template are not drift it would repair.
            entry["verdict"] = "adopted"
            entry["findings"] = []
            entry["template"] = str(template)
            results.append(entry)
            continue
        # The service layer writes its marker as line 1 of every unit it
        # installs and most templates do not carry it, so that exact line is
        # expected, not drift. Exact equality, never startswith: a template
        # whose own line 1 begins with the marker must keep that line compared.
        disk_lines = disk_text.splitlines(keepends=True)
        dropped = 0
        if disk_lines and disk_lines[0].splitlines()[0] == SERVICE_LAYER_MARKER:
            disk_text = "".join(disk_lines[1:])
            dropped = 1
        entry.update(compare(template_text, disk_text))
        for finding in entry["findings"]:
            if "unit_line" in finding:
                finding["unit_line"] += dropped
        entry["template"] = str(template)
        try:
            apply_dropins(entry, template_text, path)
        except (OSError, UnicodeDecodeError) as exc:
            # An unreadable drop-in REFUSES: the directives stay reported as
            # drift and the read failure is an error, never a supply.
            entry["supplied_by"] = []
            errors.append(f"unreadable drop-in for {path}: {exc}")
        results.append(entry)

    return {"units_dir": str(units_dir), "templates_dir": str(templates_dir),
            "results": results, "errors": errors}


def survey_default(templates_dir: Path, only: list[str] | None = None) -> dict[str, Any]:
    """`survey` over every directory of `default_units_dirs()` that exists, merged (HOS-617).

    None present and none skipped: exactly `survey` of `default_units_dir()`,
    so its "no unit directory" error stands. Otherwise each readable directory
    is surveyed and the results and errors are joined in directory order;
    `units_dir` names the first and `units_dirs` all of them. With `only`, a
    named unit is looked for in each directory, and one found in none is the
    "not installed" error, naming every place looked. A directory whose
    filesystem calls fail (`default_units_dirs`, or here) is skipped with one
    stderr line and the survey goes on; when none could be read, the result
    carries one "could not survey" error, so the run exits EXIT_ERROR, never
    EXIT_DRIFT (/code-review max of cad7fab9, 0).
    """
    present, skipped = default_units_dirs()
    if not present and not skipped:
        return survey(default_units_dir(), templates_dir, only=only)
    parts: list[dict[str, Any]] = []
    read: list[Path] = []
    held: dict[Path, list[str]] = {}
    for d in present:
        try:
            if only:
                held[d] = [n for n in only if (d / n).is_file()]
                # An empty `only` would survey everything, so a directory holding none of the names is not surveyed.
                if held[d]:
                    parts.append(survey(d, templates_dir, only=held[d]))
            else:
                parts.append(survey(d, templates_dir))
        except (RuntimeError, OSError) as exc:
            skipped.append(_skip_line(d, exc))
            held.pop(d, None)
            continue
        read.append(d)
    if not read:
        return {"units_dir": str(default_units_dir()), "units_dirs": [], "templates_dir": str(templates_dir),
                "results": [], "errors": [f"could not survey: no unit directory could be read ({'; '.join(skipped)})"]}
    missing = [f"not installed: {' or '.join(str(d / n) for d in read)}"
               for n in (only or []) if not any(n in held[d] for d in read)]
    errors = list(dict.fromkeys(e for p in parts for e in p["errors"])) + missing
    return {"units_dir": str(read[0]), "units_dirs": [str(d) for d in read],
            "templates_dir": str(templates_dir),
            "results": [r for p in parts for r in p["results"]], "errors": errors}


def counts(survey_result: dict[str, Any]) -> dict[str, int]:
    tally = {"match": 0, "comment-drift": 0, "directive-drift": 0,
             "no-template": 0, "unreadable": 0, "adopted": 0}
    for entry in survey_result["results"]:
        tally[entry["verdict"]] = tally.get(entry["verdict"], 0) + 1
    tally["template-rendered"] = (tally["match"] + tally["comment-drift"]
                                  + tally["directive-drift"])
    return tally


_INSTALLER_GLOBS = ("install-*.sh", "install-*.py")


def installer_for(unit: str, scripts_dir: Path = ROOT / "scripts",
                  units_dir: Path | None = None) -> str | None:
    """The installer that renders `unit`, as a command line, or None.

    The service manifest first: a unit of a family with an installer script
    answers that script, and one of a family without one answers
    `heading-services.py install <family>`. Only a unit no family claims falls
    back to `install-<stem>-timer.sh`, then to the single installer whose text
    names the unit stem as a whole word. Two or more candidates, or none, answer
    None: a guessed installer is worse than "its installer". The manifest comes
    first because a text match is a guess (HOS-595 review: the audit-rotation
    installer, which only checks that `lific` exists, was the one installer
    naming `lific` and so was offered for a drifted lific.service).

    `units_dir` is the directory surveyed. The conflict check reads the user
    unit directory (`conflict_reason`), so it is asked only when the survey is
    of that directory: a `--units-dir` survey of another tree got notes about
    the live directory's units (HOS-595 review, round 28).

    A family the install skips on this machine (another host's unit, a platform
    it is not offered on, a unit it conflicts with installed here), or whose installer leaves its unit files as they are
    (`installer_renders`), answers a note saying so instead of a command: no
    installer re-renders that unit here (HOS-595 review).
    """
    fam = family_of_unit(unit)
    if fam is not None:
        # The same two skips install_services applies, so the note never offers
        # an install that would skip the family (HOS-595 review, round 22).
        try:
            live = units_dir is None or units_dir.resolve() == systemd_user_dir().resolve()
        except (RuntimeError, OSError) as exc:
            # HOS-617 review round 1 (1:1, the sibling): a directory that cannot be resolved (a symlink loop)
            # is not the one surveyed, which was read; the survey is then not of the live directory.
            print(f"check-unit-drift: cannot compare {units_dir} with the user unit directory "
                  f"({type(exc).__name__}: {exc}); treated as not live", file=sys.stderr)
            live = False
        skip = _skip_reason(fam, _target(None)) or (conflict_reason(fam) if live else None)
        if skip:
            return f"none on this machine ({skip})"
        if not fam.installer_renders:
            return f"none: its installer does not render {unit} ({fam.why})"
        if not fam.installer:
            return f".venv/bin/python scripts/heading-services.py install {fam.name}"
        script = fam.installer[0]
        runner = "bash" if script.endswith(".sh") else ".venv/bin/python"
        return " ".join([runner, script, *fam.installer[1:]])
    stem = unit.rsplit(".", 1)[0]
    direct = scripts_dir / f"install-{stem}-timer.sh"
    if direct.is_file():
        return f"bash scripts/{direct.name}"
    word = re.compile(rf"(?<![\w-]){re.escape(stem)}(?![\w-])")
    hits = []
    for pattern in _INSTALLER_GLOBS:
        for path in sorted(scripts_dir.glob(pattern)):
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                print(f"  [warn] cannot read {path}: {exc}", file=sys.stderr)
                continue
            if word.search(text):
                hits.append(path)
    if len(hits) != 1:
        return None
    runner = "bash" if hits[0].suffix == ".sh" else ".venv/bin/python"
    return f"{runner} scripts/{hits[0].name}"


def render(survey_result: dict[str, Any], installer_hint: bool = True) -> str:
    lines: list[str] = []
    tally = counts(survey_result)
    for entry in survey_result["results"]:
        verdict = entry["verdict"]
        if verdict == "match":
            lines.append(f"  [ok] {entry['unit']} matches its template")
        elif verdict == "no-template":
            lines.append(f"  [skip] {entry['unit']} has no template here (out of scope)")
        elif verdict == "unreadable":
            lines.append(f"  [ERROR] {entry['unit']}: {entry['error']}")
        elif verdict == "adopted":
            lines.append(f"  [adopted] {entry['unit']} was not written by HEADING OS; "
                         "the installer leaves it as it is")
        else:
            label = "STALE" if verdict == "comment-drift" else "DRIFT"
            lines.append(f"  [{label}] {entry['unit']} was rendered from an OLDER template")
            for finding in entry["findings"]:
                mark = "directive" if finding["directive"] else "comment  "
                if finding["kind"] == "missing_from_unit":
                    where = f"template line {finding['template_line']}"
                    lines.append(f"         - {mark}  missing from the unit   ({where}): {finding['text']}")
                else:
                    where = f"unit line {finding['unit_line']}"
                    lines.append(f"         - {mark}  not in the template     ({where}): {finding['text']}")
        for supplied in entry.get("supplied_by", []):
            lines.append(f"         note: {supplied['line']} supplied by drop-in {supplied['dropin']}")
        if entry["dropins"]:
            lines.append(f"         note: {len(entry['dropins'])} drop-in(s) override this unit; "
                         "they are read only for a template directive they supply, "
                         f"nothing else in them is compared: {', '.join(entry['dropins'])}")
    lines.append("")
    lines.append(
        f"  {tally['template-rendered']} template-rendered, {tally['match']} match, "
        f"{tally['directive-drift']} directive drift, {tally['comment-drift']} comment-only drift, "
        f"{tally['no-template']} out of scope, {tally['unreadable']} unreadable"
        + (f", {tally['adopted']} adopted" if tally["adopted"] else ""))
    if installer_hint and tally["directive-drift"]:
        lines.append("")
        lines.append("  A drifted unit is re-rendered by re-running its own installer, in HELM,")
        lines.append("  on the operator's word:")
        for entry in survey_result["results"]:
            if entry["verdict"] != "directive-drift":
                continue
            # HOS-617: the directory this unit was read from, since a default survey can read two.
            command = installer_for(entry["unit"], units_dir=Path(entry["path"]).parent)
            lines.append(f"    {entry['unit']}: "
                         + (command or "its installer (none found by name under scripts/)"))
    for error in survey_result["errors"]:
        lines.append(f"  [ERROR] {error}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true",
                        help="exit 1 on directive drift, 2 on an error")
    parser.add_argument("--json", action="store_true", help="machine-readable report")
    parser.add_argument("--unit", action="append", default=None, metavar="NAME",
                        help="scope to one unit file name; repeatable")
    parser.add_argument("--units-dir", type=Path, default=None,
                        help="default ${XDG_CONFIG_HOME:-~/.config}/systemd/user, and "
                             "~/.config/systemd/user when the two differ")
    parser.add_argument("--templates-dir", type=Path, default=DEFAULT_TEMPLATES)
    args = parser.parse_args(argv)

    if args.units_dir is not None:
        result = survey(args.units_dir, args.templates_dir, only=args.unit)
    else:
        result = survey_default(args.templates_dir, only=args.unit)
    tally = counts(result)

    if args.json:
        print(json.dumps({**result, "counts": tally}, indent=2))
    else:
        print(render(result))

    if result["errors"]:
        return EXIT_ERROR
    if args.check and tally["directive-drift"]:
        return EXIT_DRIFT
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
