"""Header reader interface: one implementation per file format (FITS and HDF5 in the core)."""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, BinaryIO

from ..model import Hdu, TableData


class HeaderReader(ABC):
    """Reads every header of one file format. `version` is recorded with each extraction, so
    bump it when the output changes and re-extraction can find stale rows.

    A reader may also read small tables a profile declares (`tables:`); `tables_version` is
    recorded with those and None means the reader cannot."""

    name: str = ""
    version: str = ""
    tables_version: str | None = None

    @abstractmethod
    def can_read(self, f: BinaryIO) -> bool:
        """Cheap sniff of the first bytes. Must leave f positioned at 0."""

    @abstractmethod
    def read(self, f: BinaryIO) -> list[Hdu]:
        """Every header unit, every card, in file order."""

    def read_tables(self, f: BinaryIO, specs: list[dict[str, Any]]) -> list[TableData]:
        """The declared tables present in the file (a spec with no matching HDU gives nothing).
        Spec keys: extname, key, label (optional), columns (optional: default every column but
        key and label), max_rows (optional)."""
        raise NotImplementedError(f"{self.name} reader does not read tables")
