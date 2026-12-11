# cctrail

A searchable local log of every Claude Code session on a machine.

Claude Code writes each session to `~/.claude/projects/<project>/<session-id>.jsonl`. Long-running terminal tabs drift across many tasks, titles stop matching what's inside, compaction drops detail, and old transcripts get deleted. That makes past work hard to find. cctrail copies every transcript into one SQLite database with [FTS5](https://www.sqlite.org/fts5.html) full-text search. A Claude agent can then search the raw record on demand through the `/recall` skill and check what it finds against the current code.

Design choice: **store the raw event log, compress only at query time.** No summaries or "memories" are generated up front. A strong model searching the raw log with keywords and SQL finds what the current question needs, and every result keeps its provenance (who said it, and when).

## Requirements

- macOS (the background job uses launchd; see [Linux](#linux) for the alternative)
- `python3` 3.9+ whose `sqlite3` module includes FTS5 (Homebrew Python and the macOS system Python both do). No third-party packages.
- Claude Code, with transcripts in `~/.claude/projects`
- `~/.local/bin` on `PATH` (the installer symlinks the CLI there)

## Install (for a Claude agent setting this up on a new machine)

Run these steps in order and check each result.

```sh
git clone https://github.com/pat-schoeps/cctrail.git ~/workspace/cctrail   # any location works
cd ~/workspace/cctrail
python3 -m unittest discover -s tests        # expect: Ran 21 tests ... OK
./scripts/install.sh
```

`scripts/install.sh` is idempotent (safe to re-run). It:

1. Checks that `python3` has FTS5. It exits with an error if not.
2. Symlinks `bin/cctrail` to `~/.local/bin/cctrail`.
3. Symlinks `skill/recall` to `~/.claude/skills/recall`, which gives every Claude Code session the `/recall` command. Because it's a symlink, edits in the repo take effect immediately.
4. Sets `"cleanupPeriodDays": 3650` in `~/.claude/settings.json` if no value is set. **This matters:** Claude Code deletes transcripts after 30 days by default. Indexed events survive deletion, but anything not yet indexed is lost.
5. Runs the first full ingest (about 4 s for roughly 800 MB of transcripts).
6. Installs and starts the launchd agent `dev.cctrail.ingest`. It runs `cctrail ingest --quiet` every 120 s and at every login.

The launchd plist stores the repo's absolute path. **If the repo moves, re-run `./scripts/install.sh`.**

### Verify

```sh
which cctrail                                   # ~/.local/bin/cctrail
cctrail stats                                   # event counts per workspace, last ingest time
cctrail sql "select ts, workspace, substr(text,1,100) from events where role='user' order by ts desc limit 5"
launchctl print gui/$(id -u)/dev.cctrail.ingest | grep -E 'runs|last exit'   # last exit code = 0
```

Then open a **new** Claude Code session and type `/recall <something you worked on recently>`. Sessions that were already open may need a restart to pick up the skill.

If `cctrail` is not found, add `export PATH="$HOME/.local/bin:$PATH"` to the shell profile.

### Optional: name workspaces

By default, a workspace is the first folder under `~` of the session's working directory (`~/acme/api` becomes `acme`). To override, create `~/.cctrail/workspaces.json`:

```json
{ "~/clients/acme": "acme", "~/code/side-projects": "personal" }
```

The longest matching prefix wins. The mapping applies to events ingested after it's created. To relabel old events, rebuild the index (see below).

## Usage

```sh
cctrail search stripe webhook -b                 # hits grouped by session
cctrail search 'retry* NOT test' -w acme --since 7d --role user
cctrail sessions -w acme --since 3d              # recent sessions in a workspace
cctrail timeline 5a8f7fd4                        # map of one session: prompts, /clear, compactions, PRs
cctrail read 48213 -B 4 -A 20                    # verbatim turns around event #48213
cctrail read -s 5a8f7fd4 -A 40                   # last 40 events of a session
cctrail sql "select role, count(*) from events group by 1"
cctrail read 48213 --phi                         # show an event withheld as possible PHI (you, not /recall)
cctrail phi-scan                                 # re-flag every event after editing ~/.cctrail/phi.json
cctrail schema                                   # tables, roles and kinds
```

Search terms use FTS5 syntax: `a b` (both), `"exact phrase"`, `prefix*`, `a OR b`, `a NOT b`, `NEAR(a b, 8)`. Input that isn't valid FTS5 syntax (such as `cal.com`) is automatically quoted term by term. Matching is by keyword with Porter stemming (`retries` finds `retry`), not by meaning, so rephrase when a search misses.

Every read command first runs a quick catch-up ingest. Pass `--no-ingest` to skip it.

In Claude Code: `/recall what did we change in the billing webhook last week`. The skill (`skill/recall/SKILL.md`) is user-invoked only (`disable-model-invocation: true`). It is never loaded unless asked for.

## How it works

```
~/.claude/projects/**/*.jsonl  ──(launchd every 2 min, or any read command)──▶  ~/.cctrail/cctrail.db
                                                                                 ├─ events      (one row per prompt / reply / tool call / ...)
                                                                                 ├─ events_fts  (FTS5 over events.text + events.paths)
                                                                                 ├─ sessions    (derived: workspace, cwd, first/last ts, title, counts)
                                                                                 └─ files       (byte offset reached in each transcript)
```

- **Incremental:** transcripts only grow, so each file's byte offset is stored and only new complete lines are read. A partially written last line waits for the next run. A file that shrinks is purged and re-read.
- **Survives deletion:** if Claude Code deletes a transcript, its events stay in the index.
- **Crash-safe:** each file is ingested in a single transaction together with its offset update.
- **Concurrency:** an `flock` on `~/.cctrail/ingest.lock` prevents overlapping ingests, and WAL mode lets reads run during writes.
- **Format isolation:** the JSONL format is internal to Claude Code and changes between versions. All format knowledge lives in `src/cctrail/parse.py`, and unknown entry types are ignored.

### What gets stored

| role | what it is | full-text indexed |
|---|---|---|
| `user` | what the human typed: prompts, `/commands` (kind `command`), `!shell` (kind `shell`) | yes |
| `assistant` | Claude's visible reply text | yes |
| `tool` | tool calls: Bash command, Edit diff excerpt, Write excerpt, Agent prompt; file paths go in `paths` | yes |
| `result` | tool output, truncated to 600 chars | **no** (stored only) |
| `summary` | compaction summaries | yes |
| `delegated` | prompts Claude wrote for subagents (**not** the human) | yes |
| `subagent` | subagent reply text | yes |
| `meta` | title and name changes (deduplicated), PR links, compaction markers | titles, names, PRs |

Dropped entirely: thinking blocks (speculation, not decisions), system reminders, harness noise (`local-command-stdout`, interrupts, `isMeta` entries), API and bookkeeping records.

**Recall activity is kept out of search.** Without this, every `/recall` would add copies of past messages to the index, and later searches would find earlier searches instead of the original work. These events are stored but not full-text indexed:

- the `/recall` prompt itself
- every `cctrail <command>` shell call
- Claude's text during a recall turn

A recall turn ends at the next user prompt or the first Edit/Write. Verification calls made during recall (`git log`, file reads) stay searchable because they record real state. Hidden events still appear in `read` and `timeline`, and SQL can reach them (`indexed = 0`). The rule lives in `recall_echo()` in `parse.py`. Indexes built before the rule existed are upgraded in place (schema `user_version` 1), and event IDs stay the same.

Separating roles is the main defence against the usual failure of memory systems, where an idea Claude once floated comes back later as "we agreed". The skill tells the agent to treat only `user` messages and executed `tool` calls as facts, to check them against the current code and git history, and to ignore pending decisions.

Note: Claude Code's AI-generated session title is set once and rarely updated, so it is **not** a reliable topic marker. `timeline` uses prompts, `/clear` and compaction markers instead.

## Files

```
bin/cctrail              launcher (runs src/ with no install step; honors $CCTRAIL_PYTHON)
src/cctrail/parse.py     JSONL entry -> normalized events (the only format-specific code)
src/cctrail/ingest.py    incremental ingest, purge-on-truncate, session refresh, lock
src/cctrail/db.py        schema, paths, workspace mapping
src/cctrail/phi.py       possible-PHI screen (patterns, ~/.cctrail/phi.json, rescan)
src/cctrail/cli.py       commands: ingest, search, read, sessions, timeline, sql, phi-scan, schema, stats
skill/recall/SKILL.md    the /recall skill
scripts/install.sh       installer (symlinks, retention setting, backfill, launchd)
tests/test_cctrail.py    unittest suite (no dependencies)
```

Environment overrides: `CCTRAIL_HOME` (default `~/.cctrail`), `CCTRAIL_PROJECTS` (default `~/.claude/projects`), `CCTRAIL_PYTHON` (interpreter used by `bin/cctrail`).

## Maintenance

```sh
tail ~/.cctrail/ingest.log                          # a line is written only when new events arrive
rm ~/.cctrail/cctrail.db* && cctrail ingest         # full rebuild (fast; transcripts are the source of truth)
python3 -m unittest discover -s tests               # run the tests
```

macOS may list the job under System Settings → General → Login Items & Extensions → "Allow in the Background" (as `cctrail` or `sh`). It must stay enabled for background updates. Searches still catch up on their own.

### Uninstall

```sh
launchctl bootout gui/$(id -u)/dev.cctrail.ingest
rm ~/Library/LaunchAgents/dev.cctrail.ingest.plist ~/.local/bin/cctrail ~/.claude/skills/recall
rm -r ~/.cctrail          # deletes the index
```

### Linux

Everything except the launchd step works unchanged. Instead of the plist, add a cron entry:

```
*/2 * * * * $HOME/.local/bin/cctrail ingest --quiet >> $HOME/.cctrail/ingest.log 2>&1
```

## Possible PHI

Sessions on healthcare work can pick up protected health information: a query result pasted into a prompt, a `psql` call's output, an API response with a member record. cctrail flags those events at ingest so `/recall` skips them.

- **What's flagged:** each event's text is screened by `src/cctrail/phi.py`. Reasons are stored in `events.phi` (NULL when nothing was found):
  - `ssn`: a US Social Security number.
  - `dob`: a date next to a date-of-birth label (`DOB: 03/14/1988`, `"date_of_birth": "1990-02-01"`).
  - `record_id`: a member, patient, subscriber, policy, MRN, Medicare or Medicaid number (the label plus an id with at least 4 digits).
  - `record`: two person fields (name, DOB, phone, email, address, member id…), or one person field and one care field (diagnosis, medication, dose, weight, labs…), with real values. JSON, `key: value`, Ruby/Python reprs and query output tables all count. Field names in code, types and schemas (`first_name: string`, `dob DATE`, `first_name: member.first_name`) don't, and neither do obvious test values (`"Test"`, `example.com`).
- **What happens to flagged events:** they stay in the index. `search`, `read` and `timeline` print `[withheld: possible PHI (…)]` in place of their text, and `search` reports how many matches it held back. Session titles that were flagged are left out of `sessions`. Pass `--phi` to see them yourself. The `/recall` skill tells Claude never to pass `--phi`, to add `phi IS NULL` to its SQL, and to point you at a withheld event's id instead of reading it.
- **Your own rules:** add patterns for your own identifiers, or ignore known false positives, in `~/.cctrail/phi.json`, then run `cctrail phi-scan` to re-flag everything already indexed:

  ```json
  { "patterns": { "acme_member": "\\bAM-\\d{6}\\b" }, "ignore": ["\\bsandbox-member\\b"] }
  ```

- **Limits:** this is a screen for structured identifiers, not de-identification. It misses clinical details written as prose with no identifier next to them ("the patient in Ohio on 2.4 mg had nausea"), names on their own, and identifier formats it doesn't know. Tool output is stored truncated to 600 characters, so only what was stored is screened. The flag hides text from `/recall`; it doesn't remove it from the database (see Privacy below).

Existing indexes are upgraded in place on the next run (schema `user_version` 2) and every stored event is screened once. Event IDs stay the same.

## Privacy

The database is a full, searchable copy of every transcript, including anything pasted into a session (credentials, customer data, PHI). It stays local: `~/.cctrail` is mode 700 and the database is mode 600. Nothing is sent anywhere, except that `/recall` places retrieved snippets into the current Claude session's context. Keep `~/.cctrail` out of cloud-synced folders and backups you don't control. Use one index per machine; nothing is shared between machines.

## Roadmap

v1 is the raw event log only. Possible next layers:

- **Per-task index:** split long sessions into task segments, using prompt and topic changes, `/clear` and PRs as boundaries, with short summaries that point back to event IDs.
- **Hot cache:** a small, always-loaded set of frequently needed facts, each linked to the events it came from.
- **Terminal control:** map Ghostty/tmux tabs to sessions with a SessionStart hook, and send prompts to live sessions.
- **Several machines:** query each machine's index from one place.
