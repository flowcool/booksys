"""Lexical rules shared by Telegram registration and source readers."""
from pathlib import Path
import re

from booksys_core.errors import LibraryError
from library.readers import GENERIC_ARCHIVE_SUFFIXES

ARCHIVE_ROOT = Path("/data/booksys/telegram-archive")
ARCHIVE_PREFIX = "telegram-archive/"
SCOPES: dict[str, tuple[int, int | None]] = {
    "BD_X18": (1235693416, None),
    "bd_fr": (1219883119, 96714),
    "webtoons-vf": (1288796629, None),
    "BD_FrBe": (1477882596, None),
    "BD_Mangas": (1257288346, None),
    "Hentais_Scans_World": (1645254779, None),
    "N_art_BD_FR": (1715660604, None),
    "N_art_BD_FRBE": (1774120183, None),
    "N_art_Comics": (1886294090, None),
    "N_art_BDP": (2001072465, None),
    "N_art_Mangas": (2203574051, None),
    "BD_Adults": (2379919217, None),
    "N_art_BD_AAA": (2401179401, None),
}
ADULT_SCOPES = ("BD_X18", "Hentais_Scans_World", "BD_Adults", "N_art_BD_AAA")
FORMATS = frozenset((".cbz", ".cbr", ".pdf", *GENERIC_ARCHIVE_SUFFIXES))


# A channel signs a file name with its handle. An `@` inside a name is part of the name.
_SIGNATURE = re.compile(
    r"(?:[\s_]*@(?:" + "|".join(scope.replace("_", "[_ ]") for scope in SCOPES)
    + r")|[\s_]+@\w+|[\s_]*(?:\[\s*@\w+\s*\]|\(\s*@\w+\s*\)))\s*$", re.I)


def without_signature(text: str) -> str:
    return _SIGNATURE.sub("", text)


def telegram_filename(value: object) -> str:
    if (not isinstance(value, str) or not value or value.startswith((".", "ug-tmp"))
            or re.search(r"[/\\\x00-\x1f\x7f-\x9f\ud800-\udfff]", value)
            or len(value.encode("utf-8")) > 255):
        raise LibraryError("Unsafe Telegram filename")
    if Path(value).suffix.lower() not in FORMATS:
        raise LibraryError("Unsupported Telegram format")
    if Path(value).stem.lower().endswith((".part", ".partial", ".tmp", ".crdownload", ".download")):
        raise LibraryError("Partial Telegram filename")
    return value


def archive_receipt_path(path: str, channel: int, topic: int | None, message: int) -> str:
    """Validate the archive path against the channel and message."""
    prefix, sep, relative = path.partition("/")
    scope, _, filename = relative.partition("/")
    if prefix != ARCHIVE_PREFIX[:-1] or not sep or SCOPES.get(scope) != (channel, topic):
        raise LibraryError("Telegram archive path is outside the receipt scope")
    filename = telegram_filename(filename)
    stem = f"{channel}_{message}_" if scope == "webtoons-vf" else f"{message}_"
    if not filename.startswith(stem) or len(filename) <= len(stem) + len(Path(filename).suffix):
        raise LibraryError("Telegram archive filename does not match the message")
    return relative


def archive_relative(path: str, channel: int, topic: int | None, message: int, original_name: str) -> str:
    """Validate the stored archive form and return the path within the archive mount."""
    relative = archive_receipt_path(path, channel, topic, message)
    scope, _, filename = relative.partition("/")
    suffix = Path(filename).suffix.lower()
    if suffix != Path(original_name).suffix.lower() or (scope == "webtoons-vf" and suffix != ".pdf"):
        raise LibraryError("Telegram path and receipt formats differ")
    return relative
