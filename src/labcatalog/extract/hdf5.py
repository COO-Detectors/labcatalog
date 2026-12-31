"""HDF5 headers: the attributes of every group and dataset (dataset contents are never read).

HDF5 has no header cards, so the file is mapped onto the same model as FITS:
- HDU 0 is the root group (extname "PRIMARY", kind "group"): its attributes are the primary
  keywords profiles read without a `scope:`.
- Every other group with attributes, and every dataset, follows in h5py's (name) order, with
  its path from the root as extname (e.g. "arrays/Image_0000") and kind "group" or "dataset".
- A dataset also gets pseudo-cards `_shape` (e.g. "4504x4504"), `_ndim`, `_dtype`, and
  `_compression` when set, so shapes are browsable without reading data.

Attribute names are kept verbatim as keywords (including any '/'); what they mean, and any
naming convention a DAQ uses for units, is for profiles. The kinds are deliberately not FITS
kinds ("image", "primary"): the Tiled tree reads them with h5py, from the pseudo-cards' shape.
"""
from __future__ import annotations

import json
import math
from typing import Any, BinaryIO

from ..model import Card, Hdu
from .base import HeaderReader

SIGNATURE = b"\x89HDF\r\n\x1a\n"
# The superblock may follow a user block of 512 * 2^n bytes.
OFFSETS = (0, 512, 1024, 2048, 4096)
MAX_ARRAY = 64  # array attributes longer than this are summarised, not stored


def _scalar(v: Any) -> tuple[str, Any]:
    """(vtype, value) for one attribute value."""
    import numpy as np

    if isinstance(v, bytes):
        v = v.decode("utf-8", "replace")
    if isinstance(v, np.ndarray):
        if v.dtype.kind in "SO" or v.dtype.kind == "U":
            items = [x.decode("utf-8", "replace") if isinstance(x, bytes) else str(x)
                     for x in v.ravel().tolist()]
        else:
            items = v.ravel().tolist()
        if len(items) == 1:
            return _scalar(items[0])
        if v.size > MAX_ARRAY:
            return "str", f"<array {'x'.join(map(str, v.shape))} {v.dtype}>"
        return "str", json.dumps([x if not isinstance(x, float) or math.isfinite(x) else None
                                  for x in items])
    if isinstance(v, (bool, np.bool_)):
        return "bool", bool(v)
    if isinstance(v, (int, np.integer)):
        return "int", int(v)
    if isinstance(v, (float, np.floating)):
        v = float(v)
        return "float", v if math.isfinite(v) else repr(v)
    if isinstance(v, (complex, np.complexfloating)):
        return "complex", [float(v.real), float(v.imag)]
    if isinstance(v, str):
        return "str", v
    if v is None:
        return "undef", None
    return "str", str(v)


def _cards(attrs) -> list[Card]:
    out = []
    for k in attrs.keys():
        try:
            vtype, value = _scalar(attrs[k])
        except Exception as e:  # unreadable attribute type: keep that it exists
            out.append(Card(k, "unparsed", f"<{type(e).__name__}>", None))
            continue
        out.append(Card(k, vtype, value, None))
    return out


class Hdf5HeaderReader(HeaderReader):
    name = "hdf5"
    version = "hdf5-1"
    tables_version = None  # declared `tables:` are FITS binary tables only, for now

    def can_read(self, f: BinaryIO) -> bool:
        try:
            for off in OFFSETS:
                f.seek(off)
                if f.read(len(SIGNATURE)) == SIGNATURE:
                    return True
            return False
        finally:
            f.seek(0)

    def read(self, f: BinaryIO) -> list[Hdu]:
        try:
            import h5py
        except ImportError as e:
            raise ImportError("reading HDF5 needs h5py: install labcatalog[hdf5]") from e

        out: list[Hdu] = []
        with h5py.File(f, "r") as h5:
            out.append(Hdu(index=0, kind="group", extname="PRIMARY", extver=None,
                           cards=_cards(h5.attrs)))

            def visit(name: str, obj) -> None:
                if isinstance(obj, h5py.Dataset):
                    cards = _cards(obj.attrs) + [
                        Card("_shape", "str", "x".join(map(str, obj.shape)) or "scalar", None),
                        Card("_ndim", "int", int(obj.ndim), None),
                        Card("_dtype", "str", str(obj.dtype), None)]
                    if obj.compression:
                        cards.append(Card("_compression", "str", str(obj.compression), None))
                    kind = "dataset"
                elif len(obj.attrs):
                    cards, kind = _cards(obj.attrs), "group"
                else:
                    return  # a bare group says nothing its members don't
                out.append(Hdu(index=len(out), kind=kind, extname=name, extver=None, cards=cards))

            h5.visititems(visit)
        return out
