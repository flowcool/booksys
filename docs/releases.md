# Image releases and recovery

The release workflow publishes the worker, library and Byparr images as one
qualified set. It does not deploy an application. The workflow runs only for
`release: published`. Branch, PR, schedule and manual validation workflows cannot
publish. Public publication needs the maintainer's separate operation approval.

## Release qualification

Preview a stable release with `ops/release.sh vX.Y.Z --dry-run`. The preview
prints the plan without contacting GitHub or GHCR.

After publication approval and the checks below, run `ops/release.sh vX.Y.Z`
from a Booksys checkout whose HEAD is on protected `main`. The script requires
Git, an authenticated GitHub CLI and Python 3. It refuses an existing version
tag and pins the release to the fetched `origin/main` commit. It waits for the
exact `release.yml` run to succeed and prints the three versioned GHCR index
digests. The anonymous readback checks image metadata and revision labels.
Use the release verification workflow for complete public artifact proof.
If publication or readback fails, inspect the existing release and its run
before taking any recovery action.

Use an exact numeric `vX.Y.Z` tag. Protect tags against replacement and deletion.
The tag must resolve to the checked-out commit and an ancestor of protected
`main`. The workflow rechecks the release ID, published time, draft/prerelease
state, tag and source before publication. The first release is `v0.1.0` with the
GitHub prerelease flag. Its image tag is `0.1.0`. It cannot update `latest`.

Future stable releases update `latest` only when GitHub designates that release
as its latest stable release. Existing aliases must have an older numeric version
label. An older stable release can publish its explicit version without moving
`latest`. The complete immutable set is verified before any alias moves.

The read-only image jobs build once with the pinned BuildKit and SBOM generator.
They export an OCI archive with SPDX SBOM and maximum SLSA v1 provenance. They run
the normal synthetic probes and full vulnerability/secret scans on that artifact.
No registry credentials reach these jobs. Release builds do not consume PR build
caches. Uploaded artifacts keep the exact archive, scan identities, component
inventory, full installed notice files and logs.

The aggregate qualification checks the complete OCI graph, source/revision/version
labels, attestation-to-runtime links and scanner config identities. It requires
the reviewed corresponding-source lock described below. A fixable HIGH/CRITICAL
finding, secret, missing attestation or changed archive blocks publication.

Only the serialized publication job has package write and OIDC rights. It uses
`GITHUB_TOKEN`, never a registry PAT. Source assets need narrowly scoped contents
write rights. Skopeo copies the tested OCI archive with `--all --preserve-digests`.
It never rebuilds or converts through Docker archives. A complete OCI round trip
checks every layer, config and attestation after upload. Cosign signs each index
digest and verifies the exact identity:

```text
issuer: https://token.actions.githubusercontent.com
identity: https://github.com/flowcool/booksys/.github/workflows/release.yml@refs/tags/vX.Y.Z
```

The source artifacts upload before the images. The release API must read back
their exact SHA256 digests. The workflow refuses existing version tags and source
assets. Registry authentication failures, transport errors and ambiguous reads
stop the operation. Only explicit manifest/name-unknown registry responses mean
absence. Actual GHCR permissions, signature issuance, package visibility and
anonymous pulls/downloads require public-operation proof.

## Corresponding-source lock

The workflow deliberately refuses a release without `release/sources.lock.json`.
`release/sources.example.json` is an incomplete format example. It cannot qualify
a release. Do not rename the example and treat it as a source audit.

Generate inventories from each exact final image with `ops/release_inventory.py`.
Retain its full output under each lock image's `inventory`. For every inventory
ID and each non-package binary, add exactly one `components` entry:

```json
{"id":"dpkg:example","license":"GPL-3.0-or-later","sources":["example-1.2-source"]}
```

An individually justified exclusion instead has `exclusion`, `license` and
`rationale` fields. No inferred SPDX finding or blanket System Library exclusion
replaces review. `reviewed_non_package_components` lists additional reviewed IDs,
such as the browser build, standalone Python distribution, uv/uvx and bundled
native libraries in wheels. Every ID must have component coverage. Image-owned
filesystem paths identify installed binaries; they are not operator paths.

Each `sources` record has an immutable HTTPS URL and independently verified
SHA256. Debian/Ubuntu records point to the exact source version's `.dsc` file.
They also have `package` and `version` fields matching its Source/Version fields.
The assembler downloads that control file and every referenced source/patch
archive and verifies SHA256 and sizes. For example:

```bash
python3 ops/release_sources.py fetch-dsc HTTPS_DSC_URL VERIFIED_SHA256 SOURCE_DIRECTORY
python3 ops/release_sources.py assemble release.json artifacts sources release/sources.lock.json
python3 ops/release_sources.py prepare release.json artifacts sources > plan.json
```

Source downloads use four workers (configurable from one to eight). Components
remain in lock order. SHA256 and DSC package/version/size checks still apply to
every source, including cached bytes. A mismatched cache entry fails closed and
is retained; it is never silently replaced. OCI graph and inventory checks stay
bound to the current candidate.

`release-source-cache.yml` warms the download cache on protected `main` only
when the source lock changes or through an explicit manual run. It has read-only
repository permissions and cannot publish images. Run it once after installing
this workflow. The warmer may restore a previous main cache and reverify its
content while downloading missing sources. It saves the result under the exact
current lock hash. Tags restore the default-branch cache by exact lock hash.
Cache misses use ordinary verified downloads. No cache entry contains credentials.

The assembler logs source download and bundle timings and byte counts to
stderr. Qualification uploads the plan and source manifest, plus four transfer
parts for the corresponding-source archive. The publication job downloads
those parts and the original three image artifacts from the same run in
parallel. It restores the whole archive and checks its SHA-256, the manifest,
and all three original image archives against the qualified plan before any
public write. These transfer parts do not set the public source asset layout.
Use the Actions step timings to compare the internal transfer before and after
this change.

The bundle also contains the exact Booksys Git revision, Dockerfiles, lockfiles,
adapters and build instructions, image notice archives and an image-to-source
manifest. Keep upstream license files intact. Review the browser source against
its installed build metadata, Python against its actual distribution, and native
wheel libraries against exact vendored versions. Version labels or upstream URLs
alone cannot prove that source correspondence. See [redistribution](redistribution.md).

Publish `corresponding-source.tar.gz` and `manifest.json` beside the binaries;
above 2 GiB minus 1 MiB, the normal workflow publishes numbered parts of at most
1792 MiB and a manifest copy with each part's URL, size and SHA256, the whole
archive's size and SHA256, and the ordered reassembly command.
GitHub limits each release asset to less than 2 GiB. For the initial v0.1.0, the
retained archive exceeds that limit. `release-recovery.yml` reuses the original
qualified run 43171690522 and its three exact OCI archives. It splits the same
source archive into two bounded parts. `manifest.json` retains the full source
ledger and records each part's size/SHA256 and the original whole archive SHA256.
Concatenate the parts in their recorded order to recover that exact archive.
The recovery signer identity is
`https://github.com/flowcool/booksys/.github/workflows/release-recovery.yml@refs/heads/main`.
Verification also pins its exact reviewed control commit with
`--certificate-github-workflow-sha`. The retained build provenance still names
the original source revision; the recovery workflow does not build images.
Keep them available for the applicable license period. Package descriptions and
release notes must point directly to these source assets. Actual anonymous source
and image downloads are part of release acceptance, after package visibility is
explicitly configured. New personal packages may initially be private.

For the initial prerelease, create the three immutable packages, verify their
digests and signatures, then set each package to Public in its GitHub Package
settings. GitHub's supported visibility control uses that web interface. This
expected private intermediate state is separate from a failed registry write.
Do not substitute authentication success for a public pull.

After that change, dispatch `release-verification.yml` from protected main with
the exact source revision and the `sha256:` digests of `manifest.json` and
the original whole `corresponding-source.tar.gz`, plus the reviewed recovery
signer workflow commit. The read-only
workflow streams and hashes the public sources without credentials. Its three
ephemeral jobs use an empty registry auth file, verify the original release's
recovery keyless identity and control commit, pull each exact graph, check
SBOM/provenance and run the existing
synthetic image probes. The existing validation helper also scans each downloaded
artifact. This check binds the public retrieval to the qualified image. The jobs
retain reports only, without downloading image archives to the operator's host.
This verifier does not change the source revision or publish any artifact.

## Failed or uncertain publication

Preserve the workflow artifacts and `release-journal.json` before any recovery.
The journal records the intended operation before each write. An error after that
point means uncertain outcome, even if the client reports failure. It records the
original error and never automatically resends that write. Keep the exact original
archives and source bundle; do not rebuild as a recovery method.

1. Freeze new releases. Download the original image artifacts, all
   `release-input-qualified-*` artifacts and the publication journal from the exact
   run into a fresh directory. Revalidate the release and source tag. Keep the
   download directory intact by copying it to scratch before running
   `bash ops/restore_release_handoff.sh SCRATCH QUALIFIED release.json > plan.json`.
   For older runs that retained a single `qualified-release` artifact, use
   `python3 ops/release_sources.py relocate DIRECTORY release.json > plan.json`.
2. Run `python3 ops/release_images.py reconcile plan.json > reconciliation.json`.
   This is read-only. It reads all version digests, current aliases, source-asset
   digests and keyless signatures. Stop on uncertain reads or conflicting digests.
3. Review exact matches, absences, pending journal operation and alias changes.
   Record the recovery operation's commands, targets, approval and readback.
   Never delete or replace an uncertain version or source asset.
4. An explicitly approved `publish plan.json NEW_JOURNAL --resume` can retain
   matching versions and source assets and fill absent versions. It checks source
   assets by exact digest, rechecks whole graphs and verifies all signatures.
   To retain the original release workflow identity, set repository variables
   `RELEASE_RECOVERY_RUN_ID` and `RELEASE_RECOVERY_REVISION` to the approved original
   run ID and full source SHA. Then rerun only its failed publication job. It
   downloads the original qualified artifacts and enables recovery only on a
   later attempt of that exact run and SHA. Clear both variables after recovery.
   Do not rerun successful qualification/build jobs. A new local keyless identity
   cannot satisfy the release workflow identity.
5. For a partial stable promotion, all three immutable versions must still verify.
   Reconcile aliases individually and resume only from these verified digests.
   Stable alias writes are not atomic across packages. Preserve the previous
   alias digests in the journal. Stop on any new uncertainty.

A later release rollback selects a retained known-good digest. It does not
restore application data. Keep images, source bundles and proof. Reverting local
workflow changes does not retract already public source or images.

## Mechanism references

- [Pinned Skopeo copy semantics](https://github.com/podman-container-tools/skopeo/blob/v1.18.0/docs/skopeo-copy.1.md)
- [Docker build attestations](https://docs.docker.com/build/metadata/attestations/)
- [Pinned BuildKit SLSA options](https://github.com/moby/buildkit/blob/v0.34.2/docs/attestations/slsa-provenance.md)
- [Cosign container signing](https://docs.sigstore.dev/cosign/signing/signing_with_containers/)
- [GitHub package access and visibility](https://docs.github.com/en/packages/learn-github-packages/configuring-a-packages-access-control-and-visibility)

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

## Before publishing a release

Check these before creating the GitHub release; each one has already cost a failed publication.
- The corresponding-source bundle may exceed the 2 GiB release-asset limit: the workflow now splits it into numbered parts, and the verifier accepts any number of parts.
- Debian packages are pinned to exact versions in the Dockerfiles and in `release/sources.lock.json`; a security update removes the old version from the archive. Rebuild one image locally the same day and refresh the pins, the lock entry (URL and sha256 of the `.dsc`) and `third_party/native` notices if apt cannot find a pinned version.
- Run the image validation locally (`ops/validate_image.sh`) for the three images; probes must follow the current runtime.
- Image probes must decode a synthetic RAR and a PDF through the worker decoder.
- Check that the `ghcr.io/flowcool/booksys-*` packages are readable by the hosts that pull them.
- Before creating the release, check that every `.dsc` URL in `release/sources.lock.json` answers 200 (about 330 URLs, two minutes with `curl -sIL`). A 502/503 from `launchpadlibrarian.net` during `qualify` is an upstream outage: nothing is published, so rerun only the failed job (`gh run rerun RUN --failed`) once the four Launchpad URLs answer in under 10 s. Never delete or replace the tag; a lock change needs a new version.
- Create the release as stable (not a prerelease) only when `latest` should move.
