"""Bind a source's files to profiles and record paths, content IDs and locations."""
from __future__ import annotations

from dataclasses import dataclass, field

from .backends.base import Backend
from .config import ProfileSet
from .store import Catalog


@dataclass
class ScanStats:
    files: int = 0
    matched: int = 0
    unmatched: int = 0
    pending_hash: int = 0
    overlaps: list[tuple[str, list[str]]] = field(default_factory=list)


class Scanner:
    def __init__(self, catalog: Catalog, profiles: ProfileSet):
        self.catalog, self.profiles = catalog, profiles

    def scan(self, backend: Backend) -> ScanStats:
        only = backend.source.profiles
        st = ScanStats()
        for entry in backend.enumerate():
            st.files += 1
            names = self.profiles.matching(entry.rel_path, only)
            if len(names) > 1:  # report, never silently resolve
                st.overlaps.append((entry.rel_path, names))
            prof = names[0] if len(names) == 1 else None
            fields = self.profiles[prof].parse_filename(entry.rel_path) if prof else None

            cid = backend.content_id(entry)
            status = "indexed" if prof and fields else "unmatched"
            if cid is None:
                status = "pending_hash" if status == "indexed" else status
                st.pending_hash += 1
            if status == "unmatched":
                st.unmatched += 1
            else:
                st.matched += 1
            self.catalog.upsert_path(backend.id, entry.rel_path, cid, entry.size, entry.mtime,
                                     prof, fields, status)
            if cid:
                self.catalog.record_content(backend.id, entry.rel_path, cid, entry.size, prof)
        self.catalog.commit()
        return st
