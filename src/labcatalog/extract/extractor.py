"""Extract headers for every readable file of a scanned source into the raw-header store.

When a file has no content_id yet (posix pending_ok, or annex keys that are not SHA256), the
content is hashed here because it is already open; the catalog rows are filled in too.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass

from ..backends.base import Backend, Entry
from ..identity import hash_stream
from ..store import Catalog, RawHeaderStore
from .base import HeaderReader

Progress = Callable[[int, int], None]


@dataclass
class ExtractStats:
    candidates: int = 0
    extracted: int = 0
    skipped_done: int = 0
    absent: int = 0          # no local content (e.g. annex content not fetched)
    unsupported: int = 0     # no header reader recognises the format
    unreadable: int = 0      # cannot be opened on this OS (e.g. an unfollowable link)
    errors: int = 0          # reader failed; recorded per file in the raw store
    hashed: int = 0

    def as_dict(self) -> dict[str, int]:
        return asdict(self)


class Extractor:
    COMMIT_EVERY = 200

    def __init__(self, catalog: Catalog, raw: RawHeaderStore, readers: Sequence[HeaderReader]):
        if not readers:
            raise ValueError("no header readers registered")
        self.catalog, self.raw, self.readers = catalog, raw, list(readers)

    def reader_for(self, f) -> HeaderReader | None:
        return next((r for r in self.readers if r.can_read(f)), None)

    def run(self, backend: Backend, *, limit: int | None = None, force: bool = False,
            only_profiled: bool = False, progress: Progress | None = None) -> ExtractStats:
        """Requires the source to have been scanned into the catalog."""
        done = set() if force else self.raw.extracted(r.version for r in self.readers)
        rows = self.catalog.paths(backend.id, only_profiled)
        st = ExtractStats(candidates=len(rows))
        for n, row in enumerate(rows, 1):
            if progress:
                progress(n, len(rows))
            if limit is not None and st.extracted >= limit:
                break
            cid = row.content_id
            if cid and cid in done:
                st.skipped_done += 1
                continue
            try:
                f = backend.open(row.rel_path)
            except FileNotFoundError:
                st.absent += 1
                continue
            except OSError:  # e.g. a link this OS cannot follow; no content_id to record it under
                st.unreadable += 1
                continue
            with f:
                reader = self.reader_for(f)
                if reader is None:
                    st.unsupported += 1
                    continue
                if cid is None:
                    cid = backend.content_id(Entry(row.rel_path, row.size, row.mtime))
                    if cid is None:
                        cid = hash_stream(f)
                        f.seek(0)
                    st.hashed += 1
                    self.catalog.record_content(backend.id, row.rel_path, cid, row.size, row.profile)
                    if cid in done and not force:  # same bytes already extracted via another path
                        st.skipped_done += 1
                        continue
                try:
                    hdus, err = reader.read(f), None
                except Exception as e:  # keep going; the error is recorded per file
                    hdus, err = None, f"{type(e).__name__}: {e}"
                    st.errors += 1
            self.raw.store(cid, hdus, reader.version, err)
            self.catalog.mark_extracted(cid)
            done.add(cid)
            st.extracted += 0 if err else 1
            if st.extracted % self.COMMIT_EVERY == 0:
                self.raw.commit(); self.catalog.commit()
        self.raw.commit(); self.catalog.commit()
        return st
