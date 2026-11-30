#!/usr/bin/env bash
# Exercises scripts/pages.sh against a throwaway local remote. No network.
set -euo pipefail

here="$(cd "$(dirname "$0")/.." && pwd)"
pages="$here/scripts/pages.sh"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

git init -q --bare "$tmp/remote.git"
git init -q "$tmp/work"
cd "$tmp/work"
git config user.name tester
git config user.email tester@example.invalid
git remote add origin "$tmp/remote.git"
echo source > source.txt
git add source.txt
git commit -q -m init
git push -q origin HEAD:refs/heads/main
branch_before="$(git rev-parse --abbrev-ref HEAD)"

published() { git --git-dir "$tmp/remote.git" ls-tree -r --name-only gh-pages | tr '\n' ' '; }
expect() {
  if [ "$1" != "$2" ]; then
    echo "FAIL: $3" >&2
    echo "  expected: $2" >&2
    echo "  got:      $1" >&2
    exit 1
  fi
  echo "ok: $3"
}

# fetch before any publish is a no-op
mkdir -p feed
"$pages" fetch feed route_index.json > /dev/null
expect "$(ls feed | wc -l | tr -d ' ')" "0" "fetch with no gh-pages branch does nothing"

# 1. the static job publishes first: only the named files, none of the source tree
echo zip > feed/gtfs.zip
echo idx > feed/route_index.json
"$pages" publish feed gtfs.zip route_index.json > /dev/null
expect "$(published)" ".nojekyll README.md gtfs.zip route_index.json " \
  "first publish holds only feed files"

# 2. the realtime job adds its files and keeps the static ones
mkdir -p feed/city
echo pb1 > feed/vehiclePositions.pb
echo a > feed/city/25.pb
echo b > feed/city/21.pb
"$pages" publish feed vehiclePositions.pb city status.json > /dev/null
expect "$(published)" \
  ".nojekyll README.md city/21.pb city/25.pb gtfs.zip route_index.json vehiclePositions.pb " \
  "second publish overlays without dropping the other job's files"

# 3. republishing replaces a directory wholesale and never grows history
rm feed/city/21.pb
echo pb2 > feed/vehiclePositions.pb
"$pages" publish feed vehiclePositions.pb city > /dev/null
expect "$(published)" ".nojekyll README.md city/25.pb gtfs.zip route_index.json vehiclePositions.pb " \
  "a city no longer built disappears"
expect "$(git --git-dir "$tmp/remote.git" rev-list --count gh-pages)" "1" \
  "gh-pages holds a single commit"
expect "$(git --git-dir "$tmp/remote.git" show gh-pages:vehiclePositions.pb)" "pb2" \
  "latest content is served"

# 4. fetch restores published files; unpublished ones are skipped
rm -rf feed
mkdir feed
"$pages" fetch feed route_index.json state.json > /dev/null
expect "$(cat feed/route_index.json)" "idx" "fetch restores the static index"
expect "$(ls feed | tr '\n' ' ')" "route_index.json " "fetch skips files never published"

# 5. the checkout is left alone
expect "$(git rev-parse --abbrev-ref HEAD)" "$branch_before" "checked-out branch unchanged"
expect "$(git status --porcelain --untracked-files=no | wc -l | tr -d ' ')" "0" \
  "tracked files unchanged"
echo "pages.sh: all checks passed"
