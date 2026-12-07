"""Shared metadata evidence version and retry constants."""
from __future__ import annotations

from typing import Any

from library.periodicals import PERIODICAL_TITLES
from library.primitives import digest


METHOD = 'work-metadata-2026-12-01-v11-file-evidence'
WEEK = 7 * 86400


def evidence_version(asset: dict[str, Any]) -> str:
    from library.names import METHOD as NAME_METHOD
    return digest({'name_method': NAME_METHOD, 'periodicals': PERIODICAL_TITLES, **{key: asset.get(key) for key in
        ('embedded', 'printed', 'captured_hints', 'assertions', 'status', 'origins')}})


def has_album_reference(asset: dict[str, Any]) -> bool:
    from library.french_metadata import BASE, page_id
    from library.primitives import LibraryError

    work = asset.get('work_result', {})
    bdnex = asset.get('bdnex', {})
    candidate_lists = (work.get('candidates'), work.get('concordant_candidates'), work.get('provenance'),
                       bdnex.get('candidates'), (bdnex.get('bookys_heading_fallback') or {}).get('candidates'))
    urls = [asset.get('embedded', {}).get('Web')]
    urls.extend(row.get('url') for rows in candidate_lists for row in rows or [])
    for url in urls:
        if isinstance(url, str) and url.startswith(BASE + '/'):
            try:
                if page_id(url, 'album'):
                    return True
            except LibraryError:
                continue
    return False


def identification_replay(state: dict[str, Any], key: str) -> bool:
    from library.asset_evidence import bind_evidence
    from library.bdnex import printed_series_queries
    from library.evidence_stage import current_barcode
    from library.file_evidence import printed_evidence, stored_label_hint
    from library.periodicals import adult_periodical_result
    from library.printed_model import single_printed_isbn
    from library.private_units import unit_markers
    from library.reading_adult import adult_origin

    asset = state['assets'][key]
    outcome = asset.get('work_result', {})
    if outcome.get('status') not in (None, 'review', 'no_match'):
        return False
    if outcome.get('reason_code') == 'printed_isbn_label_conflict':
        return True
    cover = outcome.get('evidence', {}).get('cover_confirmation', {})
    if cover.get('reason') == 'extraction_unavailable' and cover.get('order_policy') in (None, 'single-comic-3'):
        return True
    inputs = bind_evidence(state, key)
    if adult_origin({oid: state['origins'][oid] for oid in asset['origins']}) and (
            adult_periodical_result(asset, inputs) is not None or unit_markers(asset, inputs) or inputs.get('web')):
        return True
    if not asset.get('bdnex', {}).get('candidates') and (
            printed_series_queries(asset, key) or stored_label_hint(asset, inputs['labels']).get('fields')):
        return True
    if (asset.get('admission') or {}).get('status') != 'holding' or has_album_reference(asset):
        return False
    if not asset.get('printed') and (barcode := current_barcode(asset, key)).get('codes'):
        asset = {**asset, 'printed': printed_evidence(key, barcode, [])}
    return single_printed_isbn(asset) is not None
