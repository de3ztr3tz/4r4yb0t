"""Discord challenge router.

Watches one or more channels for challenge posts, asks each configured
provider (your routes.json, Hack The Box, generic keyword detection, ...)
which challenge the message is about, and creates a forum post for it,
tagged by category and platform.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path

import discord
from discord import app_commands
from dotenv import load_dotenv

load_dotenv()

from collector import MdFile, build_zips, dedupe, is_markdown  # noqa: E402
from providers import Challenge, Provider, load_providers  # noqa: E402 (needs env loaded)
from providers.base import title_of, well_formed_url  # noqa: E402
from providers.platforms import PlatformDirectory, kind_matches, leet_key, slug  # noqa: E402

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
)
log = logging.getLogger("router")


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _flag(name: str, default: bool) -> bool:
    return _env(name, str(default)).lower() in ("1", "true", "yes", "on")


def _refs(value: str) -> list[str]:
    return [x.strip() for x in value.split(",") if x.strip()]


def _plain(name: str) -> str:
    """'💬｜htb-g3n3r4l' -> 'htb-g3n3r4l' so channels can be named without emojis
    (styled Unicode letters like '𝐡𝐭𝐛' count as plain ones)."""
    return re.sub(r"[^a-z0-9_-]", "", unicodedata.normalize("NFKC", name).lower()).strip("-_")


def channel_is(channel, ref: str) -> bool:
    """Does this channel match a configured ID or name?"""
    if ref.isdigit():
        return channel.id == int(ref)
    name, want = _plain(getattr(channel, "name", "") or ""), _plain(ref)
    return bool(want) and (name == want or name.endswith(want))


DISCORD_TOKEN = _env("DISCORD_TOKEN")
# Channel IDs or names, e.g. SOURCE_CHANNELS=htb-g3n3r4l  FORUM=ch4ll3ng3z
SOURCES = _refs(_env("SOURCE_CHANNELS") or _env("SOURCE_CHANNEL_IDS") or _env("SOURCE_CHANNEL_ID"))
DEFAULT_FORUM = _env("FORUM") or _env("FORUM_CHANNEL_ID")
GUILD_ID = int(_env("GUILD_ID", "0") or 0)          # optional: instant slash-command sync
ALLOW_BOT_POSTS = _flag("ALLOW_BOT_POSTS", True)     # webhooks / feed bots
REPLY_IN_SOURCE = _flag("REPLY_IN_SOURCE", True)
REACT_UNMATCHED = _flag("REACT_UNMATCHED", False)    # ❓ on messages that matched nothing
CREATE_MISSING_TAGS = _flag("CREATE_MISSING_TAGS", True)
TAG_PLATFORM = _flag("TAG_PLATFORM", True)
TAG_DIFFICULTY = _flag("TAG_DIFFICULTY", False)     # create difficulty tags (existing ones are always used)
TAG_STATUS = _flag("TAG_STATUS", False)             # create Active/Retired tags (existing ones are always used)
MATCH_CUTOFF = float(_env("MATCH_CUTOFF", "0.85"))
STORE_PATH = Path(_env("STORE_PATH", "routed.json"))
COPY_ORIGINAL = _flag("COPY_ORIGINAL", True)         # copy the writeup text/files/embeds into the post
FOLLOW_CHUNKS = _flag("FOLLOW_CHUNKS", True)         # append follow-up messages of a split writeup
CHUNK_WINDOW_MIN = int(_env("CHUNK_WINDOW_MINUTES", "15"))
DELETE_ORIGINAL = _flag("DELETE_ORIGINAL", False)    # delete the source message once copied (moves it)
PLATFORM_ROUTING = _flag("PLATFORM_ROUTING", True)   # route by the platform's Discord category / forum
CREATE_PLATFORM_FORUMS = _flag("CREATE_PLATFORM_FORUMS", True)  # create a forum in an empty platform category
ROUTES_FILE = _env("ROUTES_FILE", "routes.json")
COLLECT_CHANNELS = _refs(_env("COLLECT_CHANNELS", "1556242099412803724"))  # where /collect looks for .md files
COLLECT_DIR = Path(_env("COLLECT_DIR", "collected"))  # /collect also saves its zips here ("" = don't)

for _name, _val in (("DISCORD_TOKEN", DISCORD_TOKEN), ("SOURCE_CHANNELS", SOURCES),
                    ("FORUM", DEFAULT_FORUM)):
    if not _val:
        raise SystemExit(f"Missing required setting {_name} (see .env.example)")

CATEGORY_EMOJI = {
    "web": "🌐", "pwn": "💥", "crypto": "🔐", "reversing": "🔁", "forensics": "🔍",
    "misc": "🧩", "mobile": "📱", "osint": "🕵️", "hardware": "🔌", "stego": "🖼️",
    "blockchain": "⛓️", "gamepwn": "🎮", "coding": "💻", "secure coding": "🛡️",
    "ai - ml": "🤖", "ics": "🏭",
}
DIFFICULTY_COLOR = {
    "very easy": 0x9FEF00, "easy": 0x9FEF00, "medium": 0xFFAF00,
    "hard": 0xFF3E3E, "insane": 0xA000FF,
}
MAX_TAGS_PER_POST = 5      # Discord limit
MAX_TAGS_PER_FORUM = 20    # Discord limit


@dataclass
class Outcome:
    """What happened to one source message (used for the backfill report)."""
    kind: str                                   # routed / existing / chunk / unmatched / failed
    title: str = ""
    message: discord.Message | None = None
    challenge: Challenge | None = None
    thread: discord.Thread | None = None
    error: str | None = None


# --------------------------------------------------------------------- store
class Store:
    """Remembers which item already has a forum post (no duplicates) and which
    source messages were already copied into a post (no double copies)."""

    def __init__(self, path: Path):
        self.path = path
        try:
            data = json.loads(path.read_text("utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            data = {}
        if "threads" not in data:  # old flat format {key: thread_id}
            data = {"threads": data, "copied": {}}
        self.threads: dict[str, int] = data.get("threads", {})
        self.copied: dict[str, int] = data.get("copied", {})  # source msg id -> thread id

    def get(self, key: str) -> int | None:
        return self.threads.get(key)

    def set(self, key: str, thread_id: int) -> None:
        self.threads[key] = thread_id
        self._save()

    def clear(self) -> None:
        self.threads, self.copied = {}, {}
        self._save()

    def was_copied(self, message_id: int) -> bool:
        return str(message_id) in self.copied

    def mark_copied(self, message_id: int, thread_id: int) -> None:
        self.copied[str(message_id)] = thread_id
        self._save()

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"threads": self.threads, "copied": self.copied}, indent=2), "utf-8")
        tmp.replace(self.path)


# ----------------------------------------------------------------------- bot
class RouterBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True  # enable "Message Content Intent" in the dev portal
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self.providers: list[Provider] = load_providers(MATCH_CUTOFF)
        self.store = Store(STORE_PATH)
        self.platforms = PlatformDirectory(ROUTES_FILE)
        self.created_forums: dict[int, discord.ForumChannel] = {}  # category id -> forum we created
        self.route_lock = asyncio.Lock()
        # (channel id, poster) -> (thread id, time of last message) for split writeups
        self.last_thread: dict[tuple, tuple[int, object]] = {}

    async def setup_hook(self) -> None:
        register_commands(self)
        if GUILD_ID:
            guild = discord.Object(id=GUILD_ID)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()
        for p in self.providers:
            try:
                n = await p.refresh(force=True)
                log.info("Provider %s ready (%d known challenges)", p.name, n)
            except Exception:
                log.exception("Provider %s failed to load", p.name)

    async def close(self) -> None:
        for p in self.providers:
            await p.close()
        await super().close()

    async def on_ready(self) -> None:
        log.info("Logged in as %s", self.user)
        sources = self.source_channels()
        log.info("Watching: %s", ", ".join(f"#{c.name}" for c in sources) or "NOTHING")
        for ref in SOURCES:
            if not any(channel_is(c, ref) for c in sources):
                log.error("Source channel %r not found", ref)
        # check every forum we might post to
        refs = {DEFAULT_FORUM} | {f for p in self.providers for f in getattr(p, "forums", {}).values() if f}
        for ref in sorted(refs):
            forum = await self.forum(ref)
            if forum is None:
                log.error("Forum %r not found (or not a forum channel)", ref)
            else:
                log.info("Forum %r -> #%s", ref, forum.name)

    def source_channels(self) -> list[discord.abc.GuildChannel]:
        return [c for c in self.get_all_channels()
                if (not GUILD_ID or c.guild.id == GUILD_ID) and any(channel_is(c, r) for r in SOURCES)]

    # ------------------------------------------------------------ matching
    async def identify(self, text: str, only: str | None = None,
                       explicit: bool = False) -> tuple[Provider, Challenge] | None:
        """Ask providers in order; first match wins."""
        for p in self.providers:
            if only and p.name.lower() != only.lower():
                continue
            try:
                ch = await p.match(text, explicit=explicit)
            except Exception:
                log.exception("Provider %s crashed while matching", p.name)
                continue
            if ch:
                return p, ch
        return None

    # ------------------------------------------------------------- helpers
    async def forum(self, ref: str) -> discord.ForumChannel | None:
        """Find a forum channel by ID or by name (emoji/separators ignored)."""
        if ref.isdigit():
            ch = self.get_channel(int(ref))
            if ch is None:
                try:
                    ch = await self.fetch_channel(int(ref))
                except discord.HTTPException:
                    return None
            return ch if isinstance(ch, discord.ForumChannel) else None
        forums = self.all_forums()
        exact = [c for c in forums if _plain(c.name) == _plain(ref)]
        return (exact or [c for c in forums if channel_is(c, ref)] or [None])[0]

    def all_forums(self) -> list[discord.ForumChannel]:
        forums = [c for c in self.get_all_channels()
                  if isinstance(c, discord.ForumChannel) and (not GUILD_ID or c.guild.id == GUILD_ID)]
        return forums + [f for f in self.created_forums.values() if f not in forums]

    def all_categories(self) -> list[discord.CategoryChannel]:
        return [c for c in self.get_all_channels()
                if isinstance(c, discord.CategoryChannel) and (not GUILD_ID or c.guild.id == GUILD_ID)]

    def category(self, ref: str) -> discord.CategoryChannel | None:
        """Find a channel category by ID or by name (emoji / leetspeak ignored)."""
        cats = self.all_categories()
        if ref.isdigit():
            return next((c for c in cats if c.id == int(ref)), None)
        return next((c for c in cats if leet_key(c.name) == leet_key(ref)), None)

    def category_forums(self, category: discord.CategoryChannel) -> list[discord.ForumChannel]:
        forums = [c for c in category.channels if isinstance(c, discord.ForumChannel)]
        made = self.created_forums.get(category.id)
        return forums + [made] if made and made not in forums else forums

    async def forum_for(self, ch: Challenge) -> discord.ForumChannel:
        """Where a post goes.

        A forum pinned in routes.json wins. Otherwise the platform decides
        (routes.json "platforms" entry, then a forum or category named like the
        platform, leetspeak ignored); within a platform category the forum for
        the post's type, or its only forum, or a new one. Platforms with no
        category or forum of their own use the per-type forums as before.
        """
        type_ref = ch.forum or DEFAULT_FORUM
        if PLATFORM_ROUTING and not ch.forum_pinned:
            found = await self.platform_forum(ch, type_ref)
            if found:
                return found
        forum = await self.forum(type_ref)
        if forum is None:
            raise RuntimeError(f"Forum {type_ref!r} not found or not a forum channel")
        return forum

    async def platform_forum(self, ch: Challenge, type_ref: str) -> discord.ForumChannel | None:
        keys, entry = self.platforms.lookup(ch.platform)
        category = None
        if entry and entry.category:
            category = self.category(entry.category)
            if category is None:
                log.warning("Platform %r: category %r not found", entry.name, entry.category)
        if entry and entry.forum:
            forum = await self.forum(entry.forum)
            if forum:
                return forum
            if category and not entry.forum.isdigit():
                return await self.create_platform_forum(category, entry.forum, ch)
            log.warning("Platform %r: forum %r not found", entry.name, entry.forum)
        if category is None:
            # a forum named like the platform: Raijin -> r41j1n
            forum = next((f for f in self.all_forums() if leet_key(f.name) in keys), None)
            if forum:
                return forum
            # a category named like the platform: TryHackMe -> Try H4ck M3
            category = next((c for c in self.all_categories() if leet_key(c.name) in keys), None)
        if category is None:
            log.info("Platform %r (%s): no forum or category with that name - using the %s forum. "
                     "Visible categories: %s | forums: %s",
                     ch.platform, "/".join(sorted(keys)), ch.kind,
                     ", ".join(repr(c.name) for c in self.all_categories()) or "none",
                     ", ".join(repr(f.name) for f in self.all_forums()) or "none")
            return None

        forums = self.category_forums(category)
        type_forum = await self.forum(type_ref)
        if type_forum in forums:  # e.g. HTB: the per-type forum is already in its category
            return type_forum
        by_kind = [f for f in forums if kind_matches(ch.kind, f.name)]
        if by_kind:
            return by_kind[0]
        if forums:
            if len(forums) > 1:
                log.info("Category %r has several forums and none for %s posts - using #%s",
                         category.name, ch.kind, forums[0].name)
            return forums[0]
        return await self.create_platform_forum(category, slug(category.name), ch)

    async def create_platform_forum(self, category: discord.CategoryChannel, name: str,
                                    ch: Challenge) -> discord.ForumChannel | None:
        """Create a forum in a platform category that has none (needs Manage Channels)."""
        made = self.created_forums.get(category.id)
        if made and leet_key(made.name) == leet_key(name):
            return made
        if not CREATE_PLATFORM_FORUMS:
            log.info("Category %r has no forum and CREATE_PLATFORM_FORUMS is off", category.name)
            return None
        try:
            forum = await category.guild.create_forum(
                name=name, category=category, reason=f"Writeups for {ch.platform}")
        except discord.HTTPException as exc:
            log.warning("Could not create forum %r in %r: %s (needs Manage Channels)", name, category.name, exc)
            return None
        self.created_forums[category.id] = forum
        log.info("Created forum #%s in category %r for %s", forum.name, category.name, ch.platform)
        return forum

    async def tag_for(self, forum: discord.ForumChannel, name: str,
                      create: bool = True) -> discord.ForumTag | None:
        """Existing forum tag matching name ('AI - ML' == 'AI/ML', 'Linux' == 'linux'),
        created if missing and create=True."""
        name = name.strip()[:20]  # Discord limit
        if not name:
            return None
        want = re.sub(r"[^a-z0-9]", "", name.lower())
        for tag in forum.available_tags:
            if re.sub(r"[^a-z0-9]", "", tag.name.lower()) == want:
                return tag
        if not create or not CREATE_MISSING_TAGS or len(forum.available_tags) >= MAX_TAGS_PER_FORUM:
            return None
        try:
            raw = CATEGORY_EMOJI.get(name.lower())
            emoji = discord.PartialEmoji.from_str(raw) if raw else None
            tag = await forum.create_tag(name=name, emoji=emoji)
            log.info("Created forum tag %r in #%s", name, forum.name)
            return tag
        except discord.HTTPException as exc:
            log.warning("Could not create tag %r: %s (needs Manage Channels)", name, exc)
            return None

    async def tags_for(self, forum: discord.ForumChannel, ch: Challenge) -> list[discord.ForumTag]:
        """Tags for a post, most important first (max 5).

        Category (OS for machines) is always applied, created if missing.
        Platform / difficulty / status are applied when the forum already has
        such a tag, and only created when TAG_PLATFORM / TAG_DIFFICULTY / TAG_STATUS say so.
        """
        # placeholder categories are only applied if the forum already has such a tag
        vague = ch.category.lower() in ("uncategorized", "other", "unknown")
        wanted: list[tuple[str, bool]] = [(ch.category, not vague)]
        if ch.difficulty != "Unknown":
            wanted.append((ch.difficulty, TAG_DIFFICULTY))
        if ch.status:
            wanted.append((ch.status, TAG_STATUS))
        wanted.append((ch.platform, TAG_PLATFORM))
        wanted += [(t, True) for t in ch.tags]

        tags: list[discord.ForumTag] = []
        for name, create in wanted:
            tag = await self.tag_for(forum, name, create=create)
            if tag and tag not in tags:
                tags.append(tag)
        # unknown OS / category -> the forum's "other" tag, if it has one
        if not any(re.sub(r"[^a-z0-9]", "", t.name.lower()) == re.sub(r"[^a-z0-9]", "", ch.category.lower())
                   for t in tags):
            other = await self.tag_for(forum, "other", create=False)
            if other and other not in tags:
                tags.insert(0, other)
        return tags[:MAX_TAGS_PER_POST]

    async def target_forums(self) -> list[discord.ForumChannel]:
        if PLATFORM_ROUTING:  # posts can land in any platform forum (only the bot's own are touched)
            return [f for f in self.all_forums()
                    if f.permissions_for(f.guild.me).read_message_history]
        refs = {DEFAULT_FORUM} | {f for p in self.providers for f in getattr(p, "forums", {}).values() if f}
        refs |= {getattr(p, "forum", None) for p in self.providers} - {None}
        forums = []
        for ref in refs:
            f = await self.forum(ref)
            if f and f not in forums:
                forums.append(f)
        return forums

    async def bot_posts(self) -> list[discord.Thread]:
        """Every forum post (open or archived) created by this bot in the target forums."""
        me = self.user.id if self.user else 0
        found: dict[int, discord.Thread] = {}
        forums = await self.target_forums()
        for forum in forums:
            for t in forum.threads:
                if t.owner_id == me:
                    found[t.id] = t
            try:
                async for t in forum.archived_threads(limit=None):
                    if t.owner_id == me:
                        found[t.id] = t
            except discord.HTTPException as exc:
                log.warning("Could not list archived posts in #%s: %s", forum.name, exc)
        if forums:  # active threads the cache may not have
            try:
                for t in await forums[0].guild.active_threads():
                    if t.owner_id == me and t.parent_id in {f.id for f in forums}:
                        found[t.id] = t
            except discord.HTTPException:
                pass
        return list(found.values())

    # ---------------------------------------------------------- .md collection
    async def collect_containers(self, guild: discord.Guild, only=None) -> list:
        """The writeups channel(s) (COLLECT_CHANNELS) plus any threads in them.

        Only these are scanned, not the forums or the source channels, so a file
        is never collected twice.
        """
        def readable(c) -> bool:
            p = c.permissions_for(guild.me)
            return p.view_channel and p.read_message_history

        parents = [only] if only is not None else [
            c for c in guild.text_channels if any(channel_is(c, r) for r in COLLECT_CHANNELS)]
        found: dict[int, object] = {}
        for p in parents:
            found[p.id] = p
            for t in p.threads:
                found[t.id] = t
            try:
                async for t in p.archived_threads(limit=None):
                    found[t.id] = t
            except discord.HTTPException as exc:
                log.debug("No archived threads from #%s: %s", p.name, exc)
        return [c for c in found.values() if readable(c)]

    async def collect_md(self, containers: list, limit: int, on_progress=None) -> tuple[list[MdFile], int]:
        """Download every .md attachment. Returns (files, number that failed to download)."""
        files: list[MdFile] = []
        failed = 0
        for i, c in enumerate(containers, 1):
            try:
                async for m in c.history(limit=limit):
                    for a in m.attachments:
                        if not is_markdown(a.filename, a.content_type):
                            continue
                        try:
                            data = await a.read()
                        except discord.HTTPException:
                            failed += 1
                            continue
                        files.append(MdFile(a.filename, data, c.name, m.author.display_name,
                                            m.created_at, m.jump_url))
            except discord.HTTPException as exc:
                log.warning("Could not read #%s: %s", c.name, exc)
            if on_progress and i % 5 == 0:
                await on_progress(f"Scanning… {i}/{len(containers)} channels/threads, {len(files)} .md files so far")
        return files, failed

    async def existing_thread(self, key: str) -> discord.Thread | None:
        thread_id = self.store.get(key)
        if not thread_id:
            return None
        thread = self.get_channel(thread_id)
        if thread is None:
            try:
                thread = await self.fetch_channel(thread_id)
            except (discord.NotFound, discord.Forbidden):
                return None  # deleted -> allow re-posting
        return thread if isinstance(thread, discord.Thread) else None

    # ------------------------------------------------------------- routing
    async def route(
        self, provider: Provider, ch: Challenge, source: discord.Message | None = None
    ) -> tuple[discord.Thread, bool]:
        """Create (or find) the forum post for a challenge. Returns (thread, created)."""
        async with self.route_lock:
            existing = await self.existing_thread(ch.key)
            if existing:
                return existing, False

            forum = await self.forum_for(ch)

            try:
                ch = await provider.details(ch)
            except Exception:
                log.exception("Provider %s failed to fetch details for %r", provider.name, ch.name)

            if ch.url and not well_formed_url(ch.url):
                log.warning("Ignoring malformed URL %r for %r", ch.url, ch.name)
                ch.url = None

            tags = await self.tags_for(forum, ch)

            title = f"{ch.name} [{ch.difficulty}]" if ch.difficulty != "Unknown" else ch.name
            content = f"**{ch.name}** — {ch.platform} · {ch.category} · {ch.difficulty}"
            if ch.url:
                content += f"\n{ch.url}"
            created = await forum.create_thread(
                name=title[:100],
                content=content[:2000],
                embed=build_embed(ch, source),
                applied_tags=tags,
                reason=f"Routed {ch.key}",
            )
            self.store.set(ch.key, created.thread.id)
            log.info("Routed %s %r (%s) -> #%s thread %s", ch.platform, ch.name, ch.category,
                     forum.name, created.thread.id)
            return created.thread, True

    # ------------------------------------------------------ copying writeups
    async def copy_into(self, thread: discord.Thread, msg: discord.Message) -> bool:
        """Copy a source message (text, attachments, embeds) into the forum post."""
        if not COPY_ORIGINAL or self.store.was_copied(msg.id):
            return False
        limit = getattr(thread.guild, "filesize_limit", 10 * 1024 * 1024)
        files, too_big = [], []
        for a in msg.attachments:
            if a.size > limit:
                too_big.append(a)
                continue
            try:
                files.append(await a.to_file())
            except discord.HTTPException:
                too_big.append(a)
        text = msg.content or ""
        if too_big:
            text += "\n" + "\n".join(f"📎 `{a.filename}` (too large to re-upload): {a.url}" for a in too_big)
        embeds = [e for e in msg.embeds if e.type == "rich"][:10]
        quiet = discord.AllowedMentions.none()

        for chunk in split_text(text, 2000):
            await thread.send(chunk, allowed_mentions=quiet)
        if embeds:
            await thread.send(embeds=embeds, allowed_mentions=quiet)
        for f in files:  # one per message so a big file can't sink the others
            try:
                await thread.send(file=f, allowed_mentions=quiet)
            except discord.HTTPException as exc:
                log.warning("Could not re-upload %s: %s", f.filename, exc)
                await thread.send(f"📎 `{f.filename}` could not be re-uploaded - see the original message.",
                                  allowed_mentions=quiet)
        self.store.mark_copied(msg.id, thread.id)
        if DELETE_ORIGINAL:
            try:
                await msg.delete()
            except discord.HTTPException as exc:
                log.warning("Could not delete original %s: %s (needs Manage Messages)", msg.id, exc)
        return True

    def _poster(self, msg: discord.Message) -> tuple:
        # one webhook can post under several names, so include the display name
        return (msg.channel.id, msg.webhook_id or msg.author.id, msg.author.name)

    async def _chunk_target(self, msg: discord.Message) -> discord.Thread | None:
        """Thread of the writeup this message continues (same poster, shortly after)."""
        last = self.last_thread.get(self._poster(msg))
        if not FOLLOW_CHUNKS or not last:
            return None
        thread_id, when = last
        if (msg.created_at - when).total_seconds() > CHUNK_WINDOW_MIN * 60:
            return None
        thread = self.get_channel(thread_id)
        if thread is None:
            try:
                thread = await self.fetch_channel(thread_id)
            except discord.HTTPException:
                return None
        return thread if isinstance(thread, discord.Thread) else None

    # -------------------------------------------------------------- messages
    async def process(self, message: discord.Message, live: bool = True) -> "Outcome":
        """Route one source message.

        live=False (backfill) skips reactions and replies under old messages.
        """
        text = message_text(message)
        title = (title_of(text).splitlines() or [""])[0][:120]
        out = Outcome("unmatched", title=title, message=message)
        found = await self.identify(text)
        if found is None:
            thread = await self._chunk_target(message)
            if thread is not None:  # continuation of a split writeup
                out.thread = thread
                try:
                    await self.copy_into(thread, message)
                except discord.HTTPException as exc:
                    log.exception("Copying chunk %s failed", message.id)
                    out.kind, out.error = "failed", str(exc)
                    return out
                self.last_thread[self._poster(message)] = (thread.id, message.created_at)
                out.kind = "chunk"
                return out
            log.debug("No match for message %s: %r", message.id, text[:80])
            if live and REACT_UNMATCHED:
                await safe_react(message, "❓")
            return out

        provider, ch = found
        out.challenge = ch
        try:
            thread, created = await self.route(provider, ch, message)
            out.thread = thread
            await self.copy_into(thread, message)
        except Exception as exc:
            log.exception("Routing failed for %r", ch.name)
            out.kind, out.error = "failed", str(exc)[:200]
            if live:
                await safe_react(message, "⚠️")
            return out
        self.last_thread[self._poster(message)] = (thread.id, message.created_at)
        if live and not DELETE_ORIGINAL:
            await safe_react(message, "✅" if created else "🔁")
            if REPLY_IN_SOURCE:
                try:
                    await message.reply(summary(ch, thread, created), mention_author=False)
                except discord.HTTPException:
                    pass
        out.kind = "routed" if created else "existing"
        return out

    async def handle(self, message: discord.Message) -> None:
        await self.process(message, live=True)

    async def on_message(self, message: discord.Message) -> None:
        if not any(channel_is(message.channel, r) for r in SOURCES):
            return
        if GUILD_ID and message.guild and message.guild.id != GUILD_ID:
            return
        if self.user and message.author.id == self.user.id:
            return
        if message.author.bot and not ALLOW_BOT_POSTS:
            return
        await self.handle(message)


# -------------------------------------------------------------- formatting
def split_text(text: str, size: int = 2000) -> list[str]:
    """Split into Discord-sized messages, preferring line breaks; keeps ``` blocks valid."""
    text = text.strip()
    if not text:
        return []
    out, cur = [], ""
    for line in text.split("\n"):
        while len(line) > size - 10:            # a single huge line
            out.append(line[: size - 10])
            line = line[size - 10:]
        if len(cur) + len(line) + 1 > size - 8:
            if cur.count("```") % 2:            # close an open code block, reopen in next part
                out.append(cur + "\n```")
                cur = "```\n" + line
            else:
                out.append(cur)
                cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        out.append(cur)
    return out


def message_text(message: discord.Message) -> str:
    """Message content plus any embed text (webhook feeds often use embeds).

    Order matters: the first line is treated as the post's title, so it is the
    content's first line (or the embed title when there is no content),
    followed by embed titles/URLs, then the rest.
    """
    content = (message.content or "").strip().splitlines()
    heads = [x for e in message.embeds for x in (e.title, e.url) if x]
    body = [x for e in message.embeds for x in [e.description or ""] + [f"{f.name}: {f.value}" for f in e.fields]]
    parts = content[:1] + heads + content[1:] + body
    return "\n".join(p for p in parts if p)


def summary(ch: Challenge, thread: discord.Thread, created: bool) -> str:
    verb = "Routed to" if created else "Already routed:"
    return f"{verb} {thread.mention} · `{ch.platform}` · `{ch.category}` · `{ch.difficulty}`"


def build_embed(ch: Challenge, source: discord.Message | None) -> discord.Embed:
    color = DIFFICULTY_COLOR.get(ch.difficulty.lower(), 0x5865F2)
    desc = (ch.description or "").strip()
    if len(desc) > 1500:
        desc = desc[:1500] + "…"
    embed = discord.Embed(title=ch.name[:256], url=ch.url, description=desc or None, color=color)
    emoji = CATEGORY_EMOJI.get(ch.category.lower(), "🚩")
    embed.add_field(name="Platform", value=ch.platform[:1024])
    if ch.kind != "challenge":
        embed.add_field(name="Type", value=ch.kind.title())
    embed.add_field(name="Category", value=f"{emoji} {ch.category}"[:1024])
    embed.add_field(name="Difficulty", value=ch.difficulty[:1024])
    if ch.status:
        embed.add_field(name="Status", value=ch.status[:1024])
    if ch.author:
        embed.add_field(name="Author", value=ch.author[:1024])
    for k, v in list(ch.fields.items())[:15]:
        embed.add_field(name=k[:256], value=v[:1024] or "-")
    if source is not None:
        embed.add_field(
            name="Posted by",
            value=f"{source.author.mention} · [original message]({source.jump_url})",
            inline=False,
        )
    embed.set_footer(text=ch.key)
    return embed


async def safe_react(message: discord.Message, emoji: str) -> None:
    try:
        await message.add_reaction(emoji)
    except discord.HTTPException:
        pass


# ------------------------------------------------------------ slash commands
def register_commands(bot: RouterBot) -> None:
    async def platform_autocomplete(_: discord.Interaction, current: str):
        return [app_commands.Choice(name=p.name, value=p.name)
                for p in bot.providers if current.lower() in p.name.lower()][:25]

    @bot.tree.command(name="route", description="Route a challenge to the forum")
    @app_commands.describe(
        challenge="Challenge name, link, or text like 'Baby Heap - Pwn - Easy'",
        platform="Only use this provider (e.g. HTB, Custom, Generic)",
    )
    @app_commands.autocomplete(platform=platform_autocomplete)
    async def route_cmd(interaction: discord.Interaction, challenge: str, platform: str | None = None):
        await interaction.response.defer(thinking=True)
        found = await bot.identify(challenge, only=platform, explicit=True)
        if found is None:
            await interaction.followup.send(f"Nothing matched `{challenge}`.")
            return
        try:
            thread, created = await bot.route(*found)
        except Exception as exc:
            log.exception("Manual route failed")
            await interaction.followup.send(f"Routing failed: {exc}")
            return
        await interaction.followup.send(summary(found[1], thread, created))

    @bot.tree.command(name="refresh", description="Reload challenge lists (HTB, routes.json, ...)")
    @app_commands.default_permissions(manage_guild=True)
    async def refresh_cmd(interaction: discord.Interaction):
        await interaction.response.defer(thinking=True, ephemeral=True)
        lines = []
        for p in bot.providers:
            try:
                lines.append(f"{p.name}: {await p.refresh(force=True)} challenges")
            except Exception as exc:
                lines.append(f"{p.name}: failed ({exc})")
        await interaction.followup.send("\n".join(lines) or "No providers.", ephemeral=True)

    @bot.tree.command(name="backfill", description="Route writeups from older messages in the source channel(s)")
    @app_commands.describe(limit="How many recent messages per channel to scan (max 1000)")
    @app_commands.default_permissions(manage_guild=True)
    async def backfill_cmd(interaction: discord.Interaction, limit: app_commands.Range[int, 1, 1000] = 100):
        await interaction.response.defer(thinking=True, ephemeral=True)
        outcomes = await run_backfill(bot, interaction, limit)
        await send_report(interaction, "Backfill", outcomes)

    @bot.tree.command(name="collect",
                      description="Download every .md file uploaded in the server and bundle them into a zip")
    @app_commands.describe(
        channel="Scan this channel instead of the writeups channel",
        limit="Messages to scan per channel or thread (max 50000)",
        public="Post the zip in the channel instead of only showing it to you",
    )
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.guild_only()
    async def collect_cmd(interaction: discord.Interaction,
                          channel: discord.TextChannel | None = None,
                          limit: app_commands.Range[int, 1, 50000] = 5000, public: bool = False):
        await interaction.response.defer(thinking=True, ephemeral=not public)

        async def say(text: str) -> None:
            await progress(interaction, text)

        containers = await bot.collect_containers(interaction.guild, channel)
        files, failed = await bot.collect_md(containers, limit, say)
        files, dupes = dedupe(files)
        if not files:
            await interaction.followup.send(
                f"No .md files found in {len(containers)} channels/threads (scanned up to {limit} messages each). "
                f"Looking for a channel named like: {', '.join(COLLECT_CHANNELS)}.")
            return

        zips = build_zips(files, getattr(interaction.guild, "filesize_limit", 10 * 1024 * 1024))
        saved = ""
        if str(COLLECT_DIR):
            try:
                COLLECT_DIR.mkdir(parents=True, exist_ok=True)
                for name, blob, _ in zips:
                    (COLLECT_DIR / name).write_bytes(blob)
                saved = f"\nAlso saved to `{COLLECT_DIR}` on the bot's machine."
            except OSError as exc:
                log.warning("Could not save zips to %s: %s", COLLECT_DIR, exc)
        note = (f"**{len(files)} .md files** from {len(containers)} channels/threads"
                + (f" ({dupes} identical copies skipped)" if dupes else "")
                + (f", {failed} failed to download" if failed else "")
                + f". Each zip has the originals in `files/` plus a single `compiled.md`."
                + (f" Split into {len(zips)} zips to fit the upload limit." if len(zips) > 1 else "") + saved)
        await progress(interaction, "Collected - uploading…")
        first = True
        for name, blob, n in zips:
            try:
                await interaction.followup.send(note if first else f"`{name}` ({n} files)",
                                                file=discord.File(io.BytesIO(blob), filename=name))
            except discord.HTTPException as exc:
                await interaction.followup.send(
                    f"Could not upload `{name}` ({len(blob) // 1024} KB): {exc}." + saved)
            first = False

    @bot.tree.command(name="rebuild",
                      description="Delete every forum post this bot created, then re-post them from the source channel")
    @app_commands.describe(
        limit="How many recent source messages to re-post from (max 1000)",
        confirm="False = only show what would be deleted. True = delete and re-post.",
    )
    @app_commands.default_permissions(manage_guild=True)
    async def rebuild_cmd(interaction: discord.Interaction,
                          limit: app_commands.Range[int, 1, 1000] = 300, confirm: bool = False):
        await interaction.response.defer(thinking=True, ephemeral=True)
        posts = await bot.bot_posts()
        by_forum: dict[str, int] = {}
        for t in posts:
            by_forum[t.parent.name if t.parent else "?"] = by_forum.get(t.parent.name if t.parent else "?", 0) + 1
        listing = ", ".join(f"#{k}: {v}" for k, v in sorted(by_forum.items())) or "none"
        if not confirm:
            await interaction.followup.send(
                f"**Dry run** - nothing deleted.\nThis bot created **{len(posts)}** forum posts ({listing}).\n"
                f"`/rebuild confirm:True limit:{limit}` deletes them (only posts made by this bot - "
                f"nobody else's) and re-posts the latest {limit} source messages with current tags and "
                f"full writeup copies. Deleted posts can't be restored.",
                ephemeral=True,
            )
            return
        deleted, errors = 0, []
        for i, t in enumerate(posts, 1):
            try:
                await t.delete(reason="/rebuild")
                deleted += 1
            except discord.Forbidden:
                errors.append("Missing **Manage Threads** permission - grant it to the bot on the forums and retry.")
                break
            except discord.HTTPException as exc:
                errors.append(f"#{t.name}: {exc}")
            if i % 10 == 0:
                await progress(interaction, f"Deleting old posts… {i}/{len(posts)}")
        if errors and deleted == 0:
            await interaction.followup.send("Rebuild stopped, nothing deleted:\n" + "\n".join(errors[:5]),
                                            ephemeral=True)
            return
        bot.store.clear()
        bot.last_thread.clear()
        note = f"Deleted {deleted}/{len(posts)} old posts." + (f" Problems: {'; '.join(errors[:3])}" if errors else "")
        outcomes = await run_backfill(bot, interaction, limit)
        await send_report(interaction, "Rebuild", outcomes, note=note)


# ------------------------------------------------------------- backfill/report
async def progress(interaction: discord.Interaction, text: str) -> None:
    try:
        await interaction.edit_original_response(content=text)
    except discord.HTTPException:
        pass


async def run_backfill(bot: RouterBot, interaction: discord.Interaction, limit: int) -> list[Outcome]:
    outcomes: list[Outcome] = []
    for source in bot.source_channels():
        if not isinstance(source, discord.TextChannel):
            continue
        # newest `limit` messages, processed oldest -> newest
        # (history(oldest_first=True) would start at the channel's very first message)
        recent = [m async for m in source.history(limit=limit)]
        for i, msg in enumerate(reversed(recent), 1):
            if bot.user and msg.author.id == bot.user.id:
                continue
            if msg.author.bot and not ALLOW_BOT_POSTS:
                continue
            outcomes.append(await bot.process(msg, live=False))
            if i % 15 == 0:
                await progress(interaction, f"Working through #{source.name}… {i}/{len(recent)}")
    return outcomes


def _post_link(t: discord.Thread | None) -> str:
    return f"https://discord.com/channels/{t.guild.id}/{t.id}" if t else ""


def build_report(action: str, outcomes: list[Outcome], note: str = "") -> tuple[str, str]:
    """Returns (short Discord message, full markdown report)."""
    groups: dict[str, list[Outcome]] = {k: [] for k in ("routed", "existing", "chunk", "unmatched", "failed")}
    for o in outcomes:
        groups.setdefault(o.kind, []).append(o)

    def item(o: Outcome) -> str:
        ch, t = o.challenge, o.thread
        tags = ", ".join(tg.name for tg in getattr(t, "applied_tags", []) or []) if t else ""
        if ch:
            return (f"**{ch.name}** — {ch.kind} · {ch.category} · {ch.difficulty} → "
                    f"#{t.parent.name if t and t.parent else '?'}" + (f" [{tags}]" if tags else ""))
        return f"\"{o.title}\"" + (f" → {t.name}" if t else "")

    when = time.strftime("%Y-%m-%d %H:%M")
    md = [f"# {action} report - {when}", ""]
    if note:
        md += [note, ""]
    md += [f"Scanned {len(outcomes)} messages.", ""]
    sections = [("routed", "New forum posts"), ("existing", "Added to an existing post (repeat writeups)"),
                ("chunk", "Follow-up parts appended to a writeup"), ("unmatched", "Not routed (no HTB title)"),
                ("failed", "Failed")]
    for key, heading in sections:
        rows = groups.get(key, [])
        if not rows:
            continue
        md += [f"## {heading} ({len(rows)})", ""]
        for o in rows:
            line = f"- {item(o)}"
            if o.thread and key in ("routed", "existing"):
                line += f"  {_post_link(o.thread)}"
            if o.message is not None and key in ("unmatched", "failed"):
                line += f"  {o.message.jump_url}"
            if o.error:
                line += f"  — error: {o.error}"
            md.append(line)
        md.append("")

    # per-forum counts for the chat summary
    per_forum: dict[str, int] = {}
    for o in groups["routed"]:
        name = o.thread.parent.name if o.thread and o.thread.parent else "?"
        per_forum[name] = per_forum.get(name, 0) + 1
    short = [f"**{action} done** — {len(groups['routed'])} new posts, {len(groups['existing'])} added to "
             f"existing posts, {len(groups['chunk'])} follow-up parts, {len(groups['unmatched'])} not routed, "
             f"{len(groups['failed'])} failed."]
    if note:
        short.insert(0, note)
    if per_forum:
        short.append("New posts: " + " · ".join(f"#{k} {v}" for k, v in sorted(per_forum.items())))
    for key, label in (("routed", "New"), ("failed", "Failed")):
        rows = groups.get(key, [])
        if rows:
            short.append(f"\n__{label}__")
            short += [f"• {item(o)}" for o in rows[:12]]
            if len(rows) > 12:
                short.append(f"…and {len(rows) - 12} more")
    short.append("\nFull list (including what was not routed and why) in the attached report.")
    text = "\n".join(short)
    if len(text) > 1990:
        text = text[:1950] + "\n…(see attached report)"
    return text, "\n".join(md)


async def send_report(interaction: discord.Interaction, action: str, outcomes: list[Outcome],
                      note: str = "") -> None:
    text, md = build_report(action, outcomes, note)
    name = f"{action.lower()}-report-{time.strftime('%Y%m%d-%H%M')}.md"

    def report_file() -> discord.File:
        return discord.File(io.BytesIO(md.encode("utf-8")), filename=name)

    try:
        await progress(interaction, f"{action} finished.")
        await interaction.followup.send(text, file=report_file(), ephemeral=True)
    except discord.HTTPException:
        # the interaction token expires after 15 minutes - fall back to the channel
        log.warning("Could not send %s report as a reply; posting it in the channel instead", action)
        if interaction.channel is not None:
            await interaction.channel.send(text, file=report_file(),
                                           allowed_mentions=discord.AllowedMentions.none())


if __name__ == "__main__":
    RouterBot().run(DISCORD_TOKEN, log_handler=None)
