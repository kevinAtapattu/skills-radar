#!/usr/bin/env bash
# Prints both coordination files at session start so Claude always sees partner status.
# Local-only (no network) so it can never hang; always exits 0.
cd "$(git rev-parse --show-toplevel 2>/dev/null || pwd)" || exit 0

echo "=== Skills Radar coordination (follow the protocol in CLAUDE.md) ==="
echo "git user: $(git config user.name 2>/dev/null) | branch: $(git branch --show-current 2>/dev/null)"
echo "Reminder: run 'git fetch origin' and read the partner file from origin/main; this snapshot may be stale."

for f in coordination/kevin.md coordination/goshanraj.md coordination/decisions.md; do
  echo
  echo "----- $f -----"
  git show "origin/main:$f" 2>/dev/null || cat "$f" 2>/dev/null || echo "(missing)"
done
exit 0
