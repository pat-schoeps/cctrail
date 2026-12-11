"""cctrail: search and read the local log of Claude Code sessions."""
from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import db as dbm
from .ingest import locked_ingest, locked_rescan

# bm25 scores are negative (lower is better); multiplying by >1 promotes a role.
ROLE_WEIGHT = {"user": 1.6, "meta": 1.4, "assistant": 1.2, "summary": 1.0, "tool": 1.0,
               "delegated": 0.8, "subagent": 0.8}
DEFAULT_READ_ROLES = ("user", "assistant", "tool", "summary", "meta", "delegated", "subagent")
HOME = str(Path.home())


# ---------- helpers ----------

def when(s: str) -> str:
    """'36h', '7d', '2w' or an ISO date/time (local) -> UTC ISO prefix comparable to stored ts."""
    m = re.fullmatch(r"(\d+)\s*([hdw])", s.strip())
    if m:
        n = int(m.group(1))
        delta = {"h": timedelta(hours=n), "d": timedelta(days=n), "w": timedelta(weeks=n)}[m.group(2)]
        dt = datetime.now(timezone.utc) - delta
    else:
        dt = datetime.fromisoformat(s)
        dt = (dt.astimezone() if dt.tzinfo is None else dt).astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def local(ts) -> str:
    if not ts:
        return "????-??-?? ??:??"
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return ts[:16]


def short_path(p) -> str:
    if not p:
        return "?"
    return "~" + p[len(HOME):] if p.startswith(HOME) else p


def one_line(s, n: int) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def clip(s, n: int) -> str:
    s = (s or "").rstrip()
    if n and len(s) > n:
        return s[:n] + f"\n… [{len(s) - n} more chars; --chars 0 for all]"
    return s


def label(r) -> str:
    lab = r["role"]
    if r["tool"]:
        lab += f":{r['tool']}"
    elif r["kind"] not in (None, "text", "prompt", "call", "result"):
        lab += f":{r['kind']}"
    return lab


def maybe_ingest(a) -> None:
    if getattr(a, "no_ingest", False):
        return
    stats = locked_ingest()
    if stats is None:
        print("(index is being updated by another process; results may be a few minutes stale)\n",
              file=sys.stderr)


def event_filters(a, alias: str = "e"):
    where, params = [], []
    if getattr(a, "workspace", None):
        where.append(f"{alias}.workspace = ?")
        params.append(a.workspace)
    if getattr(a, "project", None):
        where.append(f"{alias}.cwd LIKE ?")
        params.append(f"%{a.project}%")
    if getattr(a, "since", None):
        where.append(f"{alias}.ts >= ?")
        params.append(when(a.since))
    if getattr(a, "until", None):
        where.append(f"{alias}.ts < ?")
        params.append(when(a.until))
    if getattr(a, "role", None):
        roles = [r.strip() for r in a.role.split(",") if r.strip()]
        where.append(f"{alias}.role IN ({','.join('?' * len(roles))})")
        params += roles
    if getattr(a, "session", None):
        where.append(f"{alias}.session_id LIKE ?")
        params.append(a.session + "%")
    if getattr(a, "main_only", False):
        where.append(f"{alias}.sidechain = 0")
    return where, params


def resolve_session(conn, prefix: str) -> str:
    rows = conn.execute("SELECT session_id FROM sessions WHERE session_id LIKE ? LIMIT 5",
                        (prefix + "%",)).fetchall()
    if not rows:
        raise SystemExit(f"no session matching {prefix!r}")
    if len(rows) > 1:
        raise SystemExit(f"ambiguous session prefix {prefix!r}: " + ", ".join(r[0] for r in rows))
    return rows[0][0]


def topic_at(conn, sid: str, eid: int):
    row = conn.execute("SELECT text FROM events WHERE session_id=? AND kind='title' AND id<=? "
                       "ORDER BY id DESC LIMIT 1", (sid, eid)).fetchone()
    if not row:
        row = conn.execute("SELECT text FROM events WHERE session_id=? AND kind='title' "
                           "ORDER BY id LIMIT 1", (sid,)).fetchone()
    return row[0] if row else None


def fts_quote(q: str) -> str:
    return " ".join('"' + t.replace('"', '""') + '"' for t in q.split())


# ---------- commands ----------

def cmd_ingest(a) -> int:
    stats = locked_ingest()
    if stats is None:
        if not a.quiet:
            print("another ingest is running; skipped")
        return 0
    if not a.quiet or stats["events"] or stats["reset"]:
        print(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} ingested {stats['events']} events "
              f"from {stats['files']} files ({stats['sessions']} sessions touched, {stats['reset']} reset)")
    return 0


def cmd_search(a) -> int:
    maybe_ingest(a)
    conn = dbm.connect(readonly=True)
    q = " ".join(a.query)
    where, params = event_filters(a)
    sql = (
        "SELECT e.id, e.ts, e.workspace, e.cwd, e.session_id, e.role, e.kind, e.tool, e.sidechain, e.phi, "
        "snippet(events_fts, -1, '«', '»', ' … ', 24) AS snip, bm25(events_fts, 1.0, 0.6) AS score "
        "FROM events_fts JOIN events e ON e.id = events_fts.rowid WHERE events_fts MATCH ? "
        + "".join(" AND " + w for w in where)
        + " ORDER BY score LIMIT ?"
    )
    pool = 400 if a.by_session else max(a.limit * 5, 100)
    try:
        rows = conn.execute(sql, [q, *params, pool]).fetchall()
    except sqlite3.OperationalError:
        q = fts_quote(q)
        print(f"(not valid FTS5 syntax; searched for {q})", file=sys.stderr)
        rows = conn.execute(sql, [q, *params, pool]).fetchall()
    hidden = 0
    if not a.phi:
        hidden = sum(1 for r in rows if r["phi"])
        rows = [r for r in rows if not r["phi"]]
    if hidden:
        print(f"({hidden} matches withheld as possible PHI. The user can see them with --phi.)\n",
              file=sys.stderr)
    if not rows:
        print("no matches. Try other words (file names, error text, synonyms), OR between terms, "
              "prefix* matching, or widen --since/-w.")
        return 0
    rows = sorted(rows, key=lambda r: r["score"] * ROLE_WEIGHT.get(r["role"], 1.0))

    if a.by_session:
        groups: dict = {}
        for r in rows:
            g = groups.setdefault(r["session_id"], {"best": r, "n": 0, "users": 0, "first": r["ts"], "last": r["ts"]})
            g["n"] += 1
            g["users"] += r["role"] == "user"
            g["first"] = min(g["first"] or "", r["ts"] or "") or g["first"]
            g["last"] = max(g["last"] or "", r["ts"] or "")
        for sid, g in list(groups.items())[: a.limit]:
            s = conn.execute("SELECT * FROM sessions WHERE session_id=?", (sid,)).fetchone()
            b = g["best"]
            print(f"{sid}  {s['workspace'] if s else '?'}  {short_path(s['cwd'] if s else b['cwd'])}")
            print(f"  hits {g['n']} ({g['users']} in your prompts), {local(g['first'])} → {local(g['last'])}"
                  f"   session last active {local(s['last_ts'] if s else None)}")
            print(f"  topic at best hit: {one_line(topic_at(conn, sid, b['id']), 90)!s}"
                  f"   | latest topic: {one_line(s['title'] if s else '', 70)}")
            print(f"  best #{b['id']} [{label(b)}] {one_line(b['snip'], 220)}\n")
        print("next: cctrail timeline <session>  |  cctrail read <#id>")
        return 0

    for r in rows[: a.limit]:
        side = " (subagent)" if r["sidechain"] else ""
        print(f"#{r['id']}  {local(r['ts'])}  [{label(r)}]{side}  {r['workspace']}  {short_path(r['cwd'])}"
              f"  s={r['session_id'][:8]}")
        print(f"    topic: {one_line(topic_at(conn, r['session_id'], r['id']), 90)}")
        print(f"    {one_line(r['snip'], 300)}\n")
    print("next: cctrail read <#id>  |  cctrail timeline <s=...>  |  --by-session to group")
    return 0


def withheld(r, show_phi: bool) -> bool:
    return bool(r["phi"]) and not show_phi


def withheld_note(r) -> str:
    return f"[withheld: possible PHI ({r['phi'].replace(',', ', ')}). The user can view it with --phi.]"


def _print_event(r, chars: int, show_phi: bool = False) -> None:
    side = " (subagent)" if r["sidechain"] else ""
    print(f"[#{r['id']} {local(r['ts'])} {label(r)}{side}]")
    body = withheld_note(r) if withheld(r, show_phi) else clip(r["text"], chars)
    print("    " + body.replace("\n", "\n    ") + "\n")


def _print_session_header(conn, sid: str, eid=None) -> None:
    s = conn.execute("SELECT * FROM sessions WHERE session_id=?", (sid,)).fetchone()
    if not s:
        print(f"── session {sid}")
        return
    topic = topic_at(conn, sid, eid) if eid else s["title"]
    print(f"── session {sid}  [{s['workspace']}]  {short_path(s['cwd'])}")
    print(f"   {local(s['first_ts'])} → {local(s['last_ts'])}  ·  {s['n_prompts']} prompts  ·  "
          f"{s['n_titles']} topic labels  ·  name: {s['agent_name'] or '-'}")
    print(f"   topic here: {one_line(topic, 100)}   | latest: {one_line(s['title'], 80)}")
    if s["cwd"]:
        print(f"   resume full thread: cd {s['cwd']} && claude --resume {sid}")
    print()


def cmd_read(a) -> int:
    maybe_ingest(a)
    conn = dbm.connect(readonly=True)
    roles = list(DEFAULT_READ_ROLES) + (["result"] if a.results else [])
    rin = f"role IN ({','.join('?' * len(roles))})"
    if a.event is not None:
        ev = conn.execute("SELECT * FROM events WHERE id=?", (a.event,)).fetchone()
        if not ev:
            raise SystemExit(f"no event #{a.event}")
        before = conn.execute(f"SELECT * FROM events WHERE source=? AND id<? AND {rin} ORDER BY id DESC LIMIT ?",
                              [ev["source"], ev["id"], *roles, a.before]).fetchall()
        after = conn.execute(f"SELECT * FROM events WHERE source=? AND id>? AND {rin} ORDER BY id LIMIT ?",
                             [ev["source"], ev["id"], *roles, a.after]).fetchall()
        _print_session_header(conn, ev["session_id"], ev["id"])
        for r in reversed(before):
            _print_event(r, a.chars, a.phi)
        print(">>> hit")
        _print_event(ev, 0 if a.chars == 0 else max(a.chars, 3000), a.phi)
        for r in after:
            _print_event(r, a.chars, a.phi)
        return 0
    if not a.session:
        raise SystemExit("give an event id, or --session SID")
    sid = resolve_session(conn, a.session)
    cond, params = [f"session_id=?", rin, "sidechain=0"], [sid, *roles]
    if a.from_id:
        cond.append("id>=?")
        params.append(a.from_id)
        order, lim = "ORDER BY id", a.after or 40
    else:
        order, lim = "ORDER BY id DESC", a.after or 40
    rows = conn.execute(f"SELECT * FROM events WHERE {' AND '.join(cond)} {order} LIMIT ?",
                        [*params, lim]).fetchall()
    if not a.from_id:
        rows = list(reversed(rows))
    _print_session_header(conn, sid, rows[0]["id"] if rows else None)
    for r in rows:
        _print_event(r, a.chars, a.phi)
    return 0


def cmd_sessions(a) -> int:
    maybe_ingest(a)
    conn = dbm.connect(readonly=True)
    where, params = [], []
    if a.workspace:
        where.append("s.workspace = ?")
        params.append(a.workspace)
    if a.project:
        where.append("s.cwd LIKE ?")
        params.append(f"%{a.project}%")
    if a.since:
        where.append("s.last_ts >= ?")
        params.append(when(a.since))
    if a.query:
        where.append("EXISTS (SELECT 1 FROM events t WHERE t.session_id=s.session_id "
                     "AND t.kind IN ('title','name') AND t.text LIKE ?)")
        params.append(f"%{a.query}%")
    where.append("s.n_prompts > 0")
    sql = (f"SELECT * FROM sessions s WHERE {' AND '.join(where)} ORDER BY s.last_ts DESC LIMIT ?")
    for s in conn.execute(sql, [*params, a.limit]):
        name = f"  name={s['agent_name']}" if s["agent_name"] else ""
        print(f"{s['session_id']}  {local(s['last_ts'])}  [{s['workspace']}] {short_path(s['cwd'])}")
        print(f"    {s['n_prompts']} prompts, {s['n_titles']} topics since {local(s['first_ts'])}{name}")
        print(f"    latest topic: {one_line(s['title'], 110)}\n")
    return 0


def cmd_timeline(a) -> int:
    maybe_ingest(a)
    conn = dbm.connect(readonly=True)
    sid = resolve_session(conn, a.session)
    where, params = event_filters(argparse.Namespace(since=a.since, until=a.until))
    sql = ("SELECT * FROM events e WHERE e.session_id=? AND e.sidechain=0 AND "
           "(e.role='user' OR e.kind IN ('title','name','pr','compact','compact_summary'))"
           + "".join(" AND " + w for w in where) + " ORDER BY e.id DESC LIMIT ?")
    rows = list(reversed(conn.execute(sql, [sid, *params, a.limit]).fetchall()))
    _print_session_header(conn, sid)
    day = None
    for r in rows:
        d = local(r["ts"])[:10]
        if d != day:
            print(f"=== {d}")
            day = d
        t = local(r["ts"])[11:]
        k = r["kind"]
        if withheld(r, a.phi):
            print(f"   {t}  #{r['id']}  {withheld_note(r)}")
        elif k == "title":
            print(f"   {t}  ── topic: {r['text']}")
        elif k == "name":
            print(f"   {t}  ── named: {r['text']}")
        elif k == "pr":
            print(f"   {t}  ── {r['text']}")
        elif k in ("compact", "compact_summary"):
            print(f"   {t}  ── [compacted]  #{r['id']}")
        elif k == "command":
            marker = "  ═══ /clear: new context ═══" if r["text"].startswith("/clear") else ""
            print(f"   {t}  #{r['id']}  {one_line(r['text'], 120)}{marker}")
        else:
            print(f"   {t}  #{r['id']}  > {one_line(r['text'], a.width)}")
    print("\nnext: cctrail read <#id> -A 30")
    return 0


def cmd_sql(a) -> int:
    maybe_ingest(a)
    conn = dbm.connect(readonly=True)
    cur = conn.execute(a.query)
    cols = [d[0] for d in cur.description or []]
    if cols:
        print("\t".join(cols))
    n = 0
    for row in cur:
        n += 1
        if n > a.max_rows:
            print(f"… truncated at {a.max_rows} rows (--max-rows)")
            break
        cells = ["" if v is None else str(v) for v in row]
        if a.width:
            cells = [one_line(c, a.width) for c in cells]
        print("\t".join(cells))
    return 0


def cmd_phi_scan(a) -> int:
    counts = locked_rescan()
    print(f"scanned {counts['events']} events: {counts['flagged']} flagged as possible PHI, "
          f"{counts['changed']} changed")
    conn = dbm.connect(readonly=True)
    reasons: dict = {}
    for (p,) in conn.execute("SELECT phi FROM events WHERE phi IS NOT NULL"):
        for r in p.split(","):
            reasons[r] = reasons.get(r, 0) + 1
    for r, n in sorted(reasons.items(), key=lambda x: -x[1]):
        print(f"  {r}\t{n}")
    return 0


def cmd_schema(a) -> int:
    conn = dbm.connect(readonly=True)
    for (sql,) in conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name IN "
                               "('sessions','events','files') ORDER BY name"):
        print(sql + ";\n")
    print("-- events_fts: FTS5(text, paths) over events where indexed=1; join on events_fts.rowid = events.id")
    print("-- ts are UTC ISO-8601 strings ('2026-12-07T15:04:05.123Z'); compare as text")
    print("-- roles: user (human typed) | assistant (Claude reply) | tool (tool call: Edit/Write/Bash...)")
    print("--        result (truncated tool output, not FTS-indexed) | summary (compaction summary)")
    print("--        delegated (Claude's prompt to a subagent) | subagent (subagent reply) | meta")
    print("-- kinds: prompt, command (/slash), shell (!cmd), text, call, result, error, title, name, pr, compact")
    print("-- phi: NULL, or comma list of reasons the event may contain PHI (ssn, dob, record_id, record, ...).")
    print("--      Add `AND phi IS NULL` to every query that returns text.\n")
    print("role\tkind\tcount")
    for r in conn.execute("SELECT role, kind, count(*) FROM events GROUP BY 1,2 ORDER BY 3 DESC"):
        print(f"{r[0]}\t{r[1]}\t{r[2]}")
    return 0


def cmd_stats(a) -> int:
    conn = dbm.connect(readonly=True)
    n_ev = conn.execute("SELECT count(*) FROM events").fetchone()[0]
    n_fts = conn.execute("SELECT count(*) FROM events WHERE indexed=1").fetchone()[0]
    n_phi = conn.execute("SELECT count(*) FROM events WHERE phi IS NOT NULL").fetchone()[0]
    last = conn.execute("SELECT max(ingested_at) FROM files").fetchone()[0]
    size = os.path.getsize(dbm.db_path()) / 1e6
    print(f"db {dbm.db_path()}  {size:.0f} MB  ·  {n_ev} events ({n_fts} searchable, {n_phi} flagged as possible PHI)"
          f"  ·  last ingest {last}")
    print("\nworkspace\tsessions\tprompts\tfirst\tlast")
    for r in conn.execute("SELECT workspace, count(*), sum(n_prompts), min(first_ts), max(last_ts) "
                          "FROM sessions GROUP BY 1 ORDER BY 5 DESC"):
        print(f"{r[0]}\t{r[1]}\t{r[2]}\t{local(r[3])[:10]}\t{local(r[4])}")
    return 0


# ---------- argparse ----------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="cctrail", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    def scope(sp, session=False):
        sp.add_argument("-w", "--workspace", help="workspace (top-level folder under ~), e.g. acme")
        sp.add_argument("-p", "--project", help="substring of the working directory")
        sp.add_argument("--since", help="e.g. 36h, 7d, 2w, 2026-12-01")
        sp.add_argument("--until", help="same formats as --since")
        sp.add_argument("--no-ingest", action="store_true", help="skip the quick catch-up ingest")
        if session:
            sp.add_argument("-s", "--session", help="session id prefix")

    sp = sub.add_parser("ingest", help="copy new transcript lines into the index")
    sp.add_argument("-q", "--quiet", action="store_true")
    sp.set_defaults(fn=cmd_ingest)

    sp = sub.add_parser("search", help="FTS5 search over prompts, replies, tool calls, titles")
    sp.add_argument("query", nargs="+", help="FTS5 query: words, \"phrase\", pre*, OR, NOT, NEAR(a b, 8)")
    scope(sp, session=True)
    sp.add_argument("--role", help="comma list: user,assistant,tool,summary,meta,delegated,subagent")
    sp.add_argument("--main-only", action="store_true", help="exclude subagent threads")
    sp.add_argument("-b", "--by-session", action="store_true", help="group hits by session")
    sp.add_argument("-n", "--limit", type=int, default=15)
    sp.add_argument("--phi", action="store_true", help="show text flagged as possible PHI (for the user only; /recall never passes it)")
    sp.set_defaults(fn=cmd_search)

    sp = sub.add_parser("read", help="verbatim events around a hit, or the tail of a session")
    sp.add_argument("event", nargs="?", type=lambda s: int(s.lstrip("#")), help="event id from search")
    sp.add_argument("-s", "--session", help="session id prefix (instead of an event id)")
    sp.add_argument("--from-id", type=int, help="with --session: start at this event id")
    sp.add_argument("-B", "--before", type=int, default=4)
    sp.add_argument("-A", "--after", type=int, default=12)
    sp.add_argument("--chars", type=int, default=1200, help="truncate each event (0 = full)")
    sp.add_argument("--results", action="store_true", help="include truncated tool output")
    sp.add_argument("--phi", action="store_true", help="show text flagged as possible PHI (for the user only; /recall never passes it)")
    sp.add_argument("--no-ingest", action="store_true")
    sp.set_defaults(fn=cmd_read)

    sp = sub.add_parser("sessions", help="list sessions, most recent first")
    scope(sp)
    sp.add_argument("-q", "--query", help="substring of any title/name the session ever had")
    sp.add_argument("-n", "--limit", type=int, default=20)
    sp.set_defaults(fn=cmd_sessions)

    sp = sub.add_parser("timeline", help="map of one session: prompts, topic changes, /clear, PRs")
    sp.add_argument("session", help="session id prefix")
    sp.add_argument("--since")
    sp.add_argument("--until")
    sp.add_argument("-n", "--limit", type=int, default=150, help="most recent N entries")
    sp.add_argument("--width", type=int, default=150)
    sp.add_argument("--phi", action="store_true", help="show text flagged as possible PHI (for the user only; /recall never passes it)")
    sp.add_argument("--no-ingest", action="store_true")
    sp.set_defaults(fn=cmd_timeline)

    sp = sub.add_parser("sql", help="read-only SQL against the index")
    sp.add_argument("query")
    sp.add_argument("--max-rows", type=int, default=200)
    sp.add_argument("--width", type=int, default=300, help="truncate cells (0 = no limit)")
    sp.add_argument("--no-ingest", action="store_true")
    sp.set_defaults(fn=cmd_sql)

    sp = sub.add_parser("phi-scan", help="re-flag possible PHI in every event (after editing ~/.cctrail/phi.json)")
    sp.set_defaults(fn=cmd_phi_scan)

    sp = sub.add_parser("schema", help="tables, roles, and kinds")
    sp.set_defaults(fn=cmd_schema)

    sp = sub.add_parser("stats", help="index size and per-workspace counts")
    sp.set_defaults(fn=cmd_stats)
    return p


def main(argv=None) -> int:
    a = build_parser().parse_args(argv)
    try:
        return a.fn(a)
    except sqlite3.OperationalError as e:
        print(f"sqlite error: {e}", file=sys.stderr)
        return 2
    except BrokenPipeError:
        return 0
