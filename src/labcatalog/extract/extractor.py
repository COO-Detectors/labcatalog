"""Extract headers for every readable file of a scanned source into the raw-header store.

Small tables a profile declares (`tables:`, per variant) are read in the same pass. Table reads
are tracked separately (spec hash + reader tables version), so adding or changing a spec re-reads
only the tables, not the headers.

A file without a content_id (posix pending_ok, annex WORM/URL keys) is hashed here, because it is
already open; the catalog rows are filled in too. An annex file with another checksum key (MD5E, ...)
is named by that key, so only its headers are read, unless hash=True asks for its SHA256.
"""
from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

from ..backends.base import Backend, Entry
from ..identity import hash_stream, is_provisional
from ..store import Catalog, RawHeaderStore
from .base import HeaderReader

if TYPE_CHECKING:
    from ..config import ProfileSet
    from ..model import PathRow


class ExtractWatcher:
    """Told what the extractor does, for progress displays; this one shows nothing."""

    def step(self, n: int, total: int) -> None:
        """Row n of total was reached (files that need no reading included)."""

    def start(self, n: int, total: int, row: PathRow, hashing: bool) -> None:
        """File n is about to be read: in full when hashing, else its headers only."""

    def finish(self, outcome: str, left_files: int, left_bytes: int) -> None:
        """The file is done ("ok", "duplicate" or an error text). Still to read: left_files
        files, of which left_bytes in full (as far as the last scan can tell)."""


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
    tables_read: int = 0     # files whose declared tables were (re)read
    table_errors: int = 0
    sidecars: Any = field(default=None, compare=False)  # SidecarStats of the sidecar pass

    def as_dict(self) -> dict[str, int]:
        return {k: v for k, v in asdict(self).items() if k != "sidecars"}


class Extractor:
    COMMIT_EVERY = 200          # files, or
    COMMIT_SECONDS = 60.0       # since the last save, whichever comes first

    def __init__(self, catalog: Catalog, raw: RawHeaderStore, readers: Sequence[HeaderReader],
                 profiles: ProfileSet | None = None):
        if not readers:
            raise ValueError("no header readers registered")
        self.catalog, self.raw, self.readers = catalog, raw, list(readers)
        self.profiles = profiles
        self._specs: dict[tuple[str, str | None], tuple[list[dict], str] | None] = {}

    def table_specs(self, row: PathRow) -> tuple[list[dict[str, Any]], str] | None:
        """(specs, spec_hash) of the tables the file's profile (variant) declares, or None."""
        if not self.profiles or not row.profile or row.profile not in self.profiles:
            return None
        prof = self.profiles[row.profile]
        k = (row.profile, prof.variant(row.fields))
        if k not in self._specs:
            specs = prof.effective(row.fields).get("tables") or None
            self._specs[k] = (specs, hashlib.sha1(json.dumps(specs, sort_keys=True).encode())
                              .hexdigest()[:16]) if specs else None
        return self._specs[k]

    @staticmethod
    def tables_tag(reader: HeaderReader) -> str:
        return f"{reader.name}:{reader.tables_version}"

    def reader_for(self, f) -> HeaderReader | None:
        return next((r for r in self.readers if r.can_read(f)), None)

    def run(self, backend: Backend, *, limit: int | None = None, force: bool = False,
            only_profiled: bool = False, hash: bool = False,
            watcher: ExtractWatcher | None = None) -> ExtractStats:
        """Requires the source to have been scanned into the catalog."""
        done = set() if force else self.raw.extracted(r.version for r in self.readers)
        tdone = {} if force else self.raw.tables_done()
        tags = {self.tables_tag(r) for r in self.readers if r.tables_version}
        rows = self.catalog.paths(backend.id, only_profiled)
        st = ExtractStats(candidates=len(rows))
        watch = watcher or ExtractWatcher()

        def tables_due(c: str | None, ts: tuple[list[dict[str, Any]], str] | None) -> bool:
            if not ts or not tags:  # nothing declared, or no reader reads tables
                return False
            prev = tdone.get(c) if c else None
            return prev is None or prev[0] != ts[1] or prev[1] not in tags

        def full_read(c: str | None) -> bool:
            return c is None or (hash and is_provisional(c))

        # what is left to read: row number -> bytes to hash (0: headers only)
        left = {n: (row.size or 0) if full_read(row.content_id) else 0
                for n, row in enumerate(rows, 1)
                if row.present and (row.content_id not in done or full_read(row.content_id)
                                    or tables_due(row.content_id, self.table_specs(row)))}
        left_bytes = sum(left.values())
        work, saved = 0, time.monotonic()
        for n, row in enumerate(rows, 1):
            watch.step(n, len(rows))
            if limit is not None and work >= limit:
                break
            cid, ts = row.content_id, self.table_specs(row)
            left_bytes -= left.pop(n, 0)
            if cid in done and not tables_due(cid, ts) and not full_read(cid):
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
            hdus = err = terr = None
            with f:
                reader = self.reader_for(f)
                if reader is None:
                    st.unsupported += 1
                    continue
                watch.start(n, len(rows), row, full_read(cid))
                read_before = False
                if cid is None or is_provisional(cid):
                    # the key as it is now: the file may have changed since the scan
                    key = backend.key_id(Entry(row.rel_path, row.size, row.mtime))
                    if key is None or hash:
                        cid = hash_stream(f)
                        f.seek(0)
                        st.hashed += 1
                    else:
                        cid = self.catalog.canonical(key) or key
                    if cid != row.content_id:
                        self.catalog.record_content(backend.id, row.rel_path, cid, row.size,
                                                    row.profile, key)
                    if key in done and cid not in done:     # headers read under the key's ID:
                        read_before = True                  # RawHeaderStore.adopt moves them
                        done.add(cid)
                        if key in tdone:
                            tdone[cid] = tdone[key]
                        st.skipped_done += 1
                    # the same bytes were done via another path
                    if not read_before and cid in done and not tables_due(cid, ts):
                        st.skipped_done += 1
                        watch.finish("duplicate", len(left), left_bytes)
                        continue
                do_headers = cid not in done
                if do_headers:
                    try:
                        hdus = reader.read(f)
                    except Exception as e:  # keep going; the error is recorded per file
                        err = f"{type(e).__name__}: {e}"
                        st.errors += 1
                if ts and tables_due(cid, ts) and reader.tables_version:
                    specs, h = ts
                    f.seek(0)
                    try:
                        tables, terr = reader.read_tables(f, specs), None
                        st.tables_read += 1
                    except Exception as e:
                        tables, terr = None, f"{type(e).__name__}: {e}"
                        st.table_errors += 1
                    tag = self.tables_tag(reader)
                    self.raw.store_tables(cid, tables, h, tag, terr)
                    if terr is None:
                        tdone[cid] = (h, tag)
            if do_headers:
                self.raw.store(cid, hdus, reader.version, err)
                self.catalog.mark_extracted(cid)
                done.add(cid)
                st.extracted += 0 if err else 1
            work += 1
            if work % self.COMMIT_EVERY == 0 or time.monotonic() - saved >= self.COMMIT_SECONDS:
                self.raw.commit()
                self.catalog.commit()
                saved = time.monotonic()
            watch.finish(err or terr or "ok", len(left), left_bytes)
        self.raw.commit()
        self.catalog.commit()
        return st
