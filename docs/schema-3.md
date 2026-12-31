# Booksys PostgreSQL schema 3

Use schema 3 for a fresh database. The worker refuses every other database
schema. The storage authority manifest and runtime activation formats keep
their existing versions.

## Asset fields

| Schema 2 source | Schema 3 owner |
|---|---|
| assets.id, revision | assets.id, revision |
| payload.record.sha256 | assets.id. Check equality before discarding the duplicate. |
| payload.cover | assets.cover references attachments.digest. Keep the attachment bytes. |
| payload.record.format, size, pages, contested, reader_policy, original_suffix, disposition, disposition_reason, edition, source | Same names on assets. |
| payload.record.status | assets.technical_status |
| payload.record.work_result.status | assets.work_result_status. Store identification_method in asset_decision.identification_method. Keep the rest in asset_decision.work_result. |
| identity_status, reader_identity | Recompute from contested and work_result. Use the same projection of work identity. |
| payload.record.source_attempts, bdnex, discovery_hint, discovery, identity_result, overrides, assertions, identity, resolution, series_requeue_method | asset_decision.details under the original keys. The reader uses identity.edition if the asset edition is empty. |
| payload.record.origins | asset_origin(source, position, target). Check the old link membership before loading the original list order. |
| payload.record.page_manifest | asset_proof.page_manifest references page_manifests(digest, proof). Keep the original order and codec representation. |
| payload.record.source_comicinfo_base64, embedded, ancillary_manifest, omitted_ancillary_manifest, ignored_ancillary, layout | asset_proof.details under the original keys. |
| payload.record.stage_metadata.evidence, evaluation, outcome, method, at, next_at | Same columns on asset_metadata, with evaluated_at for at. Store all other stage_metadata keys in asset_metadata.details. |
| payload.record.target, destination, publication.target, provisional.target | asset_destinations by asset and named slot. Preserve other nested fields and null forms in asset_retained.details. |
| payload.record.admission | asset_admission(asset, operation). Resolve the same asset's committed operation. The operation supplies every other admission field. |
| payload.record.reader_selection | assets.selection references reader_selections. Reader selections keep duplicate_of, default_operation, operation, signature, journal and review, with the original codec values for other fields or historical null/type forms. |
| payload.record.automation, barcode, captured_hints, printed, file_evidence, printed_attempts, filename, labels, label_hint, file_evidence_batch_history and unlisted keys | asset_evidence.details under the original keys. |

An explicit null in a typed asset field, admission, selection, stage metadata
or the work result retains its key in assets.explicit_nulls. A date column keeps
an alternate spelling in the corresponding detail record when UTC ISO
format changes the original text. The export reconstructs the logical asset.
The conflict token still uses the canonical encoding of the old logical
envelope, including the cover digest. Discovery reads current admission
fields and loads the transformation only for a decision that hashes the
whole asset.

## Copy fields

| Schema 2 source | Schema 3 owner |
|---|---|
| namespace, payload.id, payload.asset, kind, phase, target, signature, status, schema, catalogue_revision, created_at, committed_at | Same columns on copy_operations. Check equality with the old namespace/id key and column projections. |
| payload.previous | copy_operations.previous_operation references the exact earlier operation for the same asset. Reconstruct the prior admission from that operation. |
| payload.conflict | copy_intent.conflict |
| payload.manifest | copy_operation_files(namespace, operation, name, digest) |
| payload.transformation | copy_proof.transformation, with a reference from copy_proof.page_manifest to page_manifests. Identical encoded source and output lists share a proof. A different list has a different proof. |
| payload.aborted_partial_manifests | copy_proof.aborted_partial_manifests |
| payload.reader_selection | copy_operations.selection references reader_selections. Identical current and operation decisions share the row. |
| explicit null, historical date spelling, unlisted keys | copy_operations.residual where no dedicated column or child carries the exact value. |

The operation stores the SHA-256 digest of the complete canonical
transformation. Recovery checks the proof with this digest. A committed
asset admission binds the operation, asset, target, status, signature,
manifest, and transformation. Interrupted operations can lack a result.
The copy history can outlive a removed catalogue asset.

New publications retain their intent before writing media. They advance the
same operation row after each effect. They stop writing full phase YAML.
Keep historical YAML, the media receipts, exact reconstruction inputs,
seals and restoration intents in their existing locations.

## Removed storage

- Remove the outer asset payload envelope and the copy payload column.
  No domain key in those documents is intentionally lost. Remove the
  duplicate representations of asset SHA-256, full admission, previous
  admission, and output page lists equal to an existing list.
- Remove asset columns source_ref, pid, fid, work_id, edition_id, asset_id,
  state, next_attempt, resolution_status and admission_status. Asset source
  and edition keep their original values. Remove origin columns work_id,
  edition_id, next_attempt, identity_status, technical_status,
  resolution_status, disposition and admission_status. Their logical values
  remain in the origin record. Remove the associated general query indexes.
- Remove asset_admission columns status, signature and target. Use the
  operation join. Remove the admission.target slot from asset_destinations.
- Remove ownership_valid, copy_operation_asset_v1 and its expression index.
  The write rejects an invalid copy scope. Keep keyed operation lookups.
- Remove destination_memberships_v1 and both expression indexes. Keep the
  asset and origin destination indexes. The typed reader selection replaces
  the assets_reader_default expression index. Remove the payload trigger
  set_reader_identity and its function. The writer projects work evidence.
- Block B already removed operator_rows and operator_sort. Schema 3 also omits
  routing_scheduler, retirement_observation and cycle_status. Their last
  rows are stale. The conversion keeps each exact row in `schema2_history`,
  with the committed operations of the first prototype (namespace
  publication). No worker reads this table. An admission that
  refers to a prototype operation blocks the conversion.
  The finished `ops/drop_backfill_tables.sql` is retired.

## Offline conversion handoff

The conversion is finished. Its script, `ops/convert_schema_3.py`, is no longer
on `main`. Use tag `v0.3.0` to convert an old schema 2 copy.

The conversion loads the same schema and uses `copy_records.insert` and
the catalogue writer. Load operations before assets, and load earlier
operations before any operation that references them. Load attachment
metadata before referenced assets. Preserve row revisions, metadata and
work event IDs, including their sequence head. Set the database schema
version after the preflight and comparison. Use the conversion transaction
for all database writes.

Inventory every historical key and validate dates, kinds and scope before
changing tables. Check same-asset previous references and reject a cycle.
Require exact equality of the old asset admissions and previous admissions
with reconstructed operations. Require the exact order of origins and
pages. Validate referenced selections, retained terminal proofs and the
absence of pending media effects. Validate grants with the application
role and compare canonical digests and queue decisions on the cold copy.
A mismatch blocks the cut.

The private operational checkout has these schema 2 query callers.
Update or retire them before that checkout uses the converted database.

| Script | Read from schema 3 |
|---|---|
| `ops/queue_progress.sql` | Read BDneX from asset_decision.details and work evidence from asset_decision.work_result. |
| `ops/retry_metadata_size_limit.py` | Read attempts from asset_decision.work_result. Keep the existing asset_metadata and work_items joins. |
| `ops/prioritize_adult_queue.sh` | Join asset_origin to origins on target. |
| `ops/trust_map.py` | Read current status from the admission operation and sample fields from asset_decision.work_result. |
| `ops/verify_reading_batch.py` | Read target and status from the admission operation. Check the asset in the join and use the keyed file digest. Remove the ownership_valid read. |
| `ops/quarantine_assets.sh`, `ops/webtoon_pilot_copy.sh` | Read target and status from the admission operation. |
| `ops/requeue_no_match.sql` | The existing work_result_status query still applies. |

The Bookys fiche and cover writer is removed. Schema 3 has no
`fiche_progress` table. The conversion drops the old rows and settles each
unfinished `fiche-` work item as superseded. The admission fiche has a
separate owner in copy_operation_files.
