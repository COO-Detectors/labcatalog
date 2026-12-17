from __future__ import annotations

import os
from pathlib import Path
from typing import BinaryIO, Iterator

from ..identity import hash_file
from .base import Backend, Entry


class PosixBackend(Backend):
    """Plain directory tree. Hashes are computed; (size, mtime) is only a cache hint."""

    def __init__(self, cfg: dict):
        super().__init__(cfg)
        self.root = Path(cfg["root"])
        self._cache: dict[str, tuple[int, float, str]] = {}  # rel -> (size, mtime, id)

    def enumerate(self) -> Iterator[Entry]:
        for dirpath, _dirs, files in os.walk(self.root):
            for name in sorted(files):
                p = Path(dirpath) / name
                st = p.stat()
                yield Entry(p.relative_to(self.root).as_posix(), st.st_size, st.st_mtime)

    def content_id(self, entry: Entry) -> str | None:
        if self.identity.get("pending_ok", False) and not self.identity.get("hash_now", False):
            hit = self._cache.get(entry.rel_path)
            if hit and hit[0] == entry.size and hit[1] == entry.mtime:
                return hit[2]
            return None
        cid = hash_file(self.root / entry.rel_path)
        self._cache[entry.rel_path] = (entry.size or 0, entry.mtime or 0.0, cid)
        return cid

    def open(self, rel_path: str) -> BinaryIO:
        return open(self.root / rel_path, "rb")
