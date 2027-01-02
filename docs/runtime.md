# PostgreSQL runtime

Booksys has one operational authority: PostgreSQL 18.6 or later.
Historical SQLite and YAML files remain migration inputs and retained proof.
Preserve original downloads and uncertain-effect journals.

| Image | Role |
| --- | --- |
| `booksys-worker` | Collector pipeline |
| `booksys-library` | Library CLI and queue workers |

`Dockerfile.stack` supplies the application image used by `compose.stack.yaml`.
Collection, intake, metadata, copies and routing use work_items.
PostgreSQL, the single retained pyLoad and the [shared solver](operations.md#shared-solver)
run as separate dependencies.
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

## Reader policy changes

Discovery queues up to 100 direct external origins per intake pass. It queues
only rejected or pending origins with a recorded reader policy or decoder
readiness that differs from the current setup. For older results, discovery
uses the recorded reader policy when the validation policy is absent. A
missing decoder baseline alone does not trigger a retry.

The regular intake worker reads the recorded file and checks the Telegram
receipt when present. It saves the outcome and the reader inputs it used.
Discovery keeps one intake item per origin and skips items already scheduled
for the current setup. The policy retry does not walk the originals share or
replay receipt pages. Tracked downloader packages retain their own intake
discovery and retry rules.

Keep discovery and intake on the same reader policy and decoder setup.
During a rolling policy change, pause old intake workers before discovery
uses the new policy. Check `work_items.state` for queue progress. Use the
origin's `availability`, `reader_policy` and `reason` to confirm validation.

## Continuous reading publication

The `copies` worker publishes committed, classified CBZ files to a separate
reader-facing root. It retains the private admission and the publication receipt.
A reading failure leaves the regular copies queue active.

Set these variables on `copies`:

- `BOOKSYS_READING_ROOT` selects an existing dedicated writable NFS bind.
  Omit it to disable publication.
- `BOOKSYS_READING_NFS_SOURCE` pins the exact NFS source visible in the mount table.
- `BOOKSYS_NAS_WRITER_UID` identifies the writer reported by the NFS export.
  The root and its output directories must deny group and other writes.
- `BOOKSYS_READING_SINCE` sets the cutoff as an explicit UTC date and time,
  for example `2026-12-04T12:00:00Z`.

Use `python -m library.reading --state <state> --library <admission-root> <asset> ...`
for a read-only preview. With no reading configuration it proposes fresh paths.
With the qualified reading bind configured it includes retained paths.
Use `--include-integrals` to preview an integral. Keep the reading root and its
`.booksys/` recovery artifacts. The [publication receipt table](operations.md#reading-publication-table)
is in PostgreSQL.

For an approved historical standalone or integral outside the continuous
source scope, use one exact manifest with at most 50 entries. Each entry
must give the asset SHA-256, current committed admission operation, CBZ
SHA-256 and exact reading target. Use schema 1 with an `entries` array of
objects with fields `asset`, `operation`, `sha256` and `target`.
The historical standalone requires an accepted standalone series proof or
an explicit qualified standalone name. A catalogue album with no number
alone does not qualify for this exact historical operation.

Preview the complete manifest with the current copies role's state, private
library and reading mount.

```sh
python -m library.reading --state <state> --library <admission-root> \
  --exact-manifest <approved.json> --manifest-sha256 <approved-sha256>
```

After approval of the exact manifest and live operation, add `--apply-exact`
to the same command. It uses the existing copy and reading locks and the
publication journal. It does not schedule another worker or change the
continuous source scope. A pending metadata task, conflicting copy, changed
admission, changed target or uncertain receipt stops the command. Completed
receipts for the same asset and approved target do not cause another copy.
Check the journal after any interrupted execution before deciding to resume.
The command emits each complete receipt and its published SHA-256 before
starting the next entry. A failed entry identifies its asset. An adult
copy can have a different published digest because the normal publisher sets
its required ComicInfo rating.

Set the cutoff no earlier than activation of the worker version that records
`committed_at` on admission journals. The cutoff applies to the terminal
admission transaction time. An operation that started before the cutoff and
committed after it can qualify. Journals that predate this timestamp are
excluded. Keep the same cutoff on restart.

Set `BOOKSYS_READING_BACKFILL=1` to also publish committed admissions from
before the cutoff, including journals without `committed_at` (historical
backfill, Florent 2026-12-05). All other rules stay the same: source scope,
family, reading naming rules, duplicate and review holds, issue identity, the
publication journal and the pause. The normal sweep finds these admissions.
Reading v4 rechecks unfinished work. It reopens earlier failures when the
admission or policy changes, when family was unconfirmed, or when an identified
work has no number and failed the earlier number or series check. The external
historical collection stays out. Unset the setting or set `0` and restart to
stop. Published files and the journal stay.
Any other value stops reading publication at startup.

Reading and private retirement check changed inputs before the next sweep
page. Reading discovery holds work while its metadata is ready, claimed or
waiting. A hold does not consume an attempt.
Startup and policy changes start a bounded catch-up pass. After catch-up,
each sweep checks up to 64 keys every five minutes for missed changes.
Reading also checks up to 64 recent ordinary copy completions on each sweep page.

### Overlap private copies and reading

Set `BOOKSYS_COPIES_SPLIT=1` on the existing `copies` role with a reading root.
Keep one replica. The default is `0`. One process admits private copies.
A second process handles publication and retirement in sequence.
Only publication can overlap a private copy. Both retirement paths wait
for the current private step before claiming work. Admission and publication
of the same asset share a lock bucket through commit and receipt recovery.
Keep the existing private publication lock and reading journal lock.

The supervisor updates the copies heartbeat with the older of two worker pulses.
If either process exits, the supervisor stops its peer and exits with an error.
The container restart policy owns recovery. A normal stop gives both workers
up to 20 seconds to finish. A restart preserves claims and operation journals.
An abandoned private claim expires after 3,610 seconds.
Allow memory for both processes and concurrent file buffers before activation.
To roll back, set `BOOKSYS_COPIES_SPLIT=0` and recreate only the copies role.
Both modes use the same schema and journal format.

The worker starts new reading steps for up to 120 seconds per pass.
Set `BOOKSYS_READING_PASS_SECONDS` on `copies` to a positive integer in seconds
to change the budget. The current step keeps its own deadline. In single-process mode, copy admission
and retirement get a turn between passes. If reading is idle or deferred,
the worker waits 30 seconds before trying reading again.
The current committed admission operation ID fences the reading work in
PostgreSQL. A restart restarts the bounded sweep and reuses queued work and
the filesystem journal.

The first publication of a validated Bookys or Telegram acquisition can qualify.
Original-only external files from the historical collection need an approved
batch. Keep the output on the qualified NFS bind. Keep `.booksys/` outside the
reader mounts. Give the reader write access to its library roots when it manages
published files.

Inspect `work_items` with `stage='reading'` and the selected cutoff in
`method`, and `work_events` for the same stage. Storage unavailability defers
reading while admission remains active. Omit `BOOKSYS_READING_ROOT` to stop
reading writes and preserve its journal.

## External changes to reading files

Booksys stages and verifies the first reading CBZ in `.booksys/` on the same
filesystem, syncs its bytes and publishes it through an exclusive hard link.
Komga owns the published file and its catalogue. Booksys can [replace a matching scan](reader-selection.md)
and keeps the old file. A move, edit or deletion in Komga
requires no Booksys step. Keep the publication record even when the file is gone.

If the worker stops after recording an initial link attempt, keep that record
and any staged file for recovery. The journal cannot tell whether the link
never appeared or Komga has already removed it. Booksys continues with other
files and does not retry the ambiguous link. After an interrupted replacement,
the reading worker restores the retained old file and clears the pending flag
at its next step. A later choice can replace the file again.

## Reading names and retained relocation maps

Booksys uses the names in [specification 0003](specs/0003-work-identification-and-metadata.md#reading-names).
The accepted BD or Manga number gives the volume. The accepted Comics number
gives the issue. Use the volume form for a sole Comics issue under `adult/`.
The accepted periodical file evidence gives the issue. Rule B in spec 0003
allows an accepted Bedetheque album without a number under `_oneshots/`.

Set `BOOKSYS_READING_NAME_PROOFS` to a read-only JSON file when an operator has
verified extra evidence. Use `{"schema":1,"assets":{}}` as its envelope. Key
`assets` by asset SHA-256. Give each entry a non-empty `reference` that identifies
the evidence. Use `year` for the verified run start, string `volume`, `issue`
or `chapter` for independent numbers, string `month` in YYYY-MM for a qualified
periodical, or `standalone: true` for a proven standalone. Use no other fields.
Keep the accepted primary number and file classification. A contradictory
proof holds the publication. Keep the approved file available for later issues.
Mount the approved file read-only in the copies container. Point the variable
to that in-container path. The file adds naming evidence for the exact asset;
it cannot change the accepted primary number or catalogue identity.
Published periodicals retain their private admission files. Automatic private
retirement still applies to classified book admissions only.

Set `BOOKSYS_SERIES_BLOCKS_FILE` to a read-only YAML file to block series on
arrival. See [blocked series](operations.md#blocked-series).

Keep both historical relocation journals under `.booksys/`.
Require `phase: complete` or `phase: rolled-back` in each existing journal before upgrading.
Keep the original reader-facing files and recovery proof.
Use `reading/adult/` and `reading/hentai/` as separate Komga library roots.
Use `reading/hentai/` for adult chapters.

The publication ledger keeps its asset, issue and original path reservations.
Its SHA-256 records the current bytes installed by Booksys. The historical
relocation journal reserves verified effective paths and issue aliases. Its
hashes describe the relocation at that time. The ledger is the PostgreSQL table
`reading_publications`. It also has the fallback key of each qualified name and
the effective path and alias of each moved comic. Keep both relocation journals.
Before a downgrade to a release without this table, run the
[export](operations.md#return-to-an-older-release).
Private retirement keeps its sealed original handoff and uses the current
publication SHA-256 for new handoff checks. See the [historical hash repair](operations.md#repair-historical-adult-reading-hashes).

## Automatic retirement of private reading CBZs

Use the configured `copies` environment and its existing reception, private
library and reading mounts. The publications come from the
[reading publication table](operations.md#reading-publication-table).
The continuous copies worker queues one retirement per classified admission
with a finished reading publication. A bounded replay of the publication
journal recovers missed obligations after restart. Each retirement verifies
the original and reconstructs the exact private CBZ before it records the seal
and removes the private payload. Pending or failed retirement stays separate
from publication. Use the `reading-retire` work items and diagnostics to
find a failure. The worker preserves an explicitly restored admission.
Retirement and copies take turns. Retirement waits 10 seconds at most for a
long copy, then publication continues and retirement tries again later.

For a targeted operator action, give the command the exact asset SHA-256,
current admission operation ID and current private CBZ SHA-256. If the
published SHA-256 differs, pass it explicitly with `--published-sha256`.
Both hashes must match their respective records for the same asset.

```sh
python -m library.reading_retirement --state STATE --reception RECEPTION --library LIBRARY preview ASSET OPERATION SHA256
```

Preview is read-only. It checks the completed handoff, current operation,
private files and original. Its result is provisional. The explicitly approved
`retire` action checks the same inputs under lock, reconstructs the exact CBZ
in private scratch space, and moves the admitted CBZ to private recovery.
Hold any asset with a pending handoff, unavailable original, or different
reconstruction hash. Keep the fiche in the admission directory.

Use `restore` with the same arguments while that admission is current.
Before reclaim, it moves the retained CBZ back. After reclaim, it reconstructs
the exact CBZ from the original in private scratch space. It records a restore
intent before putting verified bytes at the original private path. Keep the
receipt and seal. An interrupted restore can resume from that proof. A later
`retire` reports the restored state. A later `reclaim` refuses restored bytes.

Use `reclaim-preview` to report the retained file's allocated bytes. Use
`reclaim` only with separate approval for irreversible removal. The command
repeats exact reconstruction in private scratch space before it seals the
receipt and unlinks the retained CBZ. A retry can verify a completed reclaim
from the seal. A missing file without that seal fails verification. The
reported payload bytes are logical bytes. Storage snapshots may retain blocks.
Use `rebuild-check` to verify exact reconstruction again in private scratch
space after reclaim. The `retire-and-reclaim` command uses one exact
reconstruction for an active private CBZ and records both the receipt and
seal. The automatic queue uses this command's operation.

After retirement, the admission remains a historic record. Later metadata
improvements stay in the catalogue. They do not create another private CBZ.
These commands do not inspect or change the reader-facing file.
Before starting an older worker that requires the legacy layout, explicitly
restore each current retired admission and verify its original full manifest.
A two-digest receipt uses schema 2. v0.2.71 cannot read that receipt. Retain a
compatible worker for recovery or, after exact restoration and manifest
verification, archive each incompatible receipt directory under a separate
private recovery path before starting v0.2.71. Preserve those directories
and their reconstruction seals.

## Retirement of adult sources

`BOOKSYS_SOURCE_RETIREMENT` selects the automatic deletion of Telegram source files.
Spec 0001 defines the rules. The values are:

- `off` (default): keep all sources.
- `adult`: delete the eligible files of the adult Telegram feeds.
- `telegram`: delete the eligible files of published assets from all configured
  Telegram feeds. Personal files and mixed personal/Telegram assets keep all
  sources. Operator exclusions and duplicates keep the adult scope.
- `all`: refused at start. pyLoad packages, multipart sets and bundles still
  need their source files.

Set the variable on the `copies` worker only. Give this worker a writable mount
of the Telegram archive. Keep the mount read-only for the other workers. The
`reading-retire` queue first retires the private CBZ, then deletes the source.
There is no delay. The setting also selects the earlier publications. The worker
does at most one retirement between two copies or publications. It takes the
newest admission first, so the earlier publications wait for the new ones.

For an accepted source, the private step does not rebuild the CBZ. It hashes the
source and the public file once, and the source step uses the same hashes if the
file identities did not change. All other assets keep the exact rebuild. The
retirement receipt has `proof_method: published_copy`. `restore` and
`rebuild-check` still rebuild from the source while it is present.

If the public file is absent or changed, the item is `blocked` and the private
CBZ stays. The `retire-sources` command does not retire a private CBZ. After the
correction, use `library.reading_retirement` with `retire`, then `reclaim`, then
apply the asset.

A refused asset keeps all its files. Its `reading-retire` item is `blocked` and
`wait_reason` gives the refusal:

| Refusal | Meaning |
|---|---|
| `reading_missing`, `reading_changed` | Publication proof requires the original file. Title deletion accepts edits and missing files. |
| `reading_not_published`, `reading_unconfirmed` | No committed reading receipt. |
| `private_copy_present`, `private_copy_unproven` | The private CBZ is not retired. |
| `duplicate_published` | The duplicate has a reading receipt of its own. |
| `blocked_but_published` | A name or pattern matched a published book. Keep all files. |
| `kept_copy_not_eligible` | The kept copy is excluded, or is a duplicate. |
| `source_work_pending`, `copy_recovery_pending` | Other work uses the asset. |
| `source_shared`, `source_unsupported`, `source_not_validated` | The file or its feed is not eligible. |
| `source_missing`, `file_changed`, `unsafe_path` | The file is not the received file. |
| `inputs_changed` | The asset changed during the run. |
| `source_retirement_off` | The setting was turned off after the item was queued. |

`source_work_pending` and `source_retirement_off` start again without an
operator. For the other refusals, correct the cause, then apply the asset with
the command below. A read-only or absent mount makes the item wait.

### First lot

Title blocks require automatic source retirement (`adult` or `telegram`) even
for manual retirement. Other rules ignore the setting in this command. The
default scope is `adult`. Pass `--scope telegram` to preview published standard
Telegram sources as well. It previews by default and writes nothing:

```sh
python -m library.cli --state STATE retire-sources --library LIBRARY --limit 20
python -m library.cli --state STATE retire-sources --library LIBRARY --scope telegram --limit 20
```

The report gives the eligible assets, files and bytes, and the refused assets
for each reason. `classes` gives separate totals for `published`,
`operator_duplicate` and `operator_block`, with the source bytes and the private
CBZ bytes. It reads each file in full, as the apply does. `--quick`
compares sizes only: use it for the full list. Put the approved SHA-256 values in
a file, one on each line, then apply that exact list:

```sh
python -m library.cli --state STATE retire-sources --library LIBRARY --assets lot.txt
python -m library.cli --state STATE retire-sources --library LIBRARY --assets lot.txt --apply
python -m library.cli --state STATE retire-sources --library LIBRARY --scope telegram --assets lot.txt
python -m library.cli --state STATE retire-sources --library LIBRARY --scope telegram --assets lot.txt --apply
```

`--apply` needs an exact `--assets` list. `--limit` is for the preview only. The
apply repeats all checks for each asset. It stops at the first unexpected error
and reports the completed assets. Run the same command again to resume. `busy` means that a worker held a lock.

### Recovery and rollback

The deletion is final. Only a storage snapshot or a new download can return a source.
Set the variable to `adult` to stop new standard retirements or `off` to stop all
source retirements. Work that has started keeps its intent. Settle it with the
command using the original scope before reverting the release.

The asset field `source_retirement` holds the receipts. The origin availability
is `retiring` after the intent and `retired` after the deletion. A release before
this function reads these records. It ignores origins that are not `validated`, so
it schedules no evidence or copy. It does not resume an intent: finish the
pending assets before the rollback. Its manual `reconcile` and `admit` commands
stop on an operator duplicate whose private CBZ was deleted. Its workers check
one asset at a time and do not read that duplicate. Remove rules with `titles`
before rollback. Older releases reject the whole file. Deletion is final.
The older queue accepts a `published_copy` receipt. If a retirement
stopped before its seal, it does the full rebuild from the source.

A command that needs the source, such as `rebuild-check` or `restore` after a
reclaim, fails with a clear error. This is also true when another message brings
the same bytes again.
