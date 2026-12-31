# Image validation

Validation uses GitHub-hosted runners and read-only repository tokens. It does
not log into a registry, publish an image or access an installation. PRs,
`main` pushes, manual validation and the weekly run use the same image workflow.
CI runs all image checks on each validation run. The required check needs all jobs to succeed.

Install the locked dev environment with `uv sync --locked --extra dev`.
The workflow declares Python 3.14. The application minimum remains Python 3.11.
Worker tests use synthetic responses, including loopback HTTP servers.
The library test job explicitly installs Node and native archive/PDF tools.
Missing Node fails the actual JavaScript tests.
No hoster, downloader or real browser session is a test prerequisite.

## Retained artifact boundary

Build one `linux/amd64` OCI archive with a `docker-container` Buildx builder:

```sh
revision=$(git rev-parse HEAD)
docker buildx build --builder validation --platform linux/amd64 \
  --file Dockerfile --label org.opencontainers.image.source=https://github.com/flowcool/booksys \
  --label org.opencontainers.image.revision="$revision" \
  --output type=oci,dest=tmp/worker.oci.tar .
bash ops/install_validation_tools.sh tmp/validation-tools
PATH="$PWD/tmp/validation-tools:$PATH" bash ops/validate_image.sh \
  worker tmp/worker.oci.tar "$revision" tmp/worker-proof
```

Create the local builder first with
`docker buildx create --name validation --driver docker-container`.
Local prerequisites are Docker 29.9 with its containerd image store and Buildx,
Python 3.11+, curl, tar and sha256sum. CI sets up the same Docker version and
containerd image store explicitly. Tool downloads have fixed versions
and SHA256 checks; update both together against the upstream release.

The helper verifies source labels and the executable OCI config digest. Docker
loads the OCI archive directly. The loaded manifest digest must equal the
retained manifest digest before a probe can start. The original
archive stays intact for promotion by digest. Docker loads a separate copy for
the probes.

The probes run without external network access, host mounts, capabilities or a
writable root filesystem. Each probe uses bounded memory and process count and
a temporary filesystem. The worker probe checks CLI startup, the PostgreSQL
client, provider spacing and synthetic RAR/PDF and cover processing. The
library probe checks the native reader tools, barcode detection and synthetic
CBZ conversion. The offline unit tests cover the shared solver with loopback
HTTP fixtures.

## Security proof

Trivy scans the extracted OCI layout. It does not accept OCI tarballs as input.
The scan image ID must match the OCI config digest. No conversion or rebuild
occurs. `vulnerabilities.json` retains all known
findings, including unfixed findings. `secrets.json` retains the secret scan.
The gate blocks every secret finding and HIGH/CRITICAL vulnerability with an
available fix. Scanner failures also fail validation. No repository ignore file
or blanket exception is consumed. Any exception requires a separate approved
finding, exact digest, rationale, expiry and follow-up.

`identity.json` binds these reports to the archive checksum, executable manifest,
config digest, platform and source revision. Docker 29.9 with containerd reports
the manifest digest as its image `Id`; Trivy reports the config digest as
`Metadata.ImageID`. The helper checks both against the original OCI archive.
Docker-archive conversion can change the manifest digest, so it is not used.
Logs and image inspection are retained
with the reports, including on a gate failure. CI retains reports for 14 days;
release proof needs its own durable retention. Local proof belongs in ignored
`tmp/` or an external evidence directory. Containers use `--rm`; evidence is in
files. Image artifacts and retained proof are not automatically removed.

GitHub workflow execution and registry publication require separate observed
evidence. Local validation proves only the recorded local artifact.

References: [Docker OCI exporter](https://docs.docker.com/build/exporters/oci-docker/),
[GitHub secure Actions](https://docs.github.com/en/actions/reference/security/secure-use),
[Trivy image inputs](https://trivy.dev/docs/latest/target/container_image/).

## Library image inputs

Use the same build commands with `Dockerfile.library` and distinct archive paths.
The image keeps its pinned Python 3.14 base.
The release workflow qualifies the worker and library OCI archives. Treat a
local Dockerfile source-path check as a prerequisite to the image probes.
