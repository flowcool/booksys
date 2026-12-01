"""Pure bibliographic normalization and ISBN validation."""
import re
import unicodedata
from typing import Any

def normalized(value: Any) -> str:
    return ' '.join(unicodedata.normalize('NFKC', str(value)).casefold().split())


def isbn13(value: str) -> str | None:
    value = re.sub(r'[-\s]', '', value)
    if not re.fullmatch(r'97[89]\d{10}', value):
        return None
    checksum = sum(int(char) * (1 if index % 2 == 0 else 3) for index, char in enumerate(value[:12]))
    return value if (10 - checksum % 10) % 10 == int(value[-1]) else None


def equivalent_isbn(value: str) -> str | None:
    code = re.sub(r'[\s.\-–−]', '', re.sub(r'^ISBN(?:[- ]?1[03])?\s*[:：]?\s*', '', value, flags=re.I)).upper()
    if isbn := isbn13(code):
        return isbn
    if not re.fullmatch(r'[0-9]{9}[0-9X]', code):
        return None
    if sum((10 - index) * (10 if char == 'X' else int(char)) for index, char in enumerate(code)) % 11:
        return None
    prefix = '978' + code[:9]
    return prefix + str(-sum((1 if index % 2 == 0 else 3) * int(char)
                             for index, char in enumerate(prefix)) % 10)
