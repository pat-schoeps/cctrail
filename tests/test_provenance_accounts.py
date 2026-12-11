"""Provenance flags, enforced withholding, config robustness, and accounts."""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from cctrail import db as dbm  # noqa: E402
from cctrail.guard import WITHHELD  # noqa: E402
from cctrail.ingest import ingest  # noqa: E402
from test_cctrail import SID, as_terminal, assistant, user, write  # noqa: E402

ACCT = "aaaa1111-2222-3333-4444-555555555555"
ACCT2 = "beef0000-9999-8888-7777-666666666666"
SID2 = "22222222-3333-4444-5555-666666666666"


def call(uuid, cid, name, inp, ts="2026-12-01T10:00:05.000Z"):
    return assistant(uuid, [{"type": "tool_use", "id": cid, "name": name, "input": inp}], ts=ts)


def result(uuid, cid, text):
    return user(uuid, [{"type": "tool_result", "tool_use_id": cid, "content": text}])


PROV = [
    user("u1", "check the refill status for the order in prod"),
    call("a1", "c1", "Bash", {"command": "aptible ssh --app shop-production rails runner 'p Order.last'"}),
    result("r1", "c1", "she said the nausea got worse after the higher dose, husband called twice"),
    assistant("a2", [{"type": "text", "text": "She reported nausea after the dose increase; I'd pause the plan."}]),
    call("a3", "c2", "Bash", {"command": "git status"}),
    result("r2", "c2", "nothing to commit"),
    assistant("a4", [{"type": "text", "text": "Paused the plan."}]),
    user("u2", "thanks, now fix the button css"),
    assistant("a5", [{"type": "text", "text": "Fixed the button padding."}]),
    # two calls in one message, results in the opposite order
    assistant("a6", [{"type": "tool_use", "id": "c3", "name": "Bash", "input": {"command": "ls"}},
                     {"type": "tool_use", "id": "c4", "name": "Bash", "input": {"command": "heroku run rails c -a shop"}}]),
    user("r6", [{"type": "tool_result", "tool_use_id": "c4", "content": "irb> customer lives on elm street"},
                {"type": "tool_result", "tool_use_id": "c3", "content": "Gemfile app"}]),
    call("a7", "c5", "mcp__ehr__get_chart", {"id": 7}),
    result("r7", "c5", "chart: anxious, follow up in two weeks"),
    user("u3", "summary please", ts="2026-12-01T11:00:00.000Z"),
    user("s1", [{"type": "text", "text": "Summary: paused a member's plan after side effects"}], isCompactSummary=True),
]


class Base(unittest.TestCase):
    config = {"sensitive_tools": ["^mcp__ehr__"]}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.home = t / "home"
        self.home.mkdir()
        (self.home / "phi.json").write_text(json.dumps(self.config))
        self.root = t / "projects"
        (self.root / "p" / SID / "subagents").mkdir(parents=True)
        os.environ["CCTRAIL_HOME"] = str(self.home)
        os.environ["CCTRAIL_CLAUDE_JSON"] = str(t / "claude.json")
        self.write_transcripts()
        self.conn = dbm.connect()
        self.err = self.run_ingest()

    def write_transcripts(self):
        write(self.root / "p" / f"{SID}.jsonl", PROV)

    def run_ingest(self):
        err = io.StringIO()
        with redirect_stderr(err):
            ingest(self.conn, self.root, {})
        return err.getvalue()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()
        for k in ("CCTRAIL_HOME", "CCTRAIL_CLAUDE_JSON"):
            os.environ.pop(k, None)

    def phi(self):
        return {r["uuid"]: r["phi"] for r in self.conn.execute("SELECT uuid, phi FROM events WHERE uuid IS NOT NULL")}

    def cli(self, *args):
        from cctrail.cli import main
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(list(args))
        return out.getvalue() + err.getvalue(), code


class ProvenanceTests(Base):
    def check(self, f):
        self.assertIsNone(f["u1:p"])
        self.assertIsNone(f["a1:0"])                 # the command itself is not PHI
        self.assertEqual(f["r1:0"], "prod_output")   # prose the content screen can't catch
        self.assertEqual(f["a2:0"], "after_prod")    # Claude summarizing it
        self.assertIsNone(f["r2:0"])                 # later non-production output in the same turn
        self.assertEqual(f["a4:0"], "after_prod")    # still the same turn
        self.assertIsNone(f["u2:p"])
        self.assertIsNone(f["a5:0"])                 # a new prompt ends the turn
        self.assertEqual(f["r6:0"], "prod_output")   # matched by call id, not by order
        self.assertIsNone(f["r6:1"])
        self.assertEqual(f["r7:0"], "prod_output")   # tool-name rule from phi.json
        self.assertEqual(f["s1:0"], "after_prod")    # summary of a session that touched production

    def test_flags_at_ingest(self):
        self.check(self.phi())

    def test_state_carries_across_incremental_runs(self):
        path = self.root / "p" / f"{SID}.jsonl"
        self.conn.execute("DELETE FROM events")
        self.conn.execute("DELETE FROM files")
        self.conn.commit()
        write(path, PROV[:3])
        self.run_ingest()
        write(path, PROV[3:], mode="a")
        self.run_ingest()
        self.check(self.phi())

    def test_upgrade_from_v2(self):
        self.conn.execute("UPDATE events SET phi=NULL, call_id=NULL, account=NULL")
        self.conn.execute("UPDATE files SET prov_state=NULL, last_account=NULL")
        self.conn.execute("PRAGMA user_version=2")
        self.conn.commit()
        self.conn.close()
        self.conn = dbm.connect()
        self.check(self.phi())
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], dbm.SCHEMA_VERSION)
        self.assertEqual(self.conn.execute("SELECT call_id FROM events WHERE uuid='r6:1'").fetchone()[0], "c3")


class GuardTests(Base):
    def test_phi_flag_needs_a_terminal(self):
        out, _ = self.run_cli_expect_exit("search", "nausea", "--no-ingest", "--phi")
        self.assertIn("only works when you run cctrail yourself", out)
        with as_terminal():
            out, _ = self.cli("read", "-s", SID[:8], "-A", "40", "--results", "--no-ingest", "--phi")
        self.assertIn("husband called", out)

    def run_cli_expect_exit(self, *args):
        with self.assertRaises(SystemExit) as cm:
            self.cli(*args)
        return str(cm.exception.code), None

    def test_sql_redacts_flagged_text(self):
        out, _ = self.cli("sql", "select uuid, text from events where uuid in ('r1:0','a5:0') order by uuid", "--no-ingest")
        self.assertIn(WITHHELD, out)
        self.assertIn("Fixed the button padding.", out)
        self.assertNotIn("husband", out)

    def test_sql_bypasses_are_closed(self):
        out, _ = self.cli("sql", "select count(*) from main.events where text like '%husband%'", "--no-ingest")
        self.assertIn("\n0", out)                    # main.events.text reads as NULL
        out, _ = self.cli("sql", "select text from events_fts where events_fts match 'husband'", "--no-ingest")
        self.assertNotIn("husband", out)
        out, code = self.cli("sql", "select snippet(events_fts, 0, '', '', '', 8) from events_fts "
                                    "where events_fts match 'husband'", "--no-ingest")
        self.assertIn("not authorized", out)
        self.assertEqual(code, 2)
        out, _ = self.cli("sql", f"attach '{dbm.db_path()}' as x", "--no-ingest")
        self.assertIn("not authorized", out)

    def test_sql_phi_flag(self):
        out, _ = self.run_cli_expect_exit("sql", "select 1", "--no-ingest", "--phi")
        self.assertIn("only works", out)
        with as_terminal():
            out, _ = self.cli("sql", "select text from events where uuid='r1:0'", "--no-ingest", "--phi")
        self.assertIn("husband", out)

    def test_flagged_title_not_shown(self):
        write(self.root / "p" / f"{SID}.jsonl",
              [{"type": "ai-title", "aiTitle": "Refund for SSN 523-41-7789", "sessionId": SID},
               user("u9", "zebracorn issue")], mode="a")
        self.run_ingest()
        out, _ = self.cli("search", "zebracorn", "-b", "--no-ingest")
        self.assertNotIn("523-41-7789", out)


class BadConfigTests(Base):
    def write_transcripts(self):
        super().write_transcripts()
        (self.home / "phi.json").write_text("{not json")

    def test_broken_json_does_not_stop_ingest(self):
        self.assertIn("ignoring", self.err)
        self.assertEqual(self.phi()["r1:0"], "prod_output")  # built-in rules still apply

    def test_bad_regex_is_skipped(self):
        (self.home / "phi.json").write_text(json.dumps(
            {"patterns": {"bad": "(unclosed"}, "sensitive_commands": ["[x"], "ignore": ["*"]}))
        out, _ = self.cli("phi-scan")
        self.assertIn("ignoring bad", out)
        self.assertEqual(self.phi()["r1:0"], "prod_output")


class AccountTests(Base):
    def write_transcripts(self):
        main = [PROV[0], {"type": "session-owner", "accountUuid": ACCT, "organizationUuid": "org-1", "sessionId": SID},
                *PROV[1:3]]
        write(self.root / "p" / f"{SID}.jsonl", main)
        write(self.root / "p" / SID / "subagents" / "agent-x.jsonl",
              [user("sa1", "look into it", isSidechain=True)])
        other = [{**user("o1", "work on the other account"), "sessionId": SID2},
                 {"type": "bridge-session", "ownerAccountUuid": ACCT2, "ownerOrganizationUuid": "org-2",
                  "sessionId": SID2}]
        write(self.root / "p" / f"{SID2}.jsonl", other)
        Path(os.environ["CCTRAIL_CLAUDE_JSON"]).write_text(json.dumps({
            "primaryApiKey": "sk-do-not-store",
            "oauthAccount": {"accountUuid": ACCT, "emailAddress": "me@example.com", "organizationName": "Personal"}}))
        (self.home / "accounts.json").write_text(json.dumps({"beef0000": {"email": "me@company.example", "label": "work"}}))

    def test_events_and_sessions_get_accounts(self):
        rows = dict(self.conn.execute("SELECT uuid, account FROM events WHERE uuid IS NOT NULL"))
        self.assertEqual(rows["u1:p"], ACCT)       # before the owner entry
        self.assertEqual(rows["r1:0"], ACCT)
        self.assertEqual(rows["sa1:p"], ACCT)      # subagent inherits the session's account
        self.assertEqual(rows["o1:p"], ACCT2)

    def test_emails_resolved(self):
        acc = {r["account_uuid"]: r for r in self.conn.execute("SELECT * FROM accounts")}
        self.assertEqual((acc[ACCT]["email"], acc[ACCT]["source"], acc[ACCT]["org_name"]),
                         ("me@example.com", "claude.json", "Personal"))
        self.assertEqual((acc[ACCT2]["email"], acc[ACCT2]["label"]), ("me@company.example", "work"))
        dump = "\n".join(self.conn.iterdump())
        self.assertNotIn("sk-do-not-store", dump)

    def test_account_filter_and_listing(self):
        out, _ = self.cli("sessions", "--account", "company.example", "--no-ingest")
        self.assertIn(SID2, out)
        self.assertNotIn(SID, out)
        out, _ = self.cli("search", "account", "--account", "work", "--no-ingest")
        self.assertIn("s=22222222", out)
        out, _ = self.cli("accounts", "--no-ingest")
        self.assertIn("me@example.com", out)
        self.assertIn("me@company.example", out)


if __name__ == "__main__":
    unittest.main()
