"""Header reader interface: one implementation per file format (FITS in the core)."""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import BinaryIO

from ..model import Hdu


class HeaderReader(ABC):
    """Reads every header of one file format. `version` is recorded with each extraction, so
    bump it when the output changes and re-extraction can find stale rows."""

    name: str = ""
    version: str = ""

    @abstractmethod
    def can_read(self, f: BinaryIO) -> bool:
        """Cheap sniff of the first bytes. Must leave f positioned at 0."""

    @abstractmethod
    def read(self, f: BinaryIO) -> list[Hdu]:
        """Every header unit, every card, in file order."""
