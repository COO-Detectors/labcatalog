from __future__ import annotations

import os
from pathlib import Path
from typing import BinaryIO, Iterator

from ..identity import hash_file, parse_annex_key
from .base import Backend, Entry


class AnnexBackend(Backend):
    """git-annex working tree. Annexed files are symlinks into .git/annex/objects whose
    target basename is the annex key, so the content ID is parsed without reading content
    (when the backend is SHA256/SHA256E). Content may be absent (dangling symlink)."""

    def __init__(self, cfg: dict):
        super().__init__(cfg)
        self.root = Path(cfg["root"])

    def enumerate(self) -> Iterator[Entry]:
        for dirpath, dirs, files in os.walk(self.root):
            dirs[:] = [d for d in dirs if d != ".git"]
            for name in sorted(files):
                p = Path(dirpath) / name
                rel = str(p.relative_to(self.root))
                if p.is_symlink():
                    key = os.path.basename(os.readlink(p))
                    parsed = parse_annex_key(key)
                    size = parsed[1] if parsed else None
                    yield Entry(rel, size, None, content_present=p.exists())
                else:  # regular file: git-tracked, or an unlocked annexed file
                    st = p.stat()
                    yield Entry(rel, st.st_size, st.st_mtime, content_present=True)

    def content_id(self, entry: Entry) -> str | None:
        p = self.root / entry.rel_path
        if p.is_symlink():
            parsed = parse_annex_key(os.path.basename(os.readlink(p)))
            if parsed:
                return parsed[0]
            if self.identity.get("on_other_backend") == "compute" and entry.content_present:
                return hash_file(p)
            return None
        # Non-symlink: compute when allowed, otherwise leave pending.
        if self.identity.get("pending_ok", True):
            return None
        return hash_file(p)

    def open(self, rel_path: str) -> BinaryIO:
        p = self.root / rel_path
        if not p.exists():
            raise FileNotFoundError(f"content not present for {rel_path} (try: git annex get)")
        return open(p, "rb")
