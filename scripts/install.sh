#!/bin/sh
# Install cctrail for the current user (idempotent; safe to re-run):
#   - ~/.local/bin/cctrail      -> repo launcher
#   - ~/.claude/skills/recall   -> repo skill (symlink, so edits apply immediately)
#   - launchd agent that runs `cctrail ingest` every 2 minutes
#   - initial backfill
set -eu

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="$(command -v python3)"
DATA="$HOME/.cctrail"
LABEL="dev.cctrail.ingest"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

"$PY" -c 'import sqlite3; sqlite3.connect(":memory:").execute("create virtual table t using fts5(x)")' \
  || { echo "python3 at $PY lacks SQLite FTS5" >&2; exit 1; }

mkdir -p "$HOME/.local/bin" "$HOME/.claude/skills" "$HOME/Library/LaunchAgents"
mkdir -m 700 -p "$DATA"
ln -sf "$ROOT/bin/cctrail" "$HOME/.local/bin/cctrail"
ln -sfn "$ROOT/skill/recall" "$HOME/.claude/skills/recall"

# Claude Code deletes transcripts after cleanupPeriodDays (default 30). Keep them,
# unless the user has already chosen a value.
"$PY" - "$HOME/.claude/settings.json" <<'PYEOF'
import json, os, sys
p = sys.argv[1]
s = json.load(open(p)) if os.path.exists(p) else {}
if "cleanupPeriodDays" in s:
    print(f"cleanupPeriodDays already set to {s['cleanupPeriodDays']}; leaving it")
else:
    s["cleanupPeriodDays"] = 3650
    with open(p, "w") as f:
        json.dump(s, f, indent=2)
        f.write("\n")
    print("set cleanupPeriodDays=3650 in", p)
PYEOF

CCTRAIL_PYTHON="$PY" "$ROOT/bin/cctrail" ingest

cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>$ROOT/bin/cctrail</string><string>ingest</string><string>--quiet</string></array>
  <key>EnvironmentVariables</key>
  <dict><key>CCTRAIL_PYTHON</key><string>$PY</string></dict>
  <key>StartInterval</key><integer>120</integer>
  <key>RunAtLoad</key><true/>
  <key>ProcessType</key><string>Background</string>
  <key>LowPriorityIO</key><true/>
  <key>Nice</key><integer>10</integer>
  <key>StandardOutPath</key><string>$DATA/ingest.log</string>
  <key>StandardErrorPath</key><string>$DATA/ingest.log</string>
</dict>
</plist>
EOF

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "installed: cctrail -> $ROOT/bin/cctrail, skill /recall, launchd $LABEL (every 2 min)"
