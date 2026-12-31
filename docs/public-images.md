# Build Booksys images locally

The public repository provides Dockerfiles for `linux/amd64`. New Booksys
images are private. Public packages are frozen at the last public release.
See the [release history](releases.md#public-release-history).

From the repository root, build the collector and library images and run
their CLI help:

```sh
docker compose -f compose.ghcr.example.yaml run --build --rm worker
docker compose -f compose.ghcr.example.yaml run --build --rm library
```

The example also lists LinuxServer pyLoad-ng and PostgreSQL under the
`upstream` profile. Set `BOOKSYS_EXAMPLE_POSTGRES_PASSWORD` before starting
the example PostgreSQL.

See the [runtime topology](runtime.md) for pyLoad and storage prerequisites.
Configure the [shared solver](operations.md#shared-solver) before collecting.

Image licenses differ from the Booksys MIT source license. Read the
[third-party notices](../THIRD_PARTY_NOTICES.md) before redistribution.
