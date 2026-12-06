#!/usr/bin/env python3
"""Make a password-protected copy of an HTML file with StatiCrypt 3.5.4.

    .venv/bin/python scripts/html-protect.py protect <file.html> [--force]
    .venv/bin/python scripts/html-protect.py self-test

`protect` writes `<name>-protected.html` beside the original and prints its
absolute Linux path, then its Windows path. The password is the one value
`STATICRYPT_PASSWORD` in this engine checkout's `.env` (operator decision,
2026-12-05, HOS-458); a value only in the process environment does not count,
and the password is never taken from the command line, printed, logged or
written anywhere but the child's environment.

HTML only. StatiCrypt 3.5.4 encrypts a path only when it ends in `.html` or
`.htm` (cli/helpers.js line 358) and copies any other file unchanged, so a PDF
or DOCX would come out unencrypted; such a file is refused before any password
is read. Only documents inside the data repository are accepted.

StatiCrypt runs from a fresh folder in this checkout's scratch (never the
engine root, whose `.env` its dotenv would load), with `--config false` (no
`.staticrypt.json`), `--remember false` (no "remember me" box), no `--share`,
stdin closed and a minimal environment. Before the copy is placed beside the
original, two checks run on it: no text run of 12 or more characters from the
original appears in it, and decrypting it with the same password and its salt
gives back the original bytes. Either failing leaves nothing beside the original.

`self-test` never reads `.env`: it protects an invented page with an invented
password in the fixed scratch folder `html-protect-selftest/` and checks the
round trip, a wrong password and the refusals.

Exit codes: 0 done; 1 a check failed; 2 refused (input or password);
3 StatiCrypt not installed; 4 StatiCrypt timed out.

Built for HOS-458, 2026-12-05.
"""
from __future__ import annotations

import argparse
import contextlib
import html.parser
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ENGINE_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ENGINE_ROOT))

from scripts.utils.data_path import checkout_scratch_dir  # noqa: E402
from scripts.utils.paths import get_data_root, read_env_value  # noqa: E402

_log = logging.getLogger("html-protect")

PASSWORD_KEY = "STATICRYPT_PASSWORD"  # noqa: S105  # pragma: allowlist secret (a key name)
MIN_PASSWORD_LENGTH = 16          # the StatiCrypt README recommends 16 or more
MIN_TEXT_RUN = 12                 # plaintext-absent check: whole text nodes this long
TIMEOUT_SECONDS = 120
HTML_SUFFIXES = (".html", ".htm")  # case-sensitive, as cli/helpers.js line 358
SALT_RE = re.compile(r'"staticryptSaltUniqueVariableName":\s*"([0-9a-f]{32})"')

# The password screen the operator approved on 2026-12-05 (HOS-482), passed through
# StatiCrypt 3.5.4's own --template-* options on the encrypt call only.
TEMPLATE_ARGS = (
    "--template-title", "Restricted Access",
    "--template-instructions",
    "This page is encrypted. Enter the access key you were given."
    "<br><br><small>Encrypted by HEADING OS.</small>",
    "--template-placeholder", "Access key",
    "--template-button", "UNLOCK",
    "--template-error", "Access denied. Check the key and try again.",
    "--template-color-primary", "#B4410F",
    "--template-color-secondary", "#FAFAF7",
)

# Invented values for self-test only; never a real password.
SELFTEST_PASSWORD = "selftest-invented-000000"  # noqa: S105  # pragma: allowlist secret
SELFTEST_WRONG_PASSWORD = "selftest-wrongpass-00000"  # noqa: S105  # pragma: allowlist secret
SELFTEST_DIR_NAME = "html-protect-selftest"
SELFTEST_PAGE = """<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>Invented harbour notes</title>
<style>body { font-family: serif; }</style></head>
<body>
<h1>Invented harbour notes</h1>
<p>The blue ketch Albatross left the invented quay at 07:40 on a calm morning.</p>
<p>Fourteen crates of imaginary lemons were counted twice by the harbour clerk.</p>
<script>var invented = "script text is not checked";</script>
</body>
</html>
"""


class ProtectError(Exception):
    """A refusal or a failed check. The message never carries the password."""

    def __init__(self, message: str, code: int):
        super().__init__(message)
        self.code = code


def staticrypt_bin() -> Path:
    return ENGINE_ROOT / "node_modules" / ".bin" / "staticrypt"


def child_env(password: str) -> dict[str, str]:
    """A minimal environment built from scratch, never a copy of os.environ."""
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "X31C_TRACE_ID": os.environ.get("X31C_TRACE_ID", ""),
        PASSWORD_KEY: password,
    }


class _TextRuns(html.parser.HTMLParser):
    """Text nodes outside <script> and <style>, whitespace collapsed."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.runs: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if self._skip:
            return
        text = " ".join(data.split())
        if len(text) >= MIN_TEXT_RUN:
            self.runs.append(text)


def text_runs(source: str) -> list[str]:
    parser = _TextRuns()
    parser.feed(source)
    parser.close()
    return parser.runs


def check_input(path: Path) -> Path:
    """Refusals that need no password, in the agreed order. Returns the resolved path."""
    if not path.is_file():
        raise ProtectError(f"no such file: {path}", 2)
    # Both names: StatiCrypt is handed the resolved path, so a `.html` symlink
    # to a non-HTML file would otherwise be copied unencrypted.
    if not (path.name.endswith(HTML_SUFFIXES) and path.resolve().name.endswith(HTML_SUFFIXES)):
        raise ProtectError(
            f"refused: {path.name} is not an .html or .htm file. StatiCrypt encrypts "
            f"only HTML; it would copy any other file (PDF, DOCX) unencrypted.", 2)
    try:
        path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ProtectError(
            f"refused: {path.name} is not valid UTF-8 (byte {exc.start}); StatiCrypt "
            f"reads HTML as UTF-8, so the protected copy would not match it.", 2) from exc
    resolved = path.resolve()
    data_root = get_data_root().resolve()
    if not resolved.is_relative_to(data_root):
        raise ProtectError(
            f"refused: {resolved} is outside the data repository ({data_root}). "
            f"Protected copies are made only for documents in the data repository.", 2)
    return resolved


def check_password(password: str | None) -> str:
    if not password:
        raise ProtectError(
            f"refused: no password. Set {PASSWORD_KEY} in the engine .env.", 2)
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ProtectError(
            f"refused: the password in {PASSWORD_KEY} is shorter than "
            f"{MIN_PASSWORD_LENGTH} characters.", 2)
    return password


def _redact(text: str, password: str) -> str:
    return text.replace(password, "[REDACTED]") if password else text


def run_staticrypt(args: list[str], password: str, cwd: Path) -> str:
    """Run StatiCrypt with a list argv; returns its stdout, password redacted."""
    binary = staticrypt_bin()
    if not binary.exists():
        raise ProtectError(
            f"staticrypt is not installed: run npm ci --ignore-scripts in {ENGINE_ROOT}", 3)
    try:
        proc = subprocess.run(
            [str(binary), *args], cwd=str(cwd), env=child_env(password),
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=TIMEOUT_SECONDS, check=False)
    except subprocess.TimeoutExpired as exc:
        raise ProtectError(
            f"StatiCrypt did not finish within {TIMEOUT_SECONDS} seconds; nothing was "
            f"written beside the original.", 4) from exc
    out = _redact(proc.stdout or "", password)
    if proc.returncode != 0:
        err = _redact(proc.stderr or "", password).strip()
        raise ProtectError(
            f"StatiCrypt exited {proc.returncode}: {out.strip()} {err}".strip(), 1)
    return out


def read_salt(protected_text: str) -> str:
    match = SALT_RE.search(protected_text)
    if not match:
        raise ProtectError("the protected file carries no StatiCrypt salt", 1)
    return match.group(1)


def decrypt_bytes(protected: Path, password: str, workdir: Path) -> bytes | None:
    """Decrypt *protected* into *workdir*; None when StatiCrypt could not decrypt it.

    StatiCrypt exits 0 on a wrong password (cli/index.js 187-188 only logs
    `ERROR: could not decrypt`), so failure is no output file or `ERROR:` on stdout.
    """
    salt = read_salt(protected.read_text(encoding="utf-8"))
    workdir.mkdir(parents=True, exist_ok=True)
    out_dir = workdir / "decrypted"
    stdout = run_staticrypt(
        [str(protected), "--decrypt", "--config", "false", "-d", str(out_dir), "-s", salt],
        password, workdir)
    result = out_dir / protected.name
    if "ERROR:" in stdout or not result.is_file():
        return None
    return result.read_bytes()


def protect_file(path, password, force: bool = False) -> Path:
    """Write `<name>-protected.html` beside *path*; return its absolute path.

    Raises ProtectError on any refusal or failed check, with nothing placed
    beside the original.
    """
    source = check_input(Path(path))
    password = check_password(password)
    dest = source.with_name(source.name.rsplit(".", 1)[0] + "-protected.html")
    # lexists: a dangling symlink at dest is an entry too, and counts as present.
    if os.path.lexists(dest) and not force:
        raise ProtectError(f"refused: {dest} already exists; pass --force to replace it.", 2)
    original = source.read_bytes()
    scratch = checkout_scratch_dir()
    with contextlib.ExitStack() as cleanup:
        # Each folder is under cleanup the moment it exists, so a failure making
        # the second still removes the first.
        enc_dir = Path(tempfile.mkdtemp(prefix="html-protect-enc-", dir=scratch))
        cleanup.callback(_remove_temp_dir, enc_dir)
        dec_dir = Path(tempfile.mkdtemp(prefix="html-protect-dec-", dir=scratch))
        cleanup.callback(_remove_temp_dir, dec_dir)
        out_dir = enc_dir / "out"
        run_staticrypt(
            [str(source), "--config", "false", "-d", str(out_dir), "--remember", "false",
             *TEMPLATE_ARGS],
            password, enc_dir)
        produced = out_dir / source.name
        if not produced.is_file():
            raise ProtectError("StatiCrypt wrote no output file", 1)
        protected_text = produced.read_text(encoding="utf-8")
        leaked = [run for run in text_runs(original.decode("utf-8")) if run in protected_text]
        if leaked:
            raise ProtectError(
                f"check failed: {len(leaked)} text run(s) of the original appear in the "
                f"protected file; nothing was written beside the original.", 1)
        if decrypt_bytes(produced, password, dec_dir) != original:
            raise ProtectError(
                "check failed: decrypting the protected file did not give back the "
                "original; nothing was written beside the original.", 1)
        if force:
            os.replace(produced, dest)
        else:
            # No-clobber: link(2) refuses any existing entry, a dangling symlink
            # included, so a second run that passed the check above cannot
            # replace the first run's copy.
            try:
                os.link(produced, dest)
            except FileExistsError as exc:
                raise ProtectError(
                    f"refused: {dest} already exists; pass --force to replace it.", 2) from exc
            except OSError as exc:
                # e.g. EXDEV: scratch and the source on different filesystems.
                raise ProtectError(
                    f"could not place {dest}: {exc}; nothing was written beside the "
                    f"original.", 1) from exc
    return dest


def _remove_temp_dir(folder: Path) -> None:
    try:
        shutil.rmtree(folder)
    except OSError as exc:
        _log.error("could not remove temporary folder %s: %s", folder, exc)


def windows_path(path: Path) -> str:
    try:
        proc = subprocess.run(["wslpath", "-w", str(path)], capture_output=True,
                              text=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        _log.debug("wslpath unavailable: %s", exc)
        return "Windows path: unavailable"
    return proc.stdout.strip() if proc.returncode == 0 else "Windows path: unavailable"


def cmd_protect(args) -> int:
    password = read_env_value(ENGINE_ROOT / ".env", PASSWORD_KEY)
    try:
        # protect_file runs the file refusals before it looks at the password.
        dest = protect_file(args.file, password, force=args.force)
    except ProtectError as exc:
        _log.error("%s", exc)
        return exc.code
    print(dest)
    print(windows_path(dest))
    return 0


def _expect_refusal(label: str, fn, needle: str, failures: list[str]) -> None:
    try:
        fn()
    except ProtectError as exc:
        if needle in str(exc):
            print(f"ok   {label}")
            return
        failures.append(f"{label}: refused with the wrong message: {exc}")
        return
    failures.append(f"{label}: was not refused")


def cmd_self_test(_args) -> int:
    folder = checkout_scratch_dir() / SELFTEST_DIR_NAME
    folder.mkdir(parents=True, exist_ok=True)
    page = folder / "invented-page.html"
    page.write_text(SELFTEST_PAGE, encoding="utf-8")
    failures: list[str] = []
    try:
        dest = protect_file(page, SELFTEST_PASSWORD, force=True)
    except ProtectError as exc:
        _log.error("self-test: protecting the invented page failed: %s", exc)
        return exc.code
    print(f"ok   protected {dest}")
    protected_text = dest.read_text(encoding="utf-8")
    runs = text_runs(SELFTEST_PAGE)
    if runs and not any(run in protected_text for run in runs):
        print(f"ok   plaintext absent ({len(runs)} text runs checked)")
    else:
        failures.append("plaintext check: a text run appears, or the page has none")
    if '"isRememberEnabled":false' not in protected_text.replace(" ", ""):
        failures.append("remember-me is not off in the protected page")
    else:
        print("ok   remember-me off")
    if ("Restricted Access" in protected_text and "#B4410F" in protected_text
            and "Protected Page" not in protected_text):
        print("ok   approved password screen (Restricted Access, #B4410F)")
    else:
        failures.append("password screen: approved title or colour missing, "
                        "or StatiCrypt's default title present")
    with tempfile.TemporaryDirectory(dir=checkout_scratch_dir()) as tmp:
        right = decrypt_bytes(dest, SELFTEST_PASSWORD, Path(tmp) / "right")
    if right == page.read_bytes():
        print("ok   right password decrypts to identical bytes")
    else:
        failures.append("right password did not decrypt to identical bytes")
    with tempfile.TemporaryDirectory(dir=checkout_scratch_dir()) as tmp:
        wrong = decrypt_bytes(dest, SELFTEST_WRONG_PASSWORD, Path(tmp) / "wrong")
    if wrong is None:
        print("ok   wrong password refused")
    else:
        failures.append("wrong password decrypted something")
    pdf = folder / "invented-document.pdf"
    pdf.write_bytes(b"%PDF-1.4\n% invented\n")
    _expect_refusal("PDF refused", lambda: protect_file(pdf, SELFTEST_PASSWORD),
                    "unencrypted", failures)
    if (folder / "invented-document-protected.html").exists():
        failures.append("a protected copy of the PDF was written")
    upper = folder / "invented-upper.HTML"
    upper.write_text(SELFTEST_PAGE, encoding="utf-8")
    _expect_refusal(".HTML refused", lambda: protect_file(upper, SELFTEST_PASSWORD),
                    "unencrypted", failures)
    _expect_refusal("missing password refused", lambda: protect_file(page, None, force=True),
                    "no password", failures)
    _expect_refusal("15-character password refused",
                    lambda: protect_file(page, "x" * 15, force=True), "shorter than", failures)
    for failure in failures:
        _log.error("FAIL %s", failure)
    print("self-test: " + ("PASS" if not failures else f"FAIL ({len(failures)})"))
    return 0 if not failures else 1


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stderr)
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("protect", help="write <name>-protected.html beside an HTML file")
    p.add_argument("file")
    p.add_argument("--force", action="store_true", help="replace an existing protected copy")
    p.set_defaults(func=cmd_protect)
    s = sub.add_parser("self-test", help="round trip on an invented page; never reads .env")
    s.set_defaults(func=cmd_self_test)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
