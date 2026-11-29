#!/usr/bin/env python3
"""Operator CLI for the Rocket.Chat access allowlist.

This is the *writer* counterpart to ``plugins/rocketchat/allowlist.py`` (the
hot-reloading *reader* enforced by the gateway). It deliberately does NOT import
the plugin package — it runs on the host regardless of plugin import paths — and
instead reimplements the trivial JSON I/O so the on-disk format stays the single
source of truth.

ON-DISK FORMAT (must match allowlist.py exactly):

    allowlist file (JSON):
        {"version": 1, "allow": [
            {"user": "alice", "id": "abc123", "added_by": "owner",
             "reason": "design team", "ts": "2026-06-30T16:00:00Z"}
        ]}

    audit log (JSON lines, append-only):
        {"ts","event":"add"|"remove","user","actor","reason"}
        {"ts","event":"blocked","user","id","rid","kind":"dm"|"channel","preview"}

Matching semantics (identical to the reader): a sender is allowed iff their _id
equals any entry ``id`` OR their username (lowercased, leading @ stripped) equals
any entry ``user`` (lowercased, @ stripped).

DESIGN: hard gate (unauthorized senders blocked before the agent); the agent only
mutates the list on EXPLICIT owner approval, never autonomously. This CLI is how
the owner applies that approval.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import tempfile
import time
from typing import NoReturn

try:
    import fcntl  # POSIX only (Linux, macOS).
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None


# --------------------------------------------------------------------------- #
# Helpers (kept identical in spirit to allowlist.py)
# --------------------------------------------------------------------------- #
def _utc_now() -> str:
    """UTC ISO8601, matching allowlist.py._utc_now exactly."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _norm_name(name: object) -> str:
    """Normalize a username: strip surrounding whitespace, drop a SINGLE leading
    '@', lowercase. MUST stay byte-identical to allowlist.py._norm_name."""
    s = str(name).strip()
    if s.startswith("@"):
        s = s[1:]
    return s.lower()


def _err(msg: str) -> None:
    print(msg, file=sys.stderr)


def _die(msg: str, code: int = 2) -> NoReturn:
    _err(msg)
    sys.exit(code)


_CTRL = {c for c in range(0x20)} | {0x7F}


def _validate_token(value: str, label: str) -> str:
    """Reject whitespace / newlines / control chars in user/id tokens."""
    if value is None:
        _die(f"{label} is required")
    if value == "":
        _die(f"{label} must not be empty")
    for ch in value:
        if ch.isspace() or ord(ch) in _CTRL:
            _die(f"{label} must not contain whitespace, newlines, or control characters: {value!r}")
    return value


def _validate_reason(reason: str) -> str:
    if reason is None or reason.strip() == "":
        _die("--reason must not be empty")
    # Reasons are free text but must not contain control chars (newlines would
    # corrupt the JSONL audit log line; json.dumps escapes them, but we keep
    # reasons single-line for readability).
    for ch in reason:
        if ord(ch) in _CTRL and ch not in ("\t",):
            _die("--reason must not contain newlines or control characters")
    return reason


# --------------------------------------------------------------------------- #
# Path resolution
# --------------------------------------------------------------------------- #
def _hermes_home() -> str:
    h = os.environ.get("HERMES_HOME", "").strip()
    return os.path.expanduser(h) if h else os.path.expanduser("~/.hermes")


def _default_allow_path() -> str:
    # Hermes-idiomatic plugin state location ($HERMES_HOME/rocketchat/), matching
    # how other platform plugins (discord, google_chat) store their state.
    return os.path.join(_hermes_home(), "rocketchat", "allowlist.json")


def _resolve_file(arg_file: "str | None") -> str:
    path = (
        arg_file
        or os.environ.get("ROCKETCHAT_ALLOWLIST_FILE")
        or _default_allow_path()
    )
    return os.path.expanduser(path)


def _resolve_audit(arg_audit: "str | None", allow_path: str) -> str:
    path = arg_audit or os.environ.get("ROCKETCHAT_AUDIT_LOG")
    if path:
        return os.path.expanduser(path)
    # Default: allowlist path with extension replaced by -audit.log (matches the
    # reader's default in allowlist.py).
    return os.path.splitext(allow_path)[0] + "-audit.log"


# --------------------------------------------------------------------------- #
# Allowlist load / save
# --------------------------------------------------------------------------- #
def _load_allow(path: str) -> dict:
    """Load the allowlist doc. Missing file -> default doc. Corrupt -> error."""
    if not os.path.exists(path):
        return {"version": 1, "allow": []}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        _die(f"could not read allowlist {path}: {exc}", code=1)
    if not isinstance(data, dict):
        _die(f"allowlist {path} is not a JSON object", code=1)
    if not isinstance(data.get("allow"), list):
        data["allow"] = []
    if "version" not in data:
        data["version"] = 1
    return data


def _save_allow(path: str, data: dict) -> None:
    """Atomically write the allowlist JSON: temp file in same dir + os.replace.

    The reader stats + parses this file live, so it must never observe a
    half-written file.
    """
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=".rc-allowlist.", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _append_audit(audit_path: str, rec: dict) -> None:
    parent = os.path.dirname(audit_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(audit_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


@contextlib.contextmanager
def _allowlist_lock(path: str):
    """Hold an exclusive flock for the whole load->mutate->save->audit sequence.

    Two simultaneous owner CLIs must not interleave writes or lost-update the
    allow list. The lock lives on a sidecar ``<allowlist>.lock`` so it never
    collides with the atomic-replace of the allowlist file itself. On platforms
    without ``fcntl`` (non-POSIX) this degrades to a no-op — acceptable for the
    single-operator host it is meant for.
    """
    if fcntl is None:
        yield
        return
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    lock_path = path + ".lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _iter_audit(audit_path: str):
    """Yield parsed audit records, skipping malformed lines. Missing -> none."""
    if not os.path.exists(audit_path):
        return
    try:
        fh = open(audit_path, "r", encoding="utf-8")
    except OSError:
        return
    with fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict):
                yield rec


# --------------------------------------------------------------------------- #
# Matching (identical semantics to the reader)
# --------------------------------------------------------------------------- #
def _entry_id_set(entries) -> set:
    return {str(e["id"]) for e in entries if isinstance(e, dict) and e.get("id")}


def _entry_name_set(entries) -> set:
    return {_norm_name(e["user"]) for e in entries if isinstance(e, dict) and e.get("user")}


def _is_in_allowlist(entries, uid, username) -> bool:
    if uid and str(uid) in _entry_id_set(entries):
        return True
    if username and _norm_name(username) in _entry_name_set(entries):
        return True
    return False


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
def cmd_list(args) -> int:
    path = _resolve_file(args.file)
    data = _load_allow(path)
    entries = data.get("allow") or []
    if not entries:
        print(f"(no entries) {path}")
        return 0
    rows = []
    for e in entries:
        if not isinstance(e, dict):
            continue
        rows.append(
            (
                str(e.get("user", "") or ""),
                str(e.get("id", "") or ""),
                str(e.get("added_by", "") or ""),
                str(e.get("reason", "") or ""),
                str(e.get("ts", "") or ""),
            )
        )
    headers = ("USER", "ID", "ADDED_BY", "REASON", "TS")
    widths = [len(h) for h in headers]
    for r in rows:
        for i, cell in enumerate(r):
            widths[i] = max(widths[i], len(cell))
    fmt = "  ".join("{:<" + str(w) + "}" for w in widths)
    print(fmt.format(*headers))
    for r in rows:
        print(fmt.format(*r))
    print(f"\n{len(rows)} entr{'y' if len(rows) == 1 else 'ies'}  ({path})")
    return 0


def cmd_add(args) -> int:
    user = _validate_token(args.user, "USER")
    if not args.id:
        _die(
            "--id <uuid> is required: the Rocket.Chat user _id is the match key "
            "(the username is only a label). Find it via 'rc-allowlist pending' "
            "(it lists the id of anyone who messaged) or GET /api/v1/me.",
            code=2,
        )
    rid = _validate_token(args.id, "--id")
    reason = _validate_reason(args.reason)
    actor = args.actor or "owner"

    path = _resolve_file(args.file)
    audit_path = _resolve_audit(args.audit, path)

    # Serialize the whole load->mutate->audit->save against concurrent CLIs so
    # two owners cannot interleave or lost-update the allow list.
    with _allowlist_lock(path):
        data = _load_allow(path)
        entries = data.get("allow") or []
        data["allow"] = entries

        norm_user = _norm_name(user)
        new_entry = {
            "user": user,
            "added_by": actor,
            "reason": reason,
            "ts": _utc_now(),
        }
        if rid:
            new_entry["id"] = rid

        # Dedup: by id if given, else by lowercased user. Replace the matching
        # entry in place (update), otherwise append.
        replaced = False
        out = []
        for e in entries:
            if not isinstance(e, dict):
                out.append(e)
                continue
            match = False
            if rid and e.get("id") and str(e["id"]) == rid:
                match = True
            elif not rid and e.get("user") and _norm_name(e["user"]) == norm_user:
                match = True
            if match and not replaced:
                out.append(new_entry)
                replaced = True
            elif match and replaced:
                # collapse any further duplicates
                continue
            else:
                out.append(e)
        if not replaced:
            out.append(new_entry)
        data["allow"] = out

        # Log the approval to the audit trail BEFORE committing the mutation, so
        # a crash/kill/full-disk between the two leaves the approval RECORDED but
        # the list unchanged (over-log, the safe direction) rather than mutated
        # but unlogged (an integrity gap in the approval trail).
        _append_audit(
            audit_path,
            {
                "ts": _utc_now(),
                "event": "add",
                "user": user,
                "actor": actor,
                "reason": reason,
            },
        )
        _save_allow(path, data)
    verb = "updated" if replaced else "added"
    idpart = f" (id={rid})" if rid else ""
    print(f"{verb} allow entry: {user}{idpart}  by {actor}  reason: {reason}")
    print(f"  allowlist: {path}")
    print(f"  audit:     {audit_path}")
    return 0


def cmd_remove(args) -> int:
    target = _validate_token(args.user_or_id, "USER_OR_ID")
    reason = _validate_reason(args.reason)
    actor = args.actor or "owner"

    path = _resolve_file(args.file)
    audit_path = _resolve_audit(args.audit, path)

    # Serialize against concurrent CLIs (see cmd_add) so a remove cannot race an
    # add or another remove and lose updates.
    with _allowlist_lock(path):
        data = _load_allow(path)
        entries = data.get("allow") or []

        norm_target = _norm_name(target)
        kept = []
        removed = []
        for e in entries:
            if not isinstance(e, dict):
                kept.append(e)
                continue
            hit = False
            if e.get("id") and str(e["id"]) == target:
                hit = True
            if e.get("user") and _norm_name(e["user"]) == norm_target:
                hit = True
            if hit:
                removed.append(e)
            else:
                kept.append(e)

        if not removed:
            print(f"no match for {target!r} — nothing removed")
            return 0

        data["allow"] = kept
        # Audit the revocation BEFORE committing it (see cmd_add rationale): a
        # crash between the two over-logs the revocation rather than leaving a
        # just-revoked (possibly compromised) user removed-but-unlogged.
        _append_audit(
            audit_path,
            {
                "ts": _utc_now(),
                "event": "remove",
                "user": target,
                "actor": actor,
                "reason": reason,
            },
        )
        _save_allow(path, data)
    print(f"removed {len(removed)} entr{'y' if len(removed) == 1 else 'ies'} matching {target!r}:")
    for e in removed:
        idpart = f" (id={e.get('id')})" if e.get("id") else ""
        print(f"  - {e.get('user', '')}{idpart}  added_by={e.get('added_by', '')}  reason={e.get('reason', '')}")
    print(f"  audit:     {audit_path}")
    return 0


def cmd_pending(args) -> int:
    path = _resolve_file(args.file)
    audit_path = _resolve_audit(args.audit, path)
    data = _load_allow(path)
    entries = data.get("allow") or []

    # Aggregate "blocked" records by id-or-user, skipping anyone already allowed.
    agg = {}  # key -> dict
    for rec in _iter_audit(audit_path):
        if rec.get("event") != "blocked":
            continue
        uid = rec.get("id")
        username = rec.get("user")
        if _is_in_allowlist(entries, uid, username):
            continue
        # Dedup key: prefer id, else normalized username, else "?".
        if uid:
            key = ("id", str(uid))
        elif username:
            key = ("user", _norm_name(username))
        else:
            key = ("user", "?")
        ts = rec.get("ts") or ""
        cur = agg.get(key)
        if cur is None:
            cur = {
                "user": username,
                "id": uid,
                "count": 0,
                "last_ts": ts,
                "last_preview": rec.get("preview") or "",
            }
            agg[key] = cur
        cur["count"] += 1
        # Track most-recent by ts string (ISO8601 sorts lexicographically).
        if ts >= cur["last_ts"]:
            cur["last_ts"] = ts
            cur["last_preview"] = rec.get("preview") or ""
            if username:
                cur["user"] = username
            if uid:
                cur["id"] = uid

    proposals = sorted(agg.values(), key=lambda d: d["last_ts"], reverse=True)
    if args.limit is not None:
        proposals = proposals[: args.limit]

    if not proposals:
        print("(no pending proposals — no blocked senders outside the allowlist)")
        return 0

    rows = []
    for p in proposals:
        rows.append(
            (
                str(p.get("user") or "(unknown)"),
                str(p.get("id") or ""),
                str(p.get("count")),
                str(p.get("last_ts") or ""),
                str(p.get("last_preview") or ""),
            )
        )
    headers = ("USER", "ID", "HITS", "LAST_SEEN", "LAST_PREVIEW")
    # Cap preview width for table readability.
    PREVIEW_MAX = 60
    rows = [(u, i, c, t, (pv[:PREVIEW_MAX] + "…") if len(pv) > PREVIEW_MAX else pv) for (u, i, c, t, pv) in rows]
    widths = [len(h) for h in headers]
    for r in rows:
        for i, cell in enumerate(r):
            widths[i] = max(widths[i], len(cell))
    fmt = "  ".join("{:<" + str(w) + "}" for w in widths)
    print(fmt.format(*headers))
    for r in rows:
        print(fmt.format(*r))
    print(f"\n{len(rows)} pending  (audit: {audit_path})")
    print("Review, then: rc-allowlist.py add <USER> [--id <ID>] --reason <why>")
    return 0


def cmd_show_audit(args) -> int:
    path = _resolve_file(args.file)
    audit_path = _resolve_audit(args.audit, path)
    limit = args.limit if args.limit is not None else 20

    records = list(_iter_audit(audit_path))
    if not records:
        print(f"(no audit records) {audit_path}")
        return 0
    tail = records[-limit:] if limit > 0 else records
    for rec in tail:
        ts = rec.get("ts", "")
        event = rec.get("event", "?")
        if event in ("add", "remove"):
            print(
                f"{ts}  {event.upper():7} user={rec.get('user', '')}"
                f"  actor={rec.get('actor', '')}  reason={rec.get('reason', '')}"
            )
        elif event == "blocked":
            print(
                f"{ts}  BLOCKED user={rec.get('user', '')}"
                f"  id={rec.get('id', '')}  kind={rec.get('kind', '')}"
                f"  rid={rec.get('rid', '')}  preview={rec.get('preview', '')!r}"
            )
        else:
            print(f"{ts}  {event}  {json.dumps(rec, ensure_ascii=False)}")
    print(f"\n(showing last {len(tail)} of {len(records)} records — {audit_path})")
    return 0


# --------------------------------------------------------------------------- #
# argparse wiring
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="rc-allowlist.py",
        description="Manage the Rocket.Chat access allowlist (writer to the "
        "format that plugins/rocketchat/allowlist.py reads live).",
    )
    p.add_argument(
        "--file",
        help="allowlist JSON path (default: $ROCKETCHAT_ALLOWLIST_FILE)",
    )
    p.add_argument(
        "--audit",
        help="audit log path (default: $ROCKETCHAT_AUDIT_LOG, else "
        "<allowlist>-audit.log)",
    )
    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("list", help="print current allow entries")
    sp.set_defaults(func=cmd_list)

    sp = sub.add_parser("add", help="add or update an allow entry")
    sp.add_argument("user", help="Rocket.Chat username")
    sp.add_argument("--id", help="Rocket.Chat user _id (uuid) — REQUIRED; the match key")
    sp.add_argument("--reason", required=True, help="why this user is allowed")
    sp.add_argument("--actor", default="owner", help="who approved (default: owner)")
    sp.set_defaults(func=cmd_add)

    sp = sub.add_parser("remove", help="remove all entries matching a user or id")
    sp.add_argument("user_or_id", help="username or _id to remove")
    sp.add_argument("--reason", required=True, help="why this is being removed")
    sp.add_argument("--actor", default="owner", help="who approved (default: owner)")
    sp.set_defaults(func=cmd_remove)

    sp = sub.add_parser(
        "pending",
        help="blocked senders not yet allowlisted (the proposal queue)",
    )
    sp.add_argument("--limit", type=int, default=None, help="max proposals to show")
    sp.set_defaults(func=cmd_pending)

    sp = sub.add_parser("show-audit", help="tail the audit log")
    sp.add_argument("--limit", type=int, default=None, help="records to show (default 20)")
    sp.set_defaults(func=cmd_show_audit)

    return p


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except SystemExit:
        raise
    except BrokenPipeError:
        # e.g. piped into `head`; exit quietly.
        try:
            sys.stdout.close()
        except Exception:
            pass
        return 0
    except Exception as exc:  # last-resort: clear message, non-zero exit
        _err(f"error: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
