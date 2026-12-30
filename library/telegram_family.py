"""Reconcile the general family supported by an asset's Telegram receipts."""
from pathlib import PurePosixPath
from typing import Any

from library.content_screen import assertion_fields, catalogue_records, has_adult_evidence
from library.primitives import LibraryError, telegram_origin_folder, telegram_origin_id
from library.telegram_paths import ARCHIVE_PREFIX, SCOPES, archive_receipt_path, telegram_filename
from library.work_identity import IDENTITY_FIELDS

METHOD = 'telegram-family-v1'
FAMILIES = {
    'BD_FrBe': 'BD',
    'N_art_BD_FRBE': 'BD',
    'N_art_Comics': 'Comics',
    'BD_Mangas': 'Manga',
    'N_art_Mangas': 'Manga',
}
SCOPES_BY_RECEIPT = {SCOPES[scope]: scope for scope in FAMILIES if scope in SCOPES}
# The work matcher also treats conflicting creator evidence as an identity conflict.
CONFLICTS = frozenset((*IDENTITY_FIELDS, 'family', 'adult', 'author', 'contributors'))
UNKNOWN_FAMILY = (None, '', 'Unknown family')
ACCEPTED_STATUSES = ('identified', 'series_identified')


def _family_assertion(key: str, oid: str, origin: dict[str, Any]) -> dict[str, Any] | None:
    path, receipt = origin.get('path'), origin.get('telegram')
    if (origin.get('availability') != 'validated' or (origin.get('state') or origin['availability']) != 'validated'
            or origin.get('sha256') != key or (origin.get('asset') or origin['sha256']) != key or origin.get('parent_origin')
            or not isinstance(path, str) or origin.get('source') != 'external:' + path
            or not isinstance(receipt, dict) or 'topic' not in receipt):
        return None
    channel, topic, message = (receipt.get(field) for field in ('channel', 'topic', 'message'))
    if type(channel) is not int or (topic is not None and type(topic) is not int) or type(message) is not int or not 0 < message < 2**31:
        return None
    scope = SCOPES_BY_RECEIPT.get((channel, topic))
    if scope is None or oid != telegram_origin_id(channel, message):
        return None
    filename = PurePosixPath(path).name
    try:
        if path.startswith(ARCHIVE_PREFIX):
            # Intake already validates the original filename and the receipt checksum.
            archive_receipt_path(path, channel, topic, message)
        elif path != f'{telegram_origin_folder(channel, message)}/{telegram_filename(filename)}':
            return None
    except LibraryError:
        return None
    return {'field': 'family', 'value': FAMILIES[scope], 'source': 'telegram', 'method': METHOD,
            'origin': oid, 'scope': scope, 'channel': channel, 'message': message}


def _telegram_assertion(row: dict[str, Any]) -> bool:
    return row.get('field') == 'family' and row.get('source') == 'telegram' and row.get('method') == METHOD


def without_telegram_family(result: dict[str, Any]) -> dict[str, Any]:
    classification = result.get('classification') or {}
    provenance = classification.get('provenance') or []
    derived = [row for row in provenance if _telegram_assertion(row)]
    if not derived:
        return result
    value = derived[0]['value']
    retained = [row for row in provenance if not _telegram_assertion(row)]
    classification = {**classification, 'provenance': retained}
    work = dict(result['work'])
    if not any(row.get('field') == 'family' and row.get('value') == value for row in retained):
        if classification.get('family') == value:
            classification['family'] = None
        if work.get('family') == value:
            work['family'] = 'Unknown family' if result.get('status') == 'series_identified' else None
    return {**result, 'work': work, 'classification': classification}


def _may_infer(asset: dict[str, Any], result: dict[str, Any],
               origins: dict[str, dict[str, Any]], family: str) -> bool:
    if asset.get('contested') or result.get('status') not in ACCEPTED_STATUSES:
        return False
    work = result.get('work') or {}
    overrides = asset.get('overrides') or {}
    classification = result.get('classification') or {}
    if (not work or 'family' in overrides
            or any(record.get('family') not in UNKNOWN_FAMILY for record in (work, classification))
            or CONFLICTS.intersection(result.get('field_conflicts') or {})):
        return False
    if (CONFLICTS.intersection(classification.get('field_conflicts') or {})
            or (result.get('evidence') or {}).get('identity_conflicts')):
        return False
    asset = {**asset, 'work_result': result}
    records = catalogue_records(asset, (result.get('series_proof') or {}).get('records') or [])
    records.append(classification)
    if result['status'] == 'series_identified':
        families = {row.get('family') for row in records if row.get('family') in ('BD', 'Manga', 'Comics')}
        if family == 'Comics' or families - {family}:
            return False
    return not has_adult_evidence(asset, origins, records, assertion_fields(asset))


def with_telegram_family(asset: dict[str, Any], origins: dict[str, dict[str, Any]],
                         key: str) -> dict[str, Any]:
    """Return the work result with current provenance, without mutating its inputs."""
    result = without_telegram_family(asset.get('work_result') or {})
    assertions: list[dict[str, Any]] = []
    for oid in sorted(asset.get('origins') or []):
        assertion = _family_assertion(key, oid, origins.get(oid, {}))
        if assertion is None or (assertions and assertion['value'] != assertions[0]['value']):
            return result
        assertions.append(assertion)
    if not assertions:
        return result
    family = assertions[0]['value']
    if not _may_infer(asset, result, origins, family):
        return result
    classification = result.get('classification') or {}
    return {**result, 'work': {**result['work'], 'family': family}, 'classification': {
        **classification, 'family': family, 'provenance': [*(classification.get('provenance') or []), *assertions]}}
