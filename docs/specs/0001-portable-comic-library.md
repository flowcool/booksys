# Portable comic library

Status: updated for the lab runtime of 13 November 2026.
See the [architecture](../architecture.md) and the
[work identification scope](0003-work-identification-and-metadata.md).

Keep a local library usable without Bookys or a specific reading application.
Process tracked Booksys PDF, CBZ and CBR inputs and finished single-volume ZIP
and RAR page archives. Preserve original downloads, except the Telegram sources
that [source retirement](#adult-source-retirement) deletes.
Track completed Telegram receipts as reception input. Validate the retained
file through the shared external reader before metadata or copy work starts.
Keep unrelated downloader files outside this pipeline.
Publish independent CBZ copies with supported ComicInfo.xml metadata.
Keep source and output hashes, file origins and transformation journals.
Keep the source `Genre` when the work supplies no genre, subject to the
[metadata rules](0003-work-identification-and-metadata.md#metadata-and-provenance).

Validate source integrity and converted page content independently.

Florent decision 2026-12-06. Keep two whole-file SHA-256 proofs for each
published copy. Establish source identity once. Reuse the intake digest when
the file identity still matches. Read back the synced CBZ once to compute the
installed digest. Verify that publication installs the file that passed readback.
On recovery, recompute any proof that is no longer available.

For archive sources, decode each page during conversion. Independently read
the output ZIP to check CRCs, member order, page digests and ComicInfo metadata.
Compare the page bytes with the validated page digests to avoid a second pixel
decode. Keep image validation for PDF output.

Reject unsafe archive paths and incomplete inputs.
Accept single comic files up to 2 GiB for validation (Florent's decision,
1 December 2026). Reinspect eligible size refusals from earlier reader policies.
A bundle contains separate complete files. A published integral remains one work.
Preserve parent/member hashes and deterministic staging for bundle retries.

Use local PostgreSQL as the operational authority.
Use work_items for collection, intake, metadata, copies and routing.
Keep stage transitions and file operations recoverable.
Do not repeat an uncertain downloader or file operation without reconciliation.
Keep credentials and operational evidence outside Git.

Organize classified copies by family, series and issue when supported.
Publish WEBTOONSVF chapters separately under `webtoon/<series>/<chapter>/`.
Each file version keeps its own managed directory with `book.cbz` and `fiche.md`.
Use the Telegram index title and filename chapter from rule 13 of spec 0003.
Keep missing metadata explicit. Preserve original files during later enrichment.

When Booksys has enough evidence to publish a reading CBZ, use the
[reading naming rules](0003-work-identification-and-metadata.md#reading-names).
Use `reading/adult/` for adult books without chapters. Use the BD layout
for numbered books and keep standalone books under `adult/_oneshots/`.
Publish each qualified adult chapter under `hentai/<series>/`, using its real
chapter number. Apply rule 24 of spec 0003 even if earlier chapters are absent.
Write `AgeRating=Adults Only 18+` and keep the original genres.
Read the publication journal under the publication lock before each write sequence.
The journal is the PostgreSQL table `reading_publications`. Reuse a snapshot only
when no write changed the table. Commit the pending receipt before linking the
file. Commit the final receipt only after the link and the directory sync.

Publish each asset once. Keep its asset and issue in the journal so later
revisions cannot publish it again. Komga can update its catalogue and the
reader-facing file after publication. Keep the private Booksys admission
record. Keep the original unless source retirement applies. Infra owns Komga deployment.
Bookys and Telegram admissions committed before the continuous cutoff use the same rules
through the historical backfill setting in [runtime](../runtime.md#continuous-reading-publication).

Hold continuous reading work while metadata for the same asset is ready,
claimed or waiting. Keep its attempt count. Discovery checks the hold again
and requeues the work when both the metadata and family holds clear.
While the queue has work, run reading steps up to the pass time budget.
Finish the current step, then give copy admission and retirement a turn.

## Retained reading relocation maps

Keep the publication reservations and both historical relocation journals.
A completed map reserves effective paths and issue aliases. Apply the regular
map before the adult map. Its hashes describe the relocation at that time.
Keep reader edits and the original retirement proof. Block publication while
a journal records an unfinished move or rollback.

The SHA-256 in `reading_publications` records the current bytes installed by Booksys.
If Booksys changes a published CBZ, it must verify the new SHA-256 and commit it
under the reading publication lock, with recovery after an interruption.
The publisher can also [replace a matching scan](../reader-selection.md). A separate exact-list
repair corrects the hashes from the historical adult rating move.

## Automatic private CBZ retirement

After a completed publication, the continuous copies worker automatically
retires the private CBZ. It keeps the admission record, file hashes, fiche
and original. A durable queue follows the finished publication journal.
A restart recovers an obligation from that journal. Qualification binds the
published hash and the current private hash independently for the same asset.
Before the first automatic reclaim, Booksys can use a public CBZ with the
same hash as the private CBZ. It locks the library and the reading copy.
It checks the original, the admitted ComicInfo and the current admission.
It requires one complete reading reservation and a clear public path.
It reads the public CBZ and checks its hash. If a check fails, it keeps
the private bytes. It checks the files and the current admission again
before it moves and removes the private CBZ.

For other reclaims, Booksys reconstructs the exact private CBZ from the
original and admitted ComicInfo. This rule also applies after an interrupted
reclaim. Booksys writes the receipt and seal before it removes the private
bytes. The receipt records when Booksys used the public CBZ as proof.
Booksys keeps the original and the reconstruction inputs. The retired
admission stays in the catalogue history.

If source retirement is on and accepts the source of the asset, Booksys does not
reconstruct the private CBZ (Florent decision 2026-12-29). The source goes next,
so the proof has no later use. Booksys verifies the source and the public CBZ
against its reading receipt instead, and checks them again before it removes the
private bytes. The receipt records `published_copy`. If the public CBZ is absent
or changed, the private CBZ stays.

## Adult source retirement

Florent decision 2026-12-29. The final reading CBZ replaces the downloaded adult
source. The deployment setting is off by default. It names its scope.
`adult` accepts the direct files of the adult Telegram feeds. Florent decision
2026-12-30: `telegram` also accepts direct files from the configured standard
Telegram feeds after a verified publication. Personal originals stay outside
both scopes.

Three classes are eligible:

- A published asset. Its reading receipt is committed, its public file has the
  SHA-256 of that receipt now, and its private CBZ is already retired. In
  `telegram` scope this also includes approved standard names.
- An operator duplicate (`DOUBLON`). The same publication checks apply to the kept
  copy, which must not be excluded or be a duplicate of another asset. The
  duplicate must have no reading receipt of its own. Booksys also deletes its
  private CBZ files. A duplicate that reader selection found alone is not in
  this class. Only adult Telegram sources qualify.
- An asset that an operator series rule blocks. No publication is necessary. With
  a reading receipt, only a title match permits deletion. Delete the public
  file first, then the private copies and the source. Keep the reservation.
  The automatic text screen alone does not make an asset eligible. Only adult
  Telegram sources qualify.

All linked files of the asset must pass, or none is deleted. Each file must be a
regular file under its source root, without a symbolic link, with the size and
SHA-256 of the intake receipt. No other asset or origin can use it, and no work
can be active for the asset. Bundles, bundle members, multipart sets, pyLoad
downloads and personal files are not eligible. An asset with a personal origin
keeps every source file, including its Telegram origins.

Private CBZ files include the retained generations. The fiche stays.

Booksys first records one intent for all files of the asset. It repeats the
checks under the publication and catalogue locks, deletes the files, syncs the
directories and records one receipt for each file. An interrupted run resumes from the intent.

A retired source is a final state. No stage reads the asset again, converts it
or reports the absent file as a failure. A later metadata or method change does
not touch the published file. The same bytes from another message stay attached
to the same asset, and Booksys deletes them under the same rules.

## Bundle limits

Bundle source sets and total expanded contents each have a 20 GB ceiling
(20,000,000,000 bytes). Keep 1 GiB per child, 64 complete comics, 64 volumes
and 256 entries, plus the existing CPU, memory, time and integrity checks.
Policy comic-bundle-4 permits ordinary reinspection after earlier size
rejections. Retained comic-bundle-2 and comic-bundle-3 manifests remain
readable with the existing integrity and provenance checks.
