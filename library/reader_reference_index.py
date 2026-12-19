"""Shared reader selection decisions and the default-copy lookup."""
from typing import Any

from library.codec import decode, encode, value_digest
from library.postgres import DeadlineConnection


COLUMNS = ('duplicate_of', 'default_operation', 'operation', 'signature', 'journal', 'review')
DEFAULT_IN_USE_SQL = """
    SELECT 1 FROM reader_selections s JOIN assets a ON a.selection=s.digest
    WHERE s.duplicate_of=%s LIMIT 1
"""


def schema(db: DeadlineConnection) -> None:
    db.execute("""
        CREATE TABLE reader_selections(
            digest TEXT COLLATE "C" PRIMARY KEY, duplicate_of TEXT COLLATE "C",
            default_operation TEXT COLLATE "C", operation TEXT, signature TEXT, journal TEXT, review TEXT,
            residual TEXT NOT NULL)
        """)
    db.execute('CREATE INDEX reader_selections_default ON reader_selections(duplicate_of) WHERE duplicate_of IS NOT NULL')


def retain(db: DeadlineConnection, value: dict[str, Any] | None) -> str | None:
    if value is None:
        return None
    key = value_digest(value)
    columns = [field for field in COLUMNS if type(value.get(field)) is str]
    residual = {field: item for field, item in value.items() if field not in columns}
    args = [value.get(field) if field in columns else None for field in COLUMNS]
    db.execute('INSERT INTO reader_selections(digest,duplicate_of,default_operation,operation,signature,journal,review,residual) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING',
               (key, *args, encode(residual)))
    return key


def restore(row: tuple[Any, ...]) -> dict[str, Any]:
    value: dict[str, Any] = decode(row[-1])
    for name, item in zip(COLUMNS, row[:-1], strict=True):
        if item is not None:
            value.setdefault(name, item)
    return dict(sorted(value.items()))
