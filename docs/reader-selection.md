# Reader copy selection

Booksys compares the SHA-256 of every page in reading order. It uses the
validated CBZ output manifest. This includes converted PDF pages. It keeps
the first verified classified copy that matches the confirmed work and pages.
A proven edition stays accessible if the default lacks that edition proof.
Uncertain comparisons appear in the publication reason. Originals and their
origins stay in the catalogue.

An asset already in holding can gain a duplicate reference when identification
completes. Its holding copy stays in place. Periodicals and webtoons use their
existing publication rules.

A shared title alone does not hold a copy when the series or number differs
and Bedetheque identifies two different albums. Many volumes use the series
name as their title.

## Choose a reading scan

A personal collection copy outside reading scope with no reading reservation
never holds, replaces or removes another copy.

1. Compare possible copies of the same work. Periodicals, chapters and
   integrals bypass image comparison (`publish, not compared`).
   A published integral stays a possible copy of a normal volume: the pages decide.
2. Require at least four usable pages per copy. At least 80% of the longer
   usable sequence must match in order. Page counts can differ.
3. Without a match, publish separately if the issue and path are free.
4. Before publication, prefer the higher median page area in pixels.
   Break ties by larger source size, then higher asset ID.
5. Replace a matching public copy only if the new median area is at least
   20% higher. Otherwise keep the public copy. Booksys keeps the previous
   file in `.booksys/*.retained.cbz` and never deletes it.
   The reading worker [recovers interrupted replacements automatically](runtime.md#external-changes-to-reading-files).

## Recheck held copies

Set `BOOKSYS_READING_PUBLICATION_PAUSE=1` on the copies worker.
Use its reading configuration. Preview all holds or append full asset IDs.

```sh
python -m library.cli --state "$STATE" recheck-reviews --library "$LIBRARY"
```

Read each decision and its peer. Resolve errors before you reopen a copy.
Apply to the selected IDs. Omit the IDs to reopen all eligible reviews.

```sh
python -m library.cli --state "$STATE" recheck-reviews "$ASSET" --apply
```

This changes `work_unconfirmed` to `pages_differ` without reading images.
Remove the pause. Discovery resumes scan-choice holds even without `--apply`.

## Preview

Run the report with the selected catalogue and reader library. This command
uses read-only catalogue access and verifies the managed files of each proposed
pair. Repeat it after the catalogue changes.

```sh
python -m library.cli --state "$STATE" reader-selection --library "$LIBRARY"
python -m library.cli --state "$STATE" reader-selection --library "$LIBRARY" \
  --select "$KEEP_ASSET" "$RETAIN_ASSET"
```

Use the full asset hashes from the report. Each selection names one copy to
keep and one to retain in recovery. The report proposes the earliest eligible
copy first. It covers classified copies with current committed journals.

## Apply and restore

Apply only an approved pair during an exclusive maintenance window. Stop the
discovery and copies workers before you apply or restore a selection. The
discovery worker holds a shared `library-cycle.lock` while it runs. Use the
qualified writer and the normal writer preflight options for this library.
In the Booksys lab, use `--lab`.

```sh
python -m library.cli --state "$STATE" reader-selection --library "$LIBRARY" \
  --reception "$RECEPTION" --lab --select "$KEEP_ASSET" "$RETAIN_ASSET" --apply
python -m library.cli --state "$STATE" reader-selection --library "$LIBRARY" \
  --reception "$RECEPTION" --lab --restore "$JOURNAL_ID" --apply
```

The selection saves `selection.yaml` in
`$LIBRARY/.recovery/reader-selection/$JOURNAL_ID/` before it moves the full
managed copy. It checks both file hashes after the move and reads back the
catalogue. A copy that already serves as the default for another asset is
protected. Keep the journal and recovery directory. To resume an interrupted
operation, run the same command again. Stop if the journal, catalogue or
file hashes disagree. Restore an applied selection with this version before
rolling back the worker if the old exposures are required.

At the end of the maintenance window, restart discovery first, then copies.
