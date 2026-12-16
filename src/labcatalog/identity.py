"""Content identity: content_id = "sha256:<hex>"."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

ALGO = "sha256"
_ANNEX_SHA256 = re.compile(r"^SHA256E?-s(?P<size>\d+)--(?P<hex>[0-9a-f]{64})(\..*)?$")


def make_id(hexdigest: str) -> str:
    return f"{ALGO}:{hexdigest}"


def hash_file(path: Path, chunk: int = 4 * 1024 * 1024) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while block := f.read(chunk):
            h.update(block)
    return make_id(h.hexdigest())


def parse_annex_key(key: str) -> tuple[str, int] | None:
    """Return (content_id, size) for SHA256/SHA256E annex keys, else None
    (MD5, SHA1, URL, WORM, ... keys carry no usable SHA256)."""
    m = _ANNEX_SHA256.match(key)
    if not m:
        return None
    return make_id(m["hex"]), int(m["size"])
