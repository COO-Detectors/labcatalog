"""Content identity: content_id = "sha256:<hex>".

A file that has not been hashed can still have a stable provisional identity when it is
in git-annex under a checksum key other than SHA256 (MD5E, SHA1, ...): `annex:<BACKEND>-s<size>--
<hex>`, normalised so the `E` (extension) variants and the extension do not matter. It stands in
for the sha256 ID until the file is hashed (never, unless asked for), and is then kept as an alias
of it. WORM and URL keys do not name the content and get no provisional ID."""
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


PROVISIONAL = "annex:"
# git-annex backends whose key holds a checksum of the content (the E variants add the extension)
_CHECKSUM = re.compile(r"^(MD5|SHA1|SHA224|SHA256|SHA384|SHA512|SHA3_\d+|SKEIN\d+|BLAKE2[A-Z0-9_]*)E?$")
_KEY_PARTS = re.compile(r"^(?P<backend>[A-Z0-9_]+)(?P<fields>(?:-[smSC]\d+)*)--(?P<hex>[0-9a-f]+)(?:\..*)?$")


def provisional_id(key: str) -> str | None:
    """`annex:<BACKEND>-s<size>--<hex>` for a checksum annex key, else None (WORM, URL, chunk
    keys, malformed). SHA256 keys give the real ID instead (parse_annex_key)."""
    m = _KEY_PARTS.match(key)
    if not m or not _CHECKSUM.match(m["backend"]) or re.search(r"-[SC]\d+", m["fields"]):
        return None
    backend = m["backend"][:-1] if m["backend"].endswith("E") else m["backend"]
    size = re.search(r"-s(\d+)", m["fields"])
    return f"{PROVISIONAL}{backend}{'-s' + size[1] if size else ''}--{m['hex']}"


def is_provisional(content_id: str | None) -> bool:
    return content_id is not None and content_id.startswith(PROVISIONAL)
