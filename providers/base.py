"""Shared pieces every challenge provider uses.

A *provider* knows one source of challenges (Hack The Box, your own list,
another CTF platform, ...). The bot asks each provider in turn "is this
message one of yours?" and routes the first match.

To add a new platform: subclass Provider, implement `match`, and register it
in providers/__init__.py.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass
class Challenge:
    platform: str                    # "HTB", "CTFd", "Custom", ...
    id: str                          # unique within the platform
    name: str
    category: str = "Uncategorized"
    difficulty: str = "Unknown"
    url: str | None = None
    description: str | None = None
    author: str | None = None
    status: str | None = None        # e.g. "Active" / "Retired"
    fields: dict[str, str] = field(default_factory=dict)  # extra embed fields
    tags: list[str] = field(default_factory=list)          # extra forum tags
    forum: str | None = None         # target forum: channel ID or name (overrides default)
    kind: str = "challenge"          # challenge / machine / sherlock / prolab / fortress ...
    forum_pinned: bool = False       # forum set by the user (routes.json): skip platform routing

    @property
    def key(self) -> str:
        """Stable key used to avoid posting the same challenge twice."""
        return f"{self.platform.lower()}:{self.kind}:{self.id}"


class Provider(ABC):
    #: short name used in PROVIDERS=..., /route platform:..., and as a forum tag
    name: str = "provider"

    async def refresh(self, force: bool = False) -> int:
        """(Re)load any cached challenge data. Returns number of challenges known."""
        return 0

    @abstractmethod
    async def match(self, text: str, explicit: bool = False) -> Challenge | None:
        """Return the challenge this message is about, or None.

        explicit=True means a user asked for this directly (/route), so
        chat-safety heuristics should be relaxed.
        """

    async def details(self, ch: Challenge) -> Challenge:
        """Optionally enrich a matched challenge (description, author, ...)."""
        return ch

    async def close(self) -> None:
        pass


# ------------------------------------------------------------------ helpers
_HOST_LABEL = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$", re.I)


def well_formed_url(url: str | None) -> str | None:
    """The URL if Discord will accept it on an embed, else None.

    Writeups often carry redacted links ("https://lab-/<...>.example.com");
    Discord rejects the whole post when an embed URL is malformed.
    """
    from urllib.parse import urlsplit
    url = (url or "").strip().strip("<>")
    if not url or len(url) > 2000 or re.search(r"[\s<>\"`]", url):
        return None
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        parts.port  # raises on a bad port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not host:
        return None
    if not (re.fullmatch(r"[\d.]+", host) or host == "localhost"
            or all(_HOST_LABEL.match(label) for label in host.rstrip(".").split("."))):
        return None
    return url


def normalize(text: str) -> str:
    """Lowercase and drop everything that isn't a letter or digit."""
    return re.sub(r"[^a-z0-9]", "", text.lower())


def words(text: str) -> str:
    """Lowercase, collapse non-alphanumerics to single spaces."""
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def candidates(text: str) -> list[str]:
    """Pull likely challenge-name strings out of a message, best first."""
    out: list[str] = []
    out += re.findall(r"`([^`\n]+)`", text)               # `code`
    out += re.findall(r"\*\*([^*\n]+)\*\*", text)         # **bold**
    out += re.findall(r"__([^_\n]+)__", text)             # __underline__
    for line in text.splitlines():
        line = re.sub(r"^[#>\-*\s]+", "", line).strip()    # strip md headers / bullets
        if not line:
            continue
        out.append(line)
        # "Challenge: Name", "Name - Web - Easy", "Name | Pwn"
        for part in re.split(r"\s*[:|–—]\s*|\s+-\s+", line):
            if part:
                out.append(part)
    seen, uniq = set(), []
    for c in (c.strip(" *_`'\"[]()") for c in out):
        if c and c.lower() not in seen:
            seen.add(c.lower())
            uniq.append(c)
    return uniq


# Keyword -> canonical category, used by providers that don't know the category.
CATEGORY_KEYWORDS: dict[str, list[str]] = {
    "Web": ["web", "xss", "sqli", "sql injection", "ssrf", "csrf", "ssti", "jwt"],
    "Pwn": ["pwn", "binary exploitation", "bof", "buffer overflow", "rop", "heap"],
    "Crypto": ["crypto", "cryptography", "rsa", "aes", "cipher"],
    "Reversing": ["reversing", "reverse engineering", "rev"],
    "Forensics": ["forensics", "dfir", "pcap", "memory dump", "disk image"],
    "Misc": ["misc", "miscellaneous"],
    "Mobile": ["mobile", "android", "ios", "apk"],
    "OSINT": ["osint"],
    "Hardware": ["hardware", "firmware", "embedded"],
    "Stego": ["stego", "steganography"],
    "Blockchain": ["blockchain", "smart contract", "solidity", "web3"],
    "GamePwn": ["gamepwn", "game hacking"],
    "Coding": ["coding", "programming", "ppc"],
    "AI - ML": ["ai", "ml", "machine learning", "llm", "prompt injection"],
    "ICS": ["ics", "scada"],
}

DIFFICULTY_KEYWORDS = ["very easy", "easy", "medium", "hard", "insane"]


def detect_category(text: str) -> str | None:
    w = f" {words(text)} "
    for cat, keys in CATEGORY_KEYWORDS.items():
        if any(f" {k} " in w for k in keys):
            return cat
    return None


def detect_difficulty(text: str) -> str | None:
    w = f" {words(text)} "
    for d in DIFFICULTY_KEYWORDS:  # "very easy" checked before "easy"
        if f" {d} " in w:
            return d.title()
    return None


_SEP_RE = re.compile(r"\s*[|–—]\s*|\s+-\s+|\s*:\s+")
_URL_RE = re.compile(r"https?://\S+")
_LABELS = {"challenge", "new challenge", "name", "title", "category", "difficulty", "ctf", "platform"}


def guess_name(text: str) -> str | None:
    """Best guess at a challenge name in free text like 'Baby Heap - Pwn - Easy'.

    Prefers `code` / **bold** spans, then the first piece of a line that isn't
    a category, difficulty, label or URL.
    """
    known = {k for keys in CATEGORY_KEYWORDS.values() for k in keys}
    known |= {c.lower() for c in CATEGORY_KEYWORDS} | set(DIFFICULTY_KEYWORDS) | _LABELS

    def ok(s: str) -> bool:
        s = s.strip(" *_`'\"[]()#>")
        return bool(s) and len(normalize(s)) >= 2 and words(s) not in known and not _URL_RE.match(s)

    spans = re.findall(r"`([^`\n]+)`", text) + re.findall(r"\*\*([^*\n]+)\*\*", text)
    for s in spans:
        if ok(s):
            return s.strip()
    for line in text.splitlines():
        line = re.sub(r"^[#>\-*\s]+", "", line).strip()
        for part in _SEP_RE.split(line):
            if ok(part):
                return part.strip(" *_`'\"[]()")
    return None


_LABEL_LINE = re.compile(r"^[*_#>\s]*([A-Za-z][A-Za-z ]{1,24})[*_\s]*:[*_\s]*$")
_TITLE_INLINE = re.compile(r"^[*_#>\s]*title[*_\s]*:[*_\s]*(.*\w.*)$", re.I)


def title_of(text: str) -> str:
    """The title of a post (writeup feeds split long posts into several messages,
    so matching on the title alone keeps continuation chunks from being routed).

    * a "**TITLE:**" line followed by the title -> that title
    * "TITLE: something" on one line -> something
    * otherwise the first non-empty line
    plus any links in the first three lines (e.g. embed URLs).
    """
    lines = [l.strip() for l in text.splitlines()]
    nonempty = [l for l in lines if l]
    title = None
    for i, line in enumerate(lines):
        lm = _LABEL_LINE.match(line)
        if lm and lm.group(1).strip().lower() == "title":   # "**TITLE:**" alone
            block = []
            for nl in lines[i + 1:]:
                if not nl:
                    if block:
                        break
                    continue
                # next field: "WRITE UP:" alone, or "TYPE: Machine" inline
                if _LABEL_LINE.match(nl) or re.match(r"^[*_#>\s]*[A-Za-z][A-Za-z ]{1,15}[*_\s]*:\s+\S", nl):
                    break
                block.append(nl)
            title = " ".join(block)
            break
        m = _TITLE_INLINE.match(line)                       # "TITLE: Name"
        if m:
            title = m.group(1)
            break
    if not title:
        title = nonempty[0] if nonempty else ""
    links = [u for l in nonempty[:3] for u in _URL_RE.findall(l)]
    return "\n".join([title, *links])


def canonical_category(value: str) -> str:
    """Map 'pwn', 'PWN', 'binary exploitation' -> 'Pwn'; unknown values kept as-is."""
    return detect_category(value) or value.strip().title()


def to_int(v) -> int | None:
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None
