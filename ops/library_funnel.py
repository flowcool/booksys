"""Print the canonical read-only library funnel: origins, assets, admission, unresolved reasons.

The query lives in ``ops/library_funnel.sql``. It never writes. Two connection modes:

* ``--psql-command CMD``: a shell command that runs psql with SQL on stdin, for
  example a private read-only wrapper on the operator workstation.
* ``--dsn-file F --schema S``: a psycopg connection in a read-only transaction.

``--upstream F`` adds the producer's own counts (tdl ``sync-status.json``), so the
report shows what the source holds next to what Booksys registered.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

QUERY = Path(__file__).with_name('library_funnel.sql')


def measure_psql(command: str) -> dict[str, Any]:
    script = ('\\set ON_ERROR_STOP on\n\\pset format unaligned\n\\pset tuples_only on\n'
              'SET search_path TO booksys;\n' + QUERY.read_text())
    done = subprocess.run(command, shell=True, input=script, capture_output=True, text=True, check=False)
    if done.returncode:
        raise SystemExit(f'psql command failed ({done.returncode}): {done.stderr.strip()}')
    lines = [line for line in done.stdout.splitlines() if line.startswith('{')]
    if len(lines) != 1:
        raise SystemExit(f'Unexpected psql output: {done.stdout[:400]!r}')
    report: dict[str, Any] = json.loads(lines[0])
    return report


def measure_dsn(dsn_file: Path, schema: str) -> dict[str, Any]:
    import psycopg
    from psycopg import sql
    with psycopg.connect(dsn_file.read_text().strip()) as db:
        db.execute('SET TRANSACTION READ ONLY')
        db.execute(sql.SQL('SET LOCAL search_path TO {}').format(sql.Identifier(schema)))
        row = db.execute(QUERY.read_text()).fetchone()
        db.rollback()
    if row is None:
        raise SystemExit('Funnel query returned no row')
    report: dict[str, Any] = json.loads(row[0])
    return report


def add_upstream(report: dict[str, Any], status: dict[str, Any]) -> None:
    """Attach producer counts per source; Booksys never derives them."""
    sources = status.get('sources', {})
    report['upstream'] = {'at': status.get('at'), 'sources': {
        name: {key: value.get(key) for key in ('known', 'done', 'pending', 'published', 'latest_id')
               if key in value}
        for name, value in sources.items()}}


def table(rows: list[dict[str, Any]], columns: list[str]) -> str:
    lines = ['| ' + ' | '.join(columns) + ' |', '|' + '|'.join('---' for _ in columns) + '|']
    for row in rows:
        lines.append('| ' + ' | '.join(str(row.get(column, '')) for column in columns) + ' |')
    return '\n'.join(lines)


def render(report: dict[str, Any]) -> str:
    out = [f"# Library funnel {report['measured_at']}", '']
    upstream = report.get('upstream', {}).get('sources', {})
    origin_rows = []
    for row in report['origins']:
        source = upstream.get(row['source'], {})
        origin_rows.append({**row, 'states': ', '.join(f'{k} {v}' for k, v in row['states'].items()),
            'upstream': source.get('known', source.get('published', ''))})
    out += ['## Origins (files registered)', '',
            table(origin_rows, ['source', 'channel', 'upstream', 'origins', 'states']), '']
    out += ['## Assets (distinct files by content)', '',
            table(report['assets'] + [{'source': 'TOTAL', 'channel': '', **report['asset_totals']}],
                  ['source', 'channel', 'assets', 'classified', 'holding', 'periodical', 'webtoon',
                   'no_admission', 'private_chapter', 'private_extract', 'printed_isbn_resolved',
                   'identification_replay_scheduled', 'manual_treatment',
                   'reading_published', 'reading_already_published', 'reading_out_of_scope',
                   'reading_done_unclassified']), '']
    out += ['## Unresolved assets (holding or no admission; private units excluded)', '',
            table(report['unresolved'], ['source', 'assets', 'no_bdnex_candidate', 'isbn', 'printed_ok',
                                         'printed_unavailable', 'printed_not_read', 'no_evidence']), '']
    out += ['## Top unresolved reasons per source', '',
            table(report['unresolved_reasons'], ['source', 'n', 'reason', 'last_attempt']), '']
    out += ['## Open work items', '', table(report['open_work'], ['stage', 'state', 'items']), '']
    return '\n'.join(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--psql-command', help='Shell command running psql with SQL on stdin (read-only)')
    mode.add_argument('--dsn-file', type=Path, help='File holding a PostgreSQL DSN')
    parser.add_argument('--schema', default='booksys', help='Schema for --dsn-file mode')
    parser.add_argument('--upstream', type=Path, help='Producer status JSON (tdl sync-status.json)')
    parser.add_argument('--output', type=Path, help='Write the JSON report here')
    parser.add_argument("--screen-journal", type=Path, help="Screen stored text and print matching published asset IDs")
    args = parser.parse_args(argv)
    if args.screen_journal is not None:
        if not args.psql_command or args.upstream:
            parser.error("--screen-journal requires --psql-command")
        from ops.library_screen import run

        run(args.psql_command, args.screen_journal, args.output)
        return 0
    report = measure_psql(args.psql_command) if args.psql_command else measure_dsn(args.dsn_file, args.schema)
    if args.upstream:
        add_upstream(report, json.loads(args.upstream.read_text()))
    if args.output:
        args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + '\n')
    sys.stdout.write(render(report) + '\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
