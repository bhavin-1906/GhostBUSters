#!/usr/bin/env bash
# Manage the `data` branch (the flat-file archive) from a workflow.
#   data-branch.sh checkout   -> ./archive is a worktree of origin/data (created empty if missing)
#   data-branch.sh push "msg" -> commit everything in ./archive and push, retrying on races
set -euo pipefail

case "${1:-}" in
  checkout)
    if git fetch --depth 1 origin data 2>/dev/null; then
      git worktree add -B data archive FETCH_HEAD
    else
      git worktree add --orphan -b data archive
    fi
    ;;
  push)
    cd archive
    git config user.name "github-actions[bot]"
    git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
    git add -A
    if git diff --cached --quiet; then echo "nothing new to archive"; exit 0; fi
    git commit -q -m "${2:-archive update}"
    for attempt in 1 2 3 4 5 6; do
      if git push origin HEAD:data; then exit 0; fi
      # Another job pushed first. Files never collide, so replaying on top is safe.
      sleep $((attempt * 5))
      git fetch --depth 1 origin data && git rebase FETCH_HEAD
    done
    echo "could not push archive" >&2; exit 1
    ;;
  *) echo "usage: $0 checkout | push <message>" >&2; exit 2 ;;
esac
