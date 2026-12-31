# Work identification, metadata and classification before Komga

Status: accepted by the operator after the eleven-question grilling on 8 November 2026.
Owner: `private-work-item`.
This is the current policy for this change. It supersedes earlier requirements
that make an exact edition a prerequisite for identification or library admission.
Earlier integrity, provenance and recovery requirements still apply.

## Outcome

Produce usable, classified CBZ files with sourced metadata. Identify the album
before trying to establish its exact edition. Reuse existing software components
before writing another metadata or matching engine. Komga deployment comes later.
The running implementation is not evidence that this accepted change is delivered.

## Accepted decisions

1. A reliable title identifies an album. Use series and issue number when they
   exist. A standalone album needs no invented series or issue number. Exact
   publisher, date, ISBN and edition remain unknown until supported.
2. Several edition records may describe one album. Retain their common supported
   information and continue. Keep edition-specific differences unknown. Do not
   combine conflicting records into an invented edition.
3. Identify one album when asset labels contain every informative series and title
   word of a Bedetheque candidate and its number agrees. The file's own Bedetheque
   `Web` can identify that candidate when the numbers agree. A number-first label
   can prove an informative title of at least two words and its number.
   Parsed filename, OCR and captured fields can support a candidate. They cannot
   veto a candidate that meets these rules. Edition variants of one work can
   share a decision. When R3 finds no candidate, a label series that is a
   whole-word prefix of exactly one catalogue family with the issue number may
   route its album to cover confirmation. Map label markers `(Série N)`,
   `Série N` and `- Série N -` to the catalogue ordinal `1re serie` or
   `Ne serie`. An unmarked catalogue family can represent the first series.
   When the label has an informative title after its issue marker, require a
   shared informative title word. Years, digits and punctuation do not count.
   Record ambiguity when another album with the same number covers the label
   title in the returned candidates or in the catalogue lookup.
   Keep the case in review if exact evidence supplies no match.
   If R3 finds no candidate, finds several works, or has an
   incomplete candidate set, apply the existing exact concordance rules.
   Accept one work when exact evidence proves it. Keep the exact proof and
   the R3 receipt. Never choose by score.
   A contradictory number blocks. An informative label title after the issue
   marker blocks a candidate title with no shared word. A valid own `Web` can
   explain a noisy title. Record the mode and matched words with method
   `candidate-concordance-r3-v1`. Keep accepted identities in later cycles.
4. Start with existing metadata, filename, captured source information and
   evidence prepared at intake. Reuse valid prior inspection and metadata
   evidence. One upstream source can suffice for work-level identification.
   An unresolved contradiction prevents identification.
5. Organize classified copies by BD / Manga / Comics, then series and issue.
   Use the title when a series or issue does not exist. Keep genres as multiple
   metadata tags. A genre does not create another physical copy. Keep an unknown
   family explicit rather than inventing one to complete a directory path.
6. Mark adult content when a source explicitly identifies adult or erotic content.
   Keep the source reference. A missing recommended age stays unknown. Do not
   infer a numeric age from an adult tag, a cover, or missing source data.
7. An identified album can be classified when sources disagree on a secondary
   field. Mark that field for review. Keep its assertions; omit an unresolved
   value from authoritative exports. Identity contradictions still require review.
8. One integral in one file remains one book. Do not split its pages into albums.
   A download bundle containing complete separate files is handled album by album.
9. Identical bytes share one managed copy and retain every source origin.
   Different files remain distinct versions until comparison. Do not assert that
   they are the same edition, or silently replace one version with another.
10. Convert technically valid unidentified comics into CBZ in the holding area
    labelled “À identifier”. Keep them available outside the classified collection.
    Keep identification and classification status separate from technical validity.
11. Retry unresolved identification weekly. Make the task due immediately when
    the method changes or useful new evidence arrives. Decision 26 limits these
    searches to three failures. Keep accepted identities. Reuse inspection and extraction results when their inputs and method remain
    valid. A temporary provider error uses bounded retry.
12. Periodical issues (operator decision, 23 November 2026). A closed list in data
    names periodical titles. The list includes Fluide Glacial, Fillette, Tintin
    Hebdoptimiste and Nouveau Tintin. On 24 November 2026, the operator added Les
    Amis de Jacobs, Schtroumpf Fanzine, La Semaine de Charlie, Psikopat,
    Tchô ! Le mégazine, Vécu and Pif le Mag. An asset whose file evidence
    names one listed title and one issue number is a periodical issue. Booksys does
    not send it to BDneX or to album discovery. A Bedetheque album record is not
    evidence for a periodical issue, even with the same number (for example a
    Fluide Glacial recueil). The title and the issue number come from file evidence
    with their provenance. The status is "periodical, named from file". It is
    separate from "identified" and from "À identifier". The CBZ goes to a separate
    `Périodiques` area, then title and issue. ComicInfo holds only `Series` and
    `Number` from file evidence. Two titles or two issue numbers keep the asset in
    review. Removal of a title from the list returns its assets to the normal
    identification queue. A later periodical source needs a new decision.
    For files from an adult Telegram scope, add BD Penthouse Comix,
    La Poudre aux Rêves and L’Immanquable Hors-série to the closed list.
    Florent, 7 December 2026. Publish an adult periodical when the file proves
    one title and one issue number. A date and an ISSN are optional.
    Require a special-issue marker for L’Immanquable Hors-série.
    Keep missing or conflicting evidence in review. Apply rule 24 to chapters
    and extracts. Publish periodicals under `periodicals/` and set
    `AgeRating` to `Adults Only 18+`.
    If a different asset already uses the issue or the target path, hold the new
    publication. Preserve the existing reading copy.
13. WEBTOONSVF chapters (operator decision, 25 November 2026). Apply this rule
    only when all origins of an asset are documents from Telegram channel
    `1288796629`. Use the `WEBTOONS_LISTS` index title from the manifest for
    `Series`. Keep its display form after normalizing Unicode and spaces.
    Read one chapter number from `Chapitre <number>` or a trailing number in
    the original filename. Use `webtoon` when the origins agree on both fields.
    Send missing or conflicting fields to review. Do not guess the series from
    the filename or use BDneX. Report these chapters and their reviews apart
    from the identification yield. Publish grouped chapters in CBZ under
    `webtoon/<series>/<chapter>/`.
    Booksys searches MangaUpdates once per normalized index title. Accept one
    exact Manhwa title or associated title in the returned results. Ignore
    case, accents and punctuation in this comparison. If there is no unique
    match, keep the top candidates for operator review. Store the series
    reference in keyed YAML. The operator can accept or reject a candidate.
    An accepted reference adds `AlternateSeries`, `Web`, `Manga` and available
    `Writer` and `Penciller` credits. The series reference does not establish
    an album, edition or chapter identity.
14. Dated series (operator decision, 23 November 2026). A Bedetheque series label
    can hold a year, for example "Ajax 1e Série SFPI 1964". The file has no year. In
    the whole numbered index, only this dated series matches the file series and
    issue number. Then this one album may be read as a proposal. Identity requires
    cover confirmation at the calibrated threshold. The title, `Web` and creator
    exemptions do not apply to this case. A file year that differs from the series
    year keeps the asset in review. Two or more dated series with this issue number
    also keep it in review.
15. Accept a finished ZIP or RAR download with the pages of one volume. Use
    the CBZ or CBR reader for the corresponding format. It checks page integrity
    and records the natural page order. It accepts JPEG, PNG, WebP and GIF pages
    and standard ancillary files. These include `ComicInfo.xml`, small `.txt`
    and `.nfo` files, one thumbnail `.db` and `.picasa.ini`. Keep multiple page
    groups pending for review. One volume can contain contiguous numbered
    chapter folders. Do not split volumes. Keep the source and publish a CBZ copy.
    Bundles of complete PDF, CBZ and CBR files use the bundle rules. Nested containers
    and misleading suffixes remain subject to the existing checks.
16. Author and title labels (2026-12-01, coordinator decision under Florent's
    delegation). Use this rule when the file has no series and number proof or
    reliable title proof. Read a possible author from `Author - Title`,
    `Title - Author`, `Title (Author)`, `[Author] Title` or `Title_Author`.
    Query BDneX with at most two title candidates. Require exactly one returned
    album with the same normalized title. Confirm the title on the canonical
    Bedetheque page. Use its series when the title is empty. Require a normalized
    surname from the label to match a writer or artist on that page. Require the
    existing cover check at threshold 40. Record `label-author-title-cover-v1`
    and the evidence. Keep creator-only and cover-only results in review with
    distinct reason codes. Keep the existing rules for bare titles and numbered
    labels.
17. Evidence prepared at intake (operator decision, 1 December 2026).
    Prepare evidence for every new asset and backfill existing assets, unresolved
    first. Keep the original file and its name unchanged. Keep the captured
    source (pyLoad link title or Telegram caption). Derive the clean label on
    read, so a parser change applies at once.
    Limit page reads to the first two and last three pages. Decode EAN-13
    barcodes at intake. Use the selected provider to read printed text when the asset
    has no accepted album or series identity and no barcode yields a valid
    ISBN. Read new arrivals synchronously. Use the Batch API for Mistral
    backfill. Read Gemini backfill one page at a time. Keep failed or expired
    batch items due. Keep completed readings when the provider changes.
    Store the printed text, codes and their page references in the
    central store. Key the evidence by asset hash and method version.
    A printed series or title line from the first two pages may supply a search
    query. Use these queries only to find candidates. Apply the existing exact
    concordance, printed title with creator, R3, cover confirmation and printed
    ISBN rules. A BnF result alone never identifies an asset from an adult
    Telegram scope.
    Keep the asset in review if valid ISBNs point to different works.
    A failed or unavailable reader never blocks metadata.
    Write only confirmed derived fields to ComicInfo. A method version change
    requeues unresolved assets under rule 11, within the limit of decision 26.
    Keep accepted identities.
18. Series identified (operator decision, 1 December 2026).
    Use the status "series identified" when the series and volume are proven
    and album identification is still open. Keep this status separate from
    "identified" and "À identifier".
    Keep unresolved US comics in review. Different runs can reuse the same
    issue number. Continue album identification under the existing rules.
    Confirm the series with a reading of the printed page and a concordant
    catalogue record. A BnF result alone never qualifies an asset from an
    adult Telegram scope.
    Use at least one of these checks to prove the volume:
    - Two distinct pages of the asset show the same volume number.
    - The number from the qualified original filename parser agrees with the
      volume number read on the page.
    - An edition record explicitly gives the volume number. The record carries
      the same checksum-valid edition ISBN as the asset. If a page shows the
      volume number, the edition record must agree with it.

    A series or title lookup alone cannot prove the volume, even if the query
    omits the volume number. Keep the asset in review if the series or volume
    evidence conflicts or if a printed volume number remains unproven.
    For a standalone book without a volume, require the two sources to
    agree on the title and a creator. Use the title fallback in decision 5.
    Publish the CBZ under `<family>/<series>/<volume>` when a volume exists.
    Write the confirmed series and volume to ComicInfo `Series` and `Number`.
    Leave `Number` empty for a standalone book without a volume.
    Add creator and publisher only when confirmed.
    Continue album identification under the existing rules. When those rules
    accept an album, move the copy to the album path with the existing
    tracked, recoverable move.
    Record the method name with the decision. Use it to requeue only the
    affected assets for review and to return their copies to the holding area
    with the existing tracked, recoverable move.
19. Printed ISBN (Florent, 2026-12-05). If the existing decision leaves the
    album unresolved, check its single valid printed ISBN against cached
    Bedetheque album pages. Identify the album if exactly one page has that
    edition ISBN. Record the ISBN, album URL and edition ID in `printed-isbn-bedetheque-v1`.
    Keep the asset in review if identity evidence conflicts or its series label
    differs from the album series. A final parenthesis with only credited names
    can qualify as the same series when the file confirms the issue number.
    For a file name that starts with `Creator - Series`, ignore the prefix
    only when it matches the full normalized name of a credited writer or
    artist with at least two words. The same file name must confirm the album
    series and number. Keep the original label and all other conflict checks.
    This rule uses no cover check or network request.
    When the metadata method changes, make held files with one valid printed
    ISBN and no stored Bedetheque album reference due immediately.
20. Series origin (Florent, 2026-12-05). If an accepted Bedetheque album has no family assertion,
    read `Origine de la série` on its linked series page. Map Franco-Belge to BD, Manga to Manga,
    and Comics to Comics. Autre and a missing value give no catalogue family.
    Record the series URL as the source. Keep the accepted identity when adding the family later.
    Use the accepted catalogue family first. If it is unknown, use a qualified
    Telegram channel. Otherwise leave the family unknown.
    For Telegram, require every linked origin to be a validated standalone
    receipt bound to this asset. All receipts must give the same family. Map
    `BD_FrBe` and `N_art_BD_FRBE` to BD, `N_art_Comics` to Comics, and
    `BD_Mangas` and `N_art_Mangas` to Manga. Keep `N_art_BD_FR` unqualified.
    Infer Comics only after album identification. Leave the family unknown
    when catalogue candidates for a series-only decision disagree on family
    or contradict the proposed channel family.
    Keep the family unknown when there is known adult evidence or an identity,
    family or adult conflict. Retain the receipt identifiers and channels as
    family provenance. Recheck held files through normal discovery. Apply the
    same rule to later arrivals and origin changes.
21. Label hint (Florent, 2026-12-05). If discovery leaves an asset unresolved,
    ask the selected provider for one hint from up to three labels. Store the
    hint, provider, model, input digest and usage. Use `label-hint-mistral-v1`
    or `label-hint-gemini-v1`. Reuse a valid hint when the input digest matches.
    Search for the series. Search for the series with its number if the hint has a number.
    Apply the existing identity checks. Keep the existing page readings.
22. Catalogue one-shots, rule B (Florent, 2026-12-05). Continuous reading publishes an identified
    work with an accepted Bedetheque album and no number as `<family>/_oneshots/<title>.cbz`.
    Use the accepted series name when the title is absent and has no conflict.
    The accepted album is sufficient. Series-page confirmation is optional.
    An accepted album URL with `HS` gives a special issue. `Tome-NTT` gives volume N.
    For either code, get a missing series only from the cached album page.
    Other special edition markers exclude the album from this rule.
    An accepted album URL with `INT` confirms an integral marker and its number, if present.
23. BDneX query fallback (Florent, 2026-12-05). Start with the file label.
    If BDneX returns no candidate, try the qualified printed series and its
    number when present. Use the first two pages or an assertion bound to
    the file. If there is still no candidate, try the stored label hint
    when its input digest matches. Record the query with the candidates.
    Apply the same work and edition checks to every candidate.
24. Adult chapters and private units (Florent, 2026-12-05; updated 2026-12-29).
    Publish one CBZ per adult chapter when the file establishes the series
    and a single chapter number. Require the exact source label to name
    the series before an explicit chapter marker. Require a qualified
    opening-page series to agree with that name.
    If the exact source label contains only a chapter marker and number,
    use the embedded ComicInfo `Series` and `Number`. Require the qualified
    opening-page series to agree with `Series` and the source label to agree
    with `Number`. Hold incompatible titles or a printed volume or ISBN
    claim for review. Hold conflicting series or chapter claims. Use the actual chapter number even if earlier chapters
    are absent. Do not assemble chapters into volumes. A chapter and an album
    with the same number are distinct. If a different asset already uses the
    chapter or target path, hold the new publication and preserve the copy.
    Use the private status for unqualified chapters, extracts and image
    compilations from an adult Telegram scope. Record `chapter` or
    `extract`. Require a clear marker or the page-count proof below.
    Read the marker on a file label or an opening page.
    The page count can prove an extract when it is at most 40% of the count
    of the exact album named by the file. Require at least 40 pages in the
    album for this comparison. Keep uncertain cases in review. Retain the
    private copy. Skip scheduled identification until the file evidence
    changes. An explicit reference can also reopen the decision. Review a
    read-only preview before applying the chapter rule to retained private units.

25. Protective text screen (Florent, 7 December 2026). Screen stored text
    for assets from adult sources and for assets with explicit adult metadata.
    Use original labels, Telegram captions, embedded fields, printed readings,
    and catalogue titles and genres. Exclude an asset when an indicator matches.
    Record only the reason code. Keep the exclusion through automatic retries
    and new evidence. Stop identification, private admission and reading
    publication, including adult periodicals. Normal discovery revisits held
    and queued assets. Preserve existing copies. The read-only funnel report
    lists the asset IDs of matching confirmed reading publications.
26. Three identification failures (Florent, 29 December 2026). This limit
    applies to every source and to the whole life of a file.
    One failure is a completed search that ends in `review` or `no_match`.
    A scheduled retry, a replay, a method change and new evidence all count.
    None of them resets the count. A technical fault does not count: a timeout,
    a quota, a provider or name reader that is down or refuses access, or a cover
    check that could not compare the two covers.
    After the third failure, the file needs manual treatment. Record the reason
    `three_failed_searches`. Do not create a metadata task, a page reading or a
    provider call for this file. Settle older queued tasks without a search. Keep
    its holding copy.
    Only the operator can continue: with an approved name, with an explicit
    catalogue reference, or with a reset of exact files. A reset allows three
    new searches.
    A file without a count that has a completed search from an earlier version
    goes directly to manual treatment, with the reason `searched_before_limit`. A
    file that was never searched starts at zero.
    A `series_identified` result is an accepted series and volume, so it is not
    a failure. Decision 18 still applies: the file keeps its weekly album search.
    A private unit or a periodical is not a failure either. If a later search
    returns one of these files to review, that search counts.
    Decision 25 has priority. A screened file stays screened.
27. Blocked series (Florent, 29 December 2026). The operator can keep a list
    of series to block on arrival. The list stays outside the repository. Each
    rule has a stable ID, its Telegram sources, and exact series names or
    anchored patterns. A rule can also list `titles`. Each title needs four
    letters or digits and matches consecutive whole words anywhere in one label.
    If a title rule omits sources, it covers all adult sources.
    Compare a rule with the file name, the path in a bundle, the caption lines
    and the index title. Ignore case, accents and punctuation. A name must equal
    the whole text, or the series before an explicit volume or chapter number.
    A part of a name never matches, and a qualifier such as `[Arc]` belongs to
    the name.
    A match excludes the file with the reason of decision 25 and records
    `operator_block` with the rule ID and the time. Apply it at intake, or at
    the next stage for a file that is already recorded, before a page reading,
    a provider call or a publication. Only the operator command
    `clear-content-block` can remove the exclusion of an exact file.
    Run the preview before each new title. Only a title match also excludes
    a published book. With `BOOKSYS_SOURCE_RETIREMENT=adult`, delete the public
    file first, then private copies and sources. Keep the reservation.
    Deletion of a published book is final.
    For names and patterns, keep a published file even when its private copy goes
    back to the holding area. Report it to the operator. The proof is a committed
    copy in the classified collection: only such a file can have a reading
    receipt. A classified file without a publication is excluded when reading
    tries to publish it.
    An unreadable or invalid list stops intake, identification and
    publication. It never counts as an empty list.

## Metadata and provenance

Use Bedetheque as the primary discovery reference for French comics. Qualified
providers may supply additional assertions. Two tools reading one site are one
upstream source. Store reference IDs, URLs, retrieval dates and field provenance.
Source prose remains untrusted data.

Keep title, series, issue, integral status, contributors, summary, language,
publisher, dates, ISBN, genres and adult/age fields when supported. Unknown values
stay empty. Preserve explicit operator corrections across later enrichment.
A secondary-field conflict does not erase other supported fields.

After a new R3 match passes the existing cover exemption, read its album page
for metadata. Use a retained successful page first, even after its refresh
date. On a cache miss, use the normal robots policy, pacing and request budget.
Check the canonical album ID, series, issue and known title against the accepted
reference. A standalone page may repeat its title as the series heading.
Keep the accepted identity. Record a mismatch with the page digest. Ignore
the rejected contents, including their series link and special edition markers.
Check replacement contents when the cache changes. Record a failed album read
without deferring the identification. Keep recovery for a failed series lookup
when the family is missing. Keep only the descriptive fields supported across
the visible edition records and keep the sources of those fields.

Keep a readable fiche and the central machine-readable reference. Write supported
ComicInfo fields into each CBZ. Retain the original ComicInfo bytes in the asset.
Keep the source `Genre` if the accepted work supplies no genre. A qualified
genre replaces it. An explicit override or unresolved genre conflict still takes
priority.

Publish each asset once. Allow [scan replacement](../reader-selection.md).
Use the accepted family, series and issue at first
publication. Keep the asset and issue in the durable reading journal. A later
identification or admission can improve Booksys metadata and its private copy.
It leaves the reader-facing CBZ and its path alone. Komga owns subsequent
changes in `reading`. Its changes and removals require no action in Booksys.
The [historical relocation maps](0001-portable-comic-library.md#retained-reading-relocation-maps)
reserve paths and keep the original relocation proof. The one-time adult rating
repair records the SHA-256 of the current installed bytes in `reading_publications`.

Export the accepted issue as `Number`. Omit `Volume` because source files use it
for several different values, including years and issue numbers.
Keep a positive `Count` only when the original ComicInfo gives that total for
the accepted series. Apply the same rule to copies identified by series only.
Leave the total empty when series evidence disagrees. Never count files in a
folder to derive it.

Write `Manga=YesAndRightToLeft` when the original ComicInfo or an accepted
edition override gives that exact value. An explicit `Yes` identifies manga
without requesting right-to-left display. Family alone gives no reading direction.
Write `AgeRating` only for an exact category accepted by the pinned schema.
Use one valid source element for each category. Repeated or attributed source
elements give no proof.

Classify a reading copy as adult when one of these signals applies
(Florent, 2026-12-05).

- The accepted family is `BD_X18`.
- A linked Telegram receipt agrees with the path and identity of an adult
  Telegram scope. The adult scopes are `BD_X18`, `Hentais_Scans_World`,
  `BD_Adults` and `N_art_BD_AAA` (Florent, 2026-12-06 and 2026-12-30).
- The accepted Bedetheque classification has a positive adult assertion or an
  explicit genre in this list. Use `Adulte`, `Adultes`, `Adult`, `Érotique`,
  `Érotisme`, `Erotic`, `Erotica`, `Pornographique` or `Hentai`. Ignore case and
  accents. Hold a conflicting category for review.

Write `AgeRating=Adults Only 18+` on each adult reading copy. Keep its genres.
Keep title and filename clues, numeric ages and unsourced tags out of the rule.

Preserve ISBN centrally. Export a checksum-valid ISBN-13 in `GTIN` when a
single ISBN from the asset agrees with the accepted work ISBN or exact edition
proof for the series and issue. Hold the export when ISBN or work evidence
conflicts. A catalogue value or embedded ComicInfo value alone gives no proof.

Use the strict 2.0 schema for copies without `GTIN`. Use the pinned
[ComicInfo 2.1 draft](https://github.com/anansi-project/comicinfo/blob/0b6e0124adcde99eaf75d20cc924cc0b7eaf607c/drafts/v2.1/ComicInfo.xsd)
for copies with `GTIN`. Its SHA-256 is
`c7a925b75a5297ec66b19898f59597077326a6b812d5ce77b3035fc179d75ed9`.
The shared Anansi MIT license is in [the schema directory](../../library/schemas/LICENSE).
Keep a source rating with two significant fractional digits on 2.0. The draft
accepts one fractional digit. Validate the generated XML again when reopening
the CBZ. Check the XML hash and the schema hash against the transform record.

An automatic Bedetheque identification with series and number alone requires
cover confirmation. A generic candidate title supplies no title proof. A series
year absent from the file also requires cover confirmation, as decision 14 states.
Pass a cover score of 40 or higher. Pass a score from 20 up to 40 only if the
proposed album is the sole work with that number in the full BDneX index across
families whose normalized names equal the label series or start with it at a
word boundary. Count editions with the same number and title as one work.
Apply the same title checks as for the prefix route before using threshold 20.
Use threshold 40 when the family lookup is unavailable. A recorded cover score
below 10 for this asset and album blocks identification, including a title or
Web exemption. Apply R3 before parsed-field
conflicts and service score decisions in all enrichment and discovery paths.
If exact concordance identifies a work, use its existing title, `Web`, creator
and cover checks. An R3 abstention grants no cover exemption.
Compare the first validated page with the selected album cover. Covers cannot
select or rank candidates or establish an edition. Record both image digests,
method, threshold and result. For a catalogue decision, also record the lookup
method and version, matched families and number of works. Mark identifications
made through the prefix route or reduced threshold for targeted requeue.
A missing or failed cover check leaves the proposal
in review. Keep the existing cache, robots policy, request budget and sequential
pacing. Do not search alternate covers.

## Reuse boundaries

Qualify the reusable Bedetheque parser from MIT-licensed cbzforge and the archive,
matching or ComicInfo components from Apache-licensed ComicTagger. Preserve their
notices and pin the source/version. Reuse functions rather than adopting a whole
catalogue application. A component is selected only after a representative proof.

Keep Booksys-specific code limited to source/file binding, orchestration, field
mapping, classification policy and review state. Do not inherit destructive
conversion or arbitrary first-match behaviour. Code from a repository with an
unclear licence is not copied into this project without a clear reuse grant.

## Outputs and lifecycle

Keep original downloads unchanged. The only deletion is the
[adult source retirement](0001-portable-comic-library.md#adult-source-retirement)
of spec 0001. All managed comic copies are CBZ. Validate
source integrity and converted page content independently. Keep source and output
hashes separate. Preserve journals, decided evidence and recovery revisions.

Classified paths reflect the accepted family/series/issue organization. Sanitize
paths and use stable IDs to avoid collisions. Unknown identity uses the separate
holding area. Missing classification stays explicit and remains reviewable.
Moving a case from the holding area into the classified collection is tracked and
recoverable. Metadata changes do not authorize an unsafe overwrite or purge.

Use the single existing pyLoad. Restrict processing to tracked Booksys inputs;
shared Lunii downloads are outside this comic pipeline. Keep the existing disk
reserve and private credentials. No additional account, paid service, external
backup or production preparation is required for this lab.

## Acceptance

- Known albums, standalone works, several editions, integrals, bundles, manga,
  comics and an explicitly sourced adult genre have representative fixtures.
- Automatic matches, wrong matches, abstentions and missing fields are measured
  separately on a frozen real corpus. Compare with the retained 145-file,
  one-identity baseline. Report coverage honestly; do not count unknown editions
  as exact-edition confirmations.
- Empty search results, contradictory identity evidence, secondary-field conflict,
  unavailable providers and exhausted budgets have distinct statuses.
- Ambiguous candidates never become an arbitrary first match. Common album fields
  survive edition ambiguity. Unknown values and manual corrections are retained.
- Classified and unidentified CBZ copies pass independent page/hash and ComicInfo
  readback. Originals stay unchanged. Exact duplicates and different versions are
  handled without a silent collision or replacement.
- Weekly and evidence-triggered retries reuse unchanged expensive results and do
  not cause a busy loop.
- Work-level identification needs no invented edition data.
  The monitoring page exposes actual stage and reason.
- Periodical issues never receive a Bedetheque album identity. Removal from the
  list returns them to the queue. Dated-series proposals without cover
  confirmation stay in review. Both rules are measured on a holdout lot with zero
  wrong identifications.
- Every new asset gets intake evidence without a rename. Backfill processes
  unresolved assets first. Verify the page limits and barcode decode at intake.
- Read back the stored label, text, codes, page references and their provenance
  by asset hash and method version. ComicInfo contains only confirmed derived
  fields from this evidence.
- Printed lines only find candidates. A BnF result alone cannot identify an
  asset from an adult Telegram scope. Valid ISBNs for different works keep
  the asset in review.
- A method version change makes unresolved assets due under rule 11 and keeps
  accepted identities.
- Before activation, pass G1 for decision 18. Visually check 30 randomly
  selected proposals for unresolved files, or all proposals if fewer exist.
  Compare the printed pages and recorded evidence. Require zero wrong series
  and zero wrong volumes among proven volumes.
- Run a read-only replay on a holdout of 200 real unresolved assets. Report
  the number evaluated, the number accepted as "series identified", and the
  numbers of proven volumes, wrong series and wrong volumes for each family.
  Require zero wrong series and zero wrong volumes among proven volumes.
- Run relevant seam tests and type checks during work. Run one full integrated
  suite for the final candidate, complete independent review, then commit.
- Record the exact lab candidate, operation plan, source preservation, readback and
  recovery before activation. Keep Komga installation outside this delivery.

## Reading names

Use `reading/<library>/<series run>/<file>.cbz`.
Use `hentai` for adult chapters and `adult` for other adult books.
Use `bd`, `manga`, `comics` or `periodicals` for other works. Use one directory per
series run in each root. Keep publisher information in metadata. The WEBTOONSVF rule
continues to use its existing separate scope.

| Qualified evidence | Example relative to `reading/` |
| --- | --- |
| BD album volume and title | `bd/Series/Series v03 - Album Title.cbz` |
| Adult book volume or sole Comics issue | `adult/Series/Series v03.cbz` |
| Qualified adult chapter | `hentai/Series/Series c007.cbz` |
| Adult standalone book | `adult/_oneshots/Standalone Title.cbz` |
| Manga volume | `manga/Series/Series v02.cbz` |
| Independently established volume and chapter | `manga/Series/Series v02 c007 - Chapter Title.cbz` |
| Comics issue and distinct run with a proven start year | `comics/Series (2003)/Series (2003) #012 - Issue Title.cbz` |
| Independently established volume and issue | `comics/Series/Series v02 #012.cbz` |
| Integral with a proven ordinal | `bd/Series/Series Intégrale 02.cbz` |
| Proven standalone book | `bd/_oneshots/Standalone Title.cbz` |
| Qualified periodical issue and month | `periodicals/Journal/Journal #024 2024-06.cbz` |

- Keep the accepted series display name and its supported edition marker.
  Add a verified start year as `(YYYY)` when it distinguishes a confirmed
  run. Keep the same marker in its directory and file names. An issue
  publication date, copyright date or uncorroborated source tag gives no
  run-year proof. Hold unresolved run collisions for review.
- Use `v` for a volume, `#` for an issue, and `c` for a chapter. Pad the
  integer part to at least two digits for volumes and three for issues and
  chapters. Keep a supported suffix and the full number. Use both identifiers
  only when the evidence supports them independently. Map the existing
  accepted BD or Manga tome number to volume. Use `#` for a sole Comics issue
  under `comics/`. Use `v` for the same number under `adult/`.
  Leave an unqualified secondary identifier empty.
- Append the accepted issue, volume or chapter title when it adds information.
  Keep accents and the real title. A title equivalent to the series name,
  an absent title or an unresolved title stays out of the filename.
  Normalize Unicode, handle unsafe characters and reject collisions caused
  by normalization, case, or component length limits.
- Give each confirmed integral one file and treat each integral number as one
  book. Use `Intégrale` with its number when present. One numbered volume or
  one file in a series is insufficient to classify a standalone book. Put a proven
  standalone under its family root in `_oneshots`, with its accepted title.
- Use the existing periodical qualification in rule 12. An accepted issue
  number uses `#NNN`. An accepted issue year and month use `YYYY-MM`.
  Include both when both are proven. The date form does not change the
  evidence required to enter the periodical pipeline.

Keep the accepted work data and the ComicInfo `Volume` rule when moving a copy.
The historical approved adult relocation applied the adult rating. The
[Komga community discussion](https://github.com/gotson/komga/discussions/1295)
illustrates possible grouping. These rules define the Booksys layout.

Acceptance covers all supported name forms, missing and conflicting qualifiers,
and names that collide after normalization. The historical inventory has
accepted family, series and number for each classified asset. When records
lack separate volume, chapter, run-year or standalone proof, use only the
qualified historical fields.

### Operator-approved names

This is an operator exception to catalogue proof. The operator reviews a list
and marks each approved file name. An adult name applies only to assets with a
validated origin in an adult Telegram scope: `BD_X18`, `Hentais_Scans_World`,
`BD_Adults` or `N_art_BD_AAA`. A standard name (`BD`, `Manga`, `Comics` or
`Periodical` in the list) applies only when no origin of the asset is adult. A
mismatch is refused. A retained adult classification also refuses a standard
name.

- The work result is `identified` with reason `operator_name` and method
  `operator-name-v1`. It has no candidates and claims no catalogue proof. It
  keeps the digest of the approved list and the operator label.
- A standard name can also be an issue, a range, an integral or a special
  issue. Its proof is marked `standard`. Its root is the root of its family.
  Source retirement deletes none of its files.
- The name is a volume, a chapter, both, or a titled one-shot. A chapter needs
  no earlier chapter and can have a decimal number and a title. The stored work
  number of a chapter carries a `c` mark, so it never equals a volume number.
  ComicInfo gets no `Number` for a chapter.
- The content screen keeps priority. Integrity, duplicate and publication
  rules do not change.
- The work family of an adult name is `BD_X18`, unless one other comic family already owns the
  same series folder. The work then adopts that family and stays adult. A
  doubtful owner, a published work or a work listed twice is not recorded.
- An approved copy can replace a duplicate link to a kept copy that reading
  never publishes. Two copies in the reading scope still follow the duplicate
  rules.
- Automatic identification does not replace an approval. A malformed or
  contradicted approval is held at publication.
- The same list can confirm a duplicate (`DOUBLON`). The asset is excluded
  with reason `operator_duplicate` only when the copy to keep has a confirmed
  reading publication. A published asset and a kept copy are never excluded.
  The row stays, so the same bytes are not taken in again. The exclusion deletes
  no file. Source retirement can delete the source and private CBZ later. The
  exclusion then has no reversal.
  The content screen reason has priority and is never replaced.
- A review list can propose a name from the file name and its caption. A
  proposal is not a decision. Only the operator writes `OUI`.

## BDneX engine pin

The private adapter uses BDneX 0.50.0. The worker checks the engine commit
in match and family responses and falls back when the commit differs.
The adapter reads the existing sitemap index. The engine pin needs no
change to request schemas, stored work results or PostgreSQL.

## References

- [Decision](../adr/0003-work-identification-before-edition.md)
- [Webtoon collection decision](../adr/0004-webtoon-collection.md)
- Tasks
- [Reuse research](../research/2026-11-08-french-comic-metadata-reuse.md)
- [Earlier library specification](0001-portable-comic-library.md)
