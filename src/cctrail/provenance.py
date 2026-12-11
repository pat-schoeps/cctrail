"""Flag events by where their data came from, not only by what it looks like.

Pattern screens (phi.py) miss PHI written as prose. This module flags by source:
output from a command that reads production (a production console, database,
log stream or PHI bucket), and whatever Claude writes after reading it in the
same turn, since that text summarizes the output. A turn ends at the next user
prompt. Compaction summaries in a session that touched production are flagged too.

Reasons stored in events.phi:
  prod_output  the result of a production-access tool call
  after_prod   Claude's reply text (or a compaction summary) after production output

Rules: built-in generic patterns below, plus your own in ~/.cctrail/phi.json:
  {"sensitive_commands": ["\\bacme-prod\\b"],      # regex over the Bash command
   "sensitive_tools":    ["^mcp__ehr__"]}          # regex over the tool name

Limitations: production output reached some other way (a pasted Slack thread, a
subagent's final report to the parent session) isn't traced. The content screen
still applies to those.
"""
from __future__ import annotations

import json
import re
import sys

DEFAULT_COMMANDS = [
    r"\baptible\s+(?:ssh|logs|db:(?:tunnel|execute|dump|backup|url))\b",
    r"\bheroku\s+(?:run|logs|pg:psql)\b",
    r"\bfly(?:ctl)?\s+(?:ssh|logs|postgres\s+connect)\b",
    r"\b(?:rails|bin/rails|rake|bin/rake)\b[^\n]*(?:-e\s*|--environment[= ]|RAILS_ENV=)prod(?:uction)?\b",
    r"\bRAILS_ENV=prod(?:uction)?\b[^\n]*\b(?:rails|rake|runner|console)\b",
    r"\b(?:psql|pg_dump|mysql|mongosh?|redis-cli)\b[^\n]*prod",
    r"\bkubectl\s+(?:exec|logs|cp)\b[^\n]*prod",
    r"\b(?:gsutil|gcloud\s+storage)\s+(?:cat|cp)\b[^\n]*(?:phi|prod)",
    r"\baws\s+s3\s+(?:cp|sync)\b[^\n]*(?:phi|prod)",
]
REPLY_ROLES = ("assistant", "subagent")
MAX_PENDING = 64


def _compile(patterns, what: str) -> list:
    out = []
    for p in patterns or []:
        try:
            out.append(re.compile(p, re.I))
        except re.error as e:
            print(f"cctrail: ignoring bad {what} pattern {p!r} in phi.json: {e}", file=sys.stderr)
    return out


class Provenance:
    def __init__(self, config: dict | None = None):
        config = config or {}
        self.commands = _compile(DEFAULT_COMMANDS, "default") + _compile(
            config.get("sensitive_commands"), "sensitive_commands")
        self.tools = _compile(config.get("sensitive_tools"), "sensitive_tools")

    def sensitive_call(self, ev) -> bool:
        tool, text = ev["tool"] or "", ev["text"] or ""
        if tool == "Bash" and any(rx.search(text) for rx in self.commands):
            return True
        return any(rx.search(tool) for rx in self.tools)

    @staticmethod
    def new_state() -> dict:
        # turn: production output was read since the last user prompt
        # seen: production output was read anywhere earlier in this transcript
        # pending: calls awaiting their result, [call_id, is_sensitive], oldest first
        return {"turn": False, "seen": False, "pending": []}

    def step(self, st: dict, ev) -> list:
        """Advance the state with one event (in transcript order) and return its reasons."""
        role = ev["role"]
        if role == "user":
            st["turn"] = False
            return []
        if role == "tool":
            st["pending"].append([ev["call_id"], self.sensitive_call(ev)])
            del st["pending"][:-MAX_PENDING]
            return []
        if role == "result":
            hit = self._match(st["pending"], ev["call_id"])
            if hit:
                st["turn"] = st["seen"] = True
                return ["prod_output"]
            return []
        if role in REPLY_ROLES and st["turn"]:
            return ["after_prod"]
        if role == "summary" and st["seen"]:
            return ["after_prod"]
        return []

    @staticmethod
    def _match(pending: list, call_id) -> bool:
        if call_id is not None:
            for i, (cid, sens) in enumerate(pending):
                if cid == call_id:
                    del pending[i]
                    return sens
            return False
        # rows indexed before call ids were stored: results follow their calls in order
        return pending.pop(0)[1] if pending else False


def dump_state(st: dict) -> str:
    return json.dumps(st, separators=(",", ":"))


def load_state(s) -> dict:
    if not s:
        return Provenance.new_state()
    try:
        st = json.loads(s)
        return {"turn": bool(st.get("turn")), "seen": bool(st.get("seen")), "pending": list(st.get("pending") or [])}
    except (ValueError, AttributeError):
        return Provenance.new_state()
