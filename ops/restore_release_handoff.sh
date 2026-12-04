#!/usr/bin/env bash
# Restore the canonical qualification layout from artifacts of the same run.
set -euo pipefail

handoff=${1:?usage: restore_release_handoff.sh DOWNLOAD QUALIFIED RELEASE_JSON}
qualified=${2:?qualification directory must not exist}
release=${3:?release preflight JSON required}

mkdir "$qualified"
mkdir "$qualified/artifacts" "$qualified/sources"
for image in worker library byparr; do
    mv "$handoff/release-input-image-$image" "$qualified/artifacts/$image"
done
cp "$handoff/release-input-qualified-metadata/plan.json" "$qualified/plan.json"
cp "$handoff/release-input-qualified-metadata/manifest.json" "$qualified/sources/manifest.json"
parts=()
for index in 0 1 2 3; do
    parts+=("$handoff/release-input-qualified-$index/source-$index")
done
cat "${parts[@]}" > "$qualified/corresponding-source.tar.gz"
# GitHub retains the input artifacts. Free scratch space before public asset splitting.
rm -- "${parts[@]}"
python3 "$(dirname "$0")/release_sources.py" relocate "$qualified" "$release"
