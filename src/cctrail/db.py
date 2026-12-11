"""SQLite storage: schema, paths, and workspace mapping."""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS files(
  path TEXT PRIMARY KEY,
  offset INTEGER NOT NULL DEFAULT 0,
  size INTEGER,
  last_ts TEXT,
  last_cwd TEXT,
  ingested_at TEXT,
  in_recall INTEGER NOT NULL DEFAULT 0,
  prov_state TEXT,
  last_account TEXT
);
CREATE TABLE IF NOT EXISTS sessions(
  session_id TEXT PRIMARY KEY,
  workspace TEXT,
  cwd TEXT,
  transcript TEXT,
  first_ts TEXT,
  last_ts TEXT,
  title TEXT,
  agent_name TEXT,
  n_titles INTEGER NOT NULL DEFAULT 0,
  n_prompts INTEGER NOT NULL DEFAULT 0,
  n_events INTEGER NOT NULL DEFAULT 0,
  account_uuid TEXT
);
CREATE TABLE IF NOT EXISTS accounts(
  account_uuid TEXT PRIMARY KEY,
  org_uuid TEXT,
  email TEXT,
  label TEXT,
  org_name TEXT,
  source TEXT
);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY,
  session_id TEXT NOT NULL,
  source TEXT NOT NULL,
  ts TEXT,
  role TEXT NOT NULL,
  kind TEXT,
  tool TEXT,
  paths TEXT,
  text TEXT,
  cwd TEXT,
  git_branch TEXT,
  workspace TEXT,
  sidechain INTEGER NOT NULL DEFAULT 0,
  indexed INTEGER NOT NULL DEFAULT 0,
  uuid TEXT UNIQUE,
  phi TEXT,
  call_id TEXT,
  account TEXT
);
CREATE INDEX IF NOT EXISTS ev_session ON events(session_id, id);
CREATE INDEX IF NOT EXISTS ev_source ON events(source, id);
CREATE INDEX IF NOT EXISTS ev_ts ON events(ts);
CREATE INDEX IF NOT EXISTS ev_ws_ts ON events(workspace, ts);
CREATE INDEX IF NOT EXISTS ev_kind ON events(kind, session_id);
CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(
  text, paths, content='events', content_rowid='id', tokenize='porter unicode61'
);
"""


def home() -> Path:
    return Path(os.environ.get("CCTRAIL_HOME", str(Path.home() / ".cctrail")))


def db_path() -> Path:
    return home() / "cctrail.db"


def projects_root() -> Path:
    return Path(os.environ.get("CCTRAIL_PROJECTS", str(Path.home() / ".claude" / "projects")))


# Read-only connections opened by CLI commands; cli.main() closes them on exit.
OPEN_READERS: list = []


def close_readers() -> None:
    while OPEN_READERS:
        OPEN_READERS.pop().close()


def connect(path: Path | None = None, readonly: bool = False) -> sqlite3.Connection:
    p = Path(path or db_path())
    if readonly:
        if not p.exists():
            raise SystemExit(f"no index at {p}; run `cctrail ingest` first")
        conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=15)
        conn.execute("PRAGMA query_only=1")
        OPEN_READERS.append(conn)
    else:
        p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        conn = sqlite3.connect(str(p), timeout=15)
        conn.executescript(SCHEMA)
        os.chmod(p, 0o600)
        conn.row_factory = sqlite3.Row
        migrate(conn)
    conn.row_factory = sqlite3.Row
    return conn


SCHEMA_VERSION = 3

# Columns added after v0, so older indexes can be upgraded with ALTER TABLE.
ADDED_COLUMNS = {
    "files": [("in_recall", "INTEGER NOT NULL DEFAULT 0"), ("prov_state", "TEXT"), ("last_account", "TEXT")],
    "events": [("phi", "TEXT"), ("call_id", "TEXT"), ("account", "TEXT")],
    "sessions": [("account_uuid", "TEXT")],
}


def migrate(conn: sqlite3.Connection) -> None:
    """Upgrade an existing index in place (event ids stay stable)."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version >= SCHEMA_VERSION:
        return
    for table, cols in ADDED_COLUMNS.items():
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for name, decl in cols:
            if name not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
    conn.execute("CREATE INDEX IF NOT EXISTS ev_account ON events(account, ts)")
    if version < 1:
        backfill_recall(conn)
    if version < 3:
        # v2 added PHI flags, v3 call ids, accounts and provenance flags: one pass covers both.
        from .ingest import backfill_v3
        backfill_v3(conn)
    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    conn.commit()


def backfill_recall(conn: sqlite3.Connection) -> int:
    """Apply the /recall suppression rule to events ingested before it existed."""
    from .parse import recall_echo

    hidden = 0
    for (source,) in conn.execute("SELECT path FROM files").fetchall():
        state = False
        rows = conn.execute("SELECT id, role, tool, text, paths, indexed FROM events "
                            "WHERE source=? ORDER BY id", (source,)).fetchall()
        for r in rows:
            state, suppress = recall_echo(state, r)
            if suppress and r["indexed"]:
                conn.execute("INSERT INTO events_fts(events_fts, rowid, text, paths) "
                             "VALUES ('delete', ?, ?, ?)", (r["id"], r["text"], r["paths"]))
                conn.execute("UPDATE events SET indexed=0 WHERE id=?", (r["id"],))
                hidden += 1
        conn.execute("UPDATE files SET in_recall=? WHERE path=?", (int(state), source))
    return hidden


def load_overrides() -> dict:
    """Optional ~/.cctrail/workspaces.json: {"/abs/path/prefix": "name"}."""
    f = home() / "workspaces.json"
    if f.exists():
        return {os.path.expanduser(k).rstrip("/"): v for k, v in json.loads(f.read_text()).items()}
    return {}


def workspace_for(cwd: str | None, overrides: dict, home_dir: str | None = None) -> str | None:
    """Map a working directory to a workspace name (default: first folder under ~)."""
    if not cwd:
        return None
    for prefix in sorted(overrides, key=len, reverse=True):
        if cwd == prefix or cwd.startswith(prefix + "/"):
            return overrides[prefix]
    h = (home_dir or str(Path.home())).rstrip("/")
    if cwd == h:
        return "home"
    if cwd.startswith(h + "/"):
        return cwd[len(h) + 1:].split("/")[0]
    return "other"
