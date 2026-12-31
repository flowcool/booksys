"""Read-only text-screen report for the library funnel."""
from __future__ import annotations

from collections.abc import Iterable
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any

from library.content_screen import excluded, matches
from library.primitives import LibraryError
from library.reading import HASH
from library.reading_names import ADULT_ROOT, HENTAI_ROOT
from library.telegram_paths import ARCHIVE_PREFIX, SCOPES

QUERY = Path(__file__).with_suffix(".sql")
# The same rows as reservation_status(...) == "already_published".
PUBLISHED = """SELECT coalesce(jsonb_object_agg(asset, coalesce(nullif(location, ''), target)), '{}')::text
FROM reading_publications WHERE NOT pending OR previous <> '';
"""


def source(origin: dict[str, Any]) -> str:
    ref = origin.get("source") or ""
    if ref.startswith("external:" + ARCHIVE_PREFIX):
        scope = ref.removeprefix("external:" + ARCHIVE_PREFIX).split("/", 1)[0]
        if scope in SCOPES:
            return scope
    receipt = origin.get("telegram") or {}
    for scope, channel_topic in SCOPES.items():
        if channel_topic == (receipt.get("channel"), receipt.get("topic")):
            return scope
    if re.match(r"https?://[^/]+\.bookys-ebooks\.com/", ref):
        return "Bookys"
    return "collection" if ref.startswith(("https://", "http://")) else "external"


def measure(rows: Iterable[str], published: dict[str, str]) -> tuple[set[str], dict[str, Any]]:
    published_matches: set[str] = set()
    cohorts: dict[str, dict[str, list[str]]] = {}
    seen: set[str] = set()
    for line in rows:
        row = json.loads(line)
        key = row["asset"]
        if not isinstance(key, str) or not HASH.fullmatch(key) or key in seen:
            raise LibraryError("Invalid asset in screen report")
        seen.add(key)
        origins = row["origins"]
        sources = {source(origin) for origin in origins.values()} or {"external"}
        for label in sources:
            cohorts.setdefault(label, {"held": [], "queued": [], "published": []})
        asset = row["record"]
        retained_name = published.get(key, "")
        if retained_name:
            origins = {**origins, "journal": {"path": retained_name}}
            if retained_name.startswith((ADULT_ROOT + "/", HENTAI_ROOT + "/")):
                asset = {**asset, "adult": True}
        if not (excluded(asset) or matches(asset, origins)):
            continue
        if key in published:
            published_matches.add(key)
        for label in sources:
            for cohort, include in (("held", row["held"]), ("queued", row["queued"]),
                                    ("published", key in published)):
                if include:
                    cohorts[label][cohort].append(key)
    missing = sorted(published.keys() - seen)
    for key in missing:
        target = published[key]
        if matches({"adult": target.startswith((ADULT_ROOT + "/", HENTAI_ROOT + "/")), "filename": target}, {}):
            published_matches.add(key)
            cohorts.setdefault("unknown", {"held": [], "queued": [], "published": []})["published"].append(key)
    report = {label: {"counts": {name: len(ids) for name, ids in groups.items()}, "ids": groups}
              for label, groups in cohorts.items()}
    return published_matches, {"sources": report, "published_without_catalogue": {"count": len(missing), "ids": missing}}


def run(command: str, output: Path | None) -> None:
    phase = 'PostgreSQL projection'
    try:
        query = QUERY.read_text()
        # Range scans bound each projection while keeping one read-only snapshot.
        parts = [
            f"SET LOCAL booksys.screen_first = '{first}';\n"
            f"SET LOCAL booksys.screen_last = '{last}';\nEXECUTE screen_asset_cohort;"
            for first, last in zip("0123456789abcdef", "123456789abcdefg")
        ]
        sql = ("\\set QUIET on\n\\set ON_ERROR_STOP on\n\\set VERBOSITY sqlstate\n\\set FETCH_COUNT 64\n"
               "\\pset format unaligned\n\\pset tuples_only on\n"
               "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\n"
               "SET LOCAL search_path TO booksys;\nSET LOCAL statement_timeout = '60s';\n"
               + PUBLISHED +
               f"PREPARE screen_asset_cohort AS {query}\n"
               + "\n".join(parts) + "\nCOMMIT;\n")
        # Both child streams stay private. Report only a recognized SQLSTATE.
        with subprocess.Popen(command, shell=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, encoding="utf-8") as process:
            assert process.stdin is not None and process.stdout is not None and process.stderr is not None
            process.stdin.write(sql)
            process.stdin.close()
            published = json.loads(next(process.stdout, "{}"))
            ids, report = measure(process.stdout, published)
            diagnostics = process.stderr.read()
            if process.wait():
                if code := re.search(r"^ERROR:\s+([0-9A-Z]{5})\s*$", diagnostics, re.M):
                    phase += " " + code[1]
                raise LibraryError("Read-only PostgreSQL screen failed")
        phase = 'report output'
        if output is not None:
            with os.fdopen(os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
                json.dump(report, stream, indent=2, sort_keys=True)
                stream.write("\n")
        for key in sorted(ids):
            print(key)
    except (OSError, ValueError, TypeError, KeyError, LibraryError):
        raise SystemExit(f"Unable to complete the read-only text screen ({phase})") from None
