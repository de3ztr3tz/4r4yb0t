"""Bundle downloaded .md attachments into zip files (no Discord dependency).

Each zip holds the original files (one folder per channel) plus a single
`compiled.md` that joins them with a header per file. Big collections are split
into several zips so each stays under Discord's upload limit.
"""

from __future__ import annotations

import hashlib
import io
import posixpath
import re
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime

MD_SUFFIXES = (".md", ".markdown")


@dataclass
class MdFile:
    name: str            # original attachment filename
    data: bytes
    channel: str         # channel / thread name
    author: str
    created: datetime
    url: str             # jump url of the message

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.data).hexdigest()


def is_markdown(filename: str, content_type: str | None = None) -> bool:
    return filename.lower().endswith(MD_SUFFIXES) or (content_type or "").startswith("text/markdown")


def safe(name: str, fallback: str = "file") -> str:
    """Filesystem/zip-safe name."""
    cleaned = re.sub(r"[^\w.\- ]+", "_", name, flags=re.UNICODE).strip(" ._")
    return cleaned[:80] or fallback


def dedupe(files: list[MdFile]) -> tuple[list[MdFile], int]:
    """Oldest first, identical content kept once (the bot re-uploads copies into forum posts)."""
    seen, out = set(), []
    for f in sorted(files, key=lambda f: f.created):
        if f.digest in seen:
            continue
        seen.add(f.digest)
        out.append(f)
    return out, len(files) - len(out)


def _text(data: bytes) -> str:
    return data.decode("utf-8-sig", errors="replace").strip()


def compile_markdown(files: list[MdFile], title: str = "Collected markdown files") -> str:
    parts = [f"# {title}", "", f"{len(files)} files · compiled {time.strftime('%Y-%m-%d %H:%M')}", "",
             "## Contents", ""]
    parts += [f"{i}. {f.name} — #{f.channel} · {f.author}" for i, f in enumerate(files, 1)]
    for f in files:
        parts += ["", "---", "", f"<!-- file: {f.name} -->",
                  f"> **{f.name}** · #{f.channel} · {f.author} · {f.created:%Y-%m-%d} · {f.url}", "",
                  _text(f.data)]
    return "\n".join(parts) + "\n"


def _zip(files: list[MdFile], title: str) -> bytes:
    buf = io.BytesIO()
    used: set[str] = set()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("compiled.md", compile_markdown(files, title))
        for f in files:
            base = f"files/{safe(f.channel, 'channel')}/{f.created:%Y-%m-%d}_{safe(f.author, 'user')}_{safe(f.name)}"
            path, n = base, 1
            while path.lower() in used:
                n += 1
                stem, ext = posixpath.splitext(base)
                path = f"{stem}_{n}{ext}"
            used.add(path.lower())
            z.writestr(path, f.data)
    return buf.getvalue()


def build_zips(files: list[MdFile], max_bytes: int) -> list[tuple[str, bytes, int]]:
    """Returns [(zip filename, zip bytes, number of files)], each zip <= max_bytes where possible.

    Parts are sized by raw bytes (the compiled copy doubles them); compression only shrinks that.
    """
    if not files:
        return []
    budget = int(max_bytes * 0.9)
    groups: list[list[MdFile]] = [[]]
    size = 0
    for f in files:
        cost = len(f.data) * 2 + 400
        if groups[-1] and size + cost > budget:
            groups.append([])
            size = 0
        groups[-1].append(f)
        size += cost
    stamp = time.strftime("%Y%m%d-%H%M")
    out = []
    for i, g in enumerate(groups, 1):
        suffix = f"-part{i}of{len(groups)}" if len(groups) > 1 else ""
        title = "Collected markdown files" + (f" (part {i}/{len(groups)})" if len(groups) > 1 else "")
        out.append((f"md-collection-{stamp}{suffix}.zip", _zip(g, title), len(g)))
    return out
