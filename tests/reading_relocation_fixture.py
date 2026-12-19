"""Build a retained relocation receipt from synthetic reading files."""
from library.primitives import atomic_yaml
from library.readers import sha256
from library.reading import ReadingPublisher
from library.reading_relocation import ReadingRelocation, snapshot_hash


def record_move(publisher: ReadingPublisher, issue: str, source: str, target: str, *,
                alias: str = '', adult: bool = False, phase: str = 'complete') -> None:
    records = publisher.records()
    path = publisher.root / (target if phase == 'complete' else source)
    info = path.stat()
    move = {'asset': records[issue]['asset'], 'issue': issue, 'alias': alias,
            'receipt_sha256': records[issue]['sha256'], 'source': source, 'target': target,
            'file_sha256': sha256(path), 'bytes': info.st_size, 'device': info.st_dev,
            'inode': info.st_ino, 'mtime_ns': info.st_mtime_ns}
    if adult:
        move["tag_adult"] = False
    plan = {'schema': 2 if adult else 1, 'moves': [move], 'receipts_sha256': snapshot_hash(records)}
    atomic_yaml(ReadingRelocation(publisher, adult=adult).journal,
                {'phase': phase, 'plan': plan, 'sha256': snapshot_hash(plan), 'plan_sha256': snapshot_hash(plan)})
