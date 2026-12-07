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


class WorkspaceTests(unittest.TestCase):
    def test_mapping(self):
        ov = {"/Users/x/acme": "acme-co"}
        self.assertEqual(dbm.workspace_for("/Users/x/acme/api", ov, "/Users/x"), "acme-co")
        self.assertEqual(dbm.workspace_for("/Users/x/globex/app", ov, "/Users/x"), "globex")
        self.assertEqual(dbm.workspace_for("/Users/x", ov, "/Users/x"), "home")
        self.assertEqual(dbm.workspace_for("/private/tmp", ov, "/Users/x"), "other")


if __name__ == "__main__":
    unittest.main()
