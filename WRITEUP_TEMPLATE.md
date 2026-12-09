# Writeup post template

The bot reads the `TITLE:` block to decide where a writeup goes. The format is
the same for every platform: HTB, TryHackMe, a CTF event, your own labs.

```
TITLE:
<Platform> | <Name> | <Status>

TYPE: <Machine | Challenge | Sherlock | Pro Lab | Fortress | Room | ...>
CATEGORY: <Linux | Windows | Web | Pwn | Crypto | Reversing | Forensics | ...>
DIFFICULTY: <Very Easy | Easy | Medium | Hard | Insane>
URL: <link to the target>

WRITE UP:
<2-3 sentence summary of the attack path>

<compact attack chain using arrows>

Attached - <name>.discord.md

FLAGS:
User: Captured - <flag location> (evidence: <evidence path>)
Root: Captured - <flag location> (evidence: <evidence path>)
```

## Fields

| Field | Required | Notes |
|---|---|---|
| `TITLE:` block | yes | `<Platform> \| <Name> \| <Status>`, on the line after `TITLE:`. Status is free text (Complete, In Progress, ...). |
| `TYPE:` | no | Which forum it goes to. Without it: HTB asks the HTB API; other platforms guess from `FLAGS` (User + Root = machine), otherwise challenge. |
| `CATEGORY:` | no | Becomes the forum tag (OS for machines, Web/Pwn/... for challenges). HTB fills this in from the API. |
| `DIFFICULTY:` | no | Shown on the post, tagged when the forum has a matching tag. HTB fills this in from the API. |
| `URL:` | no | Link on the post. HTB builds it automatically. |
| `WRITE UP:` / `FLAGS:` / attachment | no | Copied into the forum post as-is, together with the attached file. |

Platform names: `HTB` / `Hack The Box` are looked up on the HTB API. Anything else
(`THM`, `TryHackMe`, `picoCTF`, `MyCTF 2026`, ...) is routed from the fields above,
and the platform becomes a tag on the post.

Examples:

```
TITLE:
HTB | Touch | Complete
```
Routed by the HTB API to the machines forum (Windows, Medium).

```
TITLE:
THM | Blue | Complete

TYPE: Machine
CATEGORY: Windows
DIFFICULTY: Easy
```
Goes to the machines forum, tagged windows / easy / THM.

```
TITLE:
MyCTF 2026 | Baby Heap | Complete

CATEGORY: Pwn
```
Goes to the challenges forum, tagged Pwn / MyCTF 2026.

## Routing by platform

The platform goes first: a writeup lands in its platform's Discord category
(`Raijin | ...` → `r41j1n`, `THM | ...` → the `Try H4ck M3` category), in the forum
for its TYPE there, or in the category's only forum. A category with no forum gets
one created. See "Routing by platform" in the README.

## Routing by type

Platforms with no category or forum of their own go by TYPE:

| TYPE | Forum (`.env`) |
|---|---|
| Machine, Box, Room | `MACHINE_FORUM` (default: same as `HTB_MACHINE_FORUM`) |
| Challenge | `CHALLENGE_FORUM` (default: same as `HTB_CHALLENGE_FORUM`) |
| Sherlock | `SHERLOCK_FORUM` |
| Pro Lab | `PROLAB_FORUM` |
| Fortress | `FORTRESS_FORUM` |
| anything else | `FORUM` |

## Note on flags
When `NOTIFY_SENSITIVE=1`, flag values are added to the `FLAGS` lines, and the bot
copies them into the forum post. HTB doesn't allow sharing flags or writeups of
**active** content, so keep those forums private, or don't enable
`NOTIFY_SENSITIVE` for active targets.
