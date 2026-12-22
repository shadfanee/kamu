#!/usr/bin/env bash
# Fail if personal or machine-specific data appears in the repository.
#
#   scripts/check-personal-data.sh --staged    staged changes (pre-commit hook)
#   scripts/check-personal-data.sh --tree      all tracked files
#   scripts/check-personal-data.sh --history   every commit on every branch
#
# Generic patterns (home directories, real-looking email addresses, private
# IP addresses) are built in. Your own patterns (username, real name, ports
# you use, hostnames) must NOT be committed: put one extended regex per line in
#   .git/kamu-personal-patterns      (local; .git/ is never committed)
# or pass them, newline-separated, in $KAMU_PERSONAL_PATTERNS (e.g. a CI secret).
# Patterns are matched case-insensitively.
set -euo pipefail

mode="${1:---tree}"
root="$(git rev-parse --show-toplevel)"
cd "$root"

patterns=$(mktemp)
trap 'rm -f "$patterns"' EXIT
cat >"$patterns" <<'PAT'
/home/[a-z_][a-z0-9_-]*
/Users/[A-Za-z][A-Za-z0-9_-]*
(^|[^0-9])192\.168\.[0-9]+\.([0-9]*[1-9][0-9]*|0([^/0-9]|$))
(^|[^0-9.])10\.[0-9]+\.[0-9]+\.([0-9]*[1-9][0-9]*|0([^/0-9]|$))([^0-9]|$)
(^|[^0-9.])172\.(1[6-9]|2[0-9]|3[01])\.[0-9]+\.([0-9]*[1-9][0-9]*|0([^/0-9]|$))
[A-Za-z0-9._%+-]+@(gmail|outlook|hotmail|yahoo|icloud|proton|protonmail|live)\.[a-z.]+
PAT
local_file="$(git rev-parse --git-dir)/kamu-personal-patterns"
if [[ -f "$local_file" ]]; then grep -v '^\s*\(#\|$\)' "$local_file" >>"$patterns" || true; fi
if [[ -n "${KAMU_PERSONAL_PATTERNS:-}" ]]; then printf '%s\n' "$KAMU_PERSONAL_PATTERNS" | grep -v '^\s*$' >>"$patterns" || true; fi

# Subnets written as x.x.x.0/NN (firewall blocklists) are generic and not flagged.
# Files allowed to mention the generic patterns (this script documents them).
exclude=':(exclude)scripts/check-personal-data.sh'

case "$mode" in
  --staged)  hits=$(git diff --cached -U0 --no-color -- . "$exclude" | grep '^+' | grep -v '^+++' | grep -n -i -E -f "$patterns" || true) ;;
  --tree)    hits=$(git grep -n -I -i -E -f "$patterns" -- . "$exclude" || true) ;;
  --history) hits=$(git log --all -p --no-color -- . "$exclude" | grep '^+' | grep -v '^+++' | grep -n -i -E -f "$patterns" || true) ;;
  *) echo "usage: $0 [--staged|--tree|--history]" >&2; exit 2 ;;
esac

# Check commit metadata too (author and committer emails and names).
if [[ "$mode" == "--history" ]]; then
  meta=$(git log --all --format='%an <%ae> / %cn <%ce>' | sort -u | grep -i -E -f "$patterns" || true)
  if [[ -n "$meta" ]]; then hits+=$'\ncommit metadata: '"$meta"; fi
fi

if [[ -n "${hits//[$'\n ']/}" ]]; then
  echo "Personal or machine-specific data found ($mode):" >&2
  printf '%s\n' "$hits" | head -50 >&2
  exit 1
fi
echo "personal-data check passed ($mode, $(wc -l <"$patterns") patterns)"
