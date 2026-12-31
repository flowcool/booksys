"""Shared rules for reads of public reference pages: page result, robots policy and no redirect."""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler


AGENT = 'BooksysMetadataQualification/0.1'


@dataclass(frozen=True)
class ProviderPage:
    status: str
    url: str
    body: str = ''
    retrieved_at: str = ''
    reason: str = ''


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def robots_allowed(body: str, url: str) -> bool:
    """Combine all wildcard groups; Python RobotFileParser ignores later groups.

    The current site has two '*' groups. Longest matching path wins, with Allow
    winning an exact tie. No named training-crawler identity is impersonated.
    """
    groups: list[tuple[list[str], list[tuple[str, str]]]] = []
    agents: list[str] = []; rules: list[tuple[str, str]] = []
    for raw in body.splitlines():
        line = raw.split('#', 1)[0].strip()
        if ':' not in line:
            continue
        key, value = (part.strip() for part in line.split(':', 1))
        key = key.lower()
        if key == 'user-agent':
            if rules:
                groups.append((agents, rules)); agents=[]; rules=[]
            agents.append(value.lower())
        elif key in ('allow', 'disallow') and agents and value:
            rules.append((key, value))
    groups.append((agents, rules))
    matching = [(names, entries) for names, entries in groups if any(
        name == '*' or name in AGENT.lower() for name in names)]
    specificity = max((max((len(name) for name in names if name != '*' and name in AGENT.lower()), default=0)
                       for names, _ in matching), default=0)
    path = urlsplit(url).path
    if urlsplit(url).query:
        path += '?' + urlsplit(url).query
    matches = []
    for names, entries in matching:
        level = max((len(name) for name in names if name != '*' and name in AGENT.lower()), default=0)
        if level != specificity:
            continue
        for kind, pattern in entries:
            expression = re.escape(pattern).replace(r'\*', '.*').replace(r'\$', '$')
            if re.match(expression, path):
                matches.append((len(pattern.replace('*', '')), kind == 'allow'))
    return max(matches)[1] if matches else True
