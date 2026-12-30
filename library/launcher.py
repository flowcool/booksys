"""Verify the selected catalogue authority at startup."""
from pathlib import Path
from library.catalog import Catalog
from library.primitives import LibraryError
from library.telegram_paths import ARCHIVE_PREFIX, SCOPES


def verify_startup(directory: Path, *, audit: bool = False, channels: bool = False) -> None:
    # Catalog checks the manifest and calls Store.verify through read_manifest.
    catalog = Catalog(directory)
    if channels:
        verify_channels(catalog)
    if audit:
        catalog.backend().audit()


def verify_channels(catalog: Catalog) -> None:
    # Historical receipts must still resolve even when collection is disabled.
    # PostgreSQL also decodes unrelated strings during json path traversal.
    # Mask escaped NULs only in the query. Keep JSON null distinct from a missing topic.
    with catalog.backend()._database.connection() as db:
        missing = db.execute("""
            WITH configured AS (
                SELECT * FROM unnest(%s::text[], %s::bigint[], %s::bigint[]) AS c(name, channel, topic)
            ), sources AS (
                SELECT source_ref, replace(payload, chr(92) || 'u0000', chr(92) || 'ufffd')::json AS receipt
                FROM origins
                WHERE starts_with(source_ref, %s) OR starts_with(source_ref, 'external:booksys/telegram/')
            ), receipts AS MATERIALIZED (
                SELECT source_ref,
                       (receipt #> '{record,telegram,channel}')::text AS peer,
                       (receipt #> '{record,telegram,topic}')::text AS thread
                FROM sources
            )
            SELECT 1 FROM receipts WHERE peer IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM configured
                WHERE peer = channel::text AND thread = coalesce(topic::text, 'null')
                  AND (starts_with(source_ref, 'external:booksys/telegram/')
                       OR starts_with(source_ref, %s || name || '/'))
            ) LIMIT 1
        """, (list(SCOPES), [pair[0] for pair in SCOPES.values()], [pair[1] for pair in SCOPES.values()],
              'external:' + ARCHIVE_PREFIX, 'external:' + ARCHIVE_PREFIX)).fetchone()
        if missing:
            raise LibraryError("Missing Telegram channel for stored receipts. Restore it with enabled: false.")
