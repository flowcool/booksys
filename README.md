[Français](README.fr.md)

# Booksys

Local Bookys collector, pyLoad submission pipeline and portable comic-library tools.
This is a personal MIT project. Issues and contributions carry no support or
response-time commitment.

The current runtime uses PostgreSQL as its only operational authority. A
controller serves HTTP in its own process. Independent workers use work_items
for collection, intake, metadata, copies and routing. Byparr owns the retained
browser session. Archive validation and CBZ conversion run in the application.

## Start here

- [Runtime roles and prerequisites](docs/runtime.md)
- [Build images locally](docs/public-images.md)
- [CI and contribution boundaries](docs/contribution-ci.md)
- [Release verification and recovery](docs/releases.md)
- [Third-party notices](THIRD_PARTY_NOTICES.md)

Build Booksys worker and library images locally with
`docker compose -f compose.ghcr.example.yaml build worker library`. The example
uses upstream images for Byparr, pyLoad and PostgreSQL. Future Booksys images
are private. Existing public images stay at their last published versions.

`compose.stack.yaml` describes the full topology with explicit images,
credentials and NAS storage. Preserve the existing downloader configuration
and original files.

## Development

Install the locked development environment with uv sync --locked --extra dev.
Use uv run python booksys.py --help or uv run python -m library.cli --help.

The full isolated unittest suite requires PostgreSQL 18.6, native archive/PDF
tools and Node. Set BOOKSYS_TEST_PG_DSN_FILE to a mode-0600 file for a disposable
test database. Never select a shared or operator database. CI creates its own
temporary database and preserves synthetic evidence. Run the suite with
uv run python -m unittest discover -s tests -v. Type checks use
uv run mypy booksys.py pipeline.py fiches.py library booksys_core.

Keep credentials, actual source downloads and operational proof outside Git.
Never repeat an uncertain downloader or publication write. Retain its journals
and reconcile the exact current outcome first.
