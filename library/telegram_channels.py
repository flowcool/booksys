"""Telegram channel identities and collection policy for this process."""
import os
from pathlib import Path
import re

import yaml

from booksys_core.errors import LibraryError

DEFAULT = Path(__file__).with_name("channels.yaml")
SETTING = "BOOKSYS_TELEGRAM_CHANNELS"


class ChannelLoader(yaml.SafeLoader):
    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[object, object]:
        row = super().construct_mapping(node, deep)
        if len(row) != len(node.value):
            raise LibraryError("Duplicate Telegram field")
        return row


def load_channels() -> tuple[dict[str, tuple[int, int | None]], tuple[str, ...], tuple[str, ...]]:
    path = Path(os.environ[SETTING]) if SETTING in os.environ else DEFAULT
    try:
        rows = yaml.load(path.read_text(encoding="utf-8"), Loader=ChannelLoader)
    except (OSError, ValueError, yaml.YAMLError, LibraryError) as exc:
        raise LibraryError(f"Cannot load {SETTING} from {path}: {exc}") from exc
    if not isinstance(rows, list) or not rows:
        raise LibraryError(f"{path}: expected a non-empty Telegram channel list")
    scopes: dict[str, tuple[int, int | None]] = {}
    adult, enabled = [], []
    names: set[str] = set()
    for index, row in enumerate(rows, 1):
        error = f"{path}: invalid Telegram channel at row {index}"
        if not isinstance(row, dict) or row.keys() - {"name", "channel", "topic", "adult", "enabled"}:
            raise LibraryError(error + " (unknown fields or invalid mapping)")
        name, channel, topic = row.get("name"), row.get("channel"), row.get("topic")
        if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}", name):
            raise LibraryError(error + " (unsafe name)")
        if (type(channel) is not int or not 0 < channel < 2**63
                or (topic is not None and (type(topic) is not int or not 0 < topic < 2**31))):
            raise LibraryError(error + " (invalid channel or topic)")
        if type(row.get("adult")) is not bool or type(row.get("enabled", True)) is not bool:
            raise LibraryError(error + " (adult is required and both flags must be boolean)")
        if name.casefold() in names or (channel, topic) in scopes.values():
            raise LibraryError(error + " (duplicate name or channel/topic)")
        names.add(name.casefold())
        scopes[name] = channel, topic
        if row["adult"]:
            adult.append(name)
        if row.get("enabled", True):
            enabled.append(name)
    return scopes, tuple(adult), tuple(enabled)
