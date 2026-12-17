"""Content identity: content_id = "sha256:<hex>"."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import BinaryIO

ALGO = "sha256"
_ANNEX_SHA256 = re.compile(r"^SHA256E?-s(?P<size>\d+)--(?P<hex>[0-9a-f]{64})(\..*)?$")
# Generic annex key: BACKEND[-sSIZE][-mMTIME][-Sn-Cn]--NAME (git-annex "key format").
_ANNEX_KEY = re.compile(r"^(?P<backend>[A-Z0-9]+)(?P<fields>(?:-[smSC]\d+)*)--(?P<name>.+)$")


def make_id(hexdigest: str) -> str:
    return f"{ALGO}:{hexdigest}"


def hash_stream(f: BinaryIO, chunk: int = 4 * 1024 * 1024) -> str:
    h = hashlib.sha256()
    while block := f.read(chunk):
        h.update(block)
    return make_id(h.hexdigest())


def hash_file(path: Path, chunk: int = 4 * 1024 * 1024) -> str:
    with open(path, "rb") as f:
        return hash_stream(f, chunk)


def parse_annex_key(key: str) -> tuple[str, int] | None:
    """Return (content_id, size) for SHA256/SHA256E annex keys, else None
    (MD5, SHA1, URL, WORM, ... keys carry no usable SHA256)."""
    m = _ANNEX_SHA256.match(key)
    if not m:
        return None
    return make_id(m["hex"]), int(m["size"])


def annex_key_info(key: str) -> tuple[str, int | None] | None:
    """Return (backend, size or None) for any well-formed annex key, else None."""
    m = _ANNEX_KEY.match(key)
    if not m:
        return None
    size = re.search(r"-s(\d+)", m["fields"])
    return m["backend"], int(size[1]) if size else None
