"""content_id -> a readable file: where the catalog says the bytes are, and whether a source
holding them has them locally right now.

Shared by anything that serves content (Tiled adapter, later downloads and previews). The
catalog's `file_path` table says which sources list a content; each source's backend says
whether it can be read here (`Backend.local_path`, e.g. an annexed file whose object was
fetched). Sources are tried in the order given, so a fast local source can be put first.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from .backends.base import Backend

Rows = Callable[[str, tuple], list]  # (sql, args) -> rows; e.g. a thread-safe reader


@dataclass(frozen=True)
class Location:
    source_id: str
    rel_path: str


class ContentNotAvailable(FileNotFoundError):
    """The catalog knows the content but no configured source has it locally."""

    def __init__(self, content_id: str, locations: list[Location]):
        self.content_id = content_id
        self.locations = locations
        where = ", ".join(f"{loc.source_id}:{loc.rel_path}" for loc in locations[:3]) or "nowhere"
        super().__init__(f"{content_id} is not present locally (listed at {where})")


class ContentLocator:
    def __init__(self, rows: Rows, backends: Iterable[Backend]):
        """rows runs a query on the catalog DB (LabCatalog.locator passes its connection;
        a server passes its own read-only, thread-safe one)."""
        self.rows = rows
        self.backends = {b.id: b for b in backends}  # dict keeps the given order

    def locations(self, content_id: str) -> list[Location]:
        """Every (source, path) the catalog lists for the content, configured sources first,
        in the order the backends were given."""
        rows = self.rows("SELECT source_id, rel_path FROM file_path WHERE content_id = ? "
                         "OR content_id = (SELECT content_id FROM content_alias WHERE alias = ?) "
                         "ORDER BY source_id, rel_path", (content_id, content_id))
        order = {sid: i for i, sid in enumerate(self.backends)}
        locs = [Location(r[0], r[1]) for r in rows]
        return sorted(locs, key=lambda loc: order.get(loc.source_id, len(order)))

    def path(self, content_id: str) -> Path:
        """A local path holding the content. Raises ContentNotAvailable."""
        locs = self.locations(content_id)
        for loc in locs:
            b = self.backends.get(loc.source_id)
            if b is not None:
                p = b.local_path(loc.rel_path)
                if p is not None:
                    return Path(p)
        raise ContentNotAvailable(content_id, locs)

    def available(self, content_id: str) -> bool:
        try:
            self.path(content_id)
            return True
        except ContentNotAvailable:
            return False

    def open(self, content_id: str) -> BinaryIO:
        """Open the content: a local path if any, else the first backend whose open() works
        (for backends without local files). Raises ContentNotAvailable."""
        try:
            return open(self.path(content_id), "rb")
        except ContentNotAvailable as e:
            for loc in e.locations:
                b = self.backends.get(loc.source_id)
                if b is None:
                    continue
                try:
                    return b.open(loc.rel_path)
                except (FileNotFoundError, OSError):
                    continue
            raise
