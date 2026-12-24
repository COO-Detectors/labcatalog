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
    pending_hash: int = 0    # files with no content_id yet (matched or not)
    no_content: int = 0      # listed but not readable here (dangling link, annex not fetched)
    removed: int = 0         # path rows dropped because the source no longer has them
    unparsed: list[tuple[str, str]] = field(default_factory=list)  # (rel_path, profile): matched
                             # a profile but none of its path/filename patterns
    overlaps: list[tuple[str, list[str]]] = field(default_factory=list)


class Scanner:
    def __init__(self, catalog: Catalog, profiles: ProfileSet):
        self.catalog, self.profiles = catalog, profiles

    def scan(self, backend: Backend) -> ScanStats:
        """Full enumeration of one source. Paths the source no longer has are removed afterwards,
        unless the enumeration found nothing at all (treated as a source that is not reachable,
        never as one that was emptied)."""
        only = backend.source.profiles
        st = ScanStats()
        seen: list[str] = []
        for entry in backend.enumerate():
            st.files += 1
            seen.append(entry.rel_path)
            if not entry.content_present:
                st.no_content += 1
            names = self.profiles.matching(entry.rel_path, only)
            if len(names) > 1:  # report, never silently resolve
                st.overlaps.append((entry.rel_path, names))
            prof = names[0] if len(names) == 1 else None
            fields = self.profiles[prof].parse_path(entry.rel_path) if prof else None
            if prof and fields is None:  # report: the profile claims it but cannot read the path
                st.unparsed.append((entry.rel_path, prof))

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
                                     prof, fields, status, entry.content_present)
            if cid:
                self.catalog.record_content(backend.id, entry.rel_path, cid, entry.size, prof)
        if st.files:
            st.removed = self.catalog.prune(backend.id, seen)
        self.catalog.commit()
        return st
