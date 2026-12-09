"""Custom provider: routes challenges you define yourself in routes.json.

Two kinds of entries (see routes.example.json):

* "challenges" - a fixed list of known challenges (any CTF / platform / your
  own labs). Matched by name, aliases, or URL appearing in the message.
* "rules" - regex patterns. When a message matches, named groups
  (?P<name>...), (?P<category>...), (?P<difficulty>...), (?P<id>...),
  (?P<url>...) fill in the challenge; missing values fall back to the rule's
  own fields, then to keyword detection.

The file is re-read automatically whenever it changes - no restart needed.
"""

from __future__ import annotations

import difflib
import json
import logging
import re
from pathlib import Path

from .base import (Challenge, Provider, candidates, canonical_category, detect_category, guess_name,
                   detect_difficulty, normalize, words)

log = logging.getLogger("provider.custom")
URL_RE = re.compile(r"https?://[^\s<>)\]]+")


class CustomProvider(Provider):
    name = "Custom"

    def __init__(self, path: str | Path, cutoff: float = 0.85):
        self.path = Path(path)
        self._cutoff = cutoff
        self._mtime = -1.0
        self._challenges: list[dict] = []
        self._rules: list[tuple[re.Pattern, dict]] = []

    async def refresh(self, force: bool = False) -> int:
        try:
            mtime = self.path.stat().st_mtime
        except FileNotFoundError:
            if self._mtime != 0:
                log.info("%s not found - custom routes disabled", self.path)
            self._mtime, self._challenges, self._rules = 0, [], []
            return 0
        if not force and mtime == self._mtime:
            return len(self._challenges)
        try:
            data = json.loads(self.path.read_text("utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            log.error("Could not read %s: %s (keeping previous routes)", self.path, exc)
            return len(self._challenges)

        self._challenges = [c for c in data.get("challenges", []) if c.get("name")]
        rules = []
        for r in data.get("rules", []):
            try:
                rules.append((re.compile(r["pattern"], re.I | re.M), r))
            except (KeyError, re.error) as exc:
                log.error("Bad rule %r in %s: %s", r, self.path, exc)
        self._rules = rules
        self._mtime = mtime
        log.info("Loaded %d custom challenges and %d rules", len(self._challenges), len(self._rules))
        return len(self._challenges)

    # ------------------------------------------------------------- matching
    async def match(self, text: str, explicit: bool = False) -> Challenge | None:
        await self.refresh()
        return self._match_list(text) or self._match_rules(text)

    def _match_list(self, text: str) -> Challenge | None:
        if not self._challenges:
            return None
        padded = f" {words(text)} "
        cand_norms = {normalize(c) for c in candidates(text)}
        best, best_len = None, 0
        for entry in self._challenges:
            if entry.get("url") and entry["url"] in text:
                return self._from_entry(entry)
            for n in [entry["name"], *entry.get("aliases", [])]:
                w = words(n)
                if normalize(n) in cand_norms or (len(w) >= 4 and f" {w} " in padded):
                    if len(w) > best_len:
                        best, best_len = entry, len(w)
        if best:
            return self._from_entry(best)

        # fuzzy on names + aliases
        lookup = {normalize(n): e for e in self._challenges
                  for n in [e["name"], *e.get("aliases", [])]}
        for cand in cand_norms:
            if len(cand) >= 4:
                close = difflib.get_close_matches(cand, list(lookup), n=1, cutoff=self._cutoff)
                if close:
                    return self._from_entry(lookup[close[0]])
        return None

    def _from_entry(self, e: dict) -> Challenge:
        return Challenge(
            platform=e.get("platform") or self.name,
            id=str(e.get("id") or normalize(e["name"])),
            name=e["name"],
            category=canonical_category(e["category"]) if e.get("category") else "Uncategorized",
            difficulty=e.get("difficulty") or "Unknown",
            url=e.get("url"),
            description=e.get("description"),
            author=e.get("author"),
            status=e.get("status"),
            fields={str(k): str(v) for k, v in (e.get("fields") or {}).items()},
            tags=list(e.get("tags") or []),
            forum=_forum(e),
            forum_pinned=_forum(e) is not None,
            kind=e.get("kind") or "challenge",
        )

    def _match_rules(self, text: str) -> Challenge | None:
        for pattern, rule in self._rules:
            m = pattern.search(text)
            if not m:
                continue
            g = {k: v.strip() for k, v in m.groupdict().items() if v}
            name = g.get("name") or rule.get("name") or guess_name(text) or g.get("id")
            if not name:
                continue
            cat = g.get("category") or rule.get("category") or detect_category(text)
            url_match = URL_RE.search(text)
            return Challenge(
                platform=rule.get("platform") or self.name,
                id=g.get("id") or normalize(name),
                name=name[:90],
                category=canonical_category(cat) if cat else "Uncategorized",
                difficulty=g.get("difficulty") or rule.get("difficulty")
                           or detect_difficulty(text) or "Unknown",
                url=g.get("url") or (url_match.group(0) if url_match else None),
                description=g.get("description") or rule.get("description"),
                tags=list(rule.get("tags") or []),
                forum=_forum(rule),
                forum_pinned=_forum(rule) is not None,
                kind=rule.get("kind") or "challenge",
            )
        return None


def _forum(entry: dict) -> str | None:
    """'forum' (ID or channel name) with 'forum_channel_id' accepted for compatibility."""
    v = entry.get("forum") or entry.get("forum_channel_id")
    return str(v).strip() if v not in (None, "") else None
