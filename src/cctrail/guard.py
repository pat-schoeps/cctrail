"""Enforce PHI withholding in code, not only in the /recall skill's instructions.

- `--phi` only works when stdin is an interactive terminal. An agent's shell tool
  runs commands without one, so `/recall` can't read flagged text even if it tries.
- `cctrail sql` runs every query through an SQLite authorizer: `events` resolves to
  a temporary view that replaces flagged text and paths with a placeholder, direct
  reads of main.events / events_fts text come back NULL, and snippet()/highlight()
  and ATTACH are refused.

Limits: a determined process could fake a terminal (e.g. `script`) or open the
database file itself. This stops an agent from reaching flagged text through
cctrail by accident or by following a bad instruction; it is not a sandbox.
"""
from __future__ import annotations

import sqlite3
import sys

from . import db as dbm

WITHHELD = "[withheld: possible PHI]"
PROTECTED_TABLES = ("events", "events_fts")
PROTECTED_COLUMNS = ("text", "paths")
DENIED_FUNCTIONS = ("snippet", "highlight")


def require_terminal(flag: str = "--phi") -> None:
    if not sys.stdin.isatty():
        raise SystemExit(f"{flag} only works when you run cctrail yourself in an interactive terminal. "
                         "It is refused for scripts and agents, including /recall.")


def _authorizer(action, arg1, arg2, dbname, source):
    if action == sqlite3.SQLITE_READ:
        if (dbname == "main" and arg1 in PROTECTED_TABLES and arg2 in PROTECTED_COLUMNS
                and source != "events"):  # allowed only through the redacting temp view
            return sqlite3.SQLITE_IGNORE
    elif action == sqlite3.SQLITE_FUNCTION:
        if (arg2 or "").lower() in DENIED_FUNCTIONS:
            return sqlite3.SQLITE_DENY
    elif action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def redacting_connection() -> sqlite3.Connection:
    """Read-only connection where flagged text can't be selected."""
    conn = dbm.connect(readonly=True)
    conn.execute("PRAGMA query_only=0")  # the file is still opened mode=ro; this allows the temp view
    cols = [r[1] for r in conn.execute("PRAGMA main.table_info(events)")]
    select = ", ".join(
        f"CASE WHEN phi IS NULL THEN {c} ELSE '{WITHHELD}' END AS {c}" if c in PROTECTED_COLUMNS else c
        for c in cols)
    conn.execute(f"CREATE TEMP VIEW events AS SELECT {select} FROM main.events")
    conn.execute("PRAGMA query_only=1")
    conn.set_authorizer(_authorizer)
    return conn
