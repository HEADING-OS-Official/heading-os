#!/usr/bin/env python3
"""Lific, the issue tracker, installed and wired by `scripts/heading-install.py` (HOS-306).

Usage (from the installer, never by hand):
    from scripts.utils import install_lific as lific
    lific.check_binary(ctx); lific.run_binary(ctx)       # and init, service, project, mcp

Five steps, each a check that reads the real state and a run that repairs it
(deployment design section 2 step 6, registry name `plans`, 2026-11-01; audit
A6). What they leave, relative to the executive's home:

    ~/.local/bin/lific                 the pinned release, checksum-verified
    ~/.config/lific/lific.toml         `lific init --no-service`, loopback only
    <data repository>/<runtime store>/lific/lific.db
                                       the database, where the registry row
                                       `lific` (runtime services) places it
    lific.service                      the service layer's family `lific`
    project HOS, bot user `claude`     maintainer, with one API key
    ~/.config/lific/agent-token        that key, mode 0600, nowhere else
    ~/.local/bin/lific-mcp             the launcher, rendered from
                                       scripts/templates/lific-mcp-launcher.sh
    Claude Code user config            `lific` registered over stdio

Never `lific connect`: it rewrites the whole Claude Code user config and writes
a key into it in plain text (.claude/rules/lific.md item 1). The project key is
always HOS, because .claude/rules/lific.md names HOS and the installer follows
the rule, not the other way round (audit A6 inconsistency).

Secrets: the admin and bot passwords are generated here and handed to Lific on
stdin, never on a command line; the admin password is kept in the engine's
`.env` as LIFIC_ADMIN_PASSWORD (mode 600, through scripts/utils/env_file.py),
the bot password nowhere, the bot key only in the token file. No output of a
command that carries a secret is ever printed.

Every function takes its home directory, its `systemctl` and its `lific`
binary from the step context (`ctx.home`, `ctx.systemctl`, `ctx.lific_bin`,
each optional), so a proof run points all three at scratch. Standard library
only at import time, like the installer. Linux (systemd user units) is the
tested path; macOS (launchd, through the service layer) is written and
UNTESTED on a Mac.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import platform
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from scripts.utils.claude_child import claude_child_env  # noqa: E402 - stdlib only
from scripts.utils.install_runner import changed_since_start, runner_env, runner_problem, service_pid

VERSION = "3.0.4"
RELEASE = f"https://github.com/VoidNullable/lific/releases/download/v{VERSION}/"
# Lific 3.0 returns an `active` issue nobody touched for 14 days to `todo`, once a
# day, by default; `lific instance set --stale-active-reset-days 0` turns that off
# (the v3.0.0 release notes, read 2026-12-13). Here `todo` means the operator
# approved an issue and it waits to be handed out, so the installer sets
# 0 (HOS-601 I2). The setting exists from 3.0.0 on.
STALE_RESET_SINCE = (3, 0, 0)
# How the setting is read back: `lific instance info --json` answers one flat
# object whose top-level `stale_active_reset_days` is an integer (its other keys:
# allow_signup, database, host, login_message, name, port, public_url,
# session_lifetime_days, signup_email_domains, stale_active_days, users,
# version). MEASURED 2026-12-13 on 3.0.4 (HELM, read-only: instance --help,
# instance info --json, restore --help); recorded per M039.
STALE_RESET_READ = ("instance", "info")  # through _cli_json, which adds --json
STALE_RESET_KEY = "stale_active_reset_days"
# Self-service sign-up is a database instance setting, and it wins over
# lific.toml's `[auth] allow_signup` (HOS-606: a scratch instance set up by
# run_init answered `allow_signup` true with false in lific.toml, MEASURED
# 2026-12-14 on 3.0.4). `lific instance set --help` on 3.0.4, MEASURED
# 2026-12-14: "--signups <SIGNUPS>  Open or close self-service signup
# [possible values: true, false]". Read back as the top-level boolean
# `allow_signup` of `instance info --json` (STALE_RESET_READ). Gated on
# STALE_RESET_SINCE like the reset: on a kept pre-3.0 Lific neither the flag
# nor the key was measured here, so it is not set or checked there.
SIGNUP_SET = ("instance", "set", "--signups", "false")
SIGNUP_KEY = "allow_signup"
# Copied from the v3.0.4 release's sha256sums.txt, MEASURED 2026-12-13; the
# linux-x86_64 sum equals the one LIFIC.md section 10 recorded at the upgrade.
# Pinned here rather than read from the release at install time, so an asset
# and checksum file replaced later on GitHub together are still refused.
SHA256 = {
    "lific-linux-x86_64": "d0cb70067d3a4ae0ea8737d8f5dda49c6e3f7fab2b82c9c17bd0b7f3be4b20ff",  # pragma: allowlist secret (a published checksum)
    "lific-linux-aarch64": "740ca460c8c4da5d18bec6fad745a09407faa765e244a306ef42a5e7e161d8fe",  # pragma: allowlist secret (a published checksum)
    "lific-macos-x86_64": "af633ae93b3811d43e9f71d4a2c9c366aebb0a7972c4c3a88215b20405a3ea78",  # pragma: allowlist secret (a published checksum)
    "lific-macos-aarch64": "4149701eb855133786da8f6f647e7578503599519888c2ae2d0957a6e1d78e79",  # pragma: allowlist secret (a published checksum)
}
PROJECT = "HOS"
PROJECT_NAME = "HEADING OS"
ADMIN = "admin"
BOT = "claude"
KEY_NAME = "claude-code"
UNIT = "lific.service"
LAUNCHD_LABEL = "com.headingos.lific"
# A lific.service without the service layer's marker was written by someone
# else (this machine's own `lific init`), and is adopted.
from scripts.utils.schedule import written_by_service_layer  # noqa: E402
ENGINE_ROOT = Path(__file__).resolve().parent.parent.parent
LAUNCHER_TEMPLATE = ENGINE_ROOT / "scripts" / "templates" / "lific-mcp-launcher.sh"


class LificError(RuntimeError):
    """A plain sentence for the installer to show; never carries a secret."""


class LificUpgradeNeeded(LificError):
    """An older or unreadable Lific is installed: the upgrade is the operator's, by hand (HOS-601)."""


# ============================================================
# Where things are
# ============================================================

def binary_path(home: Path) -> Path:
    return home / ".local" / "bin" / "lific"


def config_path(home: Path) -> Path:
    return home / ".config" / "lific" / "lific.toml"


def token_path(home: Path) -> Path:
    return home / ".config" / "lific" / "agent-token"


def launcher_path(home: Path) -> Path:
    return home / ".local" / "bin" / "lific-mcp"


def unit_path(home: Path) -> Path:
    return home / ".config" / "systemd" / "user" / UNIT


def claude_config_path(home: Path) -> Path:
    """The Claude Code user config `claude mcp add --scope user` writes to."""
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(base).expanduser() if base else home) / ".claude.json"


def _home(ctx) -> Path:
    return Path(getattr(ctx, "home", None) or Path.home())


def _lific(ctx) -> Path:
    return Path(getattr(ctx, "lific_bin", None) or binary_path(_home(ctx)))


def _systemctl(ctx) -> str:
    return str(getattr(ctx, "systemctl", None) or "systemctl")


def _env(ctx) -> dict[str, str]:
    """The installer's child environment, with HOME pointed at this context's home.

    An injected `ctx.systemctl` puts its directory first on PATH, so every
    service-manager tool a child resolves by name (the service layer's
    `systemctl`, `loginctl`, `launchctl`) comes from there, never from the
    machine's own service manager.
    """
    env = ctx.env()
    env["HOME"] = str(_home(ctx))
    runner_env(env, getattr(ctx, "systemctl", None))
    env.pop("LIFIC_TOKEN", None)  # an inherited token would make admin commands run as someone else
    return env


def _cli(ctx, *args: str, stdin: str | None = None, timeout: int = 60) -> subprocess.CompletedProcess:
    """`lific --config <ours> <args>`, output captured and returned, never printed here."""
    return subprocess.run([str(_lific(ctx)), "--config", str(config_path(_home(ctx))), *args],
                          input=stdin, capture_output=True, text=True, errors="replace",
                          env=_env(ctx), cwd=str(_home(ctx)), timeout=timeout)


# The JSON fields read from `user list`, `member list`, `project list` and
# `key list` (username, is_admin, is_bot, role, identifier, name, revoked) were
# re-read by HELM's review on the installed 3.0.4, 2026-12-13, read-only (HOS-601 N11).
def _cli_json(ctx, *args: str):
    proc = _cli(ctx, *args, "--json")
    if proc.returncode != 0:
        return None
    try:
        return json.loads(proc.stdout)
    except ValueError:
        return None


def _why(proc: subprocess.CompletedProcess) -> str:
    """The last stderr line only: stdout of these commands can hold a key."""
    lines = (proc.stderr or "").strip().splitlines()
    return lines[-1][-300:] if lines else f"exit {proc.returncode}"


def _write_private(path: Path, text: str, mode: int = 0o600) -> None:
    """Atomically, and never readable by others for an instant (created at `mode`)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


# ============================================================
# Step lific-binary
# ============================================================

def asset_name() -> str:
    system, machine = platform.system(), platform.machine().lower()
    arch = {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "aarch64", "arm64": "aarch64"}.get(machine)
    osname = {"Linux": "linux", "Darwin": "macos"}.get(system)
    name = f"lific-{osname}-{arch}"
    if name not in SHA256:
        raise LificError(f"Lific {VERSION} publishes no build for {system} {machine}")
    return name


VERSION_TIMEOUT = 30  # seconds `<lific> --version` may take


def _version_answer(binary: Path) -> subprocess.CompletedProcess:
    """`<binary> --version`, decoded with errors="replace" like `_cli` (HOS-601 P3).

    Raises what running it raises (OSError, subprocess.TimeoutExpired); each
    caller handles that at its own call site (HOS-601 P2).
    """
    return subprocess.run([str(binary), "--version"], capture_output=True, text=True, errors="replace",
                          timeout=VERSION_TIMEOUT)


def _parse_version(proc: subprocess.CompletedProcess) -> tuple[int, ...] | None:
    m = re.search(r"lific (\d+)\.(\d+)\.(\d+)", proc.stdout or "") if proc.returncode == 0 else None
    return tuple(int(x) for x in m.groups()) if m else None


def _why_unread(proc: subprocess.CompletedProcess) -> str:
    text = " ".join(((proc.stdout or "") + " " + (proc.stderr or "")).split())
    return f"`--version` exited {proc.returncode} and printed " + (repr(text[:120]) if text else "nothing")


def _pinned() -> tuple[int, ...]:
    return tuple(int(x) for x in VERSION.split("."))


def _dotted(version: tuple[int, ...]) -> str:
    return ".".join(map(str, version))


# An older Lific the lific-binary step found and kept in this run, by target
# path: the step counts as done and lific-init accepts it (HOS-601 I3).
_kept_older: dict[str, tuple[int, ...]] = {}
# The version last read from each target in this run, by target path, with the
# file's identity at that read, so a later step decides from it rather than
# from a second read (HOS-601 3:4); a replaced file is read again (4:2).
_read_versions: dict[str, tuple[tuple[int, ...] | None, tuple[int, ...]]] = {}


def _identity(target: Path) -> tuple[int, ...] | None:
    """(st_dev, st_ino, st_size, st_mtime_ns) of the target, or None when it cannot be stat'ed."""
    try:
        st = target.stat()
    except OSError:
        return None  # no identity: never matches, so the version is read again
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _remember(target: Path, identity: tuple[int, ...] | None, version: tuple[int, ...]) -> None:
    if identity is not None:
        _read_versions[str(target)] = (identity, version)


def _remembered(target: Path) -> tuple[int, ...] | None:
    kept = _read_versions.get(str(target))
    now = _identity(target)
    return kept[1] if kept is not None and now is not None and kept[0] == now else None


def check_binary(ctx) -> bool:
    """The pinned version or newer, or an older one this run kept (HOS-601 I3).

    A newer one is kept, never downgraded under its database.
    """
    target = _lific(ctx)
    if not (target.is_file() and os.access(target, os.X_OK)):
        return False
    identity = _identity(target)
    try:
        found = _parse_version(_version_answer(target))
    except (OSError, subprocess.SubprocessError) as exc:
        # Not known to be in place; said here, and run_binary reports it too (HOS-601 #12).
        print(f"  note: {target} --version could not be read ({type(exc).__name__}: {exc})")
        return False
    if found is not None:
        _remember(target, identity, found)
    return found is not None and (found >= _pinned() or _kept_older.get(str(target)) == found)


def default_data_dirs(home: Path) -> tuple[Path, Path]:
    """Lific's default data directories: Linux, then macOS (UNTESTED); see _database_candidates."""
    return home / ".local" / "share" / "lific", home / "Library" / "Application Support" / "lific"


def _database_candidates(ctx) -> list[Path]:
    """Every file an earlier Lific database could be at for this install (HOS-601 I1, 3:2, 3:3).

    The [database] path of lific.toml: an absolute one as it is, a relative one
    against every directory Lific runs from here: the config folder (the
    WorkingDirectory of scripts/templates/systemd/lific.service), the home
    folder (the cwd `_cli` uses) and this process's cwd. And database_path(ctx),
    the data repository's own, once that repository exists. A lookup that fails
    raises: not knowing is never read as a fresh install (3:2).
    """
    home = _home(ctx)
    found: list[Path] = []
    # Read here, never through read_config: an unreadable or unparseable
    # lific.toml is not "no configured database path" (HOS-601 #7).
    conf_file = config_path(home)
    unknown = (", so whether it names a database from an earlier Lific is unknown and nothing was installed; "
               "repair that and run this again")
    try:
        conf_text = conf_file.read_text(encoding="utf-8")
    except FileNotFoundError:
        conf_text = None  # no lific.toml: no configured path
    except (OSError, UnicodeDecodeError) as exc:
        raise LificError(f"{conf_file} could not be read ({type(exc).__name__}: {exc}){unknown}") from exc
    configured = None
    if conf_text is not None:
        try:
            database = _table(tomllib.loads(conf_text), "database")
        except tomllib.TOMLDecodeError as exc:
            raise LificError(f"{conf_file} is not valid TOML ({exc}){unknown}") from exc
        configured = database.get("path") if database is not None else None
        if database is None or not (configured is None or isinstance(configured, str)):
            raise LificError(f"{conf_file} holds a [database] entry that is not a table with a text path{unknown}")
    if configured:
        raw = home / configured[2:] if configured.startswith("~/") else Path(configured)
        if raw.is_absolute():
            found.append(raw)
        else:
            found += [config_path(home).parent / raw, home / raw, Path.cwd() / raw]
    # Lific's own default locations, always and whatever lific.toml says. `lific
    # init --help`: "By default the instance lives in your OS's standard
    # locations (config in ~/.config/lific/, data in ~/.local/share/lific/ on
    # Linux; macOS and Windows equivalents) ... Use `--here` for a
    # directory-local instance (./lific.toml + ./lific.db, the pre-2.1
    # behavior)". MEASURED 2026-12-13 on 3.0.4 (HELM, read-only: init --help).
    # The file name inside the data directory is not stated there, so every
    # *.db in it counts. The macOS directory is UNTESTED. A --here instance is
    # lific.db in each directory Lific runs from (HOS-601, round 6 addendum).
    for data_dir in default_data_dirs(home):
        try:
            if data_dir.is_dir():
                # Regular files only; an entry that cannot be stat'ed raises below (HOS-601 7:1).
                found += sorted(p for p in data_dir.iterdir()
                                if p.name.endswith(".db") and stat.S_ISREG(p.stat().st_mode))
        except OSError as exc:
            raise LificError(f"{data_dir} could not be read ({exc}), so whether a database from an earlier Lific "
                             "is there is unknown and nothing was installed; repair that and run this again") from exc
    found += [config_path(home).parent / "lific.db", home / "lific.db", Path.cwd() / "lific.db"]
    data = getattr(ctx, "data", None)
    if data is not None and Path(data).is_dir() and getattr(ctx, "python", None) and getattr(ctx, "engine", None):
        try:
            found.append(database_path(ctx))
        except (LificError, OSError, subprocess.SubprocessError) as exc:
            raise LificError(f"the data repository could not say where the Lific database goes ({exc}), so "
                             "whether a database from an earlier Lific is there is unknown and nothing was "
                             "installed; repair that and run this again") from exc
    unique: list[Path] = []
    for db in found:
        if db not in unique:
            unique.append(db)
    return unique


def _quoted(paths) -> list[str]:
    """Paths shell-quoted for prose too, so an odd file name never prints as a command line."""
    return [shlex.quote(str(p)) for p in paths]


def _paragraph(target: Path, version: tuple[int, ...] | None, cause: str | None,
               databases: list[Path] | None = None, candidates: list[Path] | None = None) -> str:
    """The one paragraph a refusal or the kept-older warning prints (HOS-601, option 1 of 2026-12-14).

    Prose only: which Lific or earlier database was found, why the installer
    does not upgrade it, the order of the upgrade by hand, and where the
    workspace's tested procedure is. No shell procedure is printed; that is
    LIFIC.md section 10 under the registry name `spec-docs`.
    """
    name = asset_name()
    q = shlex.quote(str(target))
    if version is not None:
        found = (f"Lific {_dotted(version)} is installed at {q} and is kept; the steps after this one run against "
                 f"{_dotted(version)}, as before.")
    elif cause is None:
        looked = f" (looked at: {', '.join(_quoted(candidates))})" if candidates else ""
        found = (f"No Lific binary is at {q}, but a database from an earlier Lific is at "
                 f"{', '.join(_quoted(databases or []))}{looked}; nothing was installed.")
    else:
        dbs = (f" A database from an earlier Lific is at {', '.join(_quoted(databases))}." if databases
               else f" No earlier database was found (looked at: {', '.join(_quoted(candidates or []))}).")
        found = (f"An existing Lific whose version could not be read is at {q} ({cause}); nothing was installed."
                 f"{dbs} If it is not an older Lific, repair what its version read reports and run this installer "
                 "again.")
    return (f"{found} This installer pins Lific {VERSION} and never upgrades an existing Lific or opens an earlier "
            f"database itself, because the first start of {VERSION} migrates the database (the {VERSION} release "
            "notes). To upgrade by hand: with the service and every `lific mcp` stopped, take a dated backup of the "
            "database outside both repositories; replace the binary with the pinned release, "
            f"{RELEASE}{name}, checked against its published sha256 {SHA256[name]}; run "
            "`lific instance set --stale-active-reset-days 0` before its first start; then run this installer "
            "again. The workspace's tested procedure is section 10 of LIFIC.md under the registry name `spec-docs`.")


@dataclass(frozen=True)
class BinaryState:
    """What the lific-binary step does, decided from ONE read of the installed version."""
    target: Path
    version: tuple[int, ...] | None
    refusal: LificError | None  # raised by run_binary; nothing is installed
    note: str | None            # printed by run_binary; nothing is installed


def assess_binary(ctx) -> BinaryState:
    """The lific-binary decision, with no side effect on disk (HOS-601 N6).

    Every branch is decided from one `--version` read and never from a second
    look at the file (HOS-601 review round 1, P1). A version that cannot be
    read because the binary did not run (timeout, ENOEXEC, ETXTBSY, any
    OSError) is a plain LificError a rerun can clear; one that ran and named no
    version is LificUpgradeNeeded (HOS-601 P2).
    """
    asset_name()  # an unsupported platform refuses before anything else
    target = _lific(ctx)
    if not (target.exists() or target.is_symlink()):
        candidates = _database_candidates(ctx)  # raises when it cannot tell (HOS-601 3:2, #7)
        databases = [db for db in candidates if db.exists() or db.is_symlink()]
        if not databases:
            return BinaryState(target, None, None, None)  # a fresh install
        return BinaryState(target, None, LificUpgradeNeeded(
            _paragraph(target, None, None, databases, candidates)), None)
    if not (target.is_file() and os.access(target, os.X_OK)):
        cause = "it is not an executable file"
    else:
        identity = _identity(target)
        try:
            proc = _version_answer(target)
        except subprocess.TimeoutExpired:
            return BinaryState(target, None, LificError(
                f"{target} --version did not answer within {VERSION_TIMEOUT} s, so the installed Lific is "
                "unknown and nothing was installed"), None)
        except OSError as exc:
            return BinaryState(target, None, LificError(
                f"{target} could not be run to read its version ({type(exc).__name__}: {exc.strerror or exc}), "
                "so nothing was installed"), None)
        version = _parse_version(proc)
        if version is not None:
            _remember(target, identity, version)
            if version < _pinned():
                return BinaryState(target, version, None, _paragraph(target, version, None))
            if version > _pinned():
                return BinaryState(target, version, None,
                                   f"Lific {_dotted(version)} at {target} is newer than the {VERSION} this "
                                   "installer pins and is kept, never downgraded under its database")
            return BinaryState(target, version, None, None)
        cause = _why_unread(proc)
    # The paragraph names the earlier database, if any, so the backup covers it (HOS-601 5:3).
    candidates = _database_candidates(ctx)
    found = [db for db in candidates if db.exists() or db.is_symlink()]
    return BinaryState(target, None, LificUpgradeNeeded(_paragraph(target, None, cause, found, candidates)), None)


def upgrade_refusal(ctx) -> LificError | None:
    """Why the real lific-binary step would stop, or None; changes nothing (HOS-601 N6)."""
    return assess_binary(ctx).refusal


def run_binary(ctx) -> None:
    state = assess_binary(ctx)
    if state.refusal is not None:
        raise state.refusal
    if state.version is not None:
        # An installed Lific is never replaced here (HOS-601 I3, P1): an older
        # one is kept with the paragraph as a warning, a newer or equal one as it is.
        if state.version < _pinned():
            _kept_older[str(state.target)] = state.version
            print("  WARNING: " + (state.note or ""))
        elif state.note:
            print("  " + state.note)
        return
    name, target = asset_name(), state.target
    sys.path.insert(0, str(ENGINE_ROOT))
    from scripts.utils.user_agent import user_agent  # stdlib only; the one workspace constant

    url = RELEASE + name
    req = urllib.request.Request(url, headers={"User-Agent": user_agent()})  # noqa: S310 - fixed https URL
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        dl = Path(tmp) / name
        with urllib.request.urlopen(req, timeout=300) as resp, dl.open("wb") as out:  # noqa: S310 - fixed https URL
            shutil.copyfileobj(resp, out)
        digest = hashlib.sha256(dl.read_bytes()).hexdigest()
        if digest != SHA256[name]:
            raise LificError(f"{name} does not match the checksum Lific {VERSION} published; nothing was installed")
        os.chmod(dl, 0o700)
        # A database restored or created during the download refuses as at the
        # start (HOS-601 4:3); one created after this check and before
        # `lific init` is not covered.
        if target.exists() or target.is_symlink():
            # A binary appeared too: the rerun assesses both from scratch (HOS-601 5:1).
            dl.unlink()
            raise LificError(f"a Lific appeared at {target} during the install; nothing was replaced; "
                             "run this again")
        late = [db for db in _database_candidates(ctx) if db.exists() or db.is_symlink()]
        if late:
            dl.unlink()
            raise LificUpgradeNeeded(_paragraph(target, None, None, late, _database_candidates(ctx)))
        # Never over a Lific that appeared during the download (HOS-601 3:6):
        # a hard link fails when the target exists; no fallback to os.replace.
        try:
            os.link(dl, target)
        except FileExistsError as exc:
            raise LificError(f"a Lific appeared at {target} during the install; nothing was replaced; "
                             "run this again") from exc
        except OSError as exc:
            raise LificError(f"{target} could not be installed without the risk of replacing a Lific that "
                             f"appeared there ({type(exc).__name__}: {exc.strerror or exc}); nothing was "
                             "replaced; run this again") from exc
        dl.unlink()


# ============================================================
# Step lific-init
# ============================================================

def database_path(ctx) -> Path:
    """Where the registry of the executive's data repository puts the database.

    The registry row `lific` (runtime services) places the tracker's files
    directly in its service folder, not under a kind; that folder is the parent
    of `runtime:lific/state`, asked of the data repository's own registry
    through the engine's resolver, never spelled here.
    """
    proc = subprocess.run([str(ctx.python), str(ctx.engine / "scripts" / "data-path.py"),
                           "--data-root", str(ctx.data), "path", "runtime:lific/state"],
                          capture_output=True, text=True, errors="replace", env=ctx.env(),
                          cwd=str(ctx.engine), timeout=60)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise LificError(f"the data repository cannot place the Lific database: {_why(proc)}")
    return Path(proc.stdout.strip().splitlines()[-1]).parent / "lific.db"


def read_config(home: Path) -> dict | None:
    try:
        return tomllib.loads(config_path(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _table(conf: dict | None, name: str) -> dict | None:
    """The `[name]` table of a lific.toml, {} when absent; None when the key holds something else."""
    value = (conf or {}).get(name, {})
    return value if isinstance(value, dict) else None


_TABLES = ("server", "auth", "database")


def _config_ok(conf: dict | None, db: Path) -> bool:
    if not conf:
        return False
    server, auth, database = (_table(conf, t) for t in _TABLES)
    if server is None or auth is None or database is None:
        return False  # a scalar where a table belongs: an invalid config, repaired by run_init
    return (server.get("host") == "127.0.0.1" and auth.get("allow_signup") is False
            and auth.get("required") is True and database.get("path") == str(db))


def _admin_exists(ctx) -> bool:
    users = _cli_json(ctx, "user", "list")
    return isinstance(users, list) and any(
        isinstance(u, dict) and u.get("username") == ADMIN and u.get("is_admin") for u in users)


def _has_stale_reset(ctx) -> bool:
    """The installed Lific has the stale-active reset, 3.0.0 or newer (HOS-601 I2).

    A kept older one (HOS-601 I3) has no such setting, and lific-init runs
    against it as before.
    """
    target = _lific(ctx)
    found = _remembered(target)
    if found is None:
        # Not read in this run, or the file changed since (HOS-601 4:2): read it
        # now; an answer that names no version is an error, never "no reset" (3:4).
        identity = _identity(target)
        try:
            proc = _version_answer(target)
        except (OSError, subprocess.SubprocessError) as exc:
            raise LificError(f"{target} --version did not run ({exc}); run this again") from exc
        found = _parse_version(proc)
        if found is None:
            raise LificError(f"{target}: {_why_unread(proc)}, so whether its reset of untouched active issues "
                             "must be turned off is unknown; run this again")
        _remember(target, identity, found)
    return found >= STALE_RESET_SINCE


def _instance_info(ctx) -> dict | None:
    """The top-level object of `instance info --json` (STALE_RESET_READ), or None, the reason said."""
    proc = _cli(ctx, *STALE_RESET_READ, "--json")
    if proc.returncode != 0:
        # Said, never swallowed (HOS-601 #12): stderr's last line, never stdout.
        raise LificError(f"`lific instance info` failed: {_why(proc)}")
    try:
        answer = json.loads(proc.stdout)
    except ValueError as exc:
        print(f"  note: `lific instance info --json` printed no JSON ({type(exc).__name__}: {exc})")
        return None
    if not isinstance(answer, dict):
        print(f"  note: `lific instance info --json` printed {type(answer).__name__}, not an object")
        return None
    return answer


def stale_reset_off(info: dict | None) -> bool:
    """`stale_active_reset_days` reads 0 (HOS-601 I2), top level of `instance info --json`, see STALE_RESET_READ."""
    days = (info or {}).get(STALE_RESET_KEY)
    return isinstance(days, int) and not isinstance(days, bool) and days == 0


def signup_off(info: dict | None) -> bool:
    """`allow_signup` reads false (HOS-606), top level of `instance info --json`, see SIGNUP_KEY."""
    return (info or {}).get(SIGNUP_KEY) is False


def _instance_ok(ctx) -> bool:
    """On 3.0.0 or newer, the database's own settings: no stale reset, no sign-up (HOS-601 I2, HOS-606).

    A kept pre-3.0 Lific (HOS-601 I3) is not asked: neither key was measured there.
    """
    if not _has_stale_reset(ctx):
        return True
    info = _instance_info(ctx)
    return stale_reset_off(info) and signup_off(info)


def check_init(ctx) -> bool:
    try:
        db = database_path(ctx)
        return (_config_ok(read_config(_home(ctx)), db) and db.is_file() and check_binary(ctx)
                and _admin_exists(ctx) and _instance_ok(ctx))
    except (LificError, OSError, subprocess.SubprocessError) as exc:
        # The step reruns; the reason it is not known to be done is said, never swallowed (HOS-601 #12).
        print(f"  note: Lific's settings could not be checked ({type(exc).__name__}: {exc})")
        return False


def _set_key(text: str, section: str, key: str, literal: str) -> str:
    """`key = literal` inside `[section]`, replaced in place or added at the section's end."""
    lines = text.splitlines()
    start = next((i for i, ln in enumerate(lines) if ln.strip() == f"[{section}]"), None)
    if start is None:
        return text.rstrip("\n") + f"\n\n[{section}]\n{key} = {literal}\n"
    end = next((i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")), len(lines))
    for i in range(start + 1, end):
        if re.match(rf"\s*{re.escape(key)}\s*=", lines[i]):
            lines[i] = f"{key} = {literal}"
            break
    else:
        while end > start + 1 and not lines[end - 1].strip():
            end -= 1
        lines.insert(end, f"{key} = {literal}")
    return "\n".join(lines) + "\n"


def run_init(ctx) -> None:
    home, db = _home(ctx), database_path(ctx)
    conf = read_config(home)
    configured = (_table(conf, "database") or {}).get("path")
    if configured and configured != str(db) and Path(configured).exists():
        raise LificError(f"{config_path(home)} already points at another Lific database ({configured}); "
                         f"move that database to {db} or remove the file, then run this again")
    config_path(home).parent.mkdir(parents=True, exist_ok=True)
    db.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(db.parent, 0o700)
    args = ["init", "--no-service", "--auth-mode", "passwords", "--name", ADMIN, "--db", str(db), "--json"]
    password = None
    # HOS-574. The database decides, not the user listing: `_admin_exists` is
    # False on any failed `lific user list`, and a password written then
    # replaced the stored one. An existing database whose admin cannot be seen
    # is refused here, before the password file is touched and before Lific is
    # asked to initialise: what `lific init` does with an empty password line
    # on a database with no user was never measured.
    existed = db.is_file()
    if existed and not _admin_exists(ctx):
        raise LificError(f"the Lific database {db} is already there and `lific user list` shows no admin "
                         f"user named {ADMIN!r}; no new password was written and `lific init` was not run. "
                         "Run `lific user list` to see why. If it fails, repair what it reports and run "
                         "this again. If it works and lists no user, the database was never initialised: "
                         "move that file aside and run this again")
    if not existed:
        # Kept BEFORE Lific sees it, so a failure after init cannot lose it.
        password = secrets.token_urlsafe(24)
        sys.path.insert(0, str(ENGINE_ROOT))
        from scripts.utils.env_file import upsert_env_value

        upsert_env_value(ctx.engine / ".env", "LIFIC_ADMIN_PASSWORD", password)
    # `lific init` reads the admin password from stdin: # ASSUMED, not measured on 3.0.4.
    proc = _cli(ctx, *args, stdin=(password + "\n") if password else "")
    if proc.returncode != 0:
        raise LificError(f"`lific init` failed: {_why(proc)}")
    # Lific's defaults for passwords mode bind every interface and allow sign-up
    # (MEASURED 2026-11-01 on v2.11.1 in scratch): loopback only, no sign-up.
    # The loopback bind re-read by HELM's review on the installed 3.0.4, 2026-12-13, read-only (HOS-601 N11).
    text = config_path(home).read_text(encoding="utf-8")
    # A top-level `server = "..."` (or auth, database) would clash with the
    # [server] table written below, so a key holding no table goes first.
    after = read_config(home)
    wrong = [t for t in _TABLES if after is not None and _table(after, t) is None]
    if wrong:
        lines = text.splitlines()
        first = next((i for i, ln in enumerate(lines) if ln.lstrip().startswith("[")), len(lines))
        text = "\n".join(ln for i, ln in enumerate(lines)
                         if not (i < first and re.match(rf"\s*({'|'.join(wrong)})\s*=", ln))) + "\n"
    for section, key, literal in (("server", "host", '"127.0.0.1"'), ("auth", "allow_signup", "false"),
                                  ("auth", "required", "true"), ("database", "path", json.dumps(str(db)))):
        text = _set_key(text, section, key, literal)
    _write_private(config_path(home), text)
    if _has_stale_reset(ctx):
        proc = _cli(ctx, "instance", "set", "--stale-active-reset-days", "0")
        if proc.returncode != 0:
            raise LificError(f"Lific's reset of untouched active issues to todo could not be turned off: {_why(proc)}")
        # The database setting, not lific.toml, decides sign-up (HOS-606, SIGNUP_SET).
        proc = _cli(ctx, *SIGNUP_SET)
        if proc.returncode != 0:
            raise LificError(f"Lific's self-service sign-up could not be closed: {_why(proc)}")


# ============================================================
# Step lific-service
# ============================================================

def _base_url(home: Path) -> str | None:
    server = _table(read_config(home), "server") or {}
    host = server.get("host") or "127.0.0.1"
    if host in (str(ipaddress.IPv4Address(0)), str(ipaddress.IPv6Address(0))):
        host = "127.0.0.1"  # a wildcard bind is reached on loopback
    port = server.get("port")
    return f"http://{host}:{port}" if isinstance(port, int) else None


def health_url(home: Path) -> str | None:
    base = _base_url(home)
    return f"{base}/api/health" if base else None


def _get(url: str, headers: dict[str, str] | None = None) -> tuple[int, bytes] | None:
    """(status, first 4 KB) of a GET to our own loopback server, or None when it does not answer."""
    sys.path.insert(0, str(ENGINE_ROOT))
    from scripts.utils.user_agent import user_agent

    req = urllib.request.Request(url, headers={"User-Agent": user_agent(), **(headers or {})})  # noqa: S310 - http to loopback, from our own config
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310 - http to loopback, from our own config
            return resp.status, resp.read(4096)
    except (OSError, ValueError):
        return None


def server_answers(home: Path) -> bool:
    """A real request: Lific's health endpoint answers `ok` (MEASURED 2026-11-01, v2.11.1;
    re-read by HELM's review on the installed 3.0.4, 2026-12-13, read-only)."""
    url = health_url(home)
    got = _get(url) if url else None
    return got is not None and got[0] == 200 and got[1].strip() == b"ok"


def unit_adopted(home: Path) -> bool:
    """A lific.service the service layer did not write: someone else's, left untouched."""
    path = unit_path(home)
    return path.exists() and not written_by_service_layer(path)


def _service_running(ctx) -> bool:
    if platform.system() == "Darwin":  # UNTESTED on a Mac; running, never only known to launchd (HOS-341)
        from scripts.utils.schedule import launchd_status

        return launchd_status(LAUNCHD_LABEL, _env(ctx))["running"]
    sc = _systemctl(ctx)
    enabled = subprocess.run([sc, "--user", "is-enabled", UNIT], capture_output=True, text=True, env=_env(ctx))
    active = subprocess.run([sc, "--user", "is-active", UNIT], capture_output=True, text=True, env=_env(ctx))
    return enabled.stdout.strip() == "enabled" and active.stdout.strip() == "active"


def _server_pid(ctx) -> int | None:
    """The running server's process id, from the service manager."""
    return service_pid(_systemctl(ctx), UNIT, LAUNCHD_LABEL, _env(ctx))


def config_newer_than_server(ctx) -> bool:
    """True when lific.toml changed after the running server started, so it runs on old settings."""
    return changed_since_start(config_path(_home(ctx)), _server_pid(ctx))


def check_service(ctx) -> bool:
    try:
        return (_service_running(ctx) and server_answers(_home(ctx))
                and not config_newer_than_server(ctx))
    except (OSError, subprocess.SubprocessError):
        return False


def _require_runner_complete(ctx) -> None:
    """An injected systemctl must bring every tool the service layer calls, or the machine's own answers."""
    problem = runner_problem(getattr(ctx, "systemctl", None))
    if problem:
        raise LificError(problem)


def _restart(ctx) -> None:
    """Restart the service layer's own lific family, so a repaired lific.toml reaches the server."""
    if platform.system() == "Darwin":  # UNTESTED on a Mac
        cmd = ["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{LAUNCHD_LABEL}"]
    else:
        cmd = [_systemctl(ctx), "--user", "restart", UNIT]
    proc = subprocess.run(cmd, capture_output=True, text=True, errors="replace", env=_env(ctx))
    if proc.returncode != 0:
        raise LificError(f"lific could not be restarted to apply its settings: {_why(proc)}")


def run_service(ctx) -> None:
    home = _home(ctx)
    _require_runner_complete(ctx)
    if platform.system() != "Darwin" and unit_adopted(home):
        print(f"  adopted: {unit_path(home)} was not written by HEADING OS and is left as it is")
        if not check_service(ctx):
            raise LificError(f"the existing {UNIT} is not running, does not answer, or runs on settings older "
                             f"than {config_path(home)}; restart it with: systemctl --user restart {UNIT}")
        return
    proc = subprocess.run([str(ctx.python), str(ctx.engine / "scripts" / "heading-services.py"), "install", "lific"],
                          capture_output=True, text=True, errors="replace", env=_env(ctx), cwd=str(ctx.engine))
    if proc.returncode != 0:
        tail = "\n".join(((proc.stdout or "") + (proc.stderr or "")).strip().splitlines()[-8:])
        raise LificError(f"the service layer could not install lific: {tail}")
    if config_newer_than_server(ctx):
        _restart(ctx)
    for _ in range(30):  # the server needs a moment after start
        if server_answers(home):
            return
        time.sleep(1)
    raise LificError(f"lific runs but does not answer at {health_url(home)}")


# ============================================================
# Step lific-project
# ============================================================

def _mcp_sees_project(ctx, token: str) -> bool:
    """`lific mcp` started with the token lists project HOS: the key is valid and its user may see it.

    `lific mcp` refuses to start on an invalid or revoked token (MEASURED
    2026-11-01, v2.11.1; # ASSUMED, not measured on 3.0.4), so a stale token
    file reads as not in place. The project line `- HOS | ...` of
    list_resources was re-read by HELM's review on the installed 3.0.4, 2026-12-13, read-only.
    """
    lines = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "heading-install", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": "list_resources", "arguments": {"resource_type": "project"}}},
    ]
    env = _env(ctx)
    env["LIFIC_TOKEN"] = token
    try:
        proc = subprocess.run([str(_lific(ctx)), "mcp", "--config", str(config_path(_home(ctx)))],
                              input="".join(json.dumps(x) + "\n" for x in lines), capture_output=True,
                              text=True, errors="replace", env=env, cwd=str(_home(ctx)), timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    for line in proc.stdout.splitlines():
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if msg.get("id") == 2:
            texts = [c.get("text", "") for c in (msg.get("result") or {}).get("content", []) if isinstance(c, dict)]
            return any(re.search(rf"^- {PROJECT} \|", t, re.M) for t in texts)
    return False


def _bot_is_member(ctx) -> bool:
    users = _cli_json(ctx, "user", "list")
    members = _cli_json(ctx, "member", "list", "--project", PROJECT)
    bot_ok = isinstance(users, list) and any(
        isinstance(u, dict) and u.get("username") == BOT and u.get("is_bot") for u in users)
    return bot_ok and isinstance(members, list) and any(
        isinstance(m, dict) and m.get("username") == BOT and m.get("role") == "maintainer" for m in members)


def _token(home: Path) -> str | None:
    path = token_path(home)
    try:
        if path.stat().st_mode & 0o077:
            return None
        value = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value or None


def token_is_bots(home: Path, token: str) -> bool:
    """The key authenticates as the bot and nobody else: `/api/auth/me` with it as a Bearer token.

    MEASURED 2026-11-01 on v2.11.1 in scratch: that endpoint answers the key's
    own user (`username`, `is_admin`), re-read by HELM's review on the installed 3.0.4, 2026-12-13, read-only. Listing HOS alone would also pass with an
    admin's key, and MCP would then run as the admin.
    """
    base = _base_url(home)
    got = _get(f"{base}/api/auth/me", {"Authorization": f"Bearer {token}"}) if base else None
    if got is None or got[0] != 200:
        return False
    try:
        me = json.loads(got[1])
    except ValueError:
        return False
    return isinstance(me, dict) and me.get("username") == BOT and me.get("is_admin") is False


def _token_ok(ctx, token: str | None) -> bool:
    return bool(token) and token_is_bots(_home(ctx), token) and _mcp_sees_project(ctx, token)


def _bot_user_set(ctx) -> bool:
    """`LIFIC_BOT_USER` in the engine's .env names the bot, the author the [dossier] journal posts as."""
    sys.path.insert(0, str(ENGINE_ROOT))
    from scripts.utils.paths import read_env_value

    return read_env_value(ctx.engine / ".env", "LIFIC_BOT_USER") == BOT


def check_project(ctx) -> bool:
    try:
        return _bot_is_member(ctx) and _token_ok(ctx, _token(_home(ctx))) and _bot_user_set(ctx)
    except (OSError, subprocess.SubprocessError):
        return False


def run_project(ctx) -> None:
    home = _home(ctx)
    projects = _cli_json(ctx, "project", "list")
    if projects is None:
        raise LificError("Lific cannot list its projects; run this again after the lific-init step")
    if not any(isinstance(p, dict) and p.get("identifier") == PROJECT for p in projects):
        proc = _cli(ctx, "project", "create", "--name", PROJECT_NAME, "--identifier", PROJECT,
                    "--description", "The work Claude and you track together", "--json")
        if proc.returncode != 0:
            raise LificError(f"project {PROJECT} could not be created: {_why(proc)}")
    users = _cli_json(ctx, "user", "list") or []
    if not any(isinstance(u, dict) and u.get("username") == BOT for u in users):
        # The bot signs in with its key only; its password is used once, here, and kept nowhere.
        proc = _cli(ctx, "user", "create", "--username", BOT, "--email", f"{BOT}@example.invalid", "--bot",
                    "--json", stdin=secrets.token_urlsafe(24) + "\n")
        if proc.returncode != 0:
            raise LificError(f"the bot user {BOT} could not be created: {_why(proc)}")
    # The [dossier] journal's author (scripts/utils/dossier.py BOT_ENV); doctor requires it.
    sys.path.insert(0, str(ENGINE_ROOT))
    from scripts.utils.env_file import upsert_env_value

    upsert_env_value(ctx.engine / ".env", "LIFIC_BOT_USER", BOT)
    members = _cli_json(ctx, "member", "list", "--project", PROJECT) or []
    mine = next((m for m in members if isinstance(m, dict) and m.get("username") == BOT), None)
    if mine is None:
        proc = _cli(ctx, "member", "add", "--project", PROJECT, "--user", BOT, "--role", "maintainer", "--json")
    elif mine.get("role") != "maintainer":
        proc = _cli(ctx, "member", "role", "--project", PROJECT, "--user", BOT, "--role", "maintainer", "--json")
    else:
        proc = None
    if proc is not None and proc.returncode != 0:
        raise LificError(f"the bot could not join project {PROJECT}: {_why(proc)}")
    if not server_answers(home):
        raise LificError("Lific's server does not answer, so the bot's key cannot be checked; "
                         "the lific-service step comes first")
    if _token_ok(ctx, _token(home)):
        return
    keys = _cli_json(ctx, "key", "list") or []
    active = any(isinstance(k, dict) and k.get("name") == KEY_NAME and not k.get("revoked") for k in keys)
    if active:
        proc = _cli(ctx, "key", "rotate", "--name", KEY_NAME, "--json")
    else:
        proc = _cli(ctx, "key", "create", "--name", KEY_NAME, "--user", BOT, "--json")
    if proc.returncode != 0:
        raise LificError(f"the bot's API key could not be issued: {_why(proc)}")
    try:
        # `key create/rotate --json` names it `key`: # ASSUMED, not measured on 3.0.4.
        key = json.loads(proc.stdout).get("key")
    except (ValueError, AttributeError):
        key = None
    if not isinstance(key, str) or not key:
        raise LificError("Lific issued no key in its answer")
    _write_private(token_path(home), key + "\n")
    assign = _cli(ctx, "key", "assign", "--name", KEY_NAME, "--user", BOT, "--json")
    if assign.returncode != 0:
        raise LificError(f"the key could not be bound to the bot: {_why(assign)}")
    if not token_is_bots(home, key):
        raise LificError(f"the issued key does not authenticate as the bot {BOT}")


# ============================================================
# Step lific-mcp
# ============================================================

def launcher_text(home: Path, lific_bin: Path) -> str:
    text = LAUNCHER_TEMPLATE.read_text(encoding="utf-8")
    for token, value in (("LIFIC_BIN", lific_bin), ("LIFIC_CONFIG", config_path(home)),
                         ("TOKEN_FILE", token_path(home))):
        text = text.replace("{{" + token + "}}", shlex.quote(str(value)))
    if "{{" in text:
        raise LificError(f"{LAUNCHER_TEMPLATE.name}: a placeholder survived the render")
    return text


def _registered_entry(home: Path) -> dict | None:
    try:
        data = json.loads(claude_config_path(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    entry = (data.get("mcpServers") or {}).get("lific") if isinstance(data, dict) else None
    return entry if isinstance(entry, dict) else None


def registered_ours(home: Path, launcher: Path) -> bool:
    """The user-scope `lific` entry is exactly what `run_mcp` writes: the launcher, with no arguments."""
    entry = _registered_entry(home)
    return entry is not None and entry.get("command") == str(launcher) and entry.get("args", []) == []


def registered_command(home: Path) -> str | None:
    """The command of the user-scope `lific` MCP server in the Claude Code user config, or None."""
    entry = _registered_entry(home)
    return entry.get("command") if entry else None


def check_mcp(ctx) -> bool:
    home = _home(ctx)
    launcher = launcher_path(home)
    try:
        current = launcher.read_text(encoding="utf-8")
        return (os.access(launcher, os.X_OK) and current == launcher_text(home, _lific(ctx))
                and registered_ours(home, launcher))
    except (OSError, LificError):
        return False


def run_mcp(ctx) -> None:
    home = _home(ctx)
    launcher = launcher_path(home)
    _write_private(launcher, launcher_text(home, _lific(ctx)), mode=0o700)
    if registered_ours(home, launcher):
        return
    claude = shutil.which("claude", path=_env(ctx)["PATH"])
    if not claude:
        raise LificError("Claude Code (`claude`) is not on PATH, so Lific cannot be registered with it")
    if registered_command(home) is not None:
        # Someone else's `lific` entry at user scope; replaced by ours, never by `lific connect`.
        subprocess.run([claude, "mcp", "remove", "--scope", "user", "lific"], capture_output=True,
                       env=claude_child_env(_env(ctx)), cwd=str(home))
    proc = subprocess.run([claude, "mcp", "add", "--scope", "user", "--transport", "stdio", "lific", "--",
                           str(launcher)], capture_output=True, text=True, errors="replace",
                          env=claude_child_env(_env(ctx)), cwd=str(home))
    if proc.returncode != 0:
        raise LificError(f"`claude mcp add` failed: {_why(proc)}")
