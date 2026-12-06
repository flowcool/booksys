# Configurable resource limits

This public extract covers the two configurable deadlines.
These guards remain enabled.

| ID | Mechanism | Current limit | Reason |
| --- | --- | --- | --- |
| R27 Byparr request wall time | `booksys_core/browser.py`; `ops/byparr/session_api.py` | `BOOKSYS_BYPARR_BUDGET`, default 120 s; API accepts 1 to the configured maximum and uses that maximum when omitted | Include browser startup and navigation in one bounded solve. The client HTTP timeout adds 20 s for cleanup. |
| R37 Database total transaction wait | `library/postgres.py`, `Database.connection` | `BOOKSYS_DB_DEADLINE`, default 30 s | Connection, lock, query and commit share one remaining deadline. Explicit caller budgets and earlier enclosing deadlines take precedence. |

R27 comment: Include browser launch and navigation in the configured request
deadline, default 120 seconds.

Cookies stay in `Byparr.session` in memory. No cookie persistence is implemented.
See [operations](operations.md) for configuration and rollback.

The discovery startup check reads authority and schema metadata. The first
discovery pass reads catalogue records as part of normal processing.

## Bundle size policy

The approved source-set and expanded-total ceilings are each 10 GB
(10,000,000,000 bytes). The per-child ceiling is 1 GiB; the bounds remain
64 complete comics, 64 volumes and 256 entries. CPU, memory, wall-time,
CRC, container-end and provenance checks remain enabled.

## Copy conversion

A generated CBZ can hold up to 2 GiB of expanded source content, plus the
generated ComicInfo and bounded ZIP headers. Independent publication readback
uses the same generated-file limit. Intake still accepts single source files
up to 2 GiB.

Whole-PDF image extraction has a 600-second limit. Per-page fallback rendering
has a 300-second limit. The enclosing copies step has a 3,600-second limit.
An abandoned copies claim becomes eligible for recovery after 3,610 seconds.
