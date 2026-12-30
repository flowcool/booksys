"""Set the reading publications of a synthetic library."""
from library import reading_journal
from library.reading_journal import Journal


def set_publications(publisher, records, locations=None, legacy_keys=None):
    """Replace every row. Without locations and legacy keys, keep those of the retained rows."""
    with publisher.database.connection(write=True) as db:
        known = reading_journal.read(db)
        keep = [values if values is not None else {key: value for key, value in old.items() if key in records}
                for values, old in ((locations, known.locations), (legacy_keys, known.legacy_keys))]
        db.execute('DELETE FROM reading_publications')
        reading_journal.insert(db, Journal(records, *keep))


def snapshot(publisher):
    """Read the rows without the process cache."""
    with publisher.database.connection() as db:
        return reading_journal.read(db)
