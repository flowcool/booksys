# Portable comic library

Status: updated for the lab runtime of 13 November 2026.
See the [architecture](../architecture.md) and the
[work identification scope](0003-work-identification-and-metadata.md).

Keep a local library usable without Bookys or a specific reading application.
Process tracked Booksys PDF, CBZ and CBR inputs and finished single-volume ZIP
and RAR page archives. Preserve original downloads.
Track completed Telegram receipts as reception input. Validate the retained
file through the shared external reader before metadata or copy work starts.
Keep unrelated downloader files outside this pipeline.
Publish independent CBZ copies with supported ComicInfo.xml metadata.
Keep source and output hashes, file origins and transformation journals.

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
Give adult works a separate Komga root at `reading/adult/`. Use the BD layout
for numbered books and keep standalone books under `adult/_oneshots/`.
Write `AgeRating=Adults Only 18+` and keep the original genres.
Publish the reading copy once. Keep its asset and issue in the journal so later
revisions cannot publish it again. Komga can update its catalogue and the
reader-facing file after publication. Keep the original and the private Booksys
admission. Infra owns Komga deployment.
Bookys and Telegram admissions committed before the continuous cutoff use the same rules
through the historical backfill setting in [runtime](../runtime.md#continuous-reading-publication).

Hold continuous reading work while metadata for the same asset is ready,
claimed or waiting. Keep its attempt count. Discovery checks the hold again
and requeues the work when both the metadata and family holds clear.
While the queue has work, run reading steps up to the pass time budget.
Finish the current step, then give copy admission and retirement a turn.

## Relocate existing reading copies once

Before the first Komga scan, use an approved manifest to move the existing
reading CBZs to the new paths. Komga has no installed catalogue or reading
progress to migrate. This is a one-time operator action.

- Reconcile the current reading tree with all publication receipts. Report
  each file as a move, already at its intended path, or held with its reason.
  Report unmanaged paths separately. Refresh the inventory at cutover.
- Record the asset, issue reservation, source and destination, original CBZ
  SHA-256 from the receipt, and current reader-facing file SHA-256 and size.
  The current CBZ can contain operator edits. Move those bytes on the same
  filesystem. Leave the original download, Booksys admission and original
  receipt intact.
- Hold missing, unmanaged, symlinked and ambiguous files. Check names against
  the full current inventory, including held files and completed moves.
  Compare names after Unicode normalization and case folding. An occupied
  destination or a source and destination overlap requires an explicitly
  verified staging plan for the same inodes, or stays held.
- Exclude automatic reading publication during the move. Keep a durable
  manifest and per-file recoverable state before changing any path. Use
  filesystem operations that preserve an unexpected file. Read back the live
  digest and size at the new path. Stop on drift or an uncertain move.
- Record verified effective paths and any proven issue or run aliases outside
  the publication receipts. The publisher uses that information to reserve
  names and to place later issues in the same folder. It keeps existing
  asset and issue reservations, including held entries. Resume publication
  after the move or rollback is verified. Recovery may complete or reverse
  an interrupted move using the same manifest. A rollback must also refuse
  changed bytes and occupied paths.
- Keep automatic private retirement bound to its original publication receipt,
  private admission and retirement proof. A change to an effective path
  does not alter that proof or cause retries, a new retirement or a recheck of
  reader-facing bytes.

Acceptance in isolation covers an edited CBZ, a collision with an unmanaged
file, a case or Unicode collision, an interruption after moving bytes, and exact
rollback. Verify original receipts byte-for-byte, stable retirement proof,
continued publication of new issues, and zero republications of moved or held
assets. Before cutover, account for every live file and reserve every approved
destination. After cutover, verify the approved hashes, counts and effective paths.

Use a separate approved manifest to move existing adult reading CBZs to
`adult/`. Start from the current path in the naming journal when it exists.
Keep the original publication receipt. Add the adult rating if it is missing.
Keep the original CBZ bytes in private recovery when the rating changes.
Run the adult relocation only by operator command.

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

Bundle source sets and total expanded contents each have a 10 GB ceiling
(10,000,000,000 bytes). Keep 1 GiB per child, 64 complete comics, 64 volumes
and 256 entries, plus the existing CPU, memory, time and integrity checks.
Policy comic-bundle-3 permits ordinary reinspection after earlier policy
rejection. Retained comic-bundle-2 manifests remain readable under strict
manifest and provenance verification. No schema conversion is required.
