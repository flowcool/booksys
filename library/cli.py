"""Versioned local tools. Commands never submit links or modify originals."""
from __future__ import annotations

import argparse
from contextlib import nullcontext
import json
from pathlib import Path
from typing import Any

import yaml

from library.catalog import Catalog
from library.primitives import LibraryError, atomic_yaml, lock
from library.intake import receive
from library.metadata import Providers, enrich
from library.admission import AdmissionPublisher
from library.publication import Capacity
from library.runtime import lab_preflight
from library.telegram_paths import ADULT_SCOPES


def load(path: Path) -> Any:
    return yaml.safe_load(path.read_text())


def isolated_paths(*paths: Path) -> None:
    for path in paths:
        if path.resolve().is_relative_to(Path('/data/booksys')):
            raise LibraryError('Isolated command refuses live Booksys paths')
        if any(p.is_symlink() for p in (path.absolute(), *path.absolute().parents)):
            raise LibraryError('Isolated paths must not contain symlinks')


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument('--state', type=Path, required=True)
    commands = result.add_subparsers(dest='command', required=True)
    commands.add_parser('status')
    intake = commands.add_parser('intake')
    intake.add_argument('--reception', type=Path, required=True)
    intake.add_argument('--captured', type=Path, required=True)
    intake.add_argument('--submissions', type=Path, required=True)
    intake.add_argument('--queue', type=Path, required=True, help='Read-only get_queue_data snapshot')
    intake_mode = intake.add_mutually_exclusive_group()
    intake_mode.add_argument('--isolated', action='store_true')
    intake_mode.add_argument('--lab', action='store_true')
    intake.add_argument('--library', type=Path)
    enrich_cmd = commands.add_parser('enrich')
    enrich_cmd.add_argument('--asset', required=True)
    enrich_cmd.add_argument('--source', action='append', default=[], help='provider:reference')
    enrich_cmd.add_argument('--reception', type=Path, help='Read the file for the cover check')
    requeue = commands.add_parser('requeue-series', help='Return series results from one method to review')
    requeue.add_argument('--method', required=True)
    requeue.add_argument('--apply', action='store_true', help='Commit the review and let discovery schedule the holding copy')
    approve = commands.add_parser('approve-names', help='Record operator-approved names and duplicates')
    approve.add_argument('list', type=Path, help='Reviewed CSV; only OUI and DOUBLON rows apply')
    approve.add_argument('--label', required=True, help='Operator reference for this approval')
    approve.add_argument('--limit', type=int, help='Stop after this many approvals')
    approve.add_argument('--apply', action='store_true', help='Commit; the default only previews')
    names = commands.add_parser('export-names', help='Write the adult files that wait for a name as a review CSV')
    names.add_argument('--source', action='append', required=True, choices=ADULT_SCOPES, help='Adult Telegram source')
    names.add_argument('--output', type=Path, required=True, help='New CSV file; an existing file is refused')
    restore = commands.add_parser('restore-duplicate', help='Reverse one operator duplicate exclusion')
    restore.add_argument('asset')
    restore.add_argument('--apply', action='store_true', help='Commit; the default only previews')
    sources = commands.add_parser('retire-sources', help='Delete eligible Telegram source files that are no longer needed')
    sources.add_argument('--scope', choices=('adult', 'telegram'), default='adult',
                         help='adult by default; telegram includes standard published Telegram files')
    sources.add_argument('--library', type=Path, required=True)
    sources.add_argument('--assets', type=Path, help='File with the exact asset SHA-256 values, one on each line')
    sources.add_argument('--limit', type=int, help='Stop the preview after this many eligible assets')
    sources.add_argument('--quick', action='store_true', help='Preview without file hashes')
    sources.add_argument('--apply', action='store_true', help='Delete; the default only previews')
    blocks = commands.add_parser('preview-series-blocks', help='Show the recorded files that a series block file names')
    blocks.add_argument('rules', type=Path, help='YAML rule file')
    clear = commands.add_parser('clear-content-block', help='Remove the content exclusion of exact files')
    clear.add_argument('assets', type=Path, help='File with the exact asset SHA-256 values, one on each line')
    clear.add_argument('--label', required=True, help='Name of the operator decision')
    clear.add_argument('--reason', required=True, help='Fact that clears the work')
    clear.add_argument('--apply', action='store_true', help='Commit; the default only previews')
    reset = commands.add_parser('reset-identification', help='Search files in manual treatment again')
    reset.add_argument('assets', nargs='+', metavar='ASSET')
    reset.add_argument('--apply', action='store_true', help='Commit; the default only previews')
    recheck = commands.add_parser('recheck-reviews', help='Recheck retained reader-copy holds')
    recheck.add_argument('assets', nargs='*', metavar='ASSET')
    recheck.add_argument('--library', type=Path, help='Private library for preview')
    recheck.add_argument('--apply', action='store_true', help='Commit the review update and let discovery schedule it')
    for name in ('admit', 'reconcile', 'preflight', 'reader-selection'):
        command = commands.add_parser(name)
        command.add_argument('--reception', type=Path, required=name != 'reader-selection')
        command.add_argument('--library', type=Path, required=True)
        mode = command.add_mutually_exclusive_group()
        mode.add_argument('--isolated', action='store_true')
        mode.add_argument('--lab', action='store_true')
        if name == 'admit':
            command.add_argument('--asset', required=True)
        if name == 'reader-selection':
            choice = command.add_mutually_exclusive_group()
            choice.add_argument('--select', nargs=2, metavar=('KEEP_ASSET', 'RETAIN_ASSET'))
            choice.add_argument('--restore', metavar='JOURNAL_ID')
            command.add_argument('--apply', action='store_true', help='Move the explicit selection after readback')
    return result


def reader_selection(args: argparse.Namespace, store: Catalog) -> dict[str, Any]:
    from library.existing_reader_copies import ExistingReaderCopies
    selection = ExistingReaderCopies(store, args.library)
    if args.select:
        return selection.pair(*args.select, apply=args.apply)
    if args.restore:
        return selection.restore(args.restore, apply=args.apply)
    return selection.groups()


def run(args: argparse.Namespace) -> Any:
    if args.command == 'reader-selection' and not args.apply:
        if args.isolated:
            isolated_paths(args.state, args.library)
        return reader_selection(args, Catalog(args.state))
    if args.command == 'reader-selection' and (not args.reception or not (args.select or args.restore)):
        raise LibraryError('Applying reader selection requires --reception and --select or --restore')
    from library.launcher import verify_startup
    verify_startup(args.state, channels=True)
    store = Catalog(args.state)
    if args.command == 'status':
        state = store.read()
        from library.operational_state import RuntimeObservation
        try:activation=RuntimeObservation(store.backend()._database).activation(role='library')
        except LibraryError:activation=None
        return {'schema': 1, 'revision': state['revision'],
                'counts': {key: len(value) for key, value in state.items() if isinstance(value, dict)},
                'activation':activation}
    if args.command == 'intake':
        if args.lab:
            if args.library is None:
                raise LibraryError('Lab intake requires --library')
            lab_preflight(args.reception, args.library, args.state,
                          (args.captured, args.submissions, args.queue))
        elif args.isolated:
            isolated_paths(args.state, args.reception)
        else:
            raise LibraryError('Choose --lab or --isolated for intake')
        retirements = None
        if args.isolated:
            captured,journal,queue=load(args.captured),load(args.submissions),load(args.queue)
        else:
            from library.operational_state import CollectorState, NativeHistory, RuntimeObservation
            from retirement_history import validate_history
            database = store.backend()._database
            captured=CollectorState(args.captured.parent,database=database).captured()
            journal=CollectorState(args.submissions.parent,database=database).monitor()
            queue=RuntimeObservation(database).queue()[0]
            retirements=validate_history(NativeHistory(args.submissions.parent,database=database).retirements())['acquisitions']
        state=receive(store,args.reception,captured,journal,queue,retirements=retirements)
        return {'status': 'received', 'assets': len(state['assets']), 'origins': len(state['origins'])}
    if args.command == 'enrich':
        refs = []
        for source in args.source:
            if ':' not in source:
                raise LibraryError('Source reference must be provider:reference')
            refs.append(tuple(source.split(':', 1)))
        providers = Providers(args.state / 'library-provider-cache')
        state = enrich(store, args.asset, providers, refs, reception=args.reception)
        from library.content_screen import REASON, excluded

        asset = state['assets'][args.asset]
        if excluded(asset):
            return {'status': 'excluded', 'reason': REASON}
        from library.identification_limit import manual_reason

        if not refs and (reason := manual_reason(asset)):
            return {'status': 'manual', 'reason': reason}
        return {'status': 'enriched', 'identity': asset.get('work_result')}
    if args.command == 'requeue-series':
        from library.series_evidence import requeue_series

        return requeue_series(store, args.method, apply_changes=args.apply)
    if args.command == 'approve-names':
        from library.operator_names import approve_names

        return approve_names(store, args.list, args.label, limit=args.limit, apply_changes=args.apply)
    if args.command == 'export-names':
        from library.name_review import export_names

        return export_names(store, args.source, args.output)
    if args.command == 'preview-series-blocks':
        from library.operator_names import preview_series_blocks

        return preview_series_blocks(store, args.rules)
    if args.command == 'restore-duplicate':
        from library.operator_names import restore_duplicate

        return restore_duplicate(store, args.asset, apply_changes=args.apply)
    if args.command == 'retire-sources':
        from library.source_retirement import retire_sources

        return retire_sources(store, args.library, assets=args.assets, limit=args.limit, quick=args.quick,
                              apply_changes=args.apply, scope=args.scope)
    if args.command == 'clear-content-block':
        from library.operator_names import clear_content_block

        return clear_content_block(store, args.assets.read_text(encoding='ascii').split(), label=args.label,
                                   reason=args.reason, apply_changes=args.apply)
    if args.command == 'reset-identification':
        from library.operator_names import reset_identification

        return reset_identification(store, args.assets, apply_changes=args.apply)
    if args.command == 'recheck-reviews':
        from library.reader_selection import recheck_reviews

        return recheck_reviews(store, args.assets, args.library, apply_changes=args.apply)
    if args.lab:
        qualification = lab_preflight(args.reception, args.library, args.state)
    elif args.isolated:
        isolated_paths(args.state, args.reception, args.library)
        qualification = {'status': 'isolated', 'capacity_window': 'owned_fixture'}
    else:
        raise LibraryError('Choose --lab or --isolated for this command')
    if args.command == 'preflight':
        return qualification
    capacity = Capacity()
    if args.command == 'reader-selection':
        capacity.check(args.library, 0)
        return reader_selection(args, store)
    if args.command == 'admit':
        from library.admission import AdmissionPublisher
        return AdmissionPublisher(store, args.reception, args.library,
            isolated=args.isolated, lab=args.lab,
            capacity=capacity).publish_asset(args.asset)
    publisher = AdmissionPublisher(store, args.reception, args.library, isolated=args.isolated, lab=args.lab,
        capacity=capacity)
    if args.command == 'reconcile':
        return publisher.reconcile()
    raise LibraryError('Unknown command')


def main() -> int:
    args = parser().parse_args()
    try:
        if args.command in ('status', 'preflight', 'export-names', 'preview-series-blocks') or (args.command in ('reader-selection', 'requeue-series', 'approve-names',
                                                               'restore-duplicate', 'clear-content-block',
                                                               'reset-identification', 'retire-sources',
                                                               'recheck-reviews') and not args.apply):
            output = run(args)
        else:
            # A local mutation is a manual cycle, serialized with the service.
            # Name decisions check each asset and its own copy journal, so discovery and the workers can run.
            live = args.command in ('approve-names', 'restore-duplicate', 'clear-content-block',
                                    'reset-identification', 'retire-sources')
            with (lock(args.state / 'library-cycle.lock', blocking=False, shared=live),
                  lock(args.state / 'operator-names.lock', blocking=False) if live else nullcontext()):
                if args.command not in ('admit', 'reconcile', 'recheck-reviews') and not live:
                    from library.operational_state import CopyOperations
                    operations = CopyOperations(Catalog(args.state).backend()._database, 'admission')
                    if operations.has_nonterminal():
                        raise LibraryError('Reconcile copy journals before a local catalogue write')
                output = run(args)
        print(json.dumps(output, ensure_ascii=False, indent=2))
        if isinstance(output, list) and any(isinstance(item, dict) and item.get('status') in ('stale', 'rejected') for item in output):
            return 3
        return 0
    except (LibraryError, OSError, ValueError, KeyError, TypeError) as exc:
        from booksys_core.diagnostics import emit, exception_details
        emit(service='library', stage='diagnostics', code='failed', **exception_details(exc))
        print(json.dumps({'status': 'blocked', 'reason': str(exc)}))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
