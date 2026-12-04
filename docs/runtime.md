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

A reviewed exact list can include one identified integral per series.
Preview with `--include-integrals`. The current CBZ and its admission must
verify. A validated original name must carry a `#INT` or `#INTnnn` marker.
A conflicting numbered original, conflicting integral ordinals or an
unresolved alternate copy holds the integral for review. The file is copied
whole as `Intégrale [ordinal] [- title].cbz`, beside numbered issues.
The integral has its own retained identity and path. A second integral for
the same series requires review. Continuous publication remains limited to
numbered issues.

## Continuous reading publication

After the pilot is settled, keep the same reading bind, NFS source and writer
UID on `copies`. Remove `BOOKSYS_READING_ALLOWLIST` and set
`BOOKSYS_READING_SINCE` to an explicit UTC date and time, for example
`2026-12-04T12:00:00Z`. The two modes are mutually exclusive.
Set the cutoff no earlier than activation of the worker version that records
`committed_at` on admission journals. The cutoff applies to the terminal
admission transaction time. An operation that started before the cutoff and
committed after it can qualify. Journals that predate this timestamp are
excluded. Keep the same cutoff on restart.

Every 30 seconds the worker checks up to 64 recent ordinary copy completions
from the last five minutes and sweeps up to 64 admission keys for missed
completions. Each turn processes at most one reading job before returning to
ordinary copy admission. The current committed admission operation ID fences
the reading work in PostgreSQL. A restart restarts the bounded sweep and
reuses queued work and the filesystem journal. After an interruption,
reconcile the retained exact path and hashes before the next write.

New and revised validated Bookys or Telegram acquisitions can qualify.
Original-only external files from the historical collection need an approved
batch. A revision of a file already selected in reading keeps its stable path,
including a file selected by the pilot. Keep the output on the qualified NFS
bind. A reader that edits or removes files needs write access to its library
roots. Keep `.booksys/` outside the reader mounts.

Inspect `work_items` with `stage='reading'` and the selected cutoff in
`method`, and `work_events` for the same stage. An external file change or a
missing file pauses the affected publication. An ambiguous copy can exhaust its
attempts. Storage unavailability defers reading while admission remains active.
Omit `BOOKSYS_READING_ROOT` to
stop reading writes and preserve its journal. Reconcile any pending output
before changing the cutoff or switching mode.

## External changes to reading files

A bounded scan records an absent finalized copy after checking the expected
NFS mount. This pauses the affected publication. A pending initial copy and
an unavailable mount cannot confirm a removal. A moved file at a different
path stays unmanaged. The pilot moves to the next listed file and revisits
the paused entry. Returning the expected bytes to the recorded path allows
that publication to proceed.

Use the qualified writer and an exact asset, current reading SHA-256 and
relative target to confirm an intentional removal. This command records the
decision in `.booksys/reading-absences.yaml`. Later admission revisions for
the same issue keep the removal.

```sh
python -m library.reading --state "$STATE" --library "$LIBRARY" \
  --confirm-removal "$ASSET" "$PUBLISHED_SHA256" "$TARGET"
```

A changed file blocks an ordinary update. After Komga removes duplicate pages,
an explicit import verifies the original and corrected versions with the
bounded Booksys CBZ reader. Retained pages keep their names, bytes and order.
Each removed page must have an exact duplicate still present in the same
book. Non-page content must match. Edits that remove a page duplicated only
in another book need a different proof.

```sh
python -m library.reading --state "$STATE" --library "$LIBRARY" \
  --import-edit "$ASSET" "$PUBLISHED_SHA256" "$CORRECTED_SHA256" "$TARGET"
```

The import keeps a checked copy under `.booksys/edited/` and records its
provenance in `.booksys/reading-edits.yaml`. It keeps the original admission
and the public file intact. Later admission revisions leave the approved edit
in place. Komga keeps its own metadata and reading progress. Booksys and Komga
do not share a writer lock. Schedule external edits away from simultaneous
Booksys replacements of the same files.
