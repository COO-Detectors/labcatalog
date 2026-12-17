"""Value types shared by the pipeline stages. Plain data: no I/O, no instrument knowledge."""
from __future__ import annotations

import posixpath
from dataclasses import dataclass, field
from typing import Any, NamedTuple

UNPROFILED = "_unprofiled"  # pseudo-profile for files no profile matched


class Card(NamedTuple):
    """One header card. vtype: bool|int|float|str|complex|undef|commentary|unparsed.
    Serialises to JSON as [keyword, vtype, value, comment]."""
    keyword: str
    vtype: str
    value: Any
    comment: str | None


@dataclass
class Hdu:
    index: int
    kind: str                    # primary | image | compimage | bintable | table | other
    extname: str | None
    extver: int | None
    cards: list[Card]


class PathRow(NamedTuple):
    """A file_path row as the extractor needs it."""
    rel_path: str
    content_id: str | None
    size: int | None
    mtime: float | None
    profile: str | None


@dataclass
class FileRecord:
    """One distinct content (per profile) as discovery sees it."""
    content_id: str
    rel_path: str
    source_id: str
    profile: str
    fields: dict[str, Any] = field(default_factory=dict)

    @property
    def run(self) -> str:
        """Default test-run grouping: one directory of one source."""
        return f"{self.source_id}:{posixpath.dirname(self.rel_path) or '.'}"
