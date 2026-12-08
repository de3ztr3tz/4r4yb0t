"""Writeup-template provider: routes posts in the WRITEUP_TEMPLATE.md format
for ANY platform.

    TITLE:
    <Platform> | <Name> | <Status>

    TYPE: Machine            (optional)
    CATEGORY: Windows        (optional)
    DIFFICULTY: Easy         (optional)
    URL: https://...         (optional)

    WRITE UP:
    ...
    FLAGS:
    User: ...
    Root: ...

HTB titles are normally handled by the HTB provider (which runs first and
uses the API). This provider routes everything else, and also catches HTB
posts the API couldn't identify.
"""

from __future__ import annotations

import re

from .base import (Challenge, Provider, canonical_category, detect_category, detect_difficulty,
                   normalize, title_of)

# TYPE: value -> kind (forum)
TYPE_WORDS = {
    "machine": "machine", "box": "machine", "room": "machine", "boot2root": "machine", "host": "machine",
    "challenge": "challenge", "chal": "challenge", "ctf": "challenge",
    "sherlock": "sherlock", "dfir": "sherlock", "investigation": "sherlock",
    "prolab": "prolab", "pro lab": "prolab", "network": "prolab", "lab": "prolab",
    "fortress": "fortress",
}
OS_WORDS = {"linux": "Linux", "windows": "Windows", "freebsd": "FreeBSD", "openbsd": "OpenBSD",
            "android": "Android", "macos": "macOS"}
STATUS_WORDS = re.compile(r"^(complete[d]?|done|solved|pwned|rooted|in progress|wip|partial|started|"
                          r"user only|root|finished|failed|abandoned)$", re.I)


def label(text: str, *names: str) -> str | None:
    """Value of an inline 'NAME: value' line (any markdown around it is ignored)."""
    for name in names:
        m = re.search(rf"(?im)^[*_#>\s]*{re.escape(name)}[*_\s]*:[*_\s]*(\S.*?)\s*$", text)
        if m:
            value = m.group(1).strip(" *_`")
            if value and not value.startswith("<"):  # ignore unfilled "<placeholder>"
                return value
    return None


def has_title_block(text: str) -> bool:
    return bool(re.search(r"(?im)^[*_#>\s]*title[*_\s]*:", text))


def kind_from(value: str | None) -> str | None:
    if not value:
        return None
    v = re.sub(r"[^a-z0-9 ]", "", value.lower()).strip()
    if v in TYPE_WORDS:
        return TYPE_WORDS[v]
    for word, kind in TYPE_WORDS.items():
        if re.search(rf"\b{word}\b", v):
            return kind
    return None


class TemplateProvider(Provider):
    name = "Template"

    def __init__(self, forums: dict[str, str | None] | None = None):
        self.forums = forums or {}

    async def match(self, text: str, explicit: bool = False) -> Challenge | None:
        if not (has_title_block(text) or explicit):
            return None
        header = (title_of(text).splitlines() or [""])[0]
        parts = [p.strip(" *_`") for p in re.split(r"\s*\|\s*", header) if p.strip(" *_`")]
        if len(parts) < 2:
            return None
        platform, name = parts[0][:40], parts[1][:90]
        if not normalize(name):
            return None
        extras = parts[2:]  # status, and optionally category / difficulty / type

        kind = kind_from(label(text, "type", "kind"))
        category = label(text, "category", "os")
        difficulty = label(text, "difficulty", "level")
        status = None
        for e in extras:
            if STATUS_WORDS.match(e):
                status = status or e.title()
            elif not kind and kind_from(e):
                kind = kind_from(e)
            elif not difficulty and detect_difficulty(e):
                difficulty = detect_difficulty(e)
            elif not category and (e.lower() in OS_WORDS or detect_category(e)):
                category = e

        # No TYPE given: user + root flags means a machine, otherwise a challenge.
        if not kind:
            flags = text[text.lower().find("flags:"):] if "flags:" in text.lower() else ""
            if re.search(r"(?im)^\W*user\W*:", flags) and re.search(r"(?im)^\W*root\W*:", flags):
                kind = "machine"
            elif category and category.lower() in OS_WORDS:
                kind = "machine"
            else:
                kind = "challenge"

        if category:
            category = OS_WORDS.get(category.lower()) or canonical_category(category)
        elif kind == "machine":
            category = "Other"
        else:
            category = "Uncategorized"

        url = label(text, "url", "link")
        if url and not url.startswith("http"):
            url = None

        return Challenge(
            platform=platform,
            kind=kind,
            id=normalize(name),
            name=name,
            category=category,
            difficulty=(difficulty or "Unknown").title() if difficulty else "Unknown",
            url=url,
            status=status,
            forum=self.forums.get(kind),
        )
