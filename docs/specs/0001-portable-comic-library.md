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

When Booksys has enough evidence to classify a comic, publish its reading CBZ
under the accepted family and series. Give it a clean issue filename and include
the title when Booksys can verify it. Publish the reading copy once. Keep its
asset and issue in the journal so later revisions cannot publish it again.
Komga can update its catalogue and the reader-facing file after publication.
Keep the original and the private Booksys admission. Infra owns Komga deployment.

An exact published receipt can permit reversible retirement of the private
CBZ. Keep the admission record, file hashes, fiche and original. Verify the
current admission against the completed receipt. Rebuild the private CBZ from
the original and the admitted ComicInfo bytes. Require the exact admitted hash
before moving the CBZ to private recovery. The recovery copy stays on the same
filesystem. This move frees no space. A separately approved reclaim can unlink
the retained CBZ after a fresh exact reconstruction and a durable seal. Keep
the original reference and original ComicInfo bytes for private reconstruction.
A retired admission stays historic while central metadata improves. The
ordinary copies worker does not recreate its CBZ. These actions do not read
the reader-facing file.

Bundle source sets and total expanded contents each have a 10 GB ceiling
(10,000,000,000 bytes). Keep 1 GiB per child, 64 complete comics, 64 volumes
and 256 entries, plus the existing CPU, memory, time and integrity checks.
Policy comic-bundle-3 permits ordinary reinspection after earlier policy
rejection. Retained comic-bundle-2 manifests remain readable under strict
manifest and provenance verification. No schema conversion is required.
