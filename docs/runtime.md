# PostgreSQL runtime

Booksys has one operational authority: PostgreSQL 18.6 or later.
Historical SQLite and YAML files remain migration inputs and retained proof.
Preserve original downloads and uncertain-effect journals.

| Image | Role |
| --- | --- |
| `booksys-worker` | Collector pipeline |
| `booksys-library` | Library CLI, HTTP controller and queue workers |
| `booksys-byparr` | Retained browser-session adapter |

`Dockerfile.stack` supplies the application image used by `compose.stack.yaml`.
The controller serves HTTP in its own process.
Collection, intake, metadata, copies and routing use work_items.
PostgreSQL and the single retained pyLoad remain separate dependencies.
`Dockerfile.pyload` adds the NAS guard to the downloader image. `Dockerfile.bdnex` adds the
BDneX service to a separately built upstream image. Neither is a published Booksys package.
The operator builds both from the release commit and tags each build with its own version,
never `latest`. Keep any registry copy private: the pyLoad base image is GPL-licensed and
the release workflow carries no corresponding-source bundle for these two images.
Do not rebuild an existing version tag.

Compose requires explicit images, credentials, qualified NAS mounts and retained
dependency selections. Private DSN files must have mode 0600.
Inspect the selected configuration before any lifecycle action.
Never repeat an uncertain downloader or file write without reconciliation.
Keep recovery copies and proof until the outcome is known.

CI uses a disposable PostgreSQL service and synthetic temporary paths.
Several tests require `BOOKSYS_TEST_PG_DSN_FILE`; they do not all skip when it is absent.
Never point tests at an operator database.
Source publication and image release remain separate from runtime activation.

## Optional reading pilot

The `copies` worker can publish an exact list of committed, classified CBZ
files to a separate reader-facing root. It copies the validated CBZ bytes and
retains the original admission. The worker checks one allowlist item per turn,
with a 30-second delay between reading attempts. A reading failure leaves the
regular copies queue active.

Set these variables on `copies` for the pilot:

- `BOOKSYS_READING_ROOT` selects an existing dedicated writable NFS bind.
- `BOOKSYS_READING_NFS_SOURCE` pins the exact NFS source visible in the
  container's mount table. Qualify the exact path (including any subdirectory)
  before enabling the pilot.
- `BOOKSYS_NAS_WRITER_UID` identifies the writer reported by that NFS export.
  The root and its output directories must deny group and other writes.
- `BOOKSYS_READING_ALLOWLIST` names a read-only JSON file. Use schema `1`
  with an `entries` array of at most 50 objects. Each object has `asset`
  (asset SHA-256), `sha256` (committed CBZ SHA-256) and `target` (exact relative
  path, such as `bd/Buck Danny/T57 - Opération Vektor.cbz`). An empty array
  schedules no write.

Use `python -m library.reading --state <state> --library <admission-root> <asset> ...`
for a read-only preview. With no reading configuration it proposes fresh paths.
With the qualified reading bind configured it includes retained paths.
Check candidate lines for issue, family, source and hash, then approve and pin
the exact entries. The publisher checks the file hash as it stages a copy.
Missing family, ambiguous issue and duplicate selections are withheld. An
existing unmanaged destination requires operator reconciliation.

Reading files live under `bd/<series>/`, `manga/<series>/` and
`comics/<series>/`. The output can be mounted read-only for a reader.
Keep `.booksys/` with the reading root as part of storage recovery. It holds
the publication journal and staging files outside the scanned library roots.
A replacement for the same selected asset keeps its original path. Preserve
any pending entry until its exact target and hash are reconciled.

Omit `BOOKSYS_READING_ROOT` to disable publication. Keep the existing admission
and original-media mounts. This pilot processes only approved entries.
Continuous discovery of reading publications and broader historical release
require separate qualification.
