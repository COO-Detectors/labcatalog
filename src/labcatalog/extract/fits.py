"""FITS headers: every card of every HDU, verbatim (pixel data is never read)."""
from __future__ import annotations

import math
from contextlib import contextmanager
from typing import BinaryIO

from ..model import Card, Hdu, TableData
from .base import HeaderReader

COMMENTARY = {"COMMENT", "HISTORY", ""}


DEFAULT_MAX_ROWS = 1000  # a declared table bigger than this is data, not conditions: refused


def _plain(v):
    """A table cell as a plain JSON value: NaN/inf -> None, 1-element bit arrays -> bool."""
    import numpy as np

    if isinstance(v, np.ndarray):
        items = [_plain(x) for x in v.tolist()]
        return items[0] if len(items) == 1 else items
    if isinstance(v, (bool, np.bool_)):
        return bool(v)
    if isinstance(v, (int, np.integer)):
        return int(v)
    if isinstance(v, (float, np.floating)):
        return float(v) if math.isfinite(v) else None
    if isinstance(v, bytes):
        v = v.decode("ascii", "replace")
    if isinstance(v, str):
        return v.rstrip()
    return str(v)


class FitsHeaderReader(HeaderReader):
    name = "fits"
    version = "headers-1"
    tables_version = "tables-1"
    MAGIC = b"SIMPLE  ="

    def can_read(self, f: BinaryIO) -> bool:
        head = f.read(len(self.MAGIC))
        f.seek(0)
        return head == self.MAGIC

    @staticmethod
    @contextmanager
    def _open(f: BinaryIO):
        """fits.open on a caller's file, leaving it open (headers and tables are read in one
        pass over the same handle)."""
        from astropy.io import fits

        hdul = fits.open(f, lazy_load_hdus=True, memmap=False, ignore_missing_end=True,
                         output_verify="ignore")
        try:
            yield hdul
        finally:
            hdul.close(closed=False)

    def read(self, f: BinaryIO) -> list[Hdu]:
        from astropy.io import fits

        out = []
        with self._open(f) as hdul:
            for i, hdu in enumerate(hdul):
                h = hdu.header
                out.append(Hdu(index=i, kind=self.kind(hdu),
                               extname=h.get("EXTNAME") or (None if i else "PRIMARY"),
                               extver=h.get("EXTVER"),
                               cards=[self.card(c) for c in h.cards]))
        return out

    def read_tables(self, f: BinaryIO, specs: list[dict]) -> list[TableData]:
        """Declared binary tables, columns read by name (column order differs between files of
        one instrument). Only the matching HDUs' data are read; image data never are."""
        from astropy.io import fits

        by_name = {s["extname"].upper(): s for s in specs}
        out = []
        with self._open(f) as hdul:
            for i, hdu in enumerate(hdul):
                spec = by_name.get(str(hdu.header.get("EXTNAME", "")).upper())
                if spec is None or not isinstance(hdu, fits.BinTableHDU):
                    continue
                n = int(hdu.header.get("NAXIS2", 0))
                limit = spec.get("max_rows", DEFAULT_MAX_ROWS)
                if n > limit:  # checked from the header, before any data are read
                    raise ValueError(f"{hdu.name}: {n} rows > max_rows {limit}")
                data = hdu.data
                names = list(data.columns.names) if data is not None else []
                key, label = spec["key"], spec.get("label")
                if key not in names:
                    raise ValueError(f"{hdu.name}: key column {key!r} not in {names}")
                # declared columns this file lacks are left out, not stored as nulls
                cols = [c for c in spec.get("columns") or names if c in names and c not in (key, label)]
                arr = {c: data[c] for c in {key, label, *cols} if c in names}  # by name
                rows = [[_plain(arr[key][r]), _plain(arr[label][r]) if label in arr else None,
                         *[_plain(arr[c][r]) for c in cols]]
                        for r in range(n)]
                out.append(TableData(i, hdu.name, key, label, list(cols), rows))
        return out

    @staticmethod
    def kind(hdu) -> str:
        from astropy.io import fits

        # CompImageHDU subclasses ImageHDU in astropy >= 6.1, so test it first.
        for cls, name in ((fits.PrimaryHDU, "primary"), (fits.CompImageHDU, "compimage"),
                          (fits.ImageHDU, "image"), (fits.BinTableHDU, "bintable"),
                          (fits.TableHDU, "table")):
            if isinstance(hdu, cls):
                return name
        return "other"

    @staticmethod
    def card(card) -> Card:
        kw = card.keyword
        try:
            value = card.value
        except Exception:  # malformed card: keep the raw 80-char image rather than lose it
            return Card(kw, "unparsed", card.image, None)
        comment = card.comment or None
        if kw in COMMENTARY:
            return Card(kw, "commentary", str(value), None)
        if isinstance(value, bool):
            return Card(kw, "bool", value, comment)
        if isinstance(value, int):
            return Card(kw, "int", value, comment)
        if isinstance(value, float):
            return Card(kw, "float", value if math.isfinite(value) else repr(value), comment)
        if isinstance(value, complex):
            return Card(kw, "complex", [value.real, value.imag], comment)
        if isinstance(value, str):
            return Card(kw, "str", value.rstrip(), comment)  # trailing blanks are FITS padding
        return Card(kw, "undef", None, comment)  # astropy Undefined
