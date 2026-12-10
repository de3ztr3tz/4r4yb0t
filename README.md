# Challenge Router

Watches Discord channel(s) for challenge posts, works out what each post is
about, and creates a forum post for it in the right forum, tagged by category.

Default layout (all configurable in `.env`, channels by name or ID):

| Posted in `htb-g3n3r4l` | Goes to | Tagged by |
|---|---|---|
| HTB challenge | `ch4ll3ng3z` | Category (Web, Pwn, Crypto, ...) |
| HTB machine | `m4ch1n3z` | OS (Linux, Windows, ...) |
| HTB Sherlock | `sh3rl0ckz` | Category (DFIR, SOC, Malware Analysis, ...) |
| HTB Pro Lab | `pr0-l4bz` | Pro Lab |
| HTB Fortress | `f0rtr3ss3z` | Fortress |
| Other platforms (Raijin, THM, ...) | their own Discord category / forum (see [Routing by platform](#routing-by-platform)) | Category + platform |
| Other CTFs / your own challenges | `ch4ll3ng3z` (or per-entry forum) | Category + platform |

Set `TAG_DIFFICULTY=true` to also tag by difficulty, and `TAG_PLATFORM=false` to drop the platform tag.

## What counts as a challenge post
Every message in the source channel is checked against the HTB data pulled with your API token.
The HTB data decides what it is (challenge, machine, Sherlock, Pro Lab, Fortress) and therefore which forum it goes to.
Links, exact names, names inside a sentence, and typos all match. When a name exists in more than one type,
words like "machine" or "sherlock" in the message decide; otherwise challenges win, then machines, and so on.

Some HTB names are ordinary words (Help, Active, Legacy). If normal chat gets routed by mistake, set
`HTB_LOOSE_MATCH=false`. Then only messages with an HTB link, a `code`/**bold** name, or words like
*htb / machine / box / sherlock / challenge* are checked.

Reactions on the source message: ✅ routed · 🔁 already has a post · ⚠️ error (❓ no match, if `REACT_UNMATCHED=true`).
Each item gets only one forum post, tracked in `routed.json`. If you delete a post, the item can be routed again.

## Providers
`PROVIDERS=custom,htb,template,generic`: they run in this order, and the first match wins.

| Provider | Matches | Configured by |
|---|---|---|
| `custom` | Challenges you list yourself, plus regex rules for any format/platform | `routes.json` (reloaded automatically when edited) |
| `htb` | HTB challenges, machines, Sherlocks, Pro Labs, Fortresses | `HTB_*` |
| `template` | Writeups in the [writeup template](WRITEUP_TEMPLATE.md) from **any** platform (`THM \| Blue \| Complete`, ...) | `MACHINE_FORUM`, `CHALLENGE_FORUM`, ... (default: the HTB forum of the same type) |
| `generic` | Other CTF posts like `Baby Heap - Pwn - Easy`, `[Web] Name`, or `Category: web` lines | `GENERIC_*` |

### Writeup template
[WRITEUP_TEMPLATE.md](WRITEUP_TEMPLATE.md) describes the post format the bot understands for every platform:
a `TITLE:` block with `<Platform> | <Name> | <Status>`, plus optional `TYPE:`, `CATEGORY:`, `DIFFICULTY:` and `URL:` lines.

### Routing by platform
Each Discord category is a platform, and a writeup goes to its platform's forums.
The platform is the first part of the title (`Raijin | Name | Complete`):

1. A `platforms` entry in `routes.json`, if one matches the name or an alias.
2. A forum named like the platform: `Raijin` → `r41j1n`.
3. A category named like the platform: `TryHackMe` / `THM` → `Try H4ck M3`. Inside it, the post goes to:
   - the forum for the post's type (machines, challenges, …), or
   - the category's only forum, or
   - a new forum the bot creates there, when the category has none (`CREATE_PLATFORM_FORUMS`, needs Manage Channels).
4. If nothing matches, the per-type forums (`MACHINE_FORUM`, `CHALLENGE_FORUM`, …).

Names are compared ignoring case, emoji, separators and leetspeak (`4→a 3→e 1→i 0→o 5→s 7→t`),
so `Try H4ck M3` is `TryHackMe`. `THM` and `HTB` are built-in aliases. A `forum` set on a
`challenges` entry or rule in `routes.json` always wins. Set `PLATFORM_ROUTING=false` to turn this off.

```json
"platforms": [
  { "name": "TryHackMe", "aliases": ["THM"], "category": "Try H4ck M3" },
  { "name": "KryptSec", "aliases": ["Advent of AI Sec"], "category": "Krypts3c", "forum": "4dv3nt-0f-41-s3c" }
]
```
`category` and `forum` take a name or an ID. A `forum` that doesn't exist yet is created in `category`.

### routes.json
Copy `routes.example.json` to `routes.json`. Besides `platforms` (above), it supports two kinds of entries:
- **`challenges`**: a fixed list. Each entry is matched by name, aliases or URL. It can set
  `platform`, `category`, `difficulty`, `url`, `description`, `author`, extra `fields`,
  extra `tags`, and `forum` (name or ID) to post into a specific forum.
- **`rules`**: regex patterns. The named groups `name`, `category`, `difficulty`, `id`, `url`,
  `description` fill in the challenge. Anything missing falls back to the rule's own values, then keyword detection.

### Adding a new platform
1. Create `providers/<name>.py` with a `Provider` subclass that implements `async match(text) -> Challenge | None`.
   Optionally also implement `refresh()` and `details()`.
2. Add a builder for it to `BUILDERS` in `providers/__init__.py`.
3. Add its key to `PROVIDERS` in `.env`.

Use `providers/htb.py` as the template for API-backed platforms.

## Setup
1. **Python 3.10+** from python.org (tick "Add python.exe to PATH").
2. **Discord bot**: create an app at https://discord.com/developers/applications → Bot →
   enable **Message Content Intent**. Invite it with the scopes `bot applications.commands` and these permissions:
   View Channels, Send Messages, Read Message History, Add Reactions, Embed Links,
   Create Public Threads, Send Messages in Threads, **Manage Channels** (only needed to create forum tags).
   Make sure it can see `htb-g3n3r4l` and all five forums. Check any private-category permission overrides.
3. **HTB App Token**: app.hackthebox.com → Profile Settings → App Tokens.
4. Copy `.env.example` to `.env`, then fill in `DISCORD_TOKEN` and `HTB_API_TOKEN` (`GUILD_ID` is optional). The channel names are already filled in.
5. Run:
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   python bot.py
   ```
   On startup, the log lists each forum it found, or which ones it couldn't find.

## Slash commands
- `/route <text> [platform]`: route something by name, link or text
- `/backfill [limit]`: route items from older messages in the source channel(s)
- `/refresh`: reload HTB data and `routes.json`
- `/collect [channel] [limit] [public]`: download every `.md` file uploaded in the writeups channel
  (`📝┃wr1t3upz`, set by `COLLECT_CHANNELS`, an ID or name; threads in it are included; the forums are not
  scanned, so nothing is collected twice) and bundle them into a zip. Each zip holds the originals in
  `files/<channel>/` and one `compiled.md` joining them all with a header per file. Any identical files are
  kept once; big collections are split into several zips to fit the
  upload limit. Zips are also saved to `COLLECT_DIR` (default `collected/`, set it empty to disable).
  Needs View Channel + Read Message History; the reply is private unless `public:True`.
