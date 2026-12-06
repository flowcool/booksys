"""Verify the selected catalogue authority at startup."""
from pathlib import Path
from library.catalog import Catalog


def verify_startup(directory: Path, *, audit: bool = False) -> None:
    # Catalog checks the manifest and calls Store.verify through read_manifest.
    catalog = Catalog(directory)
    if audit:
        catalog.backend().audit()
