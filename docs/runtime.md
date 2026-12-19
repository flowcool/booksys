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
The journal keeps the asset, issue and path after the first publication.
Later admissions for the same recorded asset or issue skip publication.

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

Set `BOOKSYS_READING_BACKFILL=1` to also publish committed admissions from
before the cutoff, including journals without `committed_at` (historical
backfill, Florent 2026-12-05). All other rules stay the same: source scope,
family, reading naming rules, duplicate and review holds, issue identity, the
publish-once journal and the pause. The normal sweep finds these admissions.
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

The worker starts new reading steps for up to 120 seconds per pass.
Set `BOOKSYS_READING_PASS_SECONDS` on `copies` to a positive integer in seconds
to change the budget. The current step keeps its own deadline. Copy admission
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
Komga owns the published file and its catalogue. Booksys skips every later
publication for the recorded asset or issue. A move, edit or deletion in Komga
requires no Booksys step. Keep the publication record even when the file is gone.

If the worker stops after recording an initial link attempt, keep that record
and any staged file for recovery. The journal cannot tell whether the link
never appeared or Komga has already removed it. Booksys continues with other
files and does not retry the ambiguous link. An old pending replacement also
keeps its existing publication record. A downgrade to a release that can replace
reading files requires disabling reading publication on that release.

## Reading names and one-time relocation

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

Run the one-time inventory from the configured copies environment. Review every
move, unchanged path, hold and unmanaged path. Extract the inventory's `plan`
as JSON and approve its exact SHA-256 before apply.
Start the new worker with `BOOKSYS_READING_PUBLICATION_PAUSE=1` for the
cutover. The pause stops new reader-facing publication and keeps private
retirement active. Refresh the inventory while paused. An unexpected receipt
change invalidates the plan before its first write.

```sh
python -m library.reading_relocation --state STATE inventory
python -m library.reading_relocation --state STATE preview MANIFEST SHA256
python -m library.reading_relocation --state STATE apply MANIFEST SHA256
python -m library.reading_relocation --state STATE rollback MANIFEST SHA256
```

Pause other writers to the reader-facing tree. The relocation journal pauses
normal publication until apply or rollback finishes. Apply creates hard links
on the same mount and verifies the approved inode and current digest before
unlinking old names. It copies no CBZ payload bytes. Budget space for directory
entries and the journal. Keep the same mounted filesystem for retries, or hold
the move if its recorded device or inode changed. Source and destination
overlaps stay held. Rollback uses the same manifest and refuses changed
files or occupied paths. Do it before resuming other writers.
Remove the pause after verifying the completed move or rollback.

For adult reclassification, use the same commands with `--adult` after
`--state STATE`. For example, use
`python -m library.reading_relocation --state STATE --adult inventory`
to list the moves and holds. The adult journal uses
`.booksys/reading-adult-relocation.yaml`. Keep the prior naming journal.
If a CBZ needs the adult rating, the manifest marks it with `tag_adult`.
An existing periodical stays at the same path under `periodicals/`.
Allow space for one new CBZ per marked entry. Keep the original file and
the proof under `.booksys/reading-adult-files/` for rollback. Pause Komga
and other writers until the post-apply preview passes for the same manifest.
Use `reading/adult/` as a separate Komga library root.

The original publication ledger stays immutable. The relocation journal
reserves verified effective paths and issue aliases. Future qualified names
keep their fallback keys in a separate `reading-name-keys.yaml`. Keep all
journals. Reverting code that cannot read the active relocation journals requires
pausing its reading publisher until the effective paths and reservations have
been reconciled.
Private retirement still uses the original published digest and receipt.

## Automatic retirement of private reading CBZs

Use the configured `copies` environment and its existing reception, private
library and reading mounts. Read only the Booksys journal on the reading mount.
The continuous copies worker queues one retirement per classified admission
with a finished reading publication. A bounded replay of the publication
journal recovers missed obligations after restart. Each retirement verifies
the original and reconstructs the exact private CBZ before it records the seal
and removes the private payload. Pending or failed retirement stays separate
from publication. Use the `reading-retire` work items and diagnostics to
find a failure. The worker preserves an explicitly restored admission.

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
