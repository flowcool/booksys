# Private image releases

Booksys publishes two `linux/amd64` images for the maintainer under
`ghcr.io/flowcool/booksys-private-{worker,library}`. Each release uses only
its exact `X.Y.Z` image tag. There is no `latest` alias.

## First release

1. In the `flowcool` package settings, confirm that the two new names are
   unused. Initialize each name by copying the corresponding already public
   v0.2.83 index by its digest to the new package's `bootstrap` tag. Use
   `skopeo copy --all --preserve-digests` with a GHCR write login. The image
   source label links the package to this repository. Keep the bootstrap tag for
   the visibility check. Use numeric release tags for deployment.
2. Prepare the new image references and a GHCR pull account with
   `read:packages` for Booksys consumers. Use exact version tags or digests.
   Keep the existing deployment references for rollback.
3. Before the first release, check that each package shows **Private**. Check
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
`bash ops/release.sh vX.Y.Z`. The script requires private package metadata,
authenticated bootstrap access and an explicit anonymous denial before it
dispatches qualification. It watches the exact run and compares the version tags,
registry digests, visibility and image labels with the release notes and commit.

A manual dispatch supplies a numeric tag and the exact commit from protected
`main`. The workflow rejects an existing Git tag or release. For each image,
a parallel job builds one OCI archive and runs the native probes, vulnerability
gate and secret scan. It verifies private bootstrap access, then pushes the
tested archive by digest. The tags job checks both image digests, revision and
version labels, and existing tags before any version tag write. It reads back
each tag before the final job creates the stable GitHub release with the
verified digests in its notes. The manual
BDneX lab workflow accepts these notes or the source manifest from a historical
public release.

If a tag write fails, rerun the failed jobs to complete the set from the saved
digests without rebuilding images or rewriting matching tags.
If the GitHub release write has an uncertain result, check the exact tag and
release before retrying. Do not start a new build for a version with saved
qualified digests.

## Public release history

Public releases through `v0.2.73` keep their published source assets.
Historical Byparr image references remain at their published versions. The
public packages `booksys-worker`, `booksys-library`, `booksys-byparr` and
`booksys-lab-{worker,library,byparr}` remain frozen. The historical source lock
and tools are available at the corresponding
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
