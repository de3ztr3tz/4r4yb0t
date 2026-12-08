"""Provider registry.

PROVIDERS in .env lists which providers run and in what order; the first one
that recognises a message wins. Default: custom,htb,template,generic

To add a platform: write providers/<name>.py with a Provider subclass and add
a builder for it to BUILDERS below.
"""

from __future__ import annotations

import logging
import os
from typing import Callable

from .base import Challenge, Provider
from .custom import CustomProvider
from .generic import GenericProvider
from .htb import KINDS as HTB_KINDS, HTBProvider
from .template import TemplateProvider

log = logging.getLogger("providers")
DEFAULT_ORDER = "custom,htb,template,generic"


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _build_htb(cutoff: float) -> Provider | None:
    token = _env("HTB_API_TOKEN")
    if not token:
        log.warning("HTB_API_TOKEN not set - HTB provider disabled")
        return None
    kinds = [k.strip().lower() for k in _env("HTB_TYPES", ",".join(HTB_KINDS)).split(",") if k.strip()]
    # Per-type forum: HTB_MACHINE_FORUM=m4ch1n3z (name or ID). Falls back to
    # HTB_FORUM, then to the bot's default FORUM.
    fallback = _env("HTB_FORUM") or _env("HTB_FORUM_CHANNEL_ID") or None
    forums = {k: _env(f"HTB_{k.upper()}_FORUM") or fallback for k in HTB_KINDS}
    return HTBProvider(
        token, cutoff=cutoff, kinds=kinds, forums=forums,
        loose=_env("HTB_LOOSE_MATCH", "true").lower() == "true",
        scope=_env("HTB_MATCH_SCOPE", "title").lower(),
    )


def _build_template(cutoff: float) -> Provider:
    # MACHINE_FORUM, CHALLENGE_FORUM, ... fall back to the HTB_*_FORUM of the same type,
    # so other platforms land in the same forums as HTB unless told otherwise.
    forums = {k: _env(f"{k.upper()}_FORUM") or _env(f"HTB_{k.upper()}_FORUM") or None for k in HTB_KINDS}
    return TemplateProvider(forums=forums)


def _build_custom(cutoff: float) -> Provider:
    return CustomProvider(_env("ROUTES_FILE", "routes.json"), cutoff=cutoff)


def _build_generic(cutoff: float) -> Provider:
    return GenericProvider(
        platform=_env("GENERIC_PLATFORM", "CTF"),
        require_category=_env("GENERIC_REQUIRE_CATEGORY", "true").lower() == "true",
    )


BUILDERS: dict[str, Callable[[float], Provider | None]] = {
    "custom": _build_custom,
    "htb": _build_htb,
    "template": _build_template,
    "generic": _build_generic,
}


def load_providers(cutoff: float) -> list[Provider]:
    order = [p.strip().lower() for p in _env("PROVIDERS", DEFAULT_ORDER).split(",")]
    providers = []
    for key in order:
        if not key:
            continue
        builder = BUILDERS.get(key)
        if builder is None:
            log.error("Unknown provider %r in PROVIDERS (known: %s)", key, ", ".join(BUILDERS))
            continue
        p = builder(cutoff)
        if p:
            providers.append(p)
    log.info("Providers: %s", ", ".join(p.name for p in providers) or "none!")
    return providers


__all__ = ["Challenge", "Provider", "load_providers", "BUILDERS"]
