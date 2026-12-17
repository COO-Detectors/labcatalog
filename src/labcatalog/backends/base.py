"""Storage backend interface. Profiles and extractors only ever see these calls."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import BinaryIO, Iterator


@dataclass
class Entry:
    rel_path: str
    size: int | None
    mtime: float | None
    content_present: bool = True
    annex_key: str | None = None  # set for git-annex pointers


class Backend(ABC):
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.id: str = cfg["id"]
        self.identity: dict = cfg.get("identity", {})

    @abstractmethod
    def enumerate(self) -> Iterator[Entry]:
        """Yield every file in the source with repo-relative paths."""

    @abstractmethod
    def content_id(self, entry: Entry) -> str | None:
        """Return the content ID cheaply, or None if it is pending (needs hashing)."""

    @abstractmethod
    def open(self, rel_path: str) -> BinaryIO:
        """Open content for reading. Raises FileNotFoundError if not present."""
