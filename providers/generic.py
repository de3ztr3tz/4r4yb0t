"""Generic fallback provider: routes any challenge post that names a category.

Handles posts from platforms there is no dedicated provider for, e.g.

    Baby Heap - Pwn - Easy
    https://ctf.example.com/challenges#baby-heap

or with labels:

    Challenge: Baby Heap
    Category: pwn
    Difficulty: easy

The category comes from a "Category:" label or keywords (web, pwn, crypto,
rev, forensics, ...). With GENERIC_REQUIRE_CATEGORY=true (default) messages
with no recognisable category are ignored, so normal chat isn't routed.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

from .base import (Challenge, Provider, canonical_category, detect_category, detect_difficulty,
                   guess_name, normalize, title_of, words)

URL_RE = re.compile(r"https?://[^\s<>)\]]+")


def _label(text: str, *labels: str) -> str | None:
    """Value of a 'Label: value' line, e.g. _label(text, 'category') -> 'pwn'."""
    for label in labels:
        m = re.search(rf"(?im)^[\W_]*{re.escape(label)}[\W_]*[:=]\s*(.+)$", text)
        if m:
            value = m.group(1).strip(" *_`")
            if value:
                return value
    return None


def _category_segment(text: str) -> bool:
    """True for 'Baby Heap - Pwn - Easy', 'Name | web', '[Crypto] Name' style lines."""
    for line in text.splitlines():
        parts = [p for p in re.split(r"\s*[|–—]\s*|\s+-\s+|[\[\]()]", line) if p.strip()]
        if len(parts) >= 2 and any(detect_category(p) and len(words(p).split()) <= 2 for p in parts):
            return True
    return False


class GenericProvider(Provider):
    name = "Generic"

    def __init__(self, platform: str = "CTF", require_category: bool = True):
        self.platform = platform
        self.require_category = require_category

    async def match(self, text: str, explicit: bool = False) -> Challenge | None:
        if not text.strip():
            return None
        # Writeup feeds split long posts into chunks; only the title decides
        # whether this is a challenge post (a /route request is taken whole).
        header = text if explicit else title_of(text)
        # HTB posts are decided by the HTB provider (via the API) - never guess them here.
        if not explicit and re.search(r"\b(htb|hack\s?the\s?box)\b|hackthebox\.", header, re.I):
            return None

        labelled_name = _label(text, "challenge name", "challenge", "name")
        labelled_cat = _label(text, "category")
        # A labelled post needs both labels ("Challenge: X" + "Category: web");
        # otherwise the title itself must look like a challenge post.
        labelled = bool(labelled_name and labelled_cat)
        ctf_link = any(re.search(r"ctf|challenge", u, re.I) for u in URL_RE.findall(header))
        if not (explicit or labelled or ctf_link or _category_segment(header)):
            return None

        cat = labelled_cat or detect_category(header)
        if not cat and self.require_category:
            return None
        name = (labelled_name if labelled else None) or guess_name(header.splitlines()[0] if header else "")
        if not name:
            return None
        name = re.sub(r"\s+", " ", name)[:90]

        url_m = URL_RE.search(header) or URL_RE.search(text)
        url = url_m.group(0) if url_m else None
        host = urlparse(url).hostname if url else None
        platform = (_label(text, "platform", "ctf", "event")
                    or (host.removeprefix("www.") if host else None)
                    or self.platform)

        return Challenge(
            platform=platform,
            id=normalize(name),
            name=name,
            category=canonical_category(cat) if cat else "Uncategorized",
            difficulty=_label(text, "difficulty", "level") or detect_difficulty(header) or "Unknown",
            url=url,
            description=_label(text, "description", "desc"),
            author=_label(text, "author", "creator"),
        )
