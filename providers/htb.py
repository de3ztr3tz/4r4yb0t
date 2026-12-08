"""Hack The Box provider: challenges, machines, Sherlocks, Pro Labs, Fortresses.

Uses an HTB *App Token* (app.hackthebox.com -> Profile Settings -> App Tokens).
Keeps an in-memory cache of everything so matching is instant and doesn't
hammer the API. Each content type can be routed to its own forum.

HTB doesn't publish API docs, so every response is parsed defensively and each
type tries more than one endpoint.
"""

from __future__ import annotations

import asyncio
import difflib
import logging
import re
import time
from urllib.parse import quote, unquote

import aiohttp

from .base import Challenge, Provider, candidates, normalize, title_of, to_int, words
from .template import kind_from, label

log = logging.getLogger("provider.htb")

API_BASE = "https://labs.hackthebox.com/api/v4"
APP = "https://app.hackthebox.com"

KINDS = ("challenge", "machine", "sherlock", "prolab", "fortress")

# URL path segment -> kind, e.g. app.hackthebox.com/machines/Lame
LINK_RE = re.compile(
    r"hackthebox\.(?:com|eu)/(challenges?|machines?|sherlocks?|prolabs?(?:/overview)?|fortress(?:es)?)/([^\s/?#>)]+)",
    re.I,
)
LINK_KIND = {"challenge": "challenge", "machine": "machine", "sherlock": "sherlock",
             "prolab": "prolab", "fortress": "fortress"}

# words in a message that hint at which kind it's about
KIND_HINTS = {
    "machine": r"\b(machines?|box(es)?|boot2root|windows|linux|freebsd|openbsd|user\s*\+\s*root|both flags)\b",
    "sherlock": r"\b(sherlocks?|dfir|soc|threat intel(ligence)?|malware analysis)\b",
    "prolab": r"\bpro\s?labs?\b",
    "fortress": r"\bfortress(es)?\b",
    "challenge": r"\b(challenges?|pwn|web|crypto|reversing|forensics|misc|blockchain|ai\s*/\s*ml"
                 r"|hardware|mobile|osint|gamepwn|stego|secure coding)\b",
}
HTB_MENTION = re.compile(r"\b(htb|hack\s?the\s?box)\b|hackthebox\.", re.I)

DEFAULT_CHALLENGE_CATEGORIES = {
    1: "Reversing", 2: "Crypto", 3: "Stego", 4: "Pwn", 5: "Web", 6: "Misc",
    7: "Forensics", 8: "Mobile", 9: "OSINT", 10: "Hardware", 11: "GamePwn",
    12: "Blockchain", 13: "Secure Coding", 14: "AI - ML", 15: "ICS", 16: "Coding",
}


def _items(data) -> list[dict]:
    """Find the list of items in whatever shape HTB returned."""
    if isinstance(data, list):
        return [d for d in data if isinstance(d, dict)]
    if not isinstance(data, dict):
        return []
    for key in ("data", "info", "challenges", "machines", "sherlocks", "labs", "fortresses"):
        v = data.get(key)
        if isinstance(v, list):
            return [d for d in v if isinstance(d, dict)]
        if isinstance(v, dict):
            inner = _items(v)
            if inner:
                return inner
            # dict keyed by id: {"1": {...}, "2": {...}}
            vals = [d for d in v.values() if isinstance(d, dict)]
            if vals and all("name" in d for d in vals):
                return vals
    return []


def _detail(data) -> dict | None:
    """Find the single-item object in an /info-style response."""
    if not isinstance(data, dict):
        return None
    for key in ("challenge", "info", "data", "machine", "sherlock", "lab", "fortress"):
        v = data.get(key)
        if isinstance(v, dict) and ("name" in v or "id" in v):
            return v
    return data if "name" in data else None


def _first(raw: dict, *keys):
    for k in keys:
        v = raw.get(k)
        if v not in (None, "", []):
            return v
    return None


class HTBProvider(Provider):
    name = "HTB"

    def __init__(self, token: str, cutoff: float = 0.85, cache_ttl: int = 3600,
                 kinds: list[str] | None = None, forums: dict[str, str | None] | None = None,
                 loose: bool = True, scope: str = "title"):
        self._token = token
        self._cutoff = cutoff
        self._cache_ttl = cache_ttl
        self.kinds = [k for k in (kinds or KINDS) if k in KINDS]
        self.forums = forums or {}
        self.loose = loose
        self.scope = scope if scope in ("title", "message") else "title"
        self._session: aiohttp.ClientSession | None = None
        self._lock = asyncio.Lock()
        self._loaded_at = 0.0
        self._chal_categories = dict(DEFAULT_CHALLENGE_CATEGORIES)
        self._raw: dict[str, dict[int, dict]] = {k: {} for k in KINDS}
        self._by_norm: dict[str, dict[str, int]] = {k: {} for k in KINDS}

    # ------------------------------------------------------------------ http
    async def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers={
                    "Authorization": f"Bearer {self._token}",
                    "Accept": "application/json",
                    # HTB's edge rejects some default library user agents.
                    "User-Agent": "Mozilla/5.0 (challenge-router-bot)",
                },
                timeout=aiohttp.ClientTimeout(total=30),
            )
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def _get(self, path: str, **params):
        session = await self._http()
        url = f"{API_BASE}{path}"
        for attempt in range(3):
            try:
                async with session.get(url, params=params or None) as resp:
                    if resp.status == 429:
                        wait = to_int(resp.headers.get("Retry-After")) or 5
                        log.warning("HTB rate limited, sleeping %ss", wait)
                        await asyncio.sleep(wait)
                        continue
                    if resp.status in (404, 405):
                        return None
                    if resp.status in (401, 403):
                        log.error("HTB API returned %s for %s - check HTB_API_TOKEN", resp.status, path)
                        return None
                    resp.raise_for_status()
                    return await resp.json(content_type=None)
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
                log.warning("HTB request %s failed (%s), attempt %d", path, exc, attempt + 1)
                await asyncio.sleep(2 * (attempt + 1))
        return None

    async def _paged(self, path: str, **params) -> list[dict]:
        """Fetch every page of a list endpoint (single-page endpoints work too)."""
        out: list[dict] = []
        page = 1
        while page <= 100:
            data = await self._get(path, page=page, per_page=100, **params)
            items = _items(data)
            out += items
            meta = (data.get("meta") or {}) if isinstance(data, dict) else {}
            last = to_int(meta.get("last_page")) or to_int((meta.get("pagination") or {}).get("total_pages"))
            if not items or not last or page >= last:
                break
            page += 1
        return out

    # ------------------------------------------------------------- loading
    async def _fetch(self, kind: str) -> list[dict]:
        """All items of one kind, trying newer endpoints first."""
        if kind == "challenge":
            data = await self._get("/challenge/categories/list")
            cats = _items(data)
            if cats:
                self._chal_categories = {int(c["id"]): c["name"] for c in cats if "id" in c}
            active = await self._paged("/challenges", state="active")
            retired = await self._paged("/challenges", state="retired")
            if not active and not retired:
                active = _items(await self._get("/challenge/list"))
                retired = _items(await self._get("/challenge/list/retired"))
            for r in retired:
                r.setdefault("retired", True)
            return active + retired

        if kind == "machine":
            active = await self._paged("/machine/paginated")
            retired = await self._paged("/machine/list/retired/paginated")
            if not active and not retired:
                active = _items(await self._get("/machine/list"))
                retired = _items(await self._get("/machine/list/retired"))
            for r in retired:
                r.setdefault("retired", True)
            return active + retired

        if kind == "sherlock":
            return await self._paged("/sherlocks")

        if kind == "prolab":
            return _items(await self._get("/prolabs"))

        if kind == "fortress":
            return _items(await self._get("/fortresses"))
        return []

    def _remember(self, kind: str, raw: dict) -> int | None:
        cid = to_int(raw.get("id"))
        name = str(raw.get("name") or "").strip()
        if cid is None or not name:
            return None
        self._raw[kind][cid] = raw
        self._by_norm[kind][normalize(name)] = cid
        return cid

    async def refresh(self, force: bool = False) -> int:
        async with self._lock:
            total = sum(len(v) for v in self._raw.values())
            if not force and total and time.time() - self._loaded_at < self._cache_ttl:
                return total
            for kind in self.kinds:
                try:
                    found = await self._fetch(kind)
                except Exception:
                    log.exception("Loading HTB %ss failed", kind)
                    found = []
                if not found:
                    log.warning("No HTB %ss loaded (keeping %d cached)", kind, len(self._raw[kind]))
                    continue
                self._raw[kind], self._by_norm[kind] = {}, {}
                for raw in found:
                    self._remember(kind, raw)
                log.info("Loaded %d HTB %ss", len(self._raw[kind]), kind)
            self._loaded_at = time.time()
            return sum(len(v) for v in self._raw.values())

    # ---------------------------------------------------------- conversion
    def _to_challenge(self, kind: str, raw: dict) -> Challenge:
        cid = int(raw["id"])
        name = str(raw["name"]).strip()
        fields: dict[str, str] = {}

        def add(label: str, *keys):
            v = _first(raw, *keys)
            if v is not None and not isinstance(v, (dict, list)):
                fields[label] = str(v)[:100]

        retired = raw.get("retired")
        if raw.get("state") in ("active", "retired"):
            retired = raw["state"] == "retired"
        status = None if retired is None else ("Retired" if retired else "Active")
        # machines: difficultyText ("Easy"); challenges/sherlocks: difficulty;
        # pro labs: skill_level ("Intermediate") - their "level" is just a number
        difficulty = str(_first(raw, "difficultyText", "difficulty_text", "skill_level", "difficulty", "level")
                         or "Unknown")
        author = _first(raw, "creator_name", "maker_name")
        if not author and isinstance(raw.get("maker"), dict):
            author = raw["maker"].get("name")
        if not author and isinstance(raw.get("company"), dict):
            author = raw["company"].get("name")

        if kind == "challenge":
            cat = _first(raw, "category_name", "challenge_category")
            if not cat:
                cat_id = to_int(_first(raw, "challenge_category_id", "category_id"))
                cat = self._chal_categories.get(cat_id) if cat_id is not None else None
            url = f"{APP}/challenges/{cid}"
            add("Points", "points"); add("Solves", "solves"); add("Rating", "stars", "rating")
        elif kind == "machine":
            cat = _first(raw, "os")
            url = f"{APP}/machines/{quote(name)}"
            add("Points", "points", "static_points")
            add("User owns", "user_owns_count", "user_owns")
            add("Root owns", "root_owns_count", "root_owns")
            add("Rating", "stars", "star")
            add("IP", "ip")
        elif kind == "sherlock":
            cat = _first(raw, "category_name", "category")
            url = f"{APP}/sherlocks/{quote(name)}"
            add("Solves", "solves"); add("Rating", "rating", "stars")
        elif kind == "prolab":
            cat = "Pro Lab"
            ident = _first(raw, "identifier", "slug")
            url = f"{APP}/prolabs/overview/{ident}" if ident else f"{APP}/prolabs"
            add("Machines", "pro_machines_count", "machines_count", "machines")
            add("Flags", "pro_flags_count", "flags_count", "flags")
        else:  # fortress
            cat = "Fortress"
            url = f"{APP}/fortresses/{cid}"
            add("Flags", "number_of_flags", "flags_count")

        released = _first(raw, "release", "release_date", "released_at")
        if released:
            fields["Released"] = str(released)[:10]
        desc = _first(raw, "description", "overview", "scenario")
        if not isinstance(cat, str):
            cat = cat.get("name") if isinstance(cat, dict) else None

        return Challenge(
            platform=self.name,
            kind=kind,
            id=str(cid),
            name=name,
            category=str(cat) if cat else kind.title(),
            difficulty=difficulty,
            url=url,
            description=desc if isinstance(desc, str) else None,
            author=str(author) if author else None,
            status=status,
            fields=fields,
            forum=self.forums.get(kind),
        )

    async def _info(self, kind: str, ref: str) -> dict | None:
        """Single-item lookup by id (or name where HTB supports it)."""
        paths = {
            "challenge": [f"/challenge/info/{ref}"],
            "machine": [f"/machine/profile/{ref}"],
            "sherlock": [f"/sherlocks/{ref}/info", f"/sherlocks/{ref}"],
            "prolab": [f"/prolab/{ref}/info", f"/prolab/{ref}/overview"],
            "fortress": [f"/fortress/{ref}"],
        }[kind]
        for path in paths:
            info = _detail(await self._get(path))
            if info:
                return info
        return None

    async def _lookup_remote(self, kind: str, ref: str) -> Challenge | None:
        """Ask HTB directly (covers things released since the last refresh)."""
        if kind not in ("challenge", "machine"):  # only these accept names
            return None
        info = await self._info(kind, quote(ref))
        if not info or self._remember(kind, info) is None:
            return None
        return self._to_challenge(kind, info)

    async def details(self, ch: Challenge) -> Challenge:
        info = await self._info(ch.kind, ch.id)
        if not info:
            return ch
        merged = {**self._raw[ch.kind].get(int(ch.id), {}), **info, "id": ch.id, "name": ch.name}
        full = self._to_challenge(ch.kind, merged)
        full.tags, full.forum = ch.tags, ch.forum
        return full

    # ------------------------------------------------------------ matching
    def _hit(self, kind: str, norm: str) -> Challenge | None:
        cid = self._by_norm[kind].get(norm)
        return self._to_challenge(kind, self._raw[kind][cid]) if cid is not None else None

    def _kind_order(self, text: str) -> list[str]:
        hinted = [k for k in self.kinds if re.search(KIND_HINTS[k], text, re.I)]
        return hinted + [k for k in self.kinds if k not in hinted]

    async def _from_links(self, text: str) -> Challenge | None:
        """Direct HTB links: /machines/Lame, /challenges/123, /sherlocks/Brutus ..."""
        for m in LINK_RE.finditer(text):
            seg = m.group(1).lower().split("/")[0].rstrip("s")
            kind = "fortress" if seg.startswith("fortres") else LINK_KIND.get(seg)
            if kind not in self.kinds:
                continue
            ref = unquote(m.group(2)).replace("+", " ")
            if ref.isdigit() and int(ref) in self._raw[kind]:
                return self._to_challenge(kind, self._raw[kind][int(ref)])
            # Pro Lab links use a slug ("/prolabs/overview/dante")
            for raw in self._raw[kind].values():
                if str(_first(raw, "identifier", "slug") or "").lower() == ref.lower():
                    return self._to_challenge(kind, raw)
            hit = self._hit(kind, normalize(ref)) or await self._lookup_remote(kind, ref)
            if hit:
                return hit
        return None

    async def match(self, text: str, explicit: bool = False) -> Challenge | None:
        await self.refresh()
        if not text.strip():
            return None

        # Writeup feeds split long posts into several messages, and the body
        # mentions lots of other names. In "title" scope (default) only the
        # title is looked at, and it must mention HTB - continuation chunks
        # ("## Flag 4 ...") are ignored.
        if self.scope == "title" and not explicit:
            header = title_of(text)
            if not (HTB_MENTION.search(header) or LINK_RE.search(header)):
                return None
            return await self._match_title(header, text)
        return await self._match_message(text, explicit)

    async def _match_title(self, header: str, text: str = "") -> Challenge | None:
        hit = await self._from_links(header)
        if hit:
            return hit
        order = self._kind_order(header)
        cands = title_candidates(header)

        # exact name - the same name can exist as several types
        # (Touch is both a challenge and a machine), so collect them all
        for cand in cands:
            hits = [h for h in (self._hit(k, normalize(cand)) for k in order) if h]
            if hits:
                return await self._pick(hits, header, text)
        # name as a phrase inside the cleaned title
        cleaned = " ".join(cands)
        hit = self._phrase(cleaned, order)
        if hit:
            return hit
        # typos
        hit = self._fuzzy(cands, order)
        if hit:
            return hit
        # not cached yet (new release) -> ask HTB
        for kind in [k for k in order if k in ("challenge", "machine")]:
            for cand in cands[:2]:
                if 3 <= len(cand) <= 40:
                    hit = await self._lookup_remote(kind, cand)
                    if hit:
                        return hit
        return None

    async def _match_message(self, text: str, explicit: bool) -> Challenge | None:
        """Whole-message matching (HTB_MATCH_SCOPE=message, and /route)."""
        hit = await self._from_links(text)
        if hit:
            return hit
        order = self._kind_order(text)
        hinted = any(re.search(KIND_HINTS[k], text, re.I) for k in self.kinds)
        about_htb = hinted or bool(HTB_MENTION.search(text)) or self.loose or explicit
        # Plain chat like "help" or "active" are also machine names, so unless the
        # message is clearly about HTB only `code` / **bold** names count.
        formatted = re.findall(r"`([^`\n]+)`|\*\*([^*\n]+)\*\*", text)
        cands = title_candidates(text) + candidates(text) if about_htb else [a or b for a, b in formatted]

        for kind in order:
            for cand in cands:
                hit = self._hit(kind, normalize(cand))
                if hit:
                    return hit
        if not about_htb:
            return None
        hit = self._phrase(text, order) or self._fuzzy(cands, order)
        if hit:
            return hit
        if not (hinted or HTB_MENTION.search(text) or explicit):
            return None
        for kind in [k for k in order if k in ("challenge", "machine")]:
            for cand in cands[:3]:
                if 3 <= len(cand) <= 40 and not HTB_MENTION.search(cand):
                    hit = await self._lookup_remote(kind, cand)
                    if hit:
                        return hit
        return None

    async def _owned(self, ch: Challenge) -> bool | None:
        """Has the token's user completed this? None if HTB doesn't say."""
        info = await self._info(ch.kind, ch.id) or self._raw[ch.kind].get(int(ch.id), {})
        flags = [info.get(k) for k in ("authUserSolve", "authUserInUserOwns", "authUserInRootOwns",
                                       "is_owned", "isCompleted", "completed")]
        if any(f is True for f in flags):
            return True
        if any(f is False for f in flags):
            return False
        progress = to_int(info.get("progress"))
        return progress >= 100 if progress is not None else None

    async def _pick(self, hits: list[Challenge], header: str, text: str) -> Challenge:
        """Several types share this name: decide which one the post is about."""
        if len(hits) == 1:
            return hits[0]
        # 0) the template's "TYPE: Machine" line
        typed = kind_from(label(text, "type", "kind"))
        if typed:
            for h in hits:
                if h.kind == typed:
                    return h
        # 1) the title says so: "HTB Fortress ...", "(Windows, Medium)", "(Pwn, Hard)"
        hinted = [h for h in hits if re.search(KIND_HINTS[h.kind], header, re.I)]
        if len(hinted) == 1:
            return hinted[0]
        # 2) HTB says which one you've completed - writeups come after solving it
        owned = []
        for h in hits:
            if await self._owned(h):
                owned.append(h)
        if len(owned) == 1:
            log.info("%r exists as %s; picked %s (completed on your account)",
                     hits[0].name, "/".join(h.kind for h in hits), owned[0].kind)
            return owned[0]
        # 3) the writeup's content
        body_hints = {
            "machine": r"\b(user\.txt|root\.txt|nmap|privesc|privilege escalation|reverse shell|10\.(10|129)\.\d+\.\d+)\b",
            "sherlock": r"\b(sherlock|artifacts?|evtx|timeline|ioc)\b",
            "challenge": r"\b(challenge|solver|solve\.py|exploit\.py)\b",
        }
        for h in hits:
            if h.kind in body_hints and re.search(body_hints[h.kind], text, re.I):
                return h
        return hits[0]

    def _phrase(self, text: str, order: list[str]) -> Challenge | None:
        """Longest HTB name appearing as a whole word/phrase in text."""
        padded = f" {words(text)} "
        for kind in order:
            best: tuple[int, int] | None = None  # (length, id)
            for cid, raw in self._raw[kind].items():
                w = words(str(raw["name"]))
                if len(w) >= 3 and f" {w} " in padded and (best is None or len(w) > best[0]):
                    best = (len(w), cid)
            if best:
                return self._to_challenge(kind, self._raw[kind][best[1]])
        return None

    def _fuzzy(self, cands: list[str], order: list[str]) -> Challenge | None:
        for kind in order:
            names = list(self._by_norm[kind])
            for cand in cands:
                norm = normalize(cand)
                if len(norm) >= 4:
                    close = difflib.get_close_matches(norm, names, n=1, cutoff=self._cutoff)
                    if close:
                        return self._hit(kind, close[0])
        return None


# ------------------------------------------------------------- title parsing

# Words that describe the post rather than name the target.
NOISE_RE = re.compile(
    r"\b(hack\s?the\s?box|htb|pro\s?labs?|fortress(es)?|machines?|challenges?|sherlocks?|box(es)?"
    r"|season\s*\d+|full\s+write-?ups?|complete[d]?|solved|pwned|rooted|owned|done|verified|finished"
    r"|walk-?through|write-?ups?|engagement|attached|\d+\s*/\s*\d+\s*flags?)\b"
    r"|#\s?\d+|[\u2705\u2714\ufe0f\U0001F3C1\U0001F6A9\U0001F3F4]",
    re.I,
)
_SPLIT_RE = re.compile(r"\s*(?:[|:\u2022\u00b7,;]|\s[-\u2013\u2014]\s|[\u2013\u2014]|\.\s)\s*")



def title_candidates(header: str) -> list[str]:
    """Likely target names in a title, best first.

    'HTB Fortress "AWS" - COMPLETE'          -> ['AWS', ...]
    '**RedEye - Walkthrough** (HTB, Hard)'   -> ['RedEye', ...]
    'HTB | Distract and Destroy | Complete'  -> ['Distract and Destroy', ...]
    """
    out: list[str] = []
    out += re.findall(r"[\"\u201c\u201d]([^\"\u201c\u201d\n]{2,60})[\"\u201c\u201d]", header)
    spans = re.findall(r"\*\*([^*\n]+)\*\*|`([^`\n]+)`", header)
    sources = [a or b for a, b in spans] + [header]
    for src in sources:
        src = LINK_RE.sub(" ", src)
        src = re.sub(r"https?://\S+", " ", src)
        src = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", src)   # (Windows, Medium) [Pwn]
        src = re.sub(r"[*_`#>]", " ", src)
        for piece in _SPLIT_RE.split(src):
            piece = NOISE_RE.sub(" ", piece)
            piece = re.sub(r"\s+", " ", piece).strip(" -\u2013\u2014\"'.!?")
            if len(normalize(piece)) >= 2:
                out.append(piece)
    seen, uniq = set(), []
    for c in out:
        c = c.strip()
        if c and c.lower() not in seen:
            seen.add(c.lower())
            uniq.append(c)
    return uniq
