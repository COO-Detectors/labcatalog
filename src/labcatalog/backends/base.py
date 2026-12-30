"""Storage backend interface. Profiles and extractors only ever see these calls."""
from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, BinaryIO

if TYPE_CHECKING:
    from ..config import SourceConfig


@dataclass
class Entry:
    rel_path: str
    size: int | None
    mtime: float | None
    content_present: bool = True
    annex_key: str | None = None  # set for git-annex pointers


class Backend(ABC):
    """One source's files. Subclasses are registered by source `type` (see plugins.py)."""

    type: str = ""

    def __init__(self, source: SourceConfig):
        self.source = source
        self.id: str = source.id
        self.root = source.root
        self.identity: dict = source.identity

    @abstractmethod
    def enumerate(self) -> Iterator[Entry]:
        """Yield every file in the source with repo-relative POSIX paths."""

    @abstractmethod
    def content_id(self, entry: Entry) -> str | None:
        """Return the content ID cheaply, or None if it is pending (needs hashing)."""

    def key_id(self, entry: Entry) -> str | None:
        """The provisional ID (`annex:...`) of the checksum key naming the file's present
        content, or None. Never reads the content. Only this ties a computed hash to an ID the
        path had before: another ID at the same path was another file."""
        return None

    @abstractmethod
    def open(self, rel_path: str) -> BinaryIO:
        """Open content for reading. Raises FileNotFoundError if not present."""

    def local_path(self, rel_path: str):
        """A local filesystem path holding the content, or None when it is not present
        (or the backend has no local files, e.g. object storage: use open() then)."""
        return None
