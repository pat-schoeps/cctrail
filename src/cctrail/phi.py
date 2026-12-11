"""Flag events that may contain PHI so recall can skip them.

This is a pattern-based screen, not a de-identification tool. It looks for the
structured identifiers that tend to leak into dev sessions (SSNs, dates of
birth, record and member numbers, patient records pasted from a database or an
API response) and marks the event. Flagged events stay in the index, so the
user can still read them with --phi, but search, read and timeline withhold
their text by default, and the /recall skill is told not to ask for them.

What it misses: free-text clinical details with no identifier attached ("the
patient in Ohio on 2.4 mg had nausea"), names on their own, and anything in a
format the patterns don't know. Add your own patterns in ~/.cctrail/phi.json.

~/.cctrail/phi.json (all keys optional):
  {
    "patterns": {"acme_member": "\\bAM-\\d{6}\\b"},   # extra rules: name -> regex
    "ignore":   ["\\b123-45-6789\\b"]                  # text matching these is never flagged
  }
"""
from __future__ import annotations

import json
import re
import sys
from typing import Iterable

from . import db as dbm

# US SSN, excluding the ranges the SSA never issues (000, 666, 9xx area; 00 group; 0000 serial).
SSN = re.compile(r"(?<![\d-])(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}(?![\d-])")

DATE = r"(?:\d{4}-\d{1,2}-\d{1,2}|\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}|[A-Z][a-z]{2,8}\.? \d{1,2},? \d{4})"
DOB = re.compile(
    r"\b(?:dob|d\.o\.b\.?|date[ _-]?of[ _-]?birth|birth[ _-]?date|birthday|born(?: on)?)\b"
    r"[\"']?\s*[:=]?\s*[\"']?\s*" + DATE,
    re.I,
)

# A record or member number: the label, then an id with at least 4 digits in it.
RECORD_ID = re.compile(
    r"\b(?:mrn|medical[ _-]?record(?:[ _-]?(?:number|no|num|#))?|patient[ _-]?(?:id|number|no)|"
    r"member[ _-]?(?:id|number|no)|subscriber[ _-]?(?:id|number|no)|insurance[ _-]?(?:id|number|no)|"
    r"policy[ _-]?(?:id|number|no|#)|group[ _-]?(?:number|no)|medicaid[ _-]?(?:id|number|no)?|"
    r"medicare[ _-]?(?:id|number|no)?|mbi)\b"
    r"[\"']?\s*[:=#]?\s*[\"']?\s*(?=[A-Z0-9-]*\d[A-Z0-9-]*\d[A-Z0-9-]*\d[A-Z0-9-]*\d)[A-Z0-9][A-Z0-9-]{3,}",
    re.I,
)

# Field names that identify a person or describe their care. One alone is common
# (an email in a git config); two person fields, or a person field and a care field,
# with real values in the same event looks like a record.
PERSON_FIELDS = (
    r"first[_ ]?name|last[_ ]?name|full[_ ]?name|patient[_ ]?name|member[_ ]?name|given[_ ]?name|"
    r"family[_ ]?name|dob|date[_ ]?of[_ ]?birth|birth[_ ]?date|ssn|social[_ ]?security|"
    r"phone(?:[_ ]?number)?|mobile|email|e-mail|street|address(?:[_ ]?line[_ ]?\d)?|zip(?:[_ ]?code)?|"
    r"postal[_ ]?code|gender|sex|mrn|member[_ ]?id|patient[_ ]?id"
)
CARE_FIELDS = (
    r"diagnos[ie]s|icd[_ ]?10|icd[_ ]?code|condition|medications?|prescriptions?|rx|dosage|dose|"
    r"allerg(?:y|ies)|bmi|weight|a1c|lab[_ ]?results?|symptoms?|treatment|clinical[_ ]?notes?|"
    r"visit[_ ]?notes?|chief[_ ]?complaint"
)
# A field counts only when it carries a value that looks like data, not code:
#   quoted:   "first_name": "Jane"   first_name='Jane'   first_name: "Jane"
#   bare:     first_name: Jane   (YAML, logs: the value runs to the end of the line and has no
#             dots, brackets, calls or camelCase, so `first_name: firstName,` and
#             `first_name = user.first_name` in code are not counted)
# Types and placeholders (`first_name: string`, `dob DATE`, `{{name}}`) never count.
PLACEHOLDER = (r"(?:str|string|text|varchar|int|integer|number|bool|boolean|date|datetime|timestamp|null|none|"
               r"nil|undefined|true|false|optional|required|any|placeholder|example|xxx|todo|tbd|n/?a|"
               r"test|tester|foo|bar|baz|sample|dummy|fake|redacted)\b")
SEP = r"[\"']?\s*[:=]\s*"
QUOTED = r"[\"'](?!" + PLACEHOLDER + r"[\"'])[A-Za-z0-9][^\"'\n]{0,80}[\"']"
BARE = r"(?!" + PLACEHOLDER + r")(?-i:(?![a-z]+[A-Z]))[A-Za-z0-9][^\n.,;()\[\]{}<>=$`]{0,60}?[ \t]*$"
PERSON_KV = re.compile(r"(?<![A-Za-z0-9_.])[\"']?(" + PERSON_FIELDS + r")" + SEP + "(?:" + QUOTED + "|" + BARE + ")",
                       re.I | re.M)
CARE_KV = re.compile(r"(?<![A-Za-z0-9_.])[\"']?(" + CARE_FIELDS + r")" + SEP + "(?:" + QUOTED + "|" + BARE + ")",
                     re.I | re.M)

# Query output as a table (psql, mysql, sqlite, markdown): a header row naming the fields,
# a rule line under it, and at least one data row.
PERSON_CELL = re.compile(r"^\s*(?:" + PERSON_FIELDS + r")\s*$", re.I)
CARE_CELL = re.compile(r"^\s*(?:" + CARE_FIELDS + r")\s*$", re.I)
RULE_LINE = re.compile(r"^[\s|+:-]*-{3,}[\s|+:-]*$")


def _table_record(text: str) -> bool:
    lines = text.splitlines()
    for i, line in enumerate(lines[:-2]):
        if "|" not in line or not RULE_LINE.match(lines[i + 1]):
            continue
        cells = line.split("|")
        person = sum(1 for c in cells if PERSON_CELL.match(c))
        care = sum(1 for c in cells if CARE_CELL.match(c))
        has_row = "|" in lines[i + 2] and not RULE_LINE.match(lines[i + 2])
        if has_row and (person >= 2 or (person and care)):
            return True
    return False


BUILTIN = {"ssn": SSN, "dob": DOB, "record_id": RECORD_ID}


def _norm(name: str) -> str:
    return re.sub(r"[_ ]", "", name.lower())


def load_config() -> dict:
    """Read ~/.cctrail/phi.json. A broken file is reported and ignored, never fatal:
    a typo here must not stop the background ingest."""
    f = dbm.home() / "phi.json"
    if not f.exists():
        return {}
    try:
        config = json.loads(f.read_text())
        if not isinstance(config, dict):
            raise ValueError("top level must be a JSON object")
        return config
    except (ValueError, OSError) as e:
        print(f"cctrail: ignoring {f}: {e}", file=sys.stderr)
        return {}


def _compile(rx: str, where: str):
    try:
        return re.compile(rx, re.I)
    except re.error as e:
        print(f"cctrail: ignoring bad {where} pattern {rx!r} in phi.json: {e}", file=sys.stderr)
        return None


class Detector:
    def __init__(self, config: dict | None = None):
        config = load_config() if config is None else config
        self.rules = dict(BUILTIN)
        for name, rx in (config.get("patterns") or {}).items():
            c = _compile(rx, "patterns")
            if c:
                self.rules[name] = c
        self.ignore = [c for c in (_compile(rx, "ignore") for rx in (config.get("ignore") or [])) if c]

    def scan(self, *texts: Iterable) -> list:
        """Return the sorted reasons this text looks like PHI (empty list if none)."""
        text = "\n".join(t for t in texts if t)
        if not text:
            return []
        for rx in self.ignore:
            text = rx.sub(" ", text)
        reasons = {name for name, rx in self.rules.items() if rx.search(text)}
        person = {_norm(m.group(1)) for m in PERSON_KV.finditer(text)}
        care = {_norm(m.group(1)) for m in CARE_KV.finditer(text)}
        # A record: two person fields, or one person field next to a care field.
        if len(person) >= 2 or (person and care) or _table_record(text):
            reasons.add("record")
        return sorted(reasons)

    def flag(self, *texts) -> str | None:
        """Comma-joined reasons, or None. This is what the events.phi column stores."""
        r = self.scan(*texts)
        return ",".join(r) if r else None


def combine(*reason_lists) -> str | None:
    """Merge reason lists (and comma strings) into the stored events.phi value."""
    out = set()
    for r in reason_lists:
        if isinstance(r, str):
            out.update(x for x in r.split(",") if x)
        elif r:
            out.update(r)
    return ",".join(sorted(out)) if out else None


def rescan(conn, detector: Detector | None = None, provenance=None) -> dict:
    """Re-flag every stored event with the current rules. Returns counts.

    Goes transcript by transcript in event order, because the provenance rules
    depend on what came earlier (which call produced a result, whether production
    output was read earlier in the turn). Each file's final provenance state is
    saved so incremental ingest continues from it."""
    from .provenance import Provenance, dump_state

    det = detector or Detector()
    prov = provenance or Provenance(load_config())
    counts = {"events": 0, "flagged": 0, "changed": 0}
    sources = [r[0] for r in conn.execute("SELECT DISTINCT source FROM events")]
    for source in sources:
        st = Provenance.new_state()
        rows = conn.execute("SELECT id, role, tool, text, paths, call_id, phi FROM events "
                            "WHERE source=? ORDER BY id", (source,)).fetchall()
        for r in rows:
            counts["events"] += 1
            new = combine(det.scan(r["text"], r["paths"]), prov.step(st, r))
            if new:
                counts["flagged"] += 1
            if new != r["phi"]:
                conn.execute("UPDATE events SET phi=? WHERE id=?", (new, r["id"]))
                counts["changed"] += 1
        conn.execute("UPDATE files SET prov_state=? WHERE path=?", (dump_state(st), source))
    return counts
