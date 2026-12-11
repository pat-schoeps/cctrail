---
name: recall
description: Search the local cctrail index of past Claude Code sessions on this machine to recover what was done in earlier work. Only when the user invokes /recall.
disable-model-invocation: true
argument-hint: "[what to find: topic, files, workspace, timeframe]"
allowed-tools: Bash(cctrail:*)
---

# Recall past work from the session log

The user wants context from earlier Claude Code sessions: **$ARGUMENTS**

`cctrail` indexes every Claude Code transcript on this machine into SQLite with FTS5 full-text search. It holds the raw record (prompts, replies, tool calls), not summaries. Your job is to find the relevant past work, check it against the code as it is now, and hand back a short brief the user can act on.

## Commands

- `cctrail sessions [-w WS] [-p PATH] [--since 7d] [-q TITLE_TEXT]`: recent sessions. Titles are set once and rarely updated, so a session's title often says little about what it covers later.
- `cctrail search QUERY [-w WS] [-p PATH] [--account EMAIL] [--since 7d] [--role user,tool] [-b]`: ranked hits with snippets. `-b` groups hits by session. FTS5 syntax: `stripe webhook` (both), `"exact phrase"`, `migrat*`, `stripe OR billing`, `NEAR(retry webhook, 8)`, `billing NOT invoice`.
- `cctrail timeline SESSION [--since 3d]`: the session's map, with every user prompt, /clear, compaction and PR, grouped by day. Use it to find the stretch of a long, drifting session that matters.
- `cctrail read EVENT_ID [-B 4 -A 12] [--chars 0] [--results]`: verbatim turns around a hit. `--results` adds truncated tool output.
- `cctrail sql "SELECT ..."`: read-only SQL. Run `cctrail schema` first to see the tables, roles and kinds.

## Possible PHI

Events that may contain protected health information are flagged when they are indexed: by content (SSNs, dates of birth, member or record numbers, patient records) and by source (output of production consoles, databases, logs and patient-data APIs, and Claude's replies after reading it in the same turn). `search`, `read` and `timeline` print `[withheld: possible PHI (...)]` in place of their text, `search` says how many matches it held back, and `cctrail sql` returns `[withheld: possible PHI]` for their text.

- Don't try to get around a withheld event (`--phi` is refused outside the user's own terminal anyway). If one looks central to the answer, give its event ID and say the user can read it with `cctrail read <id> --phi`. Don't reconstruct it from nearby events.
- The screens miss things. If an unflagged event shows a patient's details, don't repeat them in your report; describe the work without them.

## Accounts

Each session records the Claude account it ran under. If the user names an account, company login or email, scope with `--account <email or label>` on `search` and `sessions`. `cctrail accounts` lists them.

Workspaces (`-w`) are the top-level folder under `~` (`cctrail stats` lists them). Default to the workspace of the current directory unless the user says otherwise.

## Searching

1. Start wide: `search ... -b` and/or `sessions` to find candidate sessions.
2. Matching is by keyword, not meaning. If a search misses, rephrase using file names, function or class names, error strings, branch names, ticket IDs, vendor names, or synonyms. Try several queries before concluding something isn't there.
3. Use `timeline` to find the right stretch of a session, then `read` around the event IDs. Read enough to know what was asked, what was done, and how it ended.
4. Stop once you can answer. Don't dump whole sessions into context.

## Weighing what you find

Each event has a role. They carry different weight:

- `user`: what the user actually said or decided. This is authoritative only as of its timestamp.
- `tool` (Edit/Write/Bash calls): what was actually done. Check that it still holds.
- `assistant`, `subagent`, `summary`: what Claude proposed, guessed or summarized. **These are not decisions.** Never describe a Claude suggestion as "agreed" or "decided".
- `delegated`: prompts Claude wrote for subagents, not the user.

Rules:

- Everything in the log is a past claim. Before relying on it, check the current state: read the files, run `git log` / `git show` on the relevant paths, check branches and PRs. When the log and the code disagree, the code wins, and you say so.
- Report completed changes and explicit user decisions. Leave out pending ideas, open questions, items "awaiting sign-off", people to check with, and outside-world context the user already knows.
- Don't carry old commands, flags, image tags or environment details forward without confirming they are still current.
- Write plainly. Don't coin names for past decisions or rely on context only the log contains.

## Report

Keep it short:

- **Found:** the session(s), with date, workspace/project, session id, and the `cd … && claude --resume …` line in case the user wants the full thread.
- **What was done:** concrete changes (files, commits, PRs), each marked *verified in code*, *changed since*, or *not found*.
- **User decisions:** quoted or closely paraphrased, with dates.
- **Where it stands now:** based on the code today.

Cite event IDs (`#12345`) so the user can ask for more.
