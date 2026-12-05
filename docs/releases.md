# Private image releases

Booksys publishes three `linux/amd64` images for the maintainer under
`ghcr.io/flowcool/booksys-lab-{worker,library,byparr}`. Each release uses only
its exact `X.Y.Z` image tag. There is no `latest` alias.

## First release

1. Merge the private release workflow before creating the release. In the
   `flowcool` package settings, confirm that the three new names are unused.
   A first push with the workflow's `GITHUB_TOKEN` creates a private package
   and links it to this repository. GitHub does not inherit the public
   repository's visibility. Keep all three packages private.
2. Prepare the new image references and a GHCR pull account with
   `read:packages` for Booksys consumers. Replace the old Byparr `latest`
   reference with the new exact version or digest. Keep the existing deployment
   references for rollback.
3. After the first release, check that each package shows **Private**. Check
   that the deployment account can pull all required digests before rollout.
   Review package access, including inherited permissions and Actions repository
   grants. GitHub warns that forks may gain access when a public repository
   can read a private package. Confirm that access is limited to the intended
   maintainer and release jobs.

See [GHCR first-push visibility](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry#pushing-container-images)
and [package access and visibility](https://docs.github.com/en/packages/learn-github-packages/configuring-a-packages-access-control-and-visibility#about-inheritance-of-access-permissions).

## Publish and verify

Run `bash ops/release.sh vX.Y.Z --dry-run` to see the plan. To publish an
approved stable release, authenticate GitHub CLI and log in to GHCR with
Skopeo. Export `REGISTRY_AUTH_FILE` to the path used by
`skopeo login --authfile "$REGISTRY_AUTH_FILE" ghcr.io`. Run
`bash ops/release.sh vX.Y.Z`. The script watches the exact run and compares
the version tags, registry digests and image labels with the release notes
and commit using that GHCR login.

A published GitHub release triggers the workflow. The workflow verifies that
its numeric tag points to an ancestor of protected `main`. For each image,
a parallel job builds one OCI archive with SBOM and maximum provenance,
runs the existing probes and vulnerability and secret gates, then pushes
that archive by digest. It signs and verifies the digest with keyless Cosign
for the release workflow and tag. It sets the exact version tag and reads it
back with authentication. The last job adds the three verified digests to
the GitHub release notes. The notes job runs only after all image jobs succeed. The manual BDneX lab
workflow accepts these notes or the source manifest from a historical public release.

If a job fails, check the registry and signature for its exact digest before
retrying. Some image jobs can publish even if another fails. Keep existing
version tags intact. If a rebuilt image differs from a published version,
use a new release version after resolving the failure. A failed notes job can
be rerun on its own with the original image results.

## Public release history

Public releases through `v0.2.73` keep their published source assets. The old
public packages `booksys-worker`, `booksys-library` and `booksys-byparr` remain
frozen. The historical source lock and tools are available at the corresponding
release tags. Use the [local build example](public-images.md) for current public use.

## Periodical admission compatibility


The catalogue adds a periodical admission record under `Périodiques`. Existing
catalogue rows keep their format. PostgreSQL uses its existing text columns and
needs no DDL or data conversion. Older readers and copy workers reject the new
status or journal path. Upgrade the catalogue readers and copy workers before
enabling the metadata worker that can emit these records. After the first
periodical copy, keep compatible readers during recovery. A version-tag rollback
alone cannot read the new admission records.

The BDneX service and metadata worker must support the same proposal protocol.
A pre-proposal worker rejects the new decisions.
