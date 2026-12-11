"""Incrementally copy Claude Code transcripts into the SQLite event log.

Each transcript is append-only, so we remember a byte offset per file and only
read what's new. Events are never deleted when Claude Code deletes a transcript:
the index outlives the source. A file that shrinks is re-read from scratch.
"""
from __future__ import annotations

import fcntl
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from . import accounts as acc
from . import db as dbm
from .parse import parse_entry, recall_echo
from .phi import Detector, combine, load_config
from .provenance import Provenance, dump_state, load_state

INSERT = """INSERT OR IGNORE INTO events
(session_id, source, ts, role, kind, tool, paths, text, cwd, git_branch, workspace, sidechain, indexed, uuid, phi,
 call_id, account)
VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"""

REFRESH_SESSION = """
INSERT INTO sessions(session_id, workspace, cwd, transcript, first_ts, last_ts, title, agent_name,
                     n_titles, n_prompts, n_events, account_uuid)
SELECT :sid,
  COALESCE((SELECT workspace FROM events WHERE session_id=:sid AND sidechain=0 AND workspace IS NOT NULL ORDER BY id LIMIT 1),
           (SELECT workspace FROM events WHERE session_id=:sid AND workspace IS NOT NULL ORDER BY id LIMIT 1)),
  COALESCE((SELECT cwd FROM events WHERE session_id=:sid AND sidechain=0 AND cwd IS NOT NULL ORDER BY id LIMIT 1),
           (SELECT cwd FROM events WHERE session_id=:sid AND cwd IS NOT NULL ORDER BY id LIMIT 1)),
  (SELECT source FROM events WHERE session_id=:sid AND sidechain=0 ORDER BY id LIMIT 1),
  (SELECT min(ts) FROM events WHERE session_id=:sid),
  (SELECT max(ts) FROM events WHERE session_id=:sid),
  (SELECT text FROM events WHERE session_id=:sid AND kind='title' AND phi IS NULL ORDER BY id DESC LIMIT 1),
  (SELECT text FROM events WHERE session_id=:sid AND kind='name' AND phi IS NULL ORDER BY id DESC LIMIT 1),
  (SELECT count(*) FROM events WHERE session_id=:sid AND kind='title'),
  (SELECT count(*) FROM events WHERE session_id=:sid AND role='user'),
  (SELECT count(*) FROM events WHERE session_id=:sid),
  (SELECT account FROM events WHERE session_id=:sid AND account IS NOT NULL ORDER BY id DESC LIMIT 1)
WHERE true
ON CONFLICT(session_id) DO UPDATE SET
  workspace=excluded.workspace, cwd=excluded.cwd, transcript=excluded.transcript,
  first_ts=excluded.first_ts, last_ts=excluded.last_ts, title=excluded.title,
  agent_name=excluded.agent_name, n_titles=excluded.n_titles,
  n_prompts=excluded.n_prompts, n_events=excluded.n_events, account_uuid=excluded.account_uuid
"""

# Subagent transcripts carry no owner entry: they inherit the session's account.
FILL_ACCOUNT = """UPDATE events SET account=(SELECT account_uuid FROM sessions WHERE session_id=:sid)
WHERE session_id=:sid AND account IS NULL"""


def refresh_session(conn, sid: str) -> None:
    conn.execute(REFRESH_SESSION, {"sid": sid})
    conn.execute(FILL_ACCOUNT, {"sid": sid})


def discover(root: Path) -> list:
    return sorted(str(p) for p in Path(root).rglob("*.jsonl"))


def _purge(conn: sqlite3.Connection, path: str, touched: set) -> None:
    touched.update(r[0] for r in conn.execute(
        "SELECT DISTINCT session_id FROM events WHERE source=?", (path,)))
    conn.execute(
        "INSERT INTO events_fts(events_fts, rowid, text, paths) "
        "SELECT 'delete', id, text, paths FROM events WHERE source=? AND indexed=1", (path,))
    conn.execute("DELETE FROM events WHERE source=?", (path,))


def _latest_meta(conn, sid: str, kind: str):
    row = conn.execute(
        "SELECT text FROM events WHERE session_id=? AND kind=? ORDER BY id DESC LIMIT 1", (sid, kind)
    ).fetchone()
    return row[0] if row else None


def ingest_file(conn, path: str, overrides: dict, touched: set, stats: dict,
                detector: Detector | None = None, prov: Provenance | None = None) -> None:
    detector = detector or Detector({})
    prov = prov or Provenance({})
    try:
        size = os.stat(path).st_size
    except FileNotFoundError:
        return
    row = conn.execute("SELECT offset, last_ts, last_cwd, in_recall, prov_state, last_account "
                       "FROM files WHERE path=?", (path,)).fetchone()
    if row:
        offset, last_ts, last_cwd, in_recall = row[0], row[1], row[2], bool(row[3])
        st, account = load_state(row[4]), row[5]
    else:
        offset, last_ts, last_cwd, in_recall, st, account = 0, None, None, False, Provenance.new_state(), None
    if size < offset:
        _purge(conn, path, touched)
        offset, last_ts, last_cwd, in_recall, st, account = 0, None, None, False, Provenance.new_state(), None
        stats["reset"] += 1
    if size == offset:
        return

    sidechain = "/subagents/" in path
    p = Path(path)
    fallback_sid = p.parent.parent.name if sidechain else p.stem
    seen_meta: dict = {}
    added = 0
    had_account = account is not None
    pos = offset
    with open(path, "rb") as f:
        f.seek(offset)
        for raw in f:
            if not raw.endswith(b"\n"):
                break  # partial line still being written; pick it up next run
            pos += len(raw)
            try:
                e = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(e, dict):
                continue
            owner = acc.owner_of(e)
            if owner:
                account = owner[0]
                acc.note_owner(conn, *owner)
            for ev in parse_entry(e, sidechain):
                sid = ev["session_id"] or fallback_sid
                if ev["ts"]:
                    last_ts = ev["ts"]
                else:
                    ev["ts"] = last_ts
                if ev["cwd"]:
                    last_cwd = ev["cwd"]
                else:
                    ev["cwd"] = last_cwd
                if ev["kind"] in ("title", "name"):
                    key = (sid, ev["kind"])
                    if key not in seen_meta:
                        seen_meta[key] = _latest_meta(conn, sid, ev["kind"])
                    if seen_meta[key] == ev["text"]:
                        continue
                    seen_meta[key] = ev["text"]
                in_recall, suppress = recall_echo(in_recall, ev)
                if suppress:
                    ev["indexed"] = False
                cur = conn.execute(INSERT, (
                    sid, path, ev["ts"], ev["role"], ev["kind"], ev["tool"], ev["paths"], ev["text"],
                    ev["cwd"], ev["git_branch"], dbm.workspace_for(ev["cwd"], overrides),
                    int(ev["sidechain"]), int(ev["indexed"]), ev["uuid"],
                    combine(detector.scan(ev["text"], ev["paths"]), prov.step(st, ev)),
                    ev["call_id"], account,
                ))
                if cur.rowcount:
                    added += 1
                    touched.add(sid)
                    if ev["indexed"]:
                        conn.execute("INSERT INTO events_fts(rowid, text, paths) VALUES (?,?,?)",
                                     (cur.lastrowid, ev["text"], ev["paths"]))

    if account and not had_account:
        # the owner entry can come after the first messages: give them the account too
        conn.execute("UPDATE events SET account=? WHERE source=? AND account IS NULL", (account, path))
    conn.execute(
        "INSERT INTO files(path, offset, size, last_ts, last_cwd, ingested_at, in_recall, prov_state, last_account) "
        "VALUES (?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(path) DO UPDATE SET offset=excluded.offset, size=excluded.size, "
        "last_ts=excluded.last_ts, last_cwd=excluded.last_cwd, ingested_at=excluded.ingested_at, "
        "in_recall=excluded.in_recall, prov_state=excluded.prov_state, last_account=excluded.last_account",
        (path, pos, size, last_ts, last_cwd, datetime.now(timezone.utc).isoformat(timespec="seconds"),
         int(in_recall), dump_state(st), account),
    )
    conn.commit()  # one transaction per file: a crash never leaves a half-advanced offset
    if added:
        stats["files"] += 1
        stats["events"] += added


def ingest(conn, root: Path | None = None, overrides: dict | None = None) -> dict:
    root = Path(root or dbm.projects_root())
    overrides = dbm.load_overrides() if overrides is None else overrides
    stats = {"files": 0, "events": 0, "reset": 0}
    touched: set = set()
    config = load_config()
    detector, prov = Detector(config), Provenance(config)
    for path in discover(root):
        ingest_file(conn, path, overrides, touched, stats, detector, prov)
    for sid in touched:
        refresh_session(conn, sid)
    acc.refresh(conn)
    conn.commit()
    stats["sessions"] = len(touched)
    return stats


def _locked(fn, wait: bool = False):
    """Run fn(conn) while holding the ingest lock. Returns its result, or None if busy."""
    h = dbm.home()
    h.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(h / "ingest.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        conn = dbm.connect()
        try:
            return fn(conn)
        finally:
            conn.close()


def locked_ingest(root: Path | None = None):
    """Run ingest unless another run holds the lock. Returns stats or None if busy."""
    return _locked(lambda conn: ingest(conn, root))


def locked_rescan():
    """Re-flag PHI on every stored event with the current rules (waits for a running ingest)."""
    from .phi import rescan

    def run(conn):
        counts = rescan(conn)
        for (sid,) in conn.execute("SELECT session_id FROM sessions").fetchall():
            refresh_session(conn, sid)
        acc.refresh(conn)
        conn.commit()
        return counts

    return _locked(run, wait=True)


def backfill_v3(conn) -> None:
    """Upgrade to v3: fill call ids and accounts for already-indexed events by re-reading
    the transcripts that still exist, then re-flag everything (content + provenance).
    Events whose transcript is gone keep NULL call ids; provenance falls back to order."""
    for path, offset in conn.execute("SELECT path, offset FROM files").fetchall():
        if not os.path.exists(path):
            continue
        sidechain = "/subagents/" in path
        account = first = None
        updates = []
        pos = 0
        with open(path, "rb") as f:
            for raw in f:
                pos += len(raw)
                if pos > offset:
                    break
                try:
                    e = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(e, dict):
                    continue
                owner = acc.owner_of(e)
                if owner:
                    account = owner[0]
                    first = first or account
                    acc.note_owner(conn, *owner)
                for ev in parse_entry(e, sidechain):
                    if ev["uuid"]:
                        updates.append((ev["call_id"], account, ev["uuid"], path))
        conn.executemany("UPDATE events SET call_id=?, account=? WHERE uuid=? AND source=?", updates)
        if first:
            conn.execute("UPDATE events SET account=? WHERE source=? AND account IS NULL", (first, path))
        conn.execute("UPDATE files SET last_account=? WHERE path=?", (account, path))
    from .phi import rescan
    rescan(conn)
    for (sid,) in conn.execute("SELECT session_id FROM sessions").fetchall():
        refresh_session(conn, sid)
    acc.refresh(conn)
