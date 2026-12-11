import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cctrail import db as dbm  # noqa: E402
from cctrail.ingest import ingest  # noqa: E402
from cctrail.parse import clean_prompt, parse_entry  # noqa: E402

SID = "11111111-2222-3333-4444-555555555555"
CWD = "/Users/someone/acme/api"


def user(uuid, text, ts="2026-12-01T10:00:00.000Z", **kw):
    return {"type": "user", "uuid": uuid, "timestamp": ts, "sessionId": SID, "cwd": CWD,
            "gitBranch": "main", "message": {"role": "user", "content": text}, **kw}


def assistant(uuid, blocks, ts="2026-12-01T10:00:05.000Z", **kw):
    return {"type": "assistant", "uuid": uuid, "timestamp": ts, "sessionId": SID, "cwd": CWD,
            "message": {"role": "assistant", "content": blocks}, **kw}


MAIN = [
    user("u1", "Fix the stripe webhook retry bug in billing"),
    {"type": "ai-title", "aiTitle": "Fix stripe webhook retries", "sessionId": SID},
    {"type": "ai-title", "aiTitle": "Fix stripe webhook retries", "sessionId": SID},
    assistant("a1", [{"type": "thinking", "thinking": "maybe we should rewrite everything"},
                     {"type": "text", "text": "I'll look at the webhook handler."}]),
    assistant("a2", [{"type": "tool_use", "id": "t1", "name": "Edit",
                      "input": {"file_path": "/Users/someone/acme/api/billing/webhook.rb",
                                "old_string": "retry 3", "new_string": "retry_with_backoff 5"}}]),
    user("u2", [{"type": "tool_result", "tool_use_id": "t1", "content": "edited ok"}]),
    user("u3", "<command-name>/clear</command-name><command-args></command-args>"),
    user("u4", "<local-command-stdout>cleared</local-command-stdout>"),
    user("u5", "caveat text", isMeta=True),
    {"type": "ai-title", "aiTitle": "Onboarding email copy", "sessionId": SID},
    user("u6", "<system-reminder>ignore me</system-reminder>now update the onboarding email copy",
         ts="2026-12-02T09:00:00.000Z"),
    {"type": "pr-link", "sessionId": SID, "prNumber": 7, "prUrl": "https://github.com/x/y/pull/7"},
]

SUB = [
    user("s1", "Search the codebase for webhook handlers", isSidechain=True),
    assistant("s2", [{"type": "text", "text": "Found billing/webhook.rb"}], isSidechain=True),
]


def write(path, entries, mode="w"):
    with open(path, mode) as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")


class ParseTests(unittest.TestCase):
    def test_noise_and_commands(self):
        self.assertIsNone(clean_prompt("<local-command-stdout>x</local-command-stdout>"))
        self.assertIsNone(clean_prompt("[Request interrupted by user]"))
        self.assertEqual(clean_prompt("<command-name>/clear</command-name>"), ("command", "/clear"))
        self.assertEqual(clean_prompt("<bash-input>ls</bash-input>"), ("shell", "! ls"))
        self.assertEqual(clean_prompt("<system-reminder>x</system-reminder> hi"), ("prompt", "hi"))

    def test_roles(self):
        self.assertEqual(parse_entry(MAIN[0])[0]["role"], "user")
        evs = parse_entry(MAIN[3])
        self.assertEqual([e["role"] for e in evs], ["assistant"])  # thinking dropped
        call = parse_entry(MAIN[4])[0]
        self.assertEqual((call["role"], call["tool"]), ("tool", "Edit"))
        self.assertIn("webhook.rb", call["paths"])
        res = parse_entry(MAIN[5])[0]
        self.assertEqual(res["role"], "result")
        self.assertFalse(res["indexed"])
        self.assertEqual(parse_entry(MAIN[8]), [])  # isMeta

    def test_sidechain_prompt_is_not_the_user(self):
        self.assertEqual(parse_entry(SUB[0], sidechain=True)[0]["role"], "delegated")
        self.assertEqual(parse_entry(SUB[1], sidechain=True)[0]["role"], "subagent")


class IngestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.root = t / "projects"
        proj = self.root / "-Users-someone-acme-api"
        (proj / SID / "subagents").mkdir(parents=True)
        self.main = proj / f"{SID}.jsonl"
        self.sub = proj / SID / "subagents" / "agent-abc.jsonl"
        write(self.main, MAIN)
        write(self.sub, SUB)
        os.environ["CCTRAIL_HOME"] = str(t / "home")
        self.conn = dbm.connect()
        self.ov = {"/Users/someone/acme": "acme"}

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()
        os.environ.pop("CCTRAIL_HOME", None)

    def q(self, sql, *p):
        return self.conn.execute(sql, p).fetchall()

    def test_backfill_session_and_titles(self):
        stats = ingest(self.conn, self.root, self.ov)
        self.assertEqual(stats["sessions"], 1)
        s = self.q("SELECT * FROM sessions")[0]
        self.assertEqual(s["workspace"], "acme")
        self.assertEqual(s["title"], "Onboarding email copy")
        self.assertEqual(s["n_titles"], 2)  # duplicate title deduped
        self.assertEqual(s["n_prompts"], 3)  # two prompts + /clear
        self.assertEqual(self.q("SELECT count(*) FROM events WHERE kind='pr'")[0][0], 1)

    def test_fts_search_and_result_not_indexed(self):
        ingest(self.conn, self.root, self.ov)
        hits = self.q("SELECT e.role FROM events_fts JOIN events e ON e.id=events_fts.rowid "
                      "WHERE events_fts MATCH 'webhook' ORDER BY rank")
        roles = {h[0] for h in hits}
        self.assertTrue({"user", "assistant", "tool", "delegated", "subagent", "meta"} <= roles)
        self.assertEqual(self.q("SELECT count(*) FROM events_fts WHERE events_fts MATCH 'edited'")[0][0], 0)
        # porter stemming: "retries" finds "retry"
        self.assertGreater(self.q("SELECT count(*) FROM events_fts WHERE events_fts MATCH 'retries'")[0][0], 0)

    def test_incremental_append_and_partial_line(self):
        ingest(self.conn, self.root, self.ov)
        n0 = self.q("SELECT count(*) FROM events")[0][0]
        self.assertEqual(ingest(self.conn, self.root, self.ov)["events"], 0)
        with open(self.main, "a") as f:
            f.write(json.dumps(user("u7", "deploy to staging", ts="2026-12-03T09:00:00.000Z")) + "\n")
            f.write('{"type": "user", "uuid": "u8", "partial')  # still being written
        self.assertEqual(ingest(self.conn, self.root, self.ov)["events"], 1)
        with open(self.main, "a") as f:
            f.write('"}\n')  # completes as junk JSON: skipped, offset advances
        ingest(self.conn, self.root, self.ov)
        self.assertEqual(self.q("SELECT count(*) FROM events")[0][0], n0 + 1)

    def test_truncated_file_is_reindexed(self):
        ingest(self.conn, self.root, self.ov)
        write(self.main, MAIN[:1])
        stats = ingest(self.conn, self.root, self.ov)
        self.assertEqual(stats["reset"], 1)
        self.assertEqual(self.q("SELECT count(*) FROM events WHERE sidechain=0")[0][0], 1)
        fts = self.q("SELECT count(*) FROM events_fts WHERE events_fts MATCH 'onboarding'")[0][0]
        self.assertEqual(fts, 0)

    def test_deleted_transcript_keeps_events(self):
        ingest(self.conn, self.root, self.ov)
        n0 = self.q("SELECT count(*) FROM events")[0][0]
        self.main.unlink()
        ingest(self.conn, self.root, self.ov)
        self.assertEqual(self.q("SELECT count(*) FROM events")[0][0], n0)

    def test_cli_search_runs(self):
        ingest(self.conn, self.root, self.ov)
        from cctrail.cli import main
        buf = io.StringIO()
        with redirect_stdout(buf):
            main(["search", "webhook", "--no-ingest", "-b"])
            main(["search", "foo_bar(", "--no-ingest"])  # invalid FTS syntax falls back
            main(["timeline", SID[:8], "--no-ingest"])
            main(["read", "1", "--no-ingest"])
        out = buf.getvalue()
        self.assertIn(SID, out)
        self.assertIn("/clear: new context", out)
        self.assertIn("topic: Onboarding email copy", out)


def bash(uuid, cmd, ts="2026-12-02T10:00:00.000Z"):
    return assistant(uuid, [{"type": "tool_use", "id": uuid, "name": "Bash", "input": {"command": cmd}}], ts=ts)


RECALL = [
    user("r1", "<command-name>/recall</command-name><command-args>find the zebracorn billing work</command-args>"),
    bash("r2", "cctrail search zebracorn -b"),
    assistant("r3", [{"type": "text", "text": "Found it: you said zebracorn billing should be monthly (#12)."}]),
    bash("r4", "cd ~/repo && git log --oneline -3  # verify zebracorn state"),
    assistant("r5", [{"type": "tool_use", "id": "r5", "name": "Edit",
                      "input": {"file_path": "/r/a.rb", "old_string": "x", "new_string": "zebracorn fix"}}]),
    assistant("r6", [{"type": "text", "text": "Applied the zebracorn fix after the recall."}]),
    user("r7", "unrelated question about invoices"),
    bash("r8", "/Users/me/.local/bin/cctrail read 12"),
    bash("r9", "cd ~/workspace/cctrail && python3 -m unittest"),  # dev work on cctrail itself: keep
]


class RecallSuppressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.root = t / "projects"
        (self.root / "p").mkdir(parents=True)
        write(self.root / "p" / f"{SID}.jsonl", RECALL)
        os.environ["CCTRAIL_HOME"] = str(t / "home")
        self.conn = dbm.connect()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()
        os.environ.pop("CCTRAIL_HOME", None)

    def indexed(self):
        return {r["uuid"].split(":")[0]: r["indexed"] for r in
                self.conn.execute("SELECT uuid, indexed FROM events WHERE role != 'result'")}

    def check(self, idx):
        self.assertEqual(idx["r1"], 0)  # the /recall prompt
        self.assertEqual(idx["r2"], 0)  # cctrail call
        self.assertEqual(idx["r3"], 0)  # Claude echoing past messages
        self.assertEqual(idx["r4"], 1)  # verification command: real state, keep
        self.assertEqual(idx["r5"], 1)  # the write itself, and it ends recall mode
        self.assertEqual(idx["r6"], 1)  # real work after recall
        self.assertEqual(idx["r7"], 1)  # next user prompt
        self.assertEqual(idx["r8"], 0)  # cctrail by absolute path, outside a recall turn
        self.assertEqual(idx["r9"], 1)  # mentions the cctrail folder but isn't a cctrail command
        hits = self.conn.execute("SELECT count(*) FROM events_fts WHERE events_fts MATCH 'monthly'").fetchone()[0]
        self.assertEqual(hits, 0)

    def test_live_ingest(self):
        ingest(self.conn, self.root, {})
        self.check(self.indexed())

    def test_state_carries_across_incremental_runs(self):
        path = self.root / "p" / f"{SID}.jsonl"
        write(path, RECALL[:2])
        ingest(self.conn, self.root, {})
        write(path, RECALL[2:], mode="a")
        ingest(self.conn, self.root, {})
        self.check(self.indexed())

    def test_migration_of_existing_index(self):
        ingest(self.conn, self.root, {})
        # simulate an index built before suppression existed
        for r in self.conn.execute("SELECT id, text, paths FROM events WHERE indexed=0 AND role!='result'").fetchall():
            self.conn.execute("UPDATE events SET indexed=1 WHERE id=?", (r["id"],))
            self.conn.execute("INSERT INTO events_fts(rowid, text, paths) VALUES (?,?,?)", (r["id"], r["text"], r["paths"]))
        self.conn.execute("PRAGMA user_version=0")
        self.conn.commit()
        self.conn.close()
        self.conn = dbm.connect()
        self.check(self.indexed())
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], dbm.SCHEMA_VERSION)


PHI = [
    user("p1", "why does the eligibility sync fail for this member?"),
    bash("p2", "psql -c 'select id, first_name, last_name, medication from members limit 1'"),
    user("p3", [{"type": "tool_result", "tool_use_id": "p2", "content":
                 " id | first_name | last_name | medication\n----+------------+-----------+-----------\n"
                 "  3 | Jane       | Doe       | sema\n"}]),
    user("p4", "her DOB: 03/14/1988 and ssn 123-45-6789, retry the zebracorn sync"),
    assistant("p5", [{"type": "text", "text": "The zebracorn sync drops members without a plan."}]),
    assistant("p6", [{"type": "tool_use", "id": "p6", "name": "Edit",
                      "input": {"file_path": "/r/sync.rb", "old_string": "first_name: string",
                                "new_string": "first_name: member.first_name,\nlast_name: member.last_name,"}}]),
]


class PhiDetectorTests(unittest.TestCase):
    def setUp(self):
        from cctrail.phi import Detector
        self.d = Detector({})

    def test_identifiers(self):
        self.assertEqual(self.d.scan("ssn 123-45-6789"), ["ssn"])
        self.assertEqual(self.d.scan("DOB: 03/14/1988"), ["dob"])
        self.assertEqual(self.d.scan('{"date_of_birth": "1990-02-01"}'), ["dob"])
        self.assertEqual(self.d.scan("member id: QH-2049381"), ["record_id"])

    def test_records(self):
        self.assertEqual(self.d.scan('{"first_name": "Jane", "last_name": "Doe"}'), ["record"])
        self.assertEqual(self.d.scan('{"email": "jane@x.com", "medication": "semaglutide"}'), ["record"])
        self.assertEqual(self.d.scan("first_name: Jane\nlast_name: Doe\n"), ["record"])
        self.assertEqual(self.d.scan(PHI[2]["message"]["content"][0]["content"]), ["record"])

    def test_code_and_noise_are_not_flagged(self):
        for text in [
            "version 2026-12-07, call 212-555-0101, id 000-12-3456",
            "first_name: string; last_name: string; dob: Date; medication: z.string()",
            "CREATE TABLE members (first_name TEXT, last_name TEXT, dob DATE)",
            "return { first_name: firstName, last_name: lastName }",
            'first_name = request.form["first"]\nlast_name = request.form["last"]',
            'create(:member, first_name: "Test", email: "t@example.com")',
            " column_name | data_type\n-------------+----------\n first_name  | text\n last_name   | text\n",
            "git config user.email pat@x.com",
            "Fix the stripe webhook retry bug in billing",
        ]:
            self.assertEqual(self.d.scan(text), [], text)

    def test_config_patterns_and_ignore(self):
        from cctrail.phi import Detector
        d = Detector({"patterns": {"acme_member": r"\bAM-\d{6}\b"}, "ignore": [r"\b123-45-6789\b"]})
        self.assertEqual(d.scan("AM-123456"), ["acme_member"])
        self.assertEqual(d.scan("ssn 123-45-6789"), [])


def as_terminal():
    """Pretend cctrail runs in an interactive terminal (--phi is refused otherwise)."""
    from unittest import mock
    return mock.patch("cctrail.guard.sys.stdin", **{"isatty.return_value": True})


class PhiIndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.root = t / "projects"
        (self.root / "p").mkdir(parents=True)
        write(self.root / "p" / f"{SID}.jsonl", PHI)
        os.environ["CCTRAIL_HOME"] = str(t / "home")
        self.conn = dbm.connect()
        ingest(self.conn, self.root, {})

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()
        os.environ.pop("CCTRAIL_HOME", None)

    def flags(self):
        return {r["uuid"].split(":")[0] + ("r" if r["role"] == "result" else ""): r["phi"] for r in
                self.conn.execute("SELECT uuid, role, phi FROM events")}

    def cli(self, *args):
        from cctrail.cli import main
        buf, err = io.StringIO(), io.StringIO()
        from contextlib import redirect_stderr
        with redirect_stdout(buf), redirect_stderr(err):
            main(list(args))
        return buf.getvalue() + err.getvalue()

    def test_flagged_at_ingest(self):
        f = self.flags()
        self.assertIsNone(f["p1"])
        self.assertIsNone(f["p2"])          # the query text names fields but holds no values
        self.assertEqual(f["p3r"], "record")  # the query output does
        self.assertEqual(f["p4"], "dob,ssn")
        self.assertIsNone(f["p5"])
        self.assertIsNone(f["p6"])          # code that maps fields is not a record

    def test_search_read_timeline_withhold(self):
        out = self.cli("search", "zebracorn", "--no-ingest")
        self.assertIn("1 matches withheld as possible PHI", out)
        self.assertNotIn("123-45-6789", out)
        self.assertIn("drops members", out)
        with as_terminal():
            out = self.cli("search", "zebracorn", "--no-ingest", "--phi")
        self.assertIn("123-45-6789", out)
        out = self.cli("read", "-s", SID[:8], "--results", "--no-ingest")
        self.assertIn("withheld: possible PHI (dob, ssn)", out)
        self.assertNotIn("123-45-6789", out)
        self.assertNotIn("Jane", out)
        with as_terminal():
            self.assertIn("123-45-6789", self.cli("read", "-s", SID[:8], "--no-ingest", "--phi"))
        out = self.cli("timeline", SID[:8], "--no-ingest")
        self.assertIn("withheld: possible PHI", out)
        self.assertNotIn("03/14/1988", out)

    def test_migration_flags_existing_index(self):
        self.conn.execute("UPDATE events SET phi=NULL")
        self.conn.execute("PRAGMA user_version=1")
        self.conn.commit()
        self.conn.close()
        self.conn = dbm.connect()
        self.assertEqual(self.flags()["p4"], "dob,ssn")
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], dbm.SCHEMA_VERSION)

    def test_phi_scan_applies_new_patterns(self):
        (Path(os.environ["CCTRAIL_HOME"]) / "phi.json").write_text(
            json.dumps({"patterns": {"plan": "zebracorn sync drops"}}))
        out = self.cli("phi-scan")
        self.assertIn("plan\t1", out)
        self.assertEqual(self.flags()["p5"], "plan")


class WorkspaceTests(unittest.TestCase):
    def test_mapping(self):
        ov = {"/Users/x/acme": "acme-co"}
        self.assertEqual(dbm.workspace_for("/Users/x/acme/api", ov, "/Users/x"), "acme-co")
        self.assertEqual(dbm.workspace_for("/Users/x/globex/app", ov, "/Users/x"), "globex")
        self.assertEqual(dbm.workspace_for("/Users/x", ov, "/Users/x"), "home")
        self.assertEqual(dbm.workspace_for("/private/tmp", ov, "/Users/x"), "other")


if __name__ == "__main__":
    unittest.main()
