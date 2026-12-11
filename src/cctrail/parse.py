"""Turn raw Claude Code JSONL entries into normalized events.

The transcript format is internal to Claude Code and changes between versions,
so everything format-specific lives in this one module. Unknown entry types are
ignored rather than treated as errors.

Roles (who produced the event) matter for provenance:
  user       the human typed it (prompt, slash command, ! shell)
  assistant  Claude's visible reply text in the main thread
  tool       a tool call Claude made (Edit/Write/Bash/...) - what actually happened
  result     truncated tool output (stored, not full-text indexed)
  summary    a compaction summary Claude wrote
  delegated  a prompt Claude wrote for a subagent (NOT the human)
  subagent   a subagent's visible reply text
  meta       session title changes, session names, PR links, compaction markers
"""
from __future__ import annotations

import json
import re

SYS_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
CMD_NAME = re.compile(r"<command-name>(.*?)</command-name>", re.S)
CMD_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)
BASH_INPUT = re.compile(r"<bash-input>(.*?)</bash-input>", re.S)
NOISE_PREFIXES = (
    "<local-command-stdout>",
    "<local-command-stderr>",
    "<local-command-caveat>",
    "<bash-stdout>",
    "<bash-stderr>",
    "<task-notification>",
    "[Request interrupted",
    "Caveat: The messages below",
)

RECALL_CALL = re.compile(
    r"(?:^|[\s;&|(`])(?:\S*/)?cctrail\s+(?:search|read|sessions|timeline|sql|schema|stats|ingest)\b"
)
WRITE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}

CALL_CHARS = 1500
RESULT_CHARS = 600
PATH_KEYS = ("file_path", "path", "notebook_path")


def _blocks(content):
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if isinstance(content, list):
        return [b for b in content if isinstance(b, dict)]
    return []


def clean_prompt(text: str):
    """Return (kind, text) for a human-typed message, or None for harness noise."""
    text = SYS_REMINDER.sub("", text).strip()
    if not text or text.startswith(NOISE_PREFIXES):
        return None
    m = CMD_NAME.search(text)
    if m:
        args = CMD_ARGS.search(text)
        return "command", f"{m.group(1).strip()} {args.group(1).strip() if args else ''}".strip()
    m = BASH_INPUT.search(text)
    if m:
        return "shell", "! " + m.group(1).strip()
    return "prompt", text


def summarize_call(name: str, inp):
    """Compact, searchable text for a tool call plus the file paths it touched."""
    if not isinstance(inp, dict):
        return str(inp)[:CALL_CHARS], []
    paths = [inp[k] for k in PATH_KEYS if isinstance(inp.get(k), str)]
    if name == "Bash":
        text = str(inp.get("command", ""))
        if inp.get("description"):
            text += f"\n# {inp['description']}"
    elif name == "Edit":
        text = (
            f"{inp.get('file_path', '')}\n"
            f"- {str(inp.get('old_string', ''))[:300]}\n"
            f"+ {str(inp.get('new_string', ''))[:900]}"
        )
    elif name == "Write":
        text = f"{inp.get('file_path', '')}\n{str(inp.get('content', ''))[:1000]}"
    elif name in ("Agent", "Task"):
        text = f"[{inp.get('subagent_type', 'agent')}] {inp.get('description', '')}\n{inp.get('prompt', '')}"
    else:
        text = json.dumps(inp, ensure_ascii=False)
    return text[:CALL_CHARS], paths


def _result_text(block) -> str:
    c = block.get("content")
    if isinstance(c, list):
        c = "\n".join(
            b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text"
        )
    return str(c or "")[:RESULT_CHARS]


def recall_echo(in_recall: bool, ev) -> tuple:
    """Track /recall turns. Returns (in_recall, suppress) for this event.

    Retrieval activity is stored but kept out of the full-text index, so later
    searches land on the original work rather than on earlier searches for it.
    Suppressed: the /recall prompt, any `cctrail <cmd>` shell call, and Claude's
    text while recalling (which quotes past messages). Recall mode ends at the
    next user prompt or the first file write; verification calls such as
    `git log` or Read stay indexed because they record real state.
    """
    role = ev["role"]
    if role == "user":
        starting = (ev["text"] or "").startswith("/recall")
        return starting, starting
    if role == "tool":
        if ev["tool"] == "Bash" and RECALL_CALL.search(ev["text"] or ""):
            return in_recall, True
        if ev["tool"] in WRITE_TOOLS:
            return False, False
        return in_recall, False
    if role == "assistant":
        return in_recall, in_recall
    return in_recall, False


def parse_entry(e: dict, sidechain: bool = False) -> list:
    """Return a list of event dicts for one JSONL entry (often empty)."""
    t = e.get("type")
    side = bool(sidechain or e.get("isSidechain"))
    uid = e.get("uuid")
    base = {
        "ts": e.get("timestamp"),
        "cwd": e.get("cwd"),
        "git_branch": e.get("gitBranch"),
        "session_id": e.get("sessionId") or e.get("session_id"),
        "sidechain": side,
        "tool": None,
        "paths": None,
        "indexed": True,
        "call_id": None,
    }

    def ev(i, **kw):
        d = dict(base)
        d["uuid"] = f"{uid}:{i}" if uid else None
        d.update(kw)
        return d

    out = []
    if t == "user":
        if e.get("isMeta"):
            return out
        msg = e.get("message") if isinstance(e.get("message"), dict) else {}
        content = msg.get("content")
        if e.get("isCompactSummary"):
            text = "\n".join(b.get("text", "") for b in _blocks(content) if b.get("type") == "text")
            if text.strip():
                out.append(ev(0, role="summary", kind="compact_summary", text=text))
            return out
        texts = []
        for i, b in enumerate(_blocks(content)):
            bt = b.get("type")
            if bt == "tool_result":
                out.append(ev(i, role="result", kind="error" if b.get("is_error") else "result",
                              text=_result_text(b), indexed=False, call_id=b.get("tool_use_id")))
            elif bt == "text":
                texts.append(b.get("text", ""))
            elif bt == "image":
                texts.append("[image]")
        if texts:
            joined = "\n".join(texts)
            if side:
                joined = SYS_REMINDER.sub("", joined).strip()
                if joined:
                    out.append(ev("p", role="delegated", kind="prompt", text=joined))
            else:
                c = clean_prompt(joined)
                if c:
                    out.append(ev("p", role="user", kind=c[0], text=c[1]))
        return out

    if t == "assistant":
        msg = e.get("message") if isinstance(e.get("message"), dict) else {}
        for i, b in enumerate(_blocks(msg.get("content"))):
            bt = b.get("type")
            if bt == "text" and str(b.get("text", "")).strip():
                out.append(ev(i, role="subagent" if side else "assistant", kind="text", text=b["text"]))
            elif bt == "tool_use":
                text, paths = summarize_call(b.get("name", ""), b.get("input"))
                out.append(ev(i, role="tool", kind="call", tool=b.get("name"),
                              paths="\n".join(paths) or None, text=text, call_id=b.get("id")))
        # thinking blocks are deliberately skipped: speculation, not decisions
        return out

    sid = base["session_id"]
    if t == "ai-title" and e.get("aiTitle"):
        out.append(ev(0, role="meta", kind="title", text=e["aiTitle"], uuid=None))
    elif t == "summary" and e.get("summary"):
        out.append(ev(0, role="meta", kind="title", text=e["summary"], uuid=None))
    elif t == "agent-name" and e.get("agentName"):
        out.append(ev(0, role="meta", kind="name", text=e["agentName"], uuid=None))
    elif t == "custom-title" and e.get("customTitle"):
        out.append(ev(0, role="meta", kind="name", text=e["customTitle"], uuid=None))
    elif t == "pr-link" and e.get("prUrl"):
        out.append(ev(0, role="meta", kind="pr", text=f"PR #{e.get('prNumber', '?')} {e['prUrl']}",
                      uuid=f"pr:{sid}:{e['prUrl']}"))
    elif t == "system" and e.get("subtype") == "compact_boundary":
        out.append(ev(0, role="meta", kind="compact", text="[context compacted]", indexed=False))
    return out
