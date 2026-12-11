"""Index-level commands: sql, schema, stats, accounts, phi-scan."""
from __future__ import annotations

import os

from . import accounts as acc
from . import db as dbm
from .cli import local, maybe_ingest, one_line
from .guard import WITHHELD, redacting_connection, require_terminal
from .ingest import locked_rescan


def cmd_sql(a) -> int:
    if a.phi:
        require_terminal()
    maybe_ingest(a)
    conn = dbm.connect(readonly=True) if a.phi else redacting_connection()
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


def cmd_accounts(a) -> int:
    maybe_ingest(a)
    conn = dbm.connect(readonly=True)
    rows = conn.execute("""
        SELECT a.*, count(s.session_id) n, group_concat(DISTINCT s.workspace) ws,
               min(s.first_ts) first, max(s.last_ts) last
        FROM accounts a LEFT JOIN sessions s ON s.account_uuid = a.account_uuid
        GROUP BY a.account_uuid ORDER BY last DESC""").fetchall()
    if not rows:
        print("no accounts recorded yet")
        return 0
    print("account\temail\tlabel\torg\tsessions\tworkspaces\tfirst\tlast\tresolved from")
    for r in rows:
        print("\t".join([r["account_uuid"], r["email"] or "?", r["label"] or "-",
                         r["org_name"] or (r["org_uuid"] or "?")[:8], str(r["n"]), r["ws"] or "-",
                         local(r["first"])[:10], local(r["last"])[:10], r["source"] or "unmapped"]))
    unmapped = sum(1 for r in rows if not r["email"])
    if unmapped:
        print(f"\n{unmapped} account(s) without an email. Name them in {dbm.home() / 'accounts.json'}, e.g.\n"
              f'  {{"{rows[-1]["account_uuid"][:8]}": "you@company.com"}}')
    no_owner = conn.execute("SELECT count(*) FROM sessions WHERE account_uuid IS NULL AND n_prompts > 0").fetchone()[0]
    if no_owner:
        print(f"\n{no_owner} session(s) have no account recorded (their transcripts predate owner entries).")
    return 0


def cmd_schema(a) -> int:
    conn = dbm.connect(readonly=True)
    for (sql,) in conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name IN "
                               "('sessions','events','files','accounts') ORDER BY name"):
        print(sql + ";\n")
    print("-- events_fts: FTS5(text, paths) over events where indexed=1; join on events_fts.rowid = events.id")
    print("-- ts are UTC ISO-8601 strings ('2026-12-07T15:04:05.123Z'); compare as text")
    print("-- roles: user (human typed) | assistant (Claude reply) | tool (tool call: Edit/Write/Bash...)")
    print("--        result (truncated tool output, not FTS-indexed) | summary (compaction summary)")
    print("--        delegated (Claude's prompt to a subagent) | subagent (subagent reply) | meta")
    print("-- kinds: prompt, command (/slash), shell (!cmd), text, call, result, error, title, name, pr, compact")
    print("-- phi: NULL, or comma list of reasons the event may contain PHI:")
    print("--      content: ssn, dob, record_id, record, <your phi.json patterns>")
    print("--      source:  prod_output (output of a production-access call), after_prod (Claude's text after it)")
    print(f"--      In `cctrail sql`, text and paths of flagged events read as '{WITHHELD}'.")
    print("-- account: the Claude account UUID; join accounts ON accounts.account_uuid = events.account for email\n")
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
    print("\nworkspace\taccount\tsessions\tprompts\tfirst\tlast")
    for r in conn.execute("SELECT workspace, account_uuid, count(*), sum(n_prompts), min(first_ts), max(last_ts) "
                          "FROM sessions GROUP BY 1, 2 ORDER BY 6 DESC"):
        print(f"{r[0]}\t{acc.display(conn, r[1])}\t{r[2]}\t{r[3]}\t{local(r[4])[:10]}\t{local(r[5])}")
    return 0


def register(sub, scope) -> None:
    sp = sub.add_parser("sql", help="read-only SQL against the index (flagged text is redacted)")
    sp.add_argument("query")
    sp.add_argument("--max-rows", type=int, default=200)
    sp.add_argument("--width", type=int, default=300, help="truncate cells (0 = no limit)")
    sp.add_argument("--phi", action="store_true", help="don't redact flagged text (interactive terminal only)")
    sp.add_argument("--no-ingest", action="store_true")
    sp.set_defaults(fn=cmd_sql)

    sp = sub.add_parser("accounts", help="Claude accounts seen in transcripts, with emails and session counts")
    sp.add_argument("--no-ingest", action="store_true")
    sp.set_defaults(fn=cmd_accounts)

    sp = sub.add_parser("phi-scan", help="re-flag possible PHI in every event (after editing ~/.cctrail/phi.json)")
    sp.set_defaults(fn=cmd_phi_scan)

    sp = sub.add_parser("schema", help="tables, roles, and kinds")
    sp.set_defaults(fn=cmd_schema)

    sp = sub.add_parser("stats", help="index size and per-workspace counts")
    sp.set_defaults(fn=cmd_stats)
