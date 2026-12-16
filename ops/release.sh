#!/usr/bin/env bash
set -euo pipefail

usage() {
  printf 'Usage: %s vX.Y.Z [--dry-run]\n' "$0" >&2
  exit 2
}

fail() {
  printf '%s\n' "$*" >&2
  exit 1
}

tag=${1:-}
[[ "$tag" =~ ^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]] || usage
repo=flowcool/booksys

if [[ $# == 2 && "$2" == --dry-run ]]; then
  cat <<PLAN
Release plan for $repo $tag
1. Fetch origin/main. Verify HEAD is its ancestor and $tag is absent locally and remotely.
2. Verify GitHub package visibility and authenticated access to the private registry.
3. Create the stable GitHub release for $tag at the fetched origin/main commit.
4. Find the release.yml run for the exact tag and commit. Watch it with gh run watch --exit-status.
5. Check image digests, visibility, version and revision with the GHCR login in REGISTRY_AUTH_FILE.
PLAN
  exit 0
fi
[[ $# == 1 ]] || usage

for tool in git gh python3 skopeo; do
  command -v "$tool" >/dev/null || fail "Required tool missing: $tool"
done
[[ -f "${REGISTRY_AUTH_FILE:-}" ]] || fail "Set REGISTRY_AUTH_FILE to an auth file with a GHCR login."
skopeo login --get-login --authfile "$REGISTRY_AUTH_FILE" ghcr.io >/dev/null ||
  fail "Log in to GHCR before creating a release."

case "$(git remote get-url origin)" in
  https://github.com/"$repo"|https://github.com/"$repo".git|git@github.com:"$repo".git) ;;
  *) fail "origin must point to github.com/$repo" ;;
esac
git fetch --no-tags origin refs/heads/main:refs/remotes/origin/main
revision=$(git rev-parse --verify 'origin/main^{commit}')
git merge-base --is-ancestor HEAD "$revision" || fail "HEAD is not an ancestor of origin/main"

if git show-ref --verify --quiet "refs/tags/$tag"; then
  fail "Local tag already exists: $tag"
else
  [[ $? == 1 ]] || fail "Cannot verify local tag absence: $tag"
fi
if git ls-remote --exit-code origin "refs/tags/$tag"; then
  fail "Remote tag already exists: $tag"
else
  [[ $? == 2 ]] || fail "Cannot verify remote tag absence: $tag"
fi

python3 "$(dirname "$0")/release_images.py" preflight
printf 'Publishing %s at %s\n' "$tag" "$revision"
gh release create "$tag" --repo "$repo" --target "$revision" --generate-notes ||
  fail "Release creation failed or its result is uncertain. Inspect $tag before any retry."

for ((attempt = 0; attempt < 30; attempt++)); do
  run_id=$(gh run list --repo "$repo" --workflow release.yml --event release \
    --branch "$tag" --commit "$revision" --limit 2 --json databaseId \
    --jq 'if length == 1 then .[0].databaseId elif length > 1 then "multiple" else empty end')
  [[ "$run_id" != multiple ]] || fail "Multiple release workflow runs match $tag at $revision"
  [[ -z "$run_id" ]] || break
  sleep 10
done
[[ -n "$run_id" ]] || fail "No release.yml run found for $tag at $revision. Inspect the published release."
gh run watch "$run_id" --repo "$repo" --exit-status

gh release view "$tag" --repo "$repo" --json body --jq .body |
  python3 "$(dirname "$0")/release_images.py" readback "${tag#v}" "$revision"
