"""Pure interpretation of retained printed evidence."""
from __future__ import annotations
import re
import unicodedata
from typing import Any
from library.bibliographic import equivalent_isbn, normalized
from library.primitives import now

def printed_isbns(printed: dict[str, Any]) -> tuple[set[str], bool]:
    codes: set[str] = set()
    invalid = False
    for page in printed.get('pages', []):
        for line in page.get('text', '').splitlines():
            labelled = list(re.finditer(
                r'\bISBN(?:[- ]?1[03])?\s*[:：]?\s*([0-9][0-9 .\-"\'–−]*[0-9X])', line, re.I))
            values = [match.group(1) for match in labelled] if labelled else [line.strip()]
            for raw in values:
                if not labelled and not re.fullmatch(r'[0-9\s\-\"\'.]+', raw):
                    continue
                digits = re.sub(r'[^0-9X]', '', raw.upper())
                if not labelled and len(digits) != 13:
                    continue
                code = equivalent_isbn(digits)
                if code:
                    codes.add(code)
                elif labelled or len(digits) == 13:
                    invalid = True
    return codes, invalid


def single_printed_isbn(asset: dict[str, Any]) -> str | None:
    printed = asset.get('printed') or {}
    if printed.get('status') != 'ok' or printed.get('asset') != asset['sha256']:
        return None
    codes, invalid = printed_isbns(printed)
    return next(iter(codes)) if len(codes) == 1 and not invalid else None


def words(value: str) -> str:
    text = ''.join(c for c in unicodedata.normalize('NFKD', value.casefold())
                   if not unicodedata.combining(c))
    return ' '.join(re.findall(r'[^\W_]+', text))
