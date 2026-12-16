#!/usr/bin/env python3
"""
sanitize_text - Library module for invisible-character detection and removal.

Extracted from scripts/sanitize-text.py during the 2026-05-12 perf v2 sprint
(Phase 2.1) so .claude/hooks/post-write-sanitize.py can import directly
instead of spawning a subprocess on every Write/Edit. The CLI front-end at
scripts/sanitize-text.py is now a thin wrapper over this module.

Functions:
  sanitize(text) -> str          Strip invisible chars from text.
  scan(text, filename, out)      Print findings to `out`, return count.
  scan_file(path) -> (int, str)  Read file, return (count, report); raises if unreadable.

Constants:
  INVISIBLE_CHARS  Characters removed entirely.
  REPLACE_MAP      Characters replaced (e.g., NBSP -> space).
  CHAR_NAMES       Human-readable names for diagnostics.
"""

from __future__ import annotations

import io
import re
import sys
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Tuple

# ============================================================
# Constants
# ============================================================

# Characters to remove entirely
INVISIBLE_CHARS = (
    "​"  # Zero-width space
    "‌"  # Zero-width non-joiner
    "‍"  # Zero-width joiner
    "‎"  # Left-to-right mark
    "‏"  # Right-to-left mark; sanitizer intentionally lists bidi/invisible chars to strip them  # nosec B613
    "­"  # Soft hyphen
    "⁠"  # Word joiner
    "﻿"  # Byte order mark, at file start included: `.claude/rules/hidden-chars.md`
         # bans U+FEFF outright and `sanitize()` runs INVISIBLE_PATTERN over the
         # whole string, so `sanitize("\ufeffhello")` is "hello". The comment
         # used to read "(when not at file start)", scoping a carve-out the
         # code has never had.
    "⁢"  # Invisible times
    "⁣"  # Invisible separator
    "⁤"  # Invisible plus
    "͏"  # Combining grapheme joiner
    "؜"  # Arabic letter mark
    "᠎"  # Mongolian vowel separator
    " "  # Line separator
    " "  # Paragraph separator
    "⁡"  # Function application
    "⁦"  # Left-to-right isolate (Trojan Source)
    "⁧"  # Right-to-left isolate (Trojan Source)
    "⁨"  # First strong isolate (Trojan Source)
    "⁩"  # Pop directional isolate (Trojan Source)
    # The bidi EMBEDDINGS and OVERRIDES, U+202A to U+202E (CVE-2021-42574), added
    # 2026-08-28. Written as escapes so an editor that normalises invisible
    # characters cannot silently drop them.
    "\u202a"  # Left-to-right embedding
    "\u202b"  # Right-to-left embedding
    "\u202c"  # Pop directional formatting
    "\u202d"  # Left-to-right override
    "\u202e"  # Right-to-left override; the Trojan Source vector  # nosec B613
)

# Characters to replace (not remove)
REPLACE_MAP = {
    " ": " ",  # Non-breaking space -> regular space
}

# HOS-550 (2026-12-08): the characters `.claude/rules/hidden-chars.md` bans by
# "ordinary spaces" and "all other invisible Unicode" that neither table held,
# so `scan` printed "Clean" over them and `sanitize` left them in place.
# Written as codepoints through chr(), so an editor that normalises invisible
# characters cannot drop them and this file gains no new invisible byte.
#   removed:  the tag block U+E0000 to U+E007F (invisible copies of ASCII) and
#             the two Hangul fillers U+115F and U+3164.
#   replaced by an ordinary space: the fixed-width spaces U+2000 to U+200A
#             (the figure space U+2007 among them), the narrow no-break space
#             U+202F and the ideographic space U+3000.
# NOT added, each a decision: the variation selectors (U+FE00 to U+FE0F), which
# ordinary emoji carry; U+205F, U+1680, U+2800, U+1160 and U+FFA0, which the
# finding did not name. What this costs legitimate text: a flag emoji spelled
# with tag characters is reported and loses its tags when cleaned, and CJK text
# that uses the ideographic space is reported and gets an ordinary space.
INVISIBLE_CHARS += chr(0x115F) + chr(0x3164) + "".join(chr(c) for c in range(0xE0000, 0xE0080))
REPLACE_MAP.update({chr(c): " " for c in (*range(0x2000, 0x200B), 0x202F, 0x3000)})

INVISIBLE_PATTERN = re.compile("[" + re.escape(INVISIBLE_CHARS) + "]")
REPLACE_PATTERN = re.compile("[" + re.escape("".join(REPLACE_MAP.keys())) + "]")

CHAR_NAMES = {
    "​": "Zero-width space",
    "‌": "Zero-width non-joiner",
    "‍": "Zero-width joiner",
    "‎": "Left-to-right mark",
    "‏": "Right-to-left mark",
    "­": "Soft hyphen",
    "⁠": "Word joiner",
    "﻿": "Byte order mark",
    "⁢": "Invisible times",
    "⁣": "Invisible separator",
    "⁤": "Invisible plus",
    "͏": "Combining grapheme joiner",
    "؜": "Arabic letter mark",
    "᠎": "Mongolian vowel separator",
    " ": "Line separator",
    " ": "Paragraph separator",
    "⁡": "Function application",
    " ": "Non-breaking space",
}

# The Trojan Source isolates, keyed by codepoint rather than typed literally so
# the entry cannot be lost to an editor that normalises invisible characters.
CHAR_NAMES.update({
    chr(0x2066): "Left-to-right isolate (Trojan Source)",
    chr(0x2067): "Right-to-left isolate (Trojan Source)",
    chr(0x2068): "First strong isolate (Trojan Source)",
    chr(0x2069): "Pop directional isolate (Trojan Source)",
    # The embeddings and overrides. `_name_for` would fall back to the Unicode
    # database and report "Right-To-Left Override", which is accurate and tells
    # the reader nothing about why the finding matters. These are the other half
    # of the same attack, so they carry the same label as the isolates.
    chr(0x202A): "Left-to-right embedding (Trojan Source)",
    chr(0x202B): "Right-to-left embedding (Trojan Source)",
    chr(0x202C): "Pop directional formatting (Trojan Source)",
    chr(0x202D): "Left-to-right override (Trojan Source)",
    chr(0x202E): "Right-to-left override (Trojan Source)",
})

# What `scan` looks for. Derived from what `sanitize` acts on, not hand-listed:
# two hand tables drifted and `scan` reported clean over the Trojan Source
# isolates `sanitize` stripped (measured 2026-08-26).
SCANNED_CHARS = frozenset(INVISIBLE_CHARS) | frozenset(REPLACE_MAP)


def _name_for(char: str) -> str:
    """A name for a scanned character, including one nobody has named yet.

    Falling back to the Unicode database keeps an unnamed character REPORTED
    instead of silently dropped, which is the failure this section exists for.
    The name is diagnostic text; the finding is what matters.
    """
    if char in CHAR_NAMES:
        return CHAR_NAMES[char]
    try:
        return unicodedata.name(char).title()
    except ValueError:
        return f"Unnamed invisible character U+{ord(char):04X}"


# ============================================================
# Core functions
# ============================================================

def sanitize(text: str) -> str:
    """Remove invisible characters and replace problematic ones."""
    text = INVISIBLE_PATTERN.sub("", text)
    text = REPLACE_PATTERN.sub(lambda m: REPLACE_MAP[m.group()], text)
    return text


def sanitize_report(text: str) -> Tuple[str, int, int]:
    """`sanitize(text)` plus what it acted on: (clean, removed, replaced).

    The CLI derived its count as `len(text) - len(clean)`, which sees deletions
    and nothing else. Every REPLACE_MAP substitution preserves length, so a file
    whose only contamination was a non-breaking space was rewritten on disk and
    then reported "already clean" - the one word the hidden-character policy is
    built around, printed over a file that had just been modified. Measured
    2026-08-28, and `--scan` on the same bytes reported the character, because
    SCANNED_CHARS is deliberately INVISIBLE_CHARS | REPLACE_MAP.

    Both counts come from the patterns `sanitize` itself uses, so a character
    added to either table is counted without anyone remembering to.
    """
    removed = len(INVISIBLE_PATTERN.findall(text))
    replaced = len(REPLACE_PATTERN.findall(text))
    return sanitize(text), removed, replaced


def scan(text: str, filename: str = "stdin", out=None) -> int:
    """Scan text and report all hidden characters found.

    Returns the count of findings. Writes a formatted report to `out`
    (default sys.stdout) matching the CLI's historical output exactly.
    Pass an io.StringIO to capture the report in-process.
    """
    if out is None:
        out = sys.stdout

    findings = []
    for i, char in enumerate(text):
        # SCANNED_CHARS, not CHAR_NAMES: what the scan reports is now tied to
        # what the sanitizer acts on, so the two cannot drift apart again.
        if char in SCANNED_CHARS:
            line_num = text[:i].count("\n") + 1
            col = i - text[:i].rfind("\n")
            findings.append({
                "char": char,
                "name": _name_for(char),
                "unicode": f"U+{ord(char):04X}",
                "line": line_num,
                "col": col,
            })

    if findings:
        print(f"\n  {filename}: Found {len(findings)} hidden character(s):\n", file=out)
        for f in findings:
            print(f"    Line {f['line']}, Col {f['col']}: {f['unicode']} {f['name']}", file=out)
        counts = Counter(f["name"] for f in findings)
        print("\n  Summary:", file=out)
        for name, count in counts.most_common():
            print(f"    {name}: {count}", file=out)
    else:
        print(f"\n  {filename}: Clean - no hidden characters found.", file=out)

    return len(findings)


def scan_file(path, strict: bool = True) -> Tuple[int, str]:
    """Read a file, scan it, return (count, formatted_report).

    Designed for in-process invocation from PostToolUse hooks. The report
    string matches the CLI output; callers can forward it as feedback to
    Claude when contamination is detected.

    A file that is not there, cannot be read or is not UTF-8 RAISES
    (`OSError` or `UnicodeDecodeError`), so "not scanned" can never be read
    as "scanned, none found". That was opt-in under HOS-544 and is the
    default since HOS-571. `strict=False` answers `(0, "")` for such a file
    and is for a caller that has already said so itself.
    """
    path = Path(path)
    if not strict and not path.is_file():
        return 0, ""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        if strict:
            raise
        return 0, ""

    buf = io.StringIO()
    count = scan(text, str(path), out=buf)
    return count, buf.getvalue().strip()


def word_count(text: str) -> int:
    """Words as a human counts them in prose. The workspace's one definition.

    A whitespace-separated run counts when it contains at least one letter or
    digit, so a bare bullet, a lone dash or a `|` table rule does not inflate
    the figure.

    It lived as `_word_count` inside `scripts/sanitize-text.py`, which is a
    kebab-case CLI and cannot be imported. So four other counters were written
    instead, and on one ordinary sentence the five disagreed 11 / 12 / 15 / 15 /
    17. `.claude/rules/hidden-chars.md` is the rule that settles this and it is
    explicit that the number "comes from the tool, never from an estimate" - a
    line that means little while the tools answer differently. This is the tool.

    Prose only. An HTML document must go through
    `scripts.utils.html_text.strip_html` first, which removes `<style>` and
    `<script>` BODIES; a bare tag-stripping regex leaves the stylesheet behind
    and counts it as text.
    """
    return sum(1 for tok in text.split() if any(ch.isalnum() for ch in tok))
