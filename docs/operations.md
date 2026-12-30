# Runtime configuration

Set these variables in the stack file under each service's `environment`.
Values must be positive integer seconds. Invalid values stop startup with an
error that names the variable. Each process reads them once at import time.
Recreate the affected services after a change. An image build is not required.

| Variable | Default | Effect | When to raise |
| --- | --- | --- | --- |
| `BOOKSYS_BYPARR_BUDGET` | 120 | Default client solve budget and API default/maximum. Includes browser startup and navigation. The client sends `maxTimeout` in milliseconds and allows another 20 seconds for HTTP cleanup. | A slow host cannot finish a valid solve within the current budget. Set the same value on the collection client and Byparr service. |
| `BOOKSYS_SOLVER_HOST` | empty | Names one host that `--byparr` may use besides loopback and `byparr`. That host must serve the standard FlareSolverr API. See [shared solver](#shared-solver). | Not a limit. Set it on the collection client only when a shared solver replaces Byparr. |
| `BOOKSYS_BYPARR_HARD_DEADLINE` | budget + 25 (145) | Absolute limit for one Byparr request, cleanup included. Must be at least budget + 20. A watchdog thread exits the process with status 1 when it expires, so the restart policy brings a clean browser. | Keep it above the longest valid solve. Set it on the Byparr service only. |
| `BOOKSYS_BYPARR_LOOP_SILENCE` | hard deadline (145) | Longest allowed gap between event-loop heartbeats, idle time included. A stalled loop makes the watchdog exit the process with status 1. | Only if a valid blocking step exceeds it. Set it on the Byparr service only. |
| `BOOKSYS_DB_DEADLINE` | 30 | Default total database transaction deadline. Connection, lock, query and commit share it. Explicit `seconds=` values and earlier enclosing deadlines still apply. | Valid transactions reach `storage_busy` on slow storage. Check contention before raising it. Set it on the application services that use PostgreSQL. |

The budget does not change the two-second Bookys pacing or browser cleanup limit.
Rollback: restore the previous values and recreate the affected services.

The Byparr health check is observational: Docker does not restart a container that is only
`unhealthy`. The watchdog is the restart trigger. A native call that holds the Python GIL
can still stop the watchdog thread; an external guard would be needed for that case.
Use `curl --connect-timeout 2 --max-time 5` in the health check, inside Docker's 10 s timeout.
A failed cleanup recovery probe emits one `collector` / `byparr` / `degraded` event with the next attempt time.

Solved cookies and the user agent remain in `Byparr.session` in process memory.
Direct HTML and cover requests reuse them. A process restart loses them.
The session API closes its browser after each solve. It does not persist cookies.

See the [limit audit](audit-limits.md) for the relevant resource guards.

## BDneX adapter upgrade

Build the private adapter and metadata worker from the same Booksys release.
Follow the [BDneX build and rollback steps](bdnex.md#private-service).
Keep the previous images and a copy of `/data/index.sqlite` before switching.
Use this order for an upgrade or a rollback. Use the images and engine commit
from the target release. The worker can use up its attempts if the adapter
reports a different engine commit.

1. Stop the metadata role with `docker compose stop metadata`.
2. Select the target image tags in the stack configuration. Replace only the
   adapter with `docker compose up -d --no-deps bdnex`.
3. Wait for `/healthz` to return 200. Send one authenticated `POST /v1/match`
   to the adapter. Verify HTTP 200 and check that `engine` equals `PIN` in
   `library/bdnex_protocol.py` from the target release. Keep `metadata`
   stopped if this check fails.
4. Start the target metadata role with `docker compose up -d --no-deps metadata`.

## Temporary adult-only processing

Set `BOOKSYS_ADULT_ONLY=1` on discovery, collection, routing, intake, evidence,
metadata and copies. Recreate these worker services. The copies worker also
runs the reading queue. Keep pyLoad running.

Use one copies worker. Publication and retirement share one copy of the
[reading publication table](#reading-publication-table). The worker reads the
table again only after a change.

Discovery reads only the configured `BD_X18`, `Hentais_Scans_World`,
`BD_Adults` and `N_art_BD_AAA` Telegram streams. Collection pauses the mixed Bookys feed.
Intake claims verified adult Telegram receipts. Evidence, metadata, copies
and reading claim assets with those receipts or an established adult
classification. Standard work keeps its queue age and due time.

Verify that collection has no unresolved native submission before activation.
Previously started pyLoad transfers remain in place. Routing can settle an
existing attempt and read back its native effect. It cannot create a new
fallback package. Saved evidence batches can finish, and copies and reading
can reconcile their existing publication journals. The usual screening and
publication checks still apply.

To resume normal processing, set the variable to `0` or remove it and
recreate the same worker services. Confirm that non-adult Telegram streams
resume from their saved checkpoints and held tasks keep their original age.

## Native pyLoad acquisition

Set `BOOKSYS_NATIVE_DOWNLOAD_HOSTS` on both `collection` and `routing`.
Use the same comma-separated priority list of exact hostnames on both workers.
Qualify each hostname in pyLoad free mode first. Include any `www` variant
explicitly. Disable the pyLoad `RestartFailed` add-on before resuming downloads.
That add-on resets failed links across the entire queue repeatedly. Disable
active debrid accounts in pyLoad to use free mode there as well.
Booksys makes no AllDebrid support check in native mode. A blank or malformed
list refuses new submissions. Unset the variable on both workers to restore
the previous selection and routing policy.

The worker still captures every source row. It submits one whole hoster set
whose URLs all use the same configured hostname. It skips groups with fewer
URLs than the largest captured group. A shorter group might be a valid
unsplit mirror, but the collector cannot verify that from link counts.
The intake still verifies actual archive completeness. If no group qualifies,
the item remains pending and the worker continues to the next item. When
expanding an earlier filtered capture, the worker keeps links for rows no
longer listed on the fresh page. Those rows stay out of native primary selection.

Creating, moving and queued submissions keep their recorded primary and
continue through their original readback path when the setting changes.
Legacy packages without a recorded primary need operator review.

If a selected member reaches `failed` or `offline`, the router can try one
qualified alternative complete set in the same priority order. It retains the
original package and files in the collector. It waits at least 60 seconds from
the routing decision before creating the alternate package. An uncertain write
requires readback. The router never sends another create on an uncertain result.
If no qualified alternative exists, routing reports `exhausted` and leaves the
original package in place. If the alternate fails, pyLoad retains its terminal
`failed` or `offline` status. Booksys makes no further automatic transfer attempt.

To retry a failed link, use pyLoad's `Restart` action for that exact file
(`POST /api/restart_file` with its `file_id`). Check the package ID first. For a
fallback, retry the exact file in the active alternate package.
To restore a parked original, use `ops/route_mirrors.py --rollback --apply`
with its exact tracked source and state paths. Verify that neither package is
transferring. Keep both packages, their journals and their files.

### Free downloader comparison

| Factor | pyLoad-ng | JDownloader 2 |
| --- | --- | --- |
| Captcha | Web UI and optional solving services. [pyLoad](https://github.com/pyload/pyload) | Dialog, browser and optional solving services. [Solvers](https://support.jdownloader.org/en/knowledgebase/category/captchas) |
| Wait time | Free hoster plugin and host limits apply. | Free hoster plugin and host limits apply. [Free download rules](https://support.jdownloader.org/en/knowledgebase/article/account-manager-account-useage-rule-disable-free-download) |
| API | Local REST API with an OpenAPI specification. [API](https://github.com/pyload/pyload#api-specification) | MyJDownloader API or local intake via Folder Watch. [API](https://my.jdownloader.org/developers/) [Folder Watch](https://support.jdownloader.org/en/knowledgebase/article/folder-watch-basic-usage) |
| Operating cost | Reuses the existing Python service, queue and integration. | A Java runtime and a new operational integration would add maintenance. [Headless setup](https://support.jdownloader.org/en/knowledgebase/article/hints-for-headless) |

Both can run without a debrid subscription. Paid captcha services are optional.
This comparison uses published features. Free-host success and resource use require runtime measurements.

## Pull Telegram receipts

Deploy a compatible worker with pull disabled first. Mount the qualified
Telegram archive at `/data/booksys/telegram-archive` on discovery, intake,
metadata and copies. Mount the published feed at
`/data/booksys/telegram-receipts`. Use read-only binds with
`create_host_path: false`. Keep the producer's private state outside Booksys.
Verify the export, worker UID/GID and sample hashes through the worker paths.
Record the worker tag and the disabled stack commit as the rollback pair.

Freeze the prior managed origin and intake IDs at cutover. Include both
historical trials and all completed manual lots. Keep the lot evidence.
### Telegram channel configuration

Set `BOOKSYS_TELEGRAM_CHANNELS` to a read-only YAML file on all library workers.
The default is [the packaged list](../library/channels.yaml). Restart all workers
together after edits. They read the file once. Invalid files stop startup.

```yaml
- {name: Example_FR, channel: 100001, topic: 42, adult: false, enabled: true}
- {name: Archive, channel: 100002, adult: true, enabled: false}
```

Use a unique folder name (ASCII letters, digits, underscores and hyphens,
starting with a letter or digit, up to 128 characters). Each positive channel ID
and optional topic pair must be unique. Always set `adult`. The optional
`enabled` flag defaults to true. Enable pull only on discovery with
`BOOKSYS_TELEGRAM_PULL=1`. For one transition release, `BOOKSYS_TELEGRAM_SCOPES`
overrides the enabled list. Remove it after matching the desired selection.
Adult-only mode further restricts this selection. The packaged list enables all
channels when pull is on. Check the selection before enabling discovery.

Set `enabled: false` to stop polling and keep existing receipts readable.
Removing a referenced channel, changing its IDs or renaming its archive folder
stops startup. Restore its original identity to recover. Keep the special
`webtoons-vf` name for indexed PDFs. Family hints still depend on known names.

The adult flag affects classification of unpublished books. A published book
stays in its folder. Automatic adult source retirement checks the current flag
even for earlier publications. Changing it to true can delete eligible originals
when retirement is active. The worker still requires publication proof and
checks every origin. Disabling collection does not disable retirement.

Discovery polls at startup and every 30 seconds. Each poll selects one scope
in turn and reads its `head.json` and exact next page. A page has at most
32 rows and each UTF-8 JSON Lines row is at most 64 KiB including the newline.
The producer uses schema 1. Each scope directory contains a head with
`schema`, `stream_id` and `ready_page`, plus numbered pages such as
`00000001.jsonl`. Each row provides `schema`, `peer`, `topic`, `message`,
`path`, `original_name`, `size`, `sha256`, `completion_proof` and
`completion_ref`. Webtoon rows can also provide `origins`, `reposts`,
`index_title` or `index_review`. The stored path adds the
`telegram-archive/` prefix to the feed's archive-relative path.

Read recent discovery events with `docker compose logs --since 10m --tail 200 discovery`.
The event detail gives the scope and
page. A current head is idle. A missing head or committed page retries on its
next turn. A damaged page or conflicting receipt blocks that scope. Ask the
producer to verify a new stream. Disable pull during the stream change. Select
the new stream with `BOOKSYS_TELEGRAM_STREAMS=BD_X18=<stream-id>` on discovery
and enable pull. Use comma-separated `scope=stream-id` entries for several
scopes. The selected stream starts at page 1 and reconciles previous origins
by message identity. Keep the failed stream and its proofs.

A missing or unreadable archive file waits in intake. A size or SHA-256
mismatch uses the bounded intake retry path. Keep the receipt, original and
prior result for investigation. Both managed and archive sources use the
normal metadata and copies queues after intake. The 2 GiB single-file limit,
source retention and CBZ publication rules apply. Discovery retries eligible
refusals when the reader inputs change. See [reader policy changes](runtime.md#reader-policy-changes).

To disable pull after an archive origin exists, restore the disabled stack
commit and its compatible worker tag. Keep the archive bind, PostgreSQL
state, originals, copies and receipts. Intake and downstream readers still
use recorded archive paths. Re-enable with the same stream to resume at the
last committed page. Before any archive origin exists, the pre-change worker
tag and stack commit are also a valid rollback pair.

## Printed evidence and series results

Run one evidence worker with `library.stage_worker --queue evidence`. Add
`evidence` to `BOOKSYS_WORK_STAGES`. Give the worker the same read-only media
mounts as intake and a writable decoder work directory.

Set `BOOKSYS_IDENTIFICATION_PROVIDER` to the same value on discovery, evidence
and metadata. Discovery schedules readings. Evidence reads pages and metadata
reads labels. Give the selected key to evidence and metadata.

| Provider | Key file | Default model | Model override |
| --- | --- | --- | --- |
| `mistral` (default) | `MISTRAL_API_KEY_FILE` | `mistral-medium-2604` | `BOOKSYS_MISTRAL_MODEL` |
| `gemini` | `GEMINI_API_KEY_FILE` | `gemini-3.1-flash-lite` | `BOOKSYS_GEMINI_MODEL` |

Use the secret file or the matching `MISTRAL_API_KEY` or `GEMINI_API_KEY`
environment variable. Confirm the selected project's quota and billing tier
before enabling the workers. Gemini sends one request per page and defers
provider work for five minutes after HTTP 429. Mistral keeps its batch path for
backfill. Both providers reuse completed evidence and valid label hints after a
switch. Both keep the existing identity checks.

Keep the Mistral evidence worker running until it reconciles every saved batch
member. A finished job at Mistral only means the provider has produced results.
Booksys still has to record those results and clear its local list of members.
Before switching to Gemini, confirm that `mistral-batch.json` in the evidence
state directory is absent or has an empty `members` object. Stop discovery,
evidence and metadata before changing the setting. Check the batch file again
after the workers stop. If members remain, resume Mistral with its key and let
it reconcile them. Recreate the three workers with the same provider setting.
Restore the previous setting and key to switch back.

Series identification and its copy moves require
`BOOKSYS_SERIES_IDENTIFIED=1` on metadata. Leave it unset to keep the series
route disabled. Google Books uses the existing metadata budget and cache. Mount the
Google Books key on metadata and set `GOOGLE_BOOKS_API_KEY_FILE` if anonymous
requests exceed the provider quota.

To roll back series results, stop discovery, evidence, metadata and copies.
Run the following command with the current worker image and its state mount.
Check the asset list. Add `--apply` to return only those series results to
review.

```bash
python -m library.cli --state <state-directory> requeue-series --method printed-series-volume-abc-v1
```

Use the previous worker image and remove `evidence` from the worker list.
Start discovery and copies. Discovery schedules holding copies for the
affected assets. The copies worker uses the existing journal and keeps the
previous copies for recovery. Verify the holding copies before resuming
metadata. Keep the originals, receipts, and evidence fields.

## Album metadata on first publication

New concordant BDneX matches that pass the cover exemption can add descriptions,
dates, publishers, credits and genres from their Bedetheque album page. A stored
successful page costs no album request. On a cache miss, the worker uses the
existing Bedetheque request budget. If the optional album read times out or
meets database or network lock contention, record the failure and keep the accepted identity.
If the initial cache read fails, make no album request. A failed series lookup
for a missing family still retries. Record a contradictory page with a digest
of its contents. Verify the album identity again before using replacement
contents at that URL.

Check the accepted record and `ComicInfo.xml` in a newly published CBZ. An empty
accepted genre keeps the source `Genre`. Booksys does not schedule a backfill for
accepted records. The reading receipt still reserves the first published file.

Rollback uses the v0.4.12 worker images with the existing PostgreSQL state and
reading receipts. The older workers read the same record fields and keep stored
metadata. They skip album metadata on new cover-exempt matches and can omit the
source genre on later exports with an empty genre list. Their one-shot check
reads cached special edition markers without the new page mismatch check.

## Submit completed Telegram documents

Prepare a private JSON Lines file with one line per completed document.
Use an approved scope. Start with an explicit list of 50 files. Review intake
errors and copy outcomes before submitting the rest. Check identification yield
for BD_X18 and bd_fr. Check chapter grouping separately for WEBTOONSVF.

Stage each completed file under
`$BOOKSYS_ORIGINALS_ROOT/booksys/telegram/<channel>_<message>/`.
Keep the path stable after submission. Booksys reads that exact file through
the originals mount. Keep the archive and the retained trial files in place.
Only [source retirement](runtime.md#retirement-of-adult-sources) deletes them.
Use the size and SHA-256 from the producer's completed-file proof. A tdl
export alone only establishes the message and original filename.

Each manifest line contains:

- `receipt` with the numeric channel `id` and a one-element `messages` array.
  The message has its numeric `id`, original filename in `file`, optional
  `type: "message"`, and optional caption in `text`. Use the same shape to
  select one message from a batch export.
- `topic` with the numeric topic ID, or `null` for the channel feed.
- `path` relative to `BOOKSYS_ORIGINALS_ROOT`. The staged basename may use
  tdl's sanitized form. Keep the same CBR, CBZ or PDF extension.
- `completed: true`, `size` in bytes, and the lowercase hex `sha256` of
  the completed file.
- For WEBTOONSVF, copy `index_title` from the matching message's
  `WEBTOONS_LISTS` entry in the retained tdl index. Use the index title when
  the entries agree. Leave it absent when the index does not establish one
  title. Booksys keeps this field as untrusted provenance. It sends missing
  titles, missing chapter numbers and conflicts to review.

Use the intake worker container for the selected Booksys instance. Set
`BD_X18_CHANNEL`, `BD_FR_CHANNEL` and `BD_FR_TOPIC` from the private receipt
inventory. The dry run checks the full list and prints the exact entries it
would submit. It opens no database connection.

```sh
docker exec -i "$BOOKSYS_INTAKE_CONTAINER" /app/.venv/bin/python -m library.telegram_intake \
  /dev/stdin --scope "$BD_X18_CHANNEL" --scope "$BD_FR_CHANNEL:$BD_FR_TOPIC" \
  --dry-run < first-50.jsonl
```

For the WEBTOONSVF channel feed, set `topic` to `null` and use this command.

```sh
docker exec -i "$BOOKSYS_INTAKE_CONTAINER" /app/.venv/bin/python -m library.telegram_intake \
  /dev/stdin --scope 1288796629 --dry-run < webtoon-first-50.jsonl
```

For the authorized submission, replace `--dry-run` with
`--state-dir /data/booksys/library-lab/state`, or use the selected worker's
`<root>/state` path. Each result reports `submitted` or `already-submitted`.
Keep the receipt and paths identical when retrying a batch. The command
validates the list before it writes. Each accepted line commits separately,
so a later database failure can leave earlier lines queued. A changed receipt
for an existing channel and message stops the batch with an error.

The manifest limit is 4096 lines. The single-comic reader applies its
2 GiB validation ceiling during intake. A queued file can still fail
technical validation. To return to archive-only operation, stop submitting
lists and retain the files, receipts and existing tasks.

## Retained webtoon series references

Keep `webtoon-series.yaml` with the Booksys state backups. The copy worker applies
accepted references to ComicInfo during discovery. It preserves the Telegram
provenance and uses the managed copy journal for recovery.

## Replay retired intake

After you verify the retained archive proofs, set
`BOOKSYS_REPLAY_RETIRED_INTAKE` on discovery to the space-separated
`source-<sha256>` task IDs. Use only the IDs in the recovery plan.
Discovery uses the current retired package and schedules one replay for each
eligible task. It does not replay sources outside the list.

Check that each selected intake task completed with the replay method. Check
the recovered child and copy records before you remove the setting.

## Operator-approved names and duplicates

See spec 0003 for this exception. The list is a UTF-8 CSV with `;` separators
and the columns `decision`, `nom_final`, `auteur`, `serie`, `tome`,
`chapitre`, `titre` and `asset`. Extra columns are ignored. Only `decision`
`OUI` and `DOUBLON` rows apply. `nom_final` is the reading path, such as
`adult/Series/Series c007.cbz`. A one-shot has a title and no series.

The optional column `famille` gives the kind of each row. `BD`, `Manga`,
`Comics` and `Periodical` give a standard name. An empty value or `BD_X18`
gives an adult name. Any other value in an `OUI` or `DOUBLON` row refuses the
list. A list with this column can omit `chapitre`.

In a standard row, `tome` holds the number of any form, and `nom_final` says
which form it is: `v01`, `#003`, `v02 #001`, `c010`, `Intégrale 01`,
`Hors-série 04`. A range such as `#117-118` and the suffixes `bis` or `b` are
accepted. An integral or a special issue can have no number.

An adult row needs an adult source (`not_adult_source`). A standard row needs
that no origin of the file is adult (`not_standard_source`). A standard row
for a file with a retained adult classification gets `adult_classification`.
Source retirement never deletes the files of a standard row, also when its
channel becomes adult later. A standard row whose work another standard family
published gets `work_already_published`. The reading worker
does not publish a file whose only origins are external files without a
Telegram receipt. With `BOOKSYS_ADULT_ONLY=1`, approved standard files stay in
the queues and are not published until the mode is off.

The command previews by default. It refuses the whole list on a repeated asset
or final path, or on a `nom_final` that differs from the other fields. It needs
the reading root and its NFS variables, as for the reading worker. It reports
each skipped asset with a reason. `--limit N` stops after N approvals,
so a later run continues with the remaining rows. A repeated run changes
nothing. A preview and an apply report the same outcomes, unless the catalogue
or the journal changes between them.

When another family already owns the series folder, an adult approval adopts
that family. A standard row keeps its family. The adult marking, the adult source check and the content screen do
not change. Four outcomes write nothing:

- `series_conflict`: several families, another series or a year-qualified run
  own the folder. Fix the series name in the list.
- `work_already_published`: the reading library has this work. `existing_paths`
  gives its path.
- `same_work_in_list`: an earlier row names the same work.
- `path_differs`: the series was moved, so the reading path is not the listed one.
  Correct the list. The reading worker makes the same check before it publishes.

An `OUI` row can name a copy that Booksys settled as a duplicate. The approval
accepts it when reading never publishes the kept copy: no origin of that copy is
in the reading scope, and it has no reading reservation. The approval records the
replaced link in `operator_name.replaced_selection`, and the copies stage does
not set it again. The kept copy does not change. When the kept copy is in the
reading scope and only waits, the outcome is `kept_copy_pending`.

```bash
python -m library.cli --state <state-directory> approve-names <list.csv> --label '<reference>'
python -m library.cli --state <state-directory> approve-names <list.csv> --label '<reference>' --limit 20 --apply
```

Before `--apply`, back up the database. The workers can run during the command.
Each row is one write that checks the inputs of its own asset, against the
current reading publications. An exclusion and a publication use the same lock. A row
whose asset a worker uses gets `in_progress` or `inputs_changed` and is not written: run the same list
again later. A manual cycle still excludes this command.

Do not return to a release before this command after the first applied row: it
does not know chapter numbers with a `c` mark, approved one-shots or a replaced
duplicate link. A release before the reading publication table needs its
[export](#return-to-an-older-release) first. Correct
forward with a new release. Otherwise restore the backup
before any worker runs. If workers already ran, the restored catalogue does not
know the files that they published and holds no receipt for them: reconcile
these files with the reading publication table first.

The command writes no work item. Discovery schedules the copy. The ordinary
copies and reading workers publish the CBZ.

A `DOUBLON` row names the copy to keep in the optional `double_de` column: its
asset SHA-256 or its reading path. Leave it empty only when the asset already
records `reader_selection.duplicate_of`. The
kept copy must have a confirmed reading publication, otherwise the report says
`kept_copy_not_published` and a later run applies the row. The excluded asset
gets no new evidence, metadata, copy or reading work. Its row stays. Its files
stay unless [source retirement](runtime.md#retirement-of-adult-sources) is on.

### Review list of new files

`export-names` writes the files that wait for a name in the format that
`approve-names` reads. It changes no record and approves nothing. It needs the
same reading root as `approve-names`. It refuses an output file that exists,
so it never replaces a list that the operator edited.

```bash
python -m library.cli --state <state-directory> export-names --source BD_X18 --source BD_Adults --output <new-list.csv>
```

A row gets a proposed name only when the file name, and the first caption line
if it has a name, give one series and one volume or chapter without a conflict.
Each word of the file name must be in the proposed name. The command checks
the name against the reading library and the earlier rows. A row with a
proposal has an empty `decision`. All other rows have `A VOIR` and a reason in
`motif`:

- `no_number`: the file name and the caption give no volume or chapter.
- `doubtful_name`: a range, an extract, extra words, or a conflict between names.
- `same_work_in_list`, `work_already_published`, `series_conflict` and
  `path_differs`: see above. `note` gives the existing path.

The extra columns are `canal`, `message`, `etat` and `legende`. `etat` is the
reason for manual treatment, or `automatic` while Booksys can still search the
file. `legende` is the first caption line. A text cell that a spreadsheet can
read as a formula starts with an apostrophe.

Check each row. Write `OUI` in `decision` to accept a name. For a row without
a proposal, also fill in the name fields and `nom_final`. Then run
`approve-names`. The report counts the files that the list does not contain:
screened, identified, published, excluded or duplicate files. If another
channel sent the same file, the list uses only the names and captions of the
requested sources. The report also counts
`bundle_member` files, because `approve-names` accepts only a file with its own
Telegram receipt.

### Reverse a duplicate

To reverse one exclusion, remove its row from the list, then run:

```bash
python -m library.cli --state <state-directory> restore-duplicate <asset-sha256> --apply
```

Source retirement makes a `DOUBLON` decision irreversible. It deletes the source
and the private CBZ of the duplicate when the kept copy is published and
verified. `restore-duplicate` refuses the asset as soon as that deletion starts.
Only a storage snapshot or a new download can return the files.

Booksys cannot lock the reader application. It checks the public file again just
before each deletion. A change to the public file after that check is not seen.
A source that another program replaces under the same name after the last check
is not seen either. Only Booksys and its Telegram producer write there.

Review the `operator_duplicate` class in the `retire-sources` preview before the
first lot.

## Reading publication table

The table `reading_publications` has one row for each published issue. It
replaces `reading.yaml` and `reading-name-keys.yaml`. It also has the current
path and the alias of each comic that a completed relocation moved. The worker
commits the row with `pending = true` before it links the public file. It sets
`pending = false` after the link and the directory sync. A source is deleted
only when its row is final. The table is an addition to schema 3.

### Import the files

Do this once, before the first start of a release that uses the table. Run the
command from the image of the new release, with the environment and mounts of
the copies worker. The DSN file must have mode 600 and the migration role. The
application role cannot create a table.

1. Back up the database.
2. Preview. This step writes nothing and the workers can run.

   ```bash
   python -m library.reading_import --state <state-directory>
   ```

   Compare `publications` and `assets`: they are equal when no file has two
   rows. `unused_name_keys` counts name keys without a publication. They are
   not imported.
3. Stop the copies worker and the discovery worker. Wait 60 seconds.
4. Import.

   ```bash
   python -m library.reading_import --state <state-directory> --dsn-file <migration-dsn> --apply
   ```

5. Check. Run the preview again. It must report `imported`, with the counts and
   the `sha256` of step 4.
6. Start the new release.

The import checks the files with the rules of the older releases. It writes all
rows in one transaction and compares each field with the files. Then it renames
the two files to `*.imported`. It never deletes them. An error before the
rename leaves the files active: correct the cause and run the command again.
A second run after a success changes nothing. The command refuses to write if
the copies worker gave a heartbeat in the last 60 seconds, if a lock is in use,
if a relocation is not complete, or if the table has a publication that the
files do not have. Keep both relocation journals. The old retirement receipts
and the export need them.

A release that uses the table publishes and retires nothing while
`reading.yaml` exists, while the table is missing, or while the table is empty
after an import. The error message gives the cause.

The receipts are now in the database. A restored backup does not have the
publications made after that backup. Their sources are then kept, and their
public files block a second publication at the same path. Reconcile these files
before a worker starts.

### Return to an older release

An older release reads only the files. Without them it sees no publication.
Export before it starts.

1. Stop the copies worker and the discovery worker. Wait 60 seconds.
2. Export.

   ```bash
   python -m library.reading_import --state <state-directory> --export --apply
   ```

   The status must be `exported`. The command reads the files back with the
   rules of the older releases and compares them with the table.
3. Check that the older release can read the size of `reading.yaml`. The limit
   is 16 MiB, or 4 MiB in the first releases.
4. Start the older release.

Without `--apply` the export only checks. To use the table again, stop these
workers and repeat the import: it adds the publications of the older release.

## Repair historical adult reading hashes

The historical adult relocation applied the adult rating to some published
CBZs and changed their SHA-256 values. The repair updates the publication
table for an exact list of assets. It uses the configured reading root,
writer UID, NFS source and library state of the copies worker.

Put one distinct asset SHA-256 on each line of a private list. Use the same
list for preview and apply. Store the output in a private location.

```bash
python -m library.reading_hash_repair --state <state-directory> --assets <assets.txt>
python -m library.reading_hash_repair --state <state-directory> --assets <assets.txt> --apply
```

The command checks each finalized reservation and completed adult rating move.
It checks the size and SHA-256 of the public CBZ against the retained
`reading-adult-files/<asset>.yaml` proof for that move. It refuses a mismatch,
a missing proof, an unrelated receipt or an unfinished relocation. It keeps
both relocation plans, their original snapshot hashes and the private
retirement receipts. Their hashes describe historical operations.

Preview writes nothing. It reports `would_repair` or `already_repaired` for
each verified file. On apply the command takes the reading publication lock
for one file at a time. It updates one row and reports
`repaired` or `already_repaired`. It releases `reading-retire` items blocked
with `reading_changed` for that asset and operator duplicates that use it as
the kept copy. The normal worker claims these items and repeats every source
retirement check. With automatic source retirement enabled, the worker can
then delete eligible sources.

An error stops the list. The command prints each completed result immediately.
Stop between files, or interrupt a running file and include it on the next
list. After an interruption, reuse the exact list or continue with the
unreported assets. An already repaired file is verified again and its blocked
work is released if necessary. If a worker still had a claim when the repair
ran, repeat the repair for that asset after it finishes if it still reports
`reading_changed`. Use small lists if the publication lock is busy.

The command reads each public file once per pass. For 268 files of 70 MB on
average, preview reads about 18.76 GB and apply reads the same amount. At
50 MB/s this is about 6.3 minutes per pass for the CBZ reads alone. The lock
is released between files. No CBZ bytes are written by this command.

Before the first applied row, keep a coordinated snapshot of the reading,
private library, sources and catalogue state. v0.4.12 reads the publication
journal. Its relocation reader rejects a map as soon as one moved receipt has
a different hash. This stops continuous, manual and exact reading publication.
It also stops `approve-names`, `export-names` and `preview-series-blocks`.
Source retirement that uses a public copy fails, including for assets outside
the repair list. Private retirement of a repaired asset can reject its earlier
handoff receipt.

After any applied repair, use a release that reads current hashes. Pause
reading and retirement before a downgrade. Restore consistent pre-repair
state to run v0.4.12, including any sources retired since the repair. An old
publication journal alone can lose new reservations and cannot restore deleted
files. Keep the relocation plans as evidence of the original moves.

## Files in manual treatment

Booksys stops the automatic identification of a file after three completed
searches without an accepted identity. See decision 26 in spec 0003. The
funnel column `manual_treatment` counts these files per source. No migration
and no catalogue pass is necessary: the workers derive the state of existing
files when they read them.

To resolve a file, approve its name with `approve-names`, or give an exact
catalogue reference with `enrich --asset <asset-sha256> --source <provider>:<reference>`.
`enrich` without `--source` is a search like the others: it counts, and it does
not search a file in manual treatment. Add `--reception <directory>` to let it
compare the cover. Without this option, a search that needs the cover does not count. To search exact files again, use:

```bash
python -m library.cli --state <state-directory> reset-identification <asset-sha256>...
python -m library.cli --state <state-directory> reset-identification <asset-sha256>... --apply
```

The command previews by default. It changes only files in manual treatment and
gives them three new searches. The other outcomes write nothing: `not_manual`,
`content_screen`, `unknown_asset`, `in_progress` and `inputs_changed`. The
workers can run during the command. Discovery schedules the search.

The count is in the asset record as `identification_failures`. The database
schema does not change. A release up to v0.4.11 keeps this field but ignores
it: after a rollback, that release searches the files in manual treatment
again, each week and after each method change. It does not count those
searches. When this release returns, a recorded count continues where it
stopped. A file without a count and with a completed search is manual.

The record of an earlier search is its last outcome. If the last search of an
existing file ended with a provider fault, its record does not prove an
earlier completed search. That file starts at zero.

## Blocked series

Set `BOOKSYS_SERIES_BLOCKS_FILE` to a read-only YAML file to block series on
arrival. See decision 27 in spec 0003. Without the variable there is no rule.
Mount the same file and set the same value on discovery, intake, evidence,
metadata and copies.

```yaml
schema: 1
rules:
  - id: rule-1
    sources: [BD_X18, BD_Adults]
    names: ["Example Series"]
  - id: rule-2
    sources: [BD_X18]
    patterns: ['^example saga( part \d+)?$']
```

- `sources` are Telegram source names, such as the funnel shows.
- `names` ignore case, accents and punctuation. `Example Series` matches
  `Example_Series T03.cbz`, `Example Series - 03.cbz` and `example series ch 4.cbz`.
  A final channel signature is not part of the name: a known handle, such as
  `@BD_X18`, or an `@handle` after a space or in brackets. `Example Series@Home` is
  another name and does not match. The rule also does not match
  `Example Series 3.cbz` or `[Author] Example Series T03.cbz`:
  a bare number or a prefix can belong to another series. Use a pattern for these.
- `patterns` are regular expressions for the same text. The text has lower
  case letters without accents and one space between words. A pattern must start
  with `^` and end with `$`. Do not nest repetitions, such as `(a+)+`: they can
  take a very long time on some names.

Check the file before you activate it. This command reads the catalogue and
the reading publication table, and changes nothing. It needs the reading root:

```bash
python -m library.cli --state <state-directory> preview-series-blocks <rules.yaml>
```

It lists the recorded files that each rule names:

| Result | Meaning |
|---|---|
| `would_block` | The rule blocks this file at the next stage. |
| `already_blocked` | An operator rule blocked this file. |
| `already_screened` | The text screen excluded this file before. The rule changes nothing. |
| `published` | The file is in the reading library. The rule does not change its record or its file. `path` gives its path. |
| `not_changed` | The file is or was classified without a publication, or is excluded for another reason. Reading excludes a classified file when it tries to publish it. |

If [source retirement](runtime.md#retirement-of-adult-sources) is on, a block
also deletes the source and private CBZ of a file without a reading receipt.
This cannot be reversed. Run the preview before you activate a rule.

A block is permanent for the workers. If you remove a rule, its files stay blocked.
Only an operator command can remove the block of exact files, after a check of the
work. Remove the series rule and restore the source files first:

```bash
python -m library.cli --state <state-directory> clear-content-block <ids.txt> --label <decision> --reason <fact>
```

The default only previews. `--apply` keeps the label, the reason and the previous
block in `content_clearance`. A file that the text screen or a series rule still
names gives `content_screen` and does not change. A file whose deletion has started
gives `source_retired`. A cleared file gets a new search. To publish it by its file
name, run `approve-names` next. The workers
read a changed file at their next step. A changed rule starts one discovery
pass. If the file is missing or invalid, intake, evidence, metadata and
copies wait with the reason `schema_invalid`, reading waits, and the discovery
process stops with the error. No task loses an attempt. Correct the file to
continue.

The database schema does not change. A release up to v0.4.11 keeps
`operator_block` and treats the file as an ordinary screened file. It does not
read the rule file, so it does not block new files. That release can also
complete a queued block task without a block. When this release returns, save
the rule file again: its new modification time gives each block task a new
revision, and discovery visits the files again.

## Library funnel

`ops/library_funnel.py` prints the canonical read-only funnel: origins per
source and channel, distinct assets per admission status, unresolved assets
with their evidence, the top unresolved reasons and open work items. The query
is `ops/library_funnel.sql`. It joins each element of
`assets.payload.record.origins` to `origins.id`. An asset with origins from
several sources counts once per source.

```bash
python3 -I ops/library_funnel.py --psql-command '<read-only psql wrapper>' \
  --upstream sync-status.json --output funnel.json
```

`--upstream` takes the tdl `sync-status.json` and shows the producer count next
to the registered origins. `--dsn-file F --schema S` uses a read-only psycopg
transaction instead of a psql command.

### Protective text screen report

Run the funnel from the checkout with the read-only PostgreSQL wrapper. The
wrapper role must be able to read `reading_publications`. The command reads no
media. Standard output contains only the asset IDs of matching
confirmed publications.

```bash
umask 077
python -m ops.library_funnel --psql-command <read-only-psql-wrapper> \
  --screen \
  --output <private-directory>/cohorts.json > <private-directory>/published.ids
```

The optional output file starts with mode 600. It records counts and IDs per
source. Held assets have a holding admission or a private work result. Queued
assets have a ready, claimed, waiting or blocked evidence, metadata, copies or
reading task. Published assets have a confirmed publication receipt. Cohorts
can overlap. One asset can belong to more than one source. The database read
uses a single snapshot. The report
also counts receipts whose catalogue record is missing. For those receipts
the screen can use only the retained reading path.

## Operational schema 3

Stage workers and the library CLI verify the PostgreSQL authority and schema at
startup. Standalone mirror routing runs a full catalogue audit.

Schema 3 keeps admission proof in the copy operation and points the current
asset to it. See the [schema map](schema-3.md) for the cold conversion.
Use tools that match the retained database schema for recovery.

## Shared solver

The collection client can use a shared solver with the FlareSolverr API in place of the Byparr image.
The contract is qualified against GoAndBypassCloudflare v3.0.12. Byparr stays the default.

Set `BOOKSYS_SOLVER_HOST` to the host name and pass the same host in `--byparr`, for example
`BOOKSYS_SOLVER_HOST=solver` with `--byparr http://solver:8191/v1`. Clear HTTP is accepted only for
loopback and for a container name without a dot. Other hosts need HTTPS.
To go back to Byparr, restore `--byparr http://byparr:8191/v1`.

Use a route that exposes `/v1`, `/health` and `/browsers`:

- `/browsers` shows a busy pool. The solver itself queues a request without a signal until the budget
  ends. Without this route, a busy solver is reported as `browser_timeout`.
- `/health` is necessary for recovery after `cleanup_failed`.
- A reverse proxy must wait longer than `BOOKSYS_BYPARR_BUDGET` plus 20 seconds.

Differences from Byparr:

- Each request sends `waitInSeconds: 1`. The solver then skips its response cache, so an old category
  page cannot advance the cursor.
- The solver does not return the remote `Retry-After` header. After a remote 429, the collection waits
  its minimum of 15 minutes. If the solver returned cookies, the next read is direct and honors `Retry-After`.
- The client accepts one site, checks the final address and the page content, and logs each read with
  the request ID that the solver receives in `X-Request-ID`.
