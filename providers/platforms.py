"""Platform -> Discord category / forum lookup.

The server is organised by platform: each Discord category is a platform
("H4ck Th3 B0x", "Try H4ck M3", "M1n1ng", ...) and holds that platform's
forums. A writeup titled "Raijin | Name | Complete" goes to the forum of the
platform it names:

1. a "platforms" entry in routes.json (aliases, category, forum),
2. a forum whose name is the platform        (Raijin   -> r41j1n),
3. a category whose name is the platform     (TryHackMe -> Try H4ck M3),
   then the forum inside it for the post's type (or its only forum),
   or a new forum created there when it has none.

Names are compared in "leet-insensitive" form, so r41j1n == Raijin and
Try H4ck M3 == TryHackMe. This module holds the pure lookup logic; the bot
does the Discord calls.
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("platforms")

LEET = str.maketrans({"4": "a", "@": "a", "3": "e", "1": "i", "!": "i", "0": "o",
                      "5": "s", "$": "s", "7": "t"})

# Common short names, so "THM | Blue | Complete" finds the "Try H4ck M3" category
# without any configuration.
BUILTIN_ALIASES = {
    "thm": "tryhackme",
    "htb": "hackthebox",
}

# Words that identify the forum for each post type inside a platform category.
KIND_WORDS = {
    "machine": ["machine", "box", "room", "host"],
    "challenge": ["challenge", "chal", "ctf"],
    "sherlock": ["sherlock", "dfir"],
    "prolab": ["prolab", "lab"],
    "fortress": ["fortress"],
}


def plain_text(name: str) -> str:
    """Styled Unicode letters to plain ones: '𝐊𝐫𝐲𝐩𝐭𝐬𝟑𝐜' -> 'Krypts3c' (also fullwidth, ...)."""
    return unicodedata.normalize("NFKC", name)


def leet_key(name: str) -> str:
    """'💬｜𝐓𝐫𝐲 𝐇𝟒𝐜𝐤 𝐌𝟑' -> 'tryhackme'. Same transform on both sides of every comparison."""
    return re.sub(r"[^a-z0-9]", "", plain_text(name).lower().translate(LEET))


def slug(name: str) -> str:
    """Channel-style name for a new forum: '𝐓𝐫𝐲 𝐇𝟒𝐜𝐤 𝐌𝟑' -> 'try-h4ck-m3'."""
    return re.sub(r"[^a-z0-9]+", "-", plain_text(name).lower()).strip("-")[:100] or "writeups"


def kind_matches(kind: str, forum_name: str) -> bool:
    key = leet_key(forum_name)
    return any(w in key for w in KIND_WORDS.get(kind, [kind]))


@dataclass
class PlatformEntry:
    name: str
    aliases: list[str] = field(default_factory=list)
    category: str | None = None      # category name or ID
    forum: str | None = None         # forum name or ID (created in the category if missing)

    def keys(self) -> set[str]:
        return {k for k in (leet_key(n) for n in [self.name, *self.aliases]) if k}


class PlatformDirectory:
    """The "platforms" section of routes.json, re-read whenever the file changes."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._mtime = -1.0
        self.entries: list[PlatformEntry] = []

    def refresh(self) -> None:
        try:
            mtime = self.path.stat().st_mtime
        except FileNotFoundError:
            self._mtime, self.entries = 0, []
            return
        if mtime == self._mtime:
            return
        try:
            data = json.loads(self.path.read_text("utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            log.error("Could not read platforms from %s: %s (keeping previous)", self.path, exc)
            return
        entries = []
        for e in data.get("platforms") or []:
            if not isinstance(e, dict) or not e.get("name"):
                log.error("Bad platforms entry in %s: %r (needs a name)", self.path, e)
                continue
            entries.append(PlatformEntry(
                name=str(e["name"]),
                aliases=[str(a) for a in e.get("aliases") or []],
                category=str(e["category"]).strip() if e.get("category") else None,
                forum=str(e["forum"]).strip() if e.get("forum") else None,
            ))
        self.entries, self._mtime = entries, mtime
        if entries:
            log.info("Loaded %d platform routes", len(entries))

    def lookup(self, platform: str) -> tuple[set[str], PlatformEntry | None]:
        """All names the platform may go by (leet keys), plus its config entry if any."""
        self.refresh()
        key = leet_key(platform)
        keys = {key} | ({BUILTIN_ALIASES[key]} if key in BUILTIN_ALIASES else set())
        for e in self.entries:
            if keys & e.keys():
                return keys | e.keys(), e
        return {k for k in keys if k}, None
