"""Screen retained text before adult material enters a library or identification."""
from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
import re
import time
from typing import Any, TYPE_CHECKING
import unicodedata

from library.primitives import CatalogState, LibraryError, now
from library.reading_adult import ADULT_GENRES, adult_metadata, adult_origin

if TYPE_CHECKING:
    from library.series_blocks import Rules
    from library.catalog import Catalog

REASON = "minor_sexual_content"
METHOD = "adult-text-screen-v1"
CLEARANCE = "content_clearance"

# Keep the vocabulary reviewable. Latin terms match complete words.
LATIN = re.compile(r"\b(?:" + "|".join((
    "csam", "child pornography", "child sexual abuse", "under ?age", "pre ?teen", "minors?",
    "pedophil(?:e|ia|ie)", "pedopornographie", "mineur(?:e|s|es)?", "lolicon", "loli", "shotacon", "shota",
)) + r")\b")
JAPANESE = ("ロリ", "ショタ", "児童ポルノ", "未成年")

CATALOGUE_FIELDS = ("title", "series", "subtitle", "genres", "tags", "family", "adult", "age_rating", "recommended_age")
CANDIDATE_LISTS = ("candidates", "concordant_candidates")


class ScreenedContent(Exception):
    """Stop the metadata step as soon as its current catalogue text matches."""


class ScreenedPublication(LibraryError):
    def __init__(self) -> None:
        super().__init__(REASON)


def folded(text: str) -> str:
    # Compatibility forms, such as mathematical letters, become ordinary capitals only here.
    normalized = unicodedata.normalize("NFKD", text.casefold()).casefold()
    return " ".join(re.sub(r"[\W_]+", " ", "".join(
        char for char in normalized if not unicodedata.combining(char)
    )).split())


def strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list, tuple)):
        for item in value.values() if isinstance(value, dict) else value:
            yield from strings(item)


def contains_indicator(values: Iterable[Any]) -> bool:
    return any(LATIN.search(folded(text)) or any(term in unicodedata.normalize("NFKC", text) for term in JAPANESE)
               for value in values for text in strings(value))


def adult_fields(record: dict[str, Any]) -> bool:
    genres = (folded(genre) for value in strings([record.get("genres"), record.get("Genre")])
              for genre in re.split(r"[,;/|]", value))
    rating = " ".join(strings([record.get("age_rating"), record.get("AgeRating"), record.get("public")]))
    age = record.get("recommended_age")
    return (record.get("adult") is True or record.get("family") == "BD_X18"
            or (type(age) is int and age >= 18) or any(genre in ADULT_GENRES for genre in genres)
            or bool(re.search(r"\b(?:adults? only|mature 17|[rx]18)\b|\b18\s*\+", rating, re.I)))


def linked_origins(state: dict[str, Any], key: str) -> dict[str, dict[str, Any]]:
    origins = state["origins"]
    linked = {oid: origins[oid] for oid in state["assets"][key].get("origins", []) if oid in origins}
    linked.update({parent: origins[parent] for row in list(linked.values())
                   if (parent := row.get("parent_origin")) in origins})
    return linked


def catalogue_fields(row: dict[str, Any]) -> Iterable[Any]:
    return (row.get(field) for field in CATALOGUE_FIELDS)


def assertion_fields(asset: dict[str, Any]) -> Iterator[tuple[str, Any]]:
    result = asset.get("work_result") or {}
    for assertion in [*(asset.get("assertions") or []),
                      *((result.get("classification") or {}).get("provenance") or [])]:
        field = assertion.get("field")
        if field in (*CATALOGUE_FIELDS, "public"):
            yield field, assertion.get("value", assertion.get("normalized", assertion.get("raw")))


def catalogue_records(asset: dict[str, Any], candidates: Iterable[dict[str, Any]] = ()) -> list[dict[str, Any]]:
    result = asset.get("work_result") or {}
    bdnex = asset.get("bdnex") or {}
    return [result.get("work") or {}, *[row for field in CANDIDATE_LISTS for row in result.get(field) or []],
            *(bdnex.get("candidates") or []), *((bdnex.get("bookys_heading_fallback") or {}).get("candidates") or []),
            *candidates]


def has_adult_evidence(asset: dict[str, Any], origins: dict[str, dict[str, Any]],
                       catalogue: Iterable[dict[str, Any]], assertions: Iterable[tuple[str, Any]]) -> bool:
    return (adult_origin(origins) or adult_metadata(asset.get("work_result") or {})
            or any(adult_fields(row) for row in
                   (asset, asset.get("embedded") or {}, asset.get("overrides") or {}, *catalogue))
            or any(adult_fields(hint) for hint in (asset.get("captured_hints") or {}).values()
                   if isinstance(hint, dict))
            or any(adult_fields({field: value}) for field, value in assertions))


def matches(asset: dict[str, Any], origins: dict[str, dict[str, Any]],
            *, candidates: Iterable[dict[str, Any]] = ()) -> bool:
    embedded = asset.get("embedded") or {}
    overrides = asset.get("overrides") or {}
    assertions = list(assertion_fields(asset))
    catalogue = catalogue_records(asset, candidates)
    if not has_adult_evidence(asset, origins, catalogue, assertions):
        return False
    if contains_indicator([*embedded.values(), *catalogue_fields(overrides),
                           *(value for _, value in assertions), asset.get("captured_hints"),
                           asset.get("label_hint"), asset.get("labels"), asset.get("filename")]):
        return True
    for origin in origins.values():
        receipt = origin.get("telegram") or {}
        if contains_indicator([origin.get("path"), origin.get("member"), origin.get("title"),
                               origin.get("labels"), receipt.get("original_name"), receipt.get("caption"),
                               receipt.get("index_title")]):
            return True
    if contains_indicator(value for row in catalogue for value in (
            *catalogue_fields(row), *catalogue_fields(row.get("canonical_identity") or {}))):
        return True
    pages = [*((asset.get("printed") or {}).get("pages") or []),
             *((asset.get("file_evidence") or {}).get("readings") or [])]
    return contains_indicator(value for page in pages
                              for value in (page.get("text"), page.get("fields"), page.get("member")))


def excluded(asset: dict[str, Any]) -> bool:
    return asset.get("disposition") == "exclude" and asset.get("disposition_reason") == REASON


def operator_blocked(asset: dict[str, Any]) -> bool:
    """An operator series rule excluded this asset. The automatic text screen alone does not."""
    return excluded(asset) and isinstance(asset.get("operator_block"), dict)


def cleared(before: dict[str, Any], after: dict[str, Any]) -> bool:
    """Only a new operator clearance can remove an exclusion."""
    clearance = after.get(CLEARANCE)
    return isinstance(clearance, dict) and bool(clearance) and clearance != before.get(CLEARANCE)


def operator_rule(state: dict[str, Any], key: str, rules: Rules | None = None) -> str:
    """Return the operator series rule that applies now, or no text.

    A file that is or was in the classified collection can have a reading receipt, so a rule does not change it here.
    """
    from library import series_blocks

    asset = state["assets"][key]
    if (asset.get("disposition") == "exclude"
            or (asset.get("admission") or {}).get("status", "holding") != "holding"):
        return ""
    rule = series_blocks.match(rules or series_blocks.current(), linked_origins(state, key))
    if rule and asset.get("admission") and isinstance(state, CatalogState) and state.was_classified(key):
        return ""
    return rule


def blocked(state: dict[str, Any], key: str) -> bool:
    asset = state["assets"][key]
    origins = linked_origins(state, key)
    return excluded(asset) or matches(asset, origins) or bool(operator_rule(state, key))


def publication_blocked(state: dict[str, Any], key: str) -> bool:
    """Before a first publication, a series rule also applies to a classified file."""
    from library import series_blocks

    return blocked(state, key) or bool(series_blocks.match(series_blocks.current(), linked_origins(state, key)))


def exclude(asset: dict[str, Any], rule: str = "") -> None:
    from library.telegram_family import without_telegram_family

    if asset.get("work_result"):
        asset["work_result"] = without_telegram_family(asset["work_result"])
    asset.update(disposition="exclude", disposition_reason=REASON)
    if rule:
        asset["operator_block"] = {"rule": rule, "at": now()}


def apply(state: dict[str, Any], key: str) -> bool:
    if blocked(state, key):
        asset = state["assets"][key]
        exclude(asset, operator_rule(state, key))
        return True
    return False


def check_catalogue(asset: dict[str, Any], origins: dict[str, dict[str, Any]],
                    candidates: Iterable[dict[str, Any]]) -> None:
    if matches(asset, origins, candidates=candidates):
        raise ScreenedContent


@contextmanager
def publication_clear(catalog: Catalog, key: str, *, first: bool = False) -> Iterator[None]:
    """Serialize final exposure with durable changes to the asset."""
    from library.postgres import DB_DEADLINE, guards

    backend = catalog.backend()
    with backend._database.connection(write=True) as db:
        guards(db, {"entity:assets:" + key})
        state = backend.working_set("publish", {"assets": [key]}, media=False, _db=db)
        if key not in state["assets"] or (publication_blocked if first else blocked)(state, key):
            raise ScreenedPublication()
        yield
        # Keep the asset lock through exposure, then budget COMMIT separately
        # so filesystem latency cannot consume its database deadline.
        db.deadline = time.monotonic() + DB_DEADLINE
