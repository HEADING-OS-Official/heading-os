#!/usr/bin/env python3
"""models.py - show, check, get and set every model the workspace uses (HOS-609).

One view over the two model files of the data repository: the 13 local slots
(registry name `local-models`, scripts/utils/local_models.py) and the remote
roles (registry name `remote-models`, scripts/utils/remote_models.py). No model
name is written in code; this command reads and edits the files.

Usage:
  .venv/bin/python scripts/models.py show [--file PATH]
  .venv/bin/python scripts/models.py check [--quiet | --json]
  .venv/bin/python scripts/models.py get <role>
  .venv/bin/python scripts/models.py get local:<N>
  .venv/bin/python scripts/models.py set <role>=<id> [<role>.floor=<id> ...] [--file PATH]

`--file` reads and writes that remote roles file instead of the registry's,
for a scratch copy.

Exit codes:
  0  success
  1  get: the role names no model and its on_missing is skip
  2  argument error: an unknown role, a malformed pair, a value that is not an id
  3  get or set: the trust check refuses the id for a private role, or the role
     names no model and its on_missing is error, or the file cannot be read
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.utils.colors import BOLD, CYAN, GRAY, GREEN, RED, RESET, YELLOW  # noqa: E402
from scripts.utils import local_models, remote_models  # noqa: E402


def show() -> int:
    """Print every local slot, then every remote role with its source, resolved
    id, trust, private and on_missing; an empty or refused role is marked."""
    local_models.show()
    print()
    print(f"{BOLD}Remote roles{RESET} {GRAY}({remote_models.config_path()}){RESET}")
    rows = remote_models.show()
    if not rows:
        print(f"  {RED}no roles read (the file is missing or unreadable){RESET}")
    for r in rows:
        source = {"id": f"id {r['id']}", "rule": f"rule {r['rule']}",
                  "floor": f"floor {r['floor']} (rule {r['rule']} unresolved)"}.get(r["source"], "")
        if r["error"] and r["model"] is None:
            print(f"  {CYAN}{r['role']:<28}{RESET} {RED}UNAVAILABLE: {r['error']}{RESET}")
            continue
        if r["empty"]:
            print(f"  {CYAN}{r['role']:<28}{RESET} {YELLOW}(empty){RESET} "
                  f"on_missing {r['on_missing']}")
            continue
        trust = {True: f"{GREEN}trusted{RESET}", False: f"{RED}untrusted{RESET}",
                 None: f"{GRAY}not checked{RESET}"}[r["trusted"]]
        refused = f" {RED}REFUSED: {r['error']}{RESET}" if r["error"] else ""
        print(f"  {CYAN}{r['role']:<28}{RESET} {r['model']:<26} {GRAY}{source}{RESET}; {trust}; "
              f"private {str(r['private']).lower()}; on_missing {r['on_missing']}{refused}")
    return 0


STATUS_COLOR = {"ok": GREEN, "stale": YELLOW, "broken": RED, "unknown": GRAY}


def check(quiet: bool, as_json: bool) -> int:
    """Read-only freshness check. Always exits 0; findings carry the status."""
    from scripts.utils import council_freshness as freshness

    findings = remote_models.check()
    if as_json:
        print(json.dumps(findings, ensure_ascii=False, indent=2))
        return 0
    line = freshness.nudge_line(findings)
    if quiet:
        if line:
            print(line)
        return 0
    print(f"{BOLD}Model freshness{RESET}")
    for f in findings:
        color = STATUS_COLOR.get(f["status"], GRAY)
        print(f"  {CYAN}{f['provider']:<28}{RESET} {color}{f['status']:<8}{RESET} {f['detail']}")
    print()
    print(line or f"{GREEN}All checked models are current.{RESET}")
    return 0


def get(target: str) -> int:
    if target.startswith("local:"):
        n = target.split(":", 1)[1]
        if not (n.isascii() and n.isdigit() and 1 <= int(n) <= local_models.SLOTS):
            print(f"{RED}Error:{RESET} local slot must be 1 to {local_models.SLOTS}, not {n!r}.",
                  file=sys.stderr)
            return 2
        value = local_models.model(int(n))
        if value is None:
            print(f"{RED}Error:{RESET} local slot {n} names no model.", file=sys.stderr)
            return 3
        print(value)
        return 0
    # A missing or unreadable file is a configuration failure, exit 3 with the
    # reader's own message, never an unknown role (HOS-609 review round 1, 1:7).
    doc, _ = remote_models._document()
    if doc is not None and target not in remote_models.roles():
        print(f"{RED}Error:{RESET} unknown role {target!r} in {remote_models.config_path()}.",
              file=sys.stderr)
        return 2
    try:
        print(remote_models.model(target))
    except remote_models.ModelUnavailable as e:
        print(f"{RED}Error:{RESET} {e.reason}", file=sys.stderr)
        return 1 if e.on_missing == "skip" and not isinstance(e, remote_models.UntrustedModel) else 3
    return 0


def parse_pair(pair: str) -> tuple[str, str, str] | None:
    """(role, field, id) of `role=id` or `role.floor=id`; None when malformed."""
    if "=" not in pair:
        return None
    left, value = (s.strip() for s in pair.split("=", 1))
    field = "id"
    if left.endswith(".floor"):
        left, field = left[: -len(".floor")], "floor"
    if not left or not value:
        return None
    return left, field, value


def set_pairs(pairs: list[str]) -> int:
    """Apply every pair, or none: all are parsed, their roles and ids checked,
    and the file written once (HOS-609 review round 1, 1:5)."""
    parsed = []
    known = remote_models.roles()
    if not known:
        print(f"{RED}Error:{RESET} {remote_models.config_path()} holds no roles (missing or unreadable).",
              file=sys.stderr)
        return 3
    for pair in pairs:
        p = parse_pair(pair)
        if p is None:
            print(f"{RED}Error:{RESET} {pair!r} is not role=id or role.floor=id.", file=sys.stderr)
            return 2
        if p[0] not in known:
            print(f"{RED}Error:{RESET} unknown role {p[0]!r}.", file=sys.stderr)
            return 2
        parsed.append(p)
    try:
        olds = remote_models.set_values(parsed)
    except ValueError as e:
        print(f"{RED}Error:{RESET} {e}", file=sys.stderr)
        return 2
    except remote_models.UntrustedModel as e:
        print(f"{RED}Error:{RESET} {e.reason}; nothing was written.", file=sys.stderr)
        return 3
    except remote_models.UnknownRole as e:
        print(f"{RED}Error:{RESET} unknown role {e.args[0]!r}; nothing was written.", file=sys.stderr)
        return 2
    except RuntimeError as e:
        # Every RuntimeError of set_values comes before os.replace or with the
        # original left as it was (HOS-609 review round 2, 2:7).
        print(f"{RED}Error:{RESET} {e}; nothing was written.", file=sys.stderr)
        return 3
    for (role, field, value), old in zip(parsed, olds, strict=True):
        print(f"{GREEN}Set{RESET} {CYAN}{role}{RESET}.{field}: {old or '(none)'} {GRAY}->{RESET} {value}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="models.py", description=__doc__.split("\n\n")[0])
    file_help = "read and write this remote roles file instead of `remote-models`"
    ap.add_argument("--file", type=Path, default=None, help=file_help)
    # --file is accepted after the subcommand too (HOS-609 review round 1, 1:6);
    # SUPPRESS keeps a subcommand without it from resetting the parent's value.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--file", type=Path, default=argparse.SUPPRESS, help=file_help)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("show", parents=[common], help="every local slot and every remote role")
    c = sub.add_parser("check", parents=[common], help="read-only freshness check against the proxy")
    c.add_argument("--quiet", action="store_true", help="only the one-line nudge, empty when all current")
    c.add_argument("--json", action="store_true", help="structured findings")
    g = sub.add_parser("get", parents=[common], help="the id of one role, or local:N")
    g.add_argument("target")
    s = sub.add_parser("set", parents=[common], help="role=id or role.floor=id")
    s.add_argument("pairs", nargs="+")
    args = ap.parse_args(argv)
    if args.file is not None:
        remote_models.use_file(args.file)
    if args.cmd == "show":
        return show()
    if args.cmd == "check":
        return check(args.quiet, args.json)
    if args.cmd == "get":
        return get(args.target)
    return set_pairs(args.pairs)


if __name__ == "__main__":
    sys.exit(main())
