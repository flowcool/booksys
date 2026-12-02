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
2. Create the stable GitHub release for $tag at the fetched origin/main commit.
3. Find the release.yml run for the exact tag and commit. Watch it with gh run watch --exit-status.
4. Read the worker, library and Byparr image digests from GHCR anonymously. Verify their version and revision.
PLAN
  exit 0
fi
[[ $# == 1 ]] || usage

for tool in git gh python3; do
  command -v "$tool" >/dev/null || fail "Required tool missing: $tool"
done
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

# Read only OCI indexes, manifests and configs, using anonymous GHCR pull tokens.
python3 - "${tag#v}" "$revision" <<'PY'
import hashlib
import json
import sys
from urllib.request import Request, urlopen

version, revision = sys.argv[1:]
accept = "application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json"


def read_index_digest(name):
    with urlopen(f"https://ghcr.io/token?service=ghcr.io&scope=repository:{name}:pull", timeout=15) as response:
        token = json.load(response)["token"]

    def read(kind, reference):
        request = Request(f"https://ghcr.io/v2/{name}/{kind}/{reference}",
                          headers={"Authorization": f"Bearer {token}", "Accept": accept})
        with urlopen(request, timeout=30) as response:
            data = response.read()
            digest = "sha256:" + hashlib.sha256(data).hexdigest()
            if reference.startswith("sha256:") and digest != reference:
                raise SystemExit(f"{name}: digest mismatch for {reference}")
            if kind == "manifests" and response.headers["Docker-Content-Digest"] != digest:
                raise SystemExit(f"{name}: registry digest mismatch for {reference}")
        return json.loads(data), digest

    index, digest = read("manifests", version)
    runtime = [descriptor for descriptor in index["manifests"]
               if descriptor.get("platform") == {"architecture": "amd64", "os": "linux"}]
    if len(runtime) != 1:
        raise SystemExit(f"{name}: expected one linux/amd64 image")
    manifest, _ = read("manifests", runtime[0]["digest"])
    config, _ = read("blobs", manifest["config"]["digest"])
    labels = config["config"]["Labels"]
    if (labels.get("org.opencontainers.image.version"), labels.get("org.opencontainers.image.revision")) != (version, revision):
        raise SystemExit(f"{name}: version or revision label mismatch")
    return digest


for image in ("worker", "library", "byparr"):
    name = f"flowcool/booksys-{image}"
    print(f"ghcr.io/{name}:{version} {read_index_digest(name)}")
PY
