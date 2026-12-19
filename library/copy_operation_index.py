"""Schema definitions for indexed copy-journal ownership."""
from __future__ import annotations

from library.postgres import DeadlineConnection


def schema(db: DeadlineConnection) -> None:
    # Version the immutable function: replacing it would invalidate existing index keys.
    existing = db.execute("SELECT to_regprocedure('copy_operation_asset_v1(text)')").fetchone()
    if existing is None or existing[0] is None:
        db.execute("""CREATE FUNCTION copy_operation_asset_v1(payload text) RETURNS text
            LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE
            SECURITY INVOKER SET search_path=pg_catalog AS $body$
            DECLARE record json := payload::json; asset text := record->>'asset';
            BEGIN
                IF json_typeof(record->'asset') IS DISTINCT FROM 'string'
                   OR asset IS NULL OR asset !~ '^[0-9a-f]{64}$' THEN
                    RETURN NULL;
                END IF;
                IF record->>'kind' = 'admission' AND
                   (record->>'target' IS NULL OR record->>'target' !~
                    ('--' || asset || E'--[0-9a-f]{12}\\n?$')) THEN
                    RETURN NULL;
                END IF;
                RETURN asset;
            END;
            $body$""")
    # NULL keys retain malformed scopes. Readers must still reject them globally.
    db.execute('CREATE INDEX IF NOT EXISTS copy_operations_asset_v1 ON copy_operations '
               '(namespace, copy_operation_asset_v1(payload), id)')
