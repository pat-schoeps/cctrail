"""Which Claude account ran each session, and its email.

Transcripts record the account's UUID (in `session-owner` and `bridge-session`
entries), never its email. Emails are resolved, in this order, from:

  1. ~/.cctrail/accounts.json, your own mapping. Keys are account UUIDs or a
     prefix of at least 8 characters (as `cctrail accounts` prints them):
       {"ae521d83": "pat@company.com", "da0025ed": {"email": "me@gmail.com", "label": "personal"}}
  2. Claude Code's own config (~/.claude.json, or $CLAUDE_CONFIG_DIR/.claude.json),
     which knows the accounts that have logged in on this machine.

Only the account fields of ~/.claude.json are read.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from . import db as dbm

OWNER_KEYS = {
    "session-owner": ("accountUuid", "organizationUuid"),
    "bridge-session": ("ownerAccountUuid", "ownerOrganizationUuid"),
}


def owner_of(e: dict):
    """(account_uuid, org_uuid) if this transcript entry names the session's owner, else None."""
    keys = OWNER_KEYS.get(e.get("type"))
    if keys and isinstance(e.get(keys[0]), str) and e[keys[0]]:
        return e[keys[0]], e.get(keys[1])
    return None


def note_owner(conn, account: str, org) -> None:
    conn.execute(
        "INSERT INTO accounts(account_uuid, org_uuid) VALUES (?, ?) ON CONFLICT(account_uuid) "
        "DO UPDATE SET org_uuid=COALESCE(excluded.org_uuid, accounts.org_uuid)", (account, org))


def claude_json_path() -> Path:
    if os.environ.get("CCTRAIL_CLAUDE_JSON"):
        return Path(os.environ["CCTRAIL_CLAUDE_JSON"])
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        return Path(os.environ["CLAUDE_CONFIG_DIR"]) / ".claude.json"
    return Path.home() / ".claude.json"


def from_claude_config() -> dict:
    """{account_uuid: {"email", "org_name"}} for accounts Claude Code knows on this machine."""
    try:
        d = json.loads(claude_json_path().read_text())
    except (OSError, ValueError):
        return {}
    out: dict = {}
    for uuid, v in (d.get("knownAccounts") or {}).items():
        if isinstance(v, dict) and v.get("emailAddress"):
            out[uuid] = {"email": v["emailAddress"], "org_name": None}
    oa = d.get("oauthAccount") or {}
    if oa.get("accountUuid"):
        out[oa["accountUuid"]] = {"email": oa.get("emailAddress"), "org_name": oa.get("organizationName")}
    return out


def from_user_mapping() -> dict:
    """{uuid_or_prefix: {"email", "label"}} from ~/.cctrail/accounts.json (bad files are ignored)."""
    f = dbm.home() / "accounts.json"
    if not f.exists():
        return {}
    try:
        raw = json.loads(f.read_text())
        if not isinstance(raw, dict):
            raise ValueError("top level must be a JSON object")
    except (OSError, ValueError) as e:
        print(f"cctrail: ignoring {f}: {e}", file=sys.stderr)
        return {}
    out = {}
    for k, v in raw.items():
        if len(k) < 8:
            print(f"cctrail: accounts.json key {k!r} is shorter than 8 characters; ignored", file=sys.stderr)
            continue
        out[k.lower()] = v if isinstance(v, dict) else {"email": str(v)}
    return out


def refresh(conn) -> None:
    """Resolve emails for every account seen in the transcripts."""
    claude = from_claude_config()
    mine = from_user_mapping()
    for (uuid,) in conn.execute("SELECT account_uuid FROM accounts").fetchall():
        email = label = org_name = None
        source = None
        if uuid in claude:
            email, org_name, source = claude[uuid]["email"], claude[uuid]["org_name"], "claude.json"
        hit = next((v for k, v in mine.items() if uuid.lower().startswith(k)), None)
        if hit:
            email, label, source = hit.get("email") or email, hit.get("label"), "accounts.json"
        conn.execute("UPDATE accounts SET email=?, label=?, org_name=COALESCE(?, org_name), source=? "
                     "WHERE account_uuid=?", (email, label, org_name, source, uuid))


def account_filter(alias_col: str, value: str):
    """SQL fragment and params matching an account by email, label or UUID prefix."""
    return (f"{alias_col} IN (SELECT account_uuid FROM accounts WHERE email LIKE ? OR label LIKE ? "
            f"OR account_uuid LIKE ?)", [f"%{value}%", f"%{value}%", f"{value}%"])


def display(conn, uuid) -> str:
    if not uuid:
        return "-"
    r = conn.execute("SELECT email, label FROM accounts WHERE account_uuid=?", (uuid,)).fetchone()
    if r and (r["email"] or r["label"]):
        return r["email"] or r["label"]
    return f"{uuid[:8]} (unmapped)"
