"""Header extraction: every card of every HDU, headers only (pixel data is never read).

Writes to the raw-header DB (raw_schema.sql), keyed by content_id. When a file has no content_id
yet (posix pending_ok, or annex keys that are not SHA256), the content is hashed here because we
already have it open; the catalog's file_path/file_content/location rows are filled in.
"""
from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path
from typing import BinaryIO, Callable

from .backends import make_backend
from .backends.base import Entry
from .identity import hash_stream
from .scan import record_content

EXTRACTOR = "headers-1"
FITS_MAGIC = b"SIMPLE  ="
COMMENTARY = {"COMMENT", "HISTORY", ""}


def open_raw_db(path: str | Path) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(resources.files("labcatalog").joinpath("raw_schema.sql").read_text())
    return db


def _hdu_kind(hdu) -> str:
    from astropy.io import fits

    # CompImageHDU subclasses ImageHDU in astropy >= 6.1, so test it first.
    for cls, name in ((fits.PrimaryHDU, "primary"), (fits.CompImageHDU, "compimage"),
                      (fits.ImageHDU, "image"), (fits.BinTableHDU, "bintable"),
                      (fits.TableHDU, "table")):
        if isinstance(hdu, cls):
            return name
    return "other"


def _card(card) -> list:
    kw = card.keyword
    try:
        value = card.value
    except Exception:  # malformed card: keep the raw 80-char image rather than lose it
        return [kw, "unparsed", card.image, None]
    comment = card.comment or None
    if kw in COMMENTARY:
        return [kw, "commentary", str(value), None]
    if isinstance(value, bool):
        return [kw, "bool", value, comment]
    if isinstance(value, int):
        return [kw, "int", value, comment]
    if isinstance(value, float):
        return [kw, "float", value if math.isfinite(value) else repr(value), comment]
    if isinstance(value, complex):
        return [kw, "complex", [value.real, value.imag], comment]
    if isinstance(value, str):
        return [kw, "str", value.rstrip(), comment]  # trailing blanks are FITS padding
    return [kw, "undef", None, comment]  # astropy Undefined


def read_headers(f: BinaryIO) -> list[dict]:
    """Return one dict per HDU: index, kind, extname, extver, cards."""
    from astropy.io import fits

    out = []
    with fits.open(f, lazy_load_hdus=True, memmap=False, ignore_missing_end=True,
                   output_verify="ignore") as hdul:
        for i, hdu in enumerate(hdul):
            h = hdu.header
            out.append({
                "index": i,
                "kind": _hdu_kind(hdu),
                "extname": (h.get("EXTNAME") or (None if i else "PRIMARY")),
                "extver": h.get("EXTVER"),
                "cards": [_card(c) for c in h.cards],
            })
    return out


def is_fits(f: BinaryIO) -> bool:
    head = f.read(len(FITS_MAGIC))
    f.seek(0)
    return head == FITS_MAGIC


def store_headers(raw: sqlite3.Connection, content_id: str, hdus: list[dict] | None,
                  error: str | None = None) -> None:
    raw.execute("DELETE FROM hdu WHERE content_id=?", (content_id,))
    for h in hdus or []:
        raw.execute(
            "INSERT INTO hdu(content_id, hdu_index, kind, extname, extver, n_cards, cards_json) "
            "VALUES (?,?,?,?,?,?,?)",
            (content_id, h["index"], h["kind"], h["extname"], h["extver"], len(h["cards"]),
             json.dumps(h["cards"], separators=(",", ":"))),
        )
    raw.execute(
        "INSERT INTO extraction(content_id, extracted_at, extractor, n_hdus, error) VALUES (?,?,?,?,?) "
        "ON CONFLICT(content_id) DO UPDATE SET extracted_at=excluded.extracted_at, "
        "extractor=excluded.extractor, n_hdus=excluded.n_hdus, error=excluded.error",
        (content_id, datetime.now(timezone.utc).isoformat(timespec="seconds"), EXTRACTOR,
         len(hdus or []), error),
    )


def extract_source(source_cfg: dict, db: sqlite3.Connection, raw: sqlite3.Connection, *,
                   limit: int | None = None, force: bool = False, only_profiled: bool = False,
                   progress: Callable[[int, int], None] | None = None) -> dict:
    """Extract headers for every FITS file of a scanned source. Requires `scan` to have run."""
    backend = make_backend(source_cfg)
    done = set()
    if not force:
        done = {r[0] for r in raw.execute(
            "SELECT content_id FROM extraction WHERE extractor=? AND error IS NULL", (EXTRACTOR,))}
    q = "SELECT rel_path, content_id, size, mtime, profile FROM file_path WHERE source_id=?"
    if only_profiled:
        q += " AND profile IS NOT NULL"
    rows = db.execute(q + " ORDER BY rel_path", (backend.id,)).fetchall()

    st = {"candidates": len(rows), "extracted": 0, "skipped_done": 0, "absent": 0,
          "not_fits": 0, "unreadable": 0, "errors": 0, "hashed": 0}
    for n, (rel, cid, size, mtime, prof) in enumerate(rows, 1):
        if progress:
            progress(n, len(rows))
        if limit is not None and st["extracted"] >= limit:
            break
        if cid and cid in done:
            st["skipped_done"] += 1
            continue
        try:
            f = backend.open(rel)
        except FileNotFoundError:
            st["absent"] += 1
            continue
        except OSError:  # e.g. a link this OS cannot follow; no content_id to record it under
            st["unreadable"] += 1
            continue
        with f:
            if not is_fits(f):
                st["not_fits"] += 1
                continue
            if cid is None:
                cid = backend.content_id(Entry(rel, size, mtime))
                if cid is None:
                    cid = hash_stream(f)
                    f.seek(0)
                st["hashed"] += 1
                record_content(db, backend.id, rel, cid, size, prof)
                if cid in done and not force:  # same bytes already extracted via another path
                    st["skipped_done"] += 1
                    continue
            try:
                hdus, err = read_headers(f), None
            except Exception as e:  # keep going; the error is recorded per file
                hdus, err = None, f"{type(e).__name__}: {e}"
                st["errors"] += 1
        store_headers(raw, cid, hdus, err)
        db.execute("UPDATE file_content SET extracted_at=? WHERE content_id=?",
                   (datetime.now(timezone.utc).isoformat(timespec="seconds"), cid))
        done.add(cid)
        st["extracted"] += 0 if err else 1
        if st["extracted"] % 200 == 0:
            raw.commit(); db.commit()
    raw.commit(); db.commit()
    return st
