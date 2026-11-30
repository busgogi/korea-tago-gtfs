#!/usr/bin/env bash
# pages.sh — move feed files to and from the gh-pages branch.
#
#   scripts/pages.sh fetch   <dir> <path>...   copy <path> from gh-pages into <dir>
#                                              (missing branch or path: skipped)
#   scripts/pages.sh publish <dir> <path>...   publish <dir>/<path> at gh-pages:<path>
#
# publish keeps every file already on the branch that is not named, so the
# realtime and static workflows publish independently. Each publish replaces the
# branch with ONE parentless commit: the branch never accumulates history, and a
# publish that races another is detected (--force-with-lease) and retried on top
# of the other's result. The working tree and the checked-out branch are untouched.
set -euo pipefail

verb="${1:?usage: pages.sh fetch|publish <dir> <path>...}"
dir="${2:?directory}"
shift 2
remote="${PAGES_REMOTE:-origin}"
branch="${PAGES_BRANCH:-gh-pages}"
ref="refs/remotes/${remote}/${branch}"

fetch_branch() {
  git fetch --quiet --depth 1 "$remote" "+refs/heads/${branch}:${ref}" 2>/dev/null
}

case "$verb" in
  fetch)
    if ! fetch_branch; then
      echo "pages: no ${branch} branch yet; nothing to fetch"
      exit 0
    fi
    for path in "$@"; do
      if git cat-file -e "${ref}:${path}" 2>/dev/null; then
        mkdir -p "$(dirname "${dir}/${path}")"
        git show "${ref}:${path}" > "${dir}/${path}"
        echo "pages: fetched ${path}"
      else
        echo "pages: ${path} not published yet"
      fi
    done
    ;;

  publish)
    export GIT_AUTHOR_NAME="${GIT_AUTHOR_NAME:-github-actions[bot]}"
    export GIT_AUTHOR_EMAIL="${GIT_AUTHOR_EMAIL:-github-actions[bot]@users.noreply.github.com}"
    export GIT_COMMITTER_NAME="$GIT_AUTHOR_NAME" GIT_COMMITTER_EMAIL="$GIT_AUTHOR_EMAIL"
    notice="TAGO GTFS feeds — data (c) 국토교통부 (MOLIT) / TAGO via data.go.kr. Unofficial conversion."
    for attempt in 1 2 3; do
      old=""
      if fetch_branch; then old="$(git rev-parse "$ref")"; fi
      GIT_INDEX_FILE="$(mktemp -u)"
      export GIT_INDEX_FILE
      if [ -n "$old" ]; then git read-tree "$old"; else git read-tree --empty; fi
      for path in "$@"; do
        [ -e "${dir}/${path}" ] || continue
        git rm -r --cached --quiet --ignore-unmatch -- "$path" > /dev/null
        while IFS= read -r -d '' file; do
          blob="$(git hash-object -w "$file")"
          git update-index --add --cacheinfo "100644,${blob},${file#"${dir}"/}"
        done < <(find "${dir}/${path}" -type f -print0)
      done
      git update-index --add --cacheinfo "100644,$(printf '' | git hash-object -w --stdin),.nojekyll"
      git update-index --add --cacheinfo \
        "100644,$(printf '%s\n' "$notice" | git hash-object -w --stdin),README.md"
      tree="$(git write-tree)"
      rm -f "$GIT_INDEX_FILE"
      unset GIT_INDEX_FILE
      commit="$(git commit-tree "$tree" -m "publish $(date -u +%Y-%m-%dT%H:%M:%SZ)")"
      if git push --quiet --force-with-lease="refs/heads/${branch}:${old}" \
           "$remote" "${commit}:refs/heads/${branch}"; then
        echo "pages: published ${commit} ($*)"
        exit 0
      fi
      echo "pages: another publish got there first (attempt ${attempt}); retrying"
      sleep $((attempt * 5))
    done
    echo "pages: could not publish after 3 attempts" >&2
    exit 1
    ;;

  *)
    echo "usage: pages.sh fetch|publish <dir> <path>..." >&2
    exit 2
    ;;
esac
