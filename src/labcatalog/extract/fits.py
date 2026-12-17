"""FITS headers: every card of every HDU, verbatim (pixel data is never read)."""
from __future__ import annotations

import math
from typing import BinaryIO

from ..model import Card, Hdu
from .base import HeaderReader

COMMENTARY = {"COMMENT", "HISTORY", ""}


class FitsHeaderReader(HeaderReader):
    name = "fits"
    version = "headers-1"
    MAGIC = b"SIMPLE  ="

    def can_read(self, f: BinaryIO) -> bool:
        head = f.read(len(self.MAGIC))
        f.seek(0)
        return head == self.MAGIC

    def read(self, f: BinaryIO) -> list[Hdu]:
        from astropy.io import fits

        out = []
        with fits.open(f, lazy_load_hdus=True, memmap=False, ignore_missing_end=True,
                       output_verify="ignore") as hdul:
            for i, hdu in enumerate(hdul):
                h = hdu.header
                out.append(Hdu(index=i, kind=self.kind(hdu),
                               extname=h.get("EXTNAME") or (None if i else "PRIMARY"),
                               extver=h.get("EXTVER"),
                               cards=[self.card(c) for c in h.cards]))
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
