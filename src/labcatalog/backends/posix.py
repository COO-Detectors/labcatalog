from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO

from ..identity import hash_file
from .base import Backend, Entry


class PosixBackend(Backend):
    """Plain directory tree. Hashes are computed; (size, mtime) is only a cache hint, kept in the
    catalog (see Catalog.upsert_path), not here."""

    type = "posix"

    def enumerate(self) -> Iterator[Entry]:
        if not Path(self.root).is_dir():  # an unmounted share must not look like an empty source
            raise FileNotFoundError(f"source root {self.root} is not a directory")
        for dirpath, dirs, files in os.walk(self.root):
            dirs[:] = [d for d in dirs if d != ".git"]
            for name in sorted(files):
                p = Path(dirpath) / name
                rel = p.relative_to(self.root).as_posix()
                try:
                    st = p.stat()
                except OSError:  # dangling symlink or unreadable entry: list it, no content
                    yield Entry(rel, None, None, content_present=False)
                    continue
                yield Entry(rel, st.st_size, st.st_mtime)

    def content_id(self, entry: Entry) -> str | None:
        if not entry.content_present:
            return None
        if self.identity.get("pending_ok", False) and not self.identity.get("hash_now", False):
            return None
        return hash_file(self.root / entry.rel_path)

    def open(self, rel_path: str) -> BinaryIO:
        return open(self.root / rel_path, "rb")

    def local_path(self, rel_path: str):
        p = Path(self.root) / rel_path
        return p if p.is_file() else None
