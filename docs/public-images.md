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

The example also lists upstream Byparr, LinuxServer pyLoad-ng and PostgreSQL
under the `upstream` profile. To start a disposable service, select it by
name, for example `docker compose -f compose.ghcr.example.yaml up byparr`.
Set `BOOKSYS_EXAMPLE_POSTGRES_PASSWORD` before starting the example PostgreSQL.

The upstream Byparr image serves its own API. For the Booksys browser-session
API, build the adapter with
`docker build --platform linux/amd64 -f Dockerfile.byparr -t booksys-byparr:local .`.
The [runtime topology](runtime.md) describes the adapter, the pyLoad guard
and the state and credentials required by `compose.stack.yaml`.

Image licenses differ from the Booksys MIT source license. Read the
[third-party notices](../THIRD_PARTY_NOTICES.md) before redistribution.
