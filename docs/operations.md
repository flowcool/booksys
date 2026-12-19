# Runtime configuration

Set these variables in the stack file under each service's `environment`.
Values must be positive integer seconds. Invalid values stop startup with an
error that names the variable. Each process reads them once at import time.
Recreate the affected services after a change. An image build is not required.

| Variable | Default | Effect | When to raise |
| --- | --- | --- | --- |
| `BOOKSYS_BYPARR_BUDGET` | 120 | Default client solve budget and API default/maximum. Includes browser startup and navigation. The client sends `maxTimeout` in milliseconds and allows another 20 seconds for HTTP cleanup. | A slow host cannot finish a valid solve within the current budget. Set the same value on the collection client and Byparr service. |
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
Enable only on discovery with `BOOKSYS_TELEGRAM_PULL=1` and
`BOOKSYS_TELEGRAM_SCOPES=BD_X18,bd_fr`. Pull starts disabled by default.
Add `webtoons-vf` after acceptance of the manual 50-chapter pilot and
confirmation that the producer limits its feed to the confirmed manifest.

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

Use Activity diagnostics for discovery. The event detail gives the scope and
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

## Submit completed Telegram documents

Prepare a private JSON Lines file with one line per completed document.
Use an approved scope. Start with an explicit list of 50 files. Review intake
errors and copy outcomes before submitting the rest. Check identification yield
for BD_X18 and bd_fr. Check chapter grouping separately for WEBTOONSVF.

Stage each completed file under
`$BOOKSYS_ORIGINALS_ROOT/booksys/telegram/<channel>_<message>/`.
Keep the path stable after submission. Booksys reads that exact file through
the originals mount. Keep the archive and the retained trial files in place.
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

## Look up and review webtoon series

Use the state directory shared by the selected instance's workers. Pass each
confirmed index title as one argument. The lookup reuses each stored decision.
It sends the title to MangaUpdates and reads the accepted series record for
credits. Requests run in sequence with at least one second between starts and
up to three attempts per request. On provider failure, rerun the command later
to continue after the titles already saved.

```sh
python -m library.mangaupdates --state-dir "$BOOKSYS_STATE_DIR" lookup 'Index title' 'Another title'
python -m library.mangaupdates --state-dir "$BOOKSYS_STATE_DIR" review
python -m library.mangaupdates --state-dir "$BOOKSYS_STATE_DIR" review 'Index title'
python -m library.mangaupdates --state-dir "$BOOKSYS_STATE_DIR" accept 'Index title' 123 --by "$USER"
python -m library.mangaupdates --state-dir "$BOOKSYS_STATE_DIR" reject 'Another title' 456 --by "$USER"
```

Use a candidate's `mu_id` from the review output. Acceptance can read the
candidate's series record for credits. Rejection leaves the candidates available
for later review. Keep `webtoon-series.yaml` with the Booksys state backups.

The copy worker applies accepted references to ComicInfo on its next discovery
pass. It uses the same journal and recovery procedure as other managed copies.
For the identification yield, divide `identified_assets` by
`identification_attempted_assets` in `/api/status` when the denominator is
positive. Read `webtoon_assets`, `webtoon_review_assets` and `webtoon_copies`
separately.

## Replay retired intake

After you verify the retained archive proofs, set
`BOOKSYS_REPLAY_RETIRED_INTAKE` on discovery to the space-separated
`source-<sha256>` task IDs. Use only the IDs in the recovery plan.
Discovery uses the current retired package and schedules one replay for each
eligible task. It does not replay sources outside the list.

Check that each selected intake task completed with the replay method. Check
the recovered child and copy records before you remove the setting.

## Copy-journal lookup index

Before activating the indexed copy-journal reader on an existing authority,
stop the application roles and run from the candidate image with the migration
credential: `python -m library.copy_operation_index --dsn-file <private-migration-dsn> --schema booksys`.
This explicit, repeatable operation creates `copy_operation_asset_v1(text)` and
`copy_operations_asset_v1`. It reads existing journals to build the index. It
does not rewrite journal payloads or change task outcomes. Fresh isolated stores
install the same index at creation. The function body is versioned and must not
be replaced under an existing index.

The reader selects only the requested asset and malformed ownership scopes.
Malformed unrelated journals still stop recovery through the existing checks.
If the install fails, its transaction rolls back; do not activate the new reader.
For application rollback, restore the preceding image through normal activation
and retain this additive function/index. No historical conversion is required.

## Reader-reference lookup index

Before deploying the first release with indexed reader-reference checks, stop
the Booksys application writers and keep PostgreSQL running. From the
candidate worker image, run:

```sh
python -m library.reader_reference_index --dsn-file <private-migration-dsn> --schema booksys
```

The command builds a partial index from the retained asset records and
refreshes planner statistics. It can run again safely. Fresh catalogues create
the index at initialization. If installation fails, keep the preceding
release and restore the service state. If the application rolls back later,
retain the additive index.

After deployment, preview each approved pair with the reader-selection command
and compare its journal and paths with the reviewed preview. Stop on any
failure or difference. See [Reader copy selection](reader-selection.md).


## Library funnel

`ops/library_funnel.py` prints the canonical read-only funnel: origins per
source and channel, distinct assets per admission status, unresolved assets
with their evidence, the top unresolved reasons and open work items. The query
is `ops/library_funnel.sql`. It joins each element of
`assets.payload.record.origins` to `origins.id`. An asset with origins from
several sources counts once per source. Do not add a view to the Booksys
schema: schema conversion fingerprints every relation and requires a primary key.

```bash
python3 -I ops/library_funnel.py --psql-command '<read-only psql wrapper>' \
  --upstream sync-status.json --output funnel.json
```

`--upstream` takes the tdl `sync-status.json` and shows the producer count next
to the registered origins. `--dsn-file F --schema S` uses a read-only psycopg
transaction instead of a psql command.

### Protective text screen report

Run the funnel from the checkout with the read-only PostgreSQL wrapper and the
authoritative reading publication journal. The journal argument can be
`/dev/stdin` when the journal is streamed from the reading mount. The command
reads no media. Standard output contains only the asset IDs of matching
confirmed publications.

```bash
umask 077
python -m ops.library_funnel --psql-command <read-only-psql-wrapper> \
  --screen-journal <reading-root>/.booksys/reading.yaml \
  --output <private-directory>/cohorts.json > <private-directory>/published.ids
```

The optional output file starts with mode 600. It records counts and IDs per
source. Held assets have a holding admission or a private work result. Queued
assets have a ready, claimed, waiting or blocked evidence, metadata, copies or
reading task. Published assets have a confirmed publication receipt. Cohorts
can overlap. One asset can belong to more than one source. The database read
uses a single snapshot. The journal reflects the time it was read. The report
also counts receipts whose catalogue record is missing. For those receipts
the screen can use only the retained reading path.

## Operational schema 2 conversion

Stage workers and the library CLI verify the PostgreSQL authority and schema at
startup without a full catalogue scan. The library controller and the standalone
package retirement and mirror routing tools still run the full catalogue audit.

Schema 2 stores operational scalars and queried collections in typed columns
and keyed relations. Existing raw payloads, journals, source evidence, hashes
and file references remain intact. Exact raw values still fence completions.
Workers require schema 2. They never convert schema 1 at startup. Old workers
reject schema 2. Do not mix writer versions.

Run the explicit conversion from the exact candidate with all application
writers stopped. Use a consistent isolated database copy first. Retain the
source dump and technical recovery set. The credential must belong to a
migration role and use an owned private file. Use a new report path in an
existing writable directory. The qualified conversion budget is 1800 seconds;
the CLI default is 600 seconds.

```sh
python -m library.operational_conversion \
  --dsn-file /private/migration.dsn \
  --schema booksys \
  --authority YOUR_AUTHORITY_ID \
  --writers-stopped \
  --seconds 1800 \
  --report /private/proof/operational-schema-2.json
```

The command locks the existing tables. It converts in one transaction. It
validates promoted values, ordered relations and current admission manifests.
It compares every original column value and raw payload hash before and after
conversion. It installs change-token triggers and selects schema 2 only after
these checks. It does not call providers, native download services or media
readers. It does not reset retries, deadlines or uncertain operations.

An incompatible value stops conversion with its table and row key. Keep the
diagnostic and resolve the value's accepted semantics before retrying. A failed
transaction leaves schema 1 and its rows unchanged. A report that only says
`conversion_started` is not success. If commit acknowledgement is lost, read
back the schema marker and retain the report before any dependent action.

After successful conversion, run the reader identity conversion below if the
candidate requires it. Bind the exact candidate with the existing activation
command while roles remain stopped. Recreate the selected roles
through the deployment runbook. Verify the delivered version and business
progress. This conversion command does not authorize a live migration or start
workers. After schema selection or new writes, retain later data and effects
and repair forward. Do not restore the old dump over later business writes or
restart an old image against schema 2.

The focused conversion test is `tests.test_operational_conversion`. Set
`BOOKSYS_TEST_PG_DSN_FILE` to a private credential for a throwaway PostgreSQL
18.6 instance. The tests create separate random schemas. Never point this
variable at shared mutable state.

## Reader identity conversion on schema 2

The copies worker reads a compact identity projection from `assets.reader_identity`.
PostgreSQL computes it on insert and when the payload is written. Schema version
2 and the original payloads remain in place. The candidate requires the
completed conversion. If the source uses schema 1, run the schema 2 conversion
above first.

1. Stop all Booksys application writers and verify they are stopped. Keep the
   database running. Retain a consistent source dump and the technical recovery
   set. Use the exact candidate worker image for the following one-shot command.
2. Run as the PostgreSQL migration role (`booksys_migration` for Booksys Lab).
   Supply the selected authority ID and the private migration DSN file. Use a
   new report path on a retained mount.

   ```sh
   python -m library.operational_conversion --reader-identity \
     --dsn-file /private/migration.dsn --schema booksys \
     --authority YOUR_AUTHORITY_ID --writers-stopped --seconds 600 \
     --report /private/proof/reader-identity.json
   ```

3. Before recreating roles, read the report. Require `conversion_committed`,
   schema version 2, the expected authority ID and `assets_checked` equal to
   the asset count. The command verifies every value against its payload.
   Recreate the roles with the candidate tag in the normal deployment order,
   with intake last.

The command commits batches of 200 rows. A failed or interrupted run keeps
completed batches. Keep the writers stopped, retain the previous report and
rerun with a fresh report path. A report that says `conversion_started` requires
readback. A repeat run checks every row again. Stop on a readback mismatch and
retain the asset ID from the diagnostic.

To roll back the application, recreate the roles with the preceding worker
tag. Keep the column, trigger and later data. v0.2.65 uses schema 2 and explicit
asset column lists, so it can write with the additive schema. The same trigger
keeps the projection current during rollback.
