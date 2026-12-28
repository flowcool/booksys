#!/usr/bin/env bash
# Read-only trusted-release gate. Run again immediately before package writes.
set -euo pipefail
destination=${1:?usage: release_preflight.sh DIRECTORY}
mkdir -p "$destination"
[[ "$GITHUB_EVENT_NAME" == workflow_dispatch && "$GITHUB_REPOSITORY" == flowcool/booksys ]]
[[ "$GITHUB_REF" == refs/heads/main ]]
tag=${RELEASE_TAG:?Missing approved release tag}
revision=${RELEASE_REVISION:?Missing approved revision}
[[ "$tag" =~ ^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]]
[[ "$revision" =~ ^[0-9a-f]{40}$ ]]
[[ "$revision" == "$GITHUB_SHA" && "$(git rev-parse HEAD)" == "$revision" ]]
if [[ "$(git rev-parse --is-shallow-repository)" == true ]]; then
  git fetch --unshallow --no-tags origin
fi
git fetch --no-tags origin refs/heads/main:refs/remotes/origin/main
git merge-base --is-ancestor "$revision" origin/main
if git ls-remote --exit-code origin "refs/tags/$tag"; then
  printf 'Existing Git tag: %s\n' "$tag" >&2
  exit 1
else
  [[ $? == 2 ]]
fi
gh api --paginate --slurp 'repos/flowcool/booksys/releases?per_page=100' |
  jq -e --arg tag "$tag" 'all(.[][]; .tag_name != $tag)' >/dev/null
jq -n --arg tag "$tag" --arg revision "$revision" \
  '{tag:$tag,version:($tag[1:]),revision:$revision}' > "$destination/release.json"
