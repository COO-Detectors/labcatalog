from __future__ import annotations

import os
import posixpath
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO

from ..identity import annex_key_info, hash_file, parse_annex_key, provisional_id
from .base import Backend, Entry

if TYPE_CHECKING:
    from ..config import SourceConfig

_POINTER_MAX = 1024  # annex pointers are one short line; anything larger is content
# Symlinks made by WSL (or Cygwin-style LX links) on an NTFS volume: Windows cannot follow or
# readlink them, so the link target has to come from git instead of the filesystem.
_IO_REPARSE_TAG_LX_SYMLINK = 0xA000001D
# WSL/Cygwin store characters NTFS forbids (e.g. ':' in ISO timestamps) as U+F000 + ord(c). Rel
# paths keep the repo name as git has it; the on-disk name is only used to open the file. Some
# repos already contain private-use characters in git (e.g. U+F022, an older Windows mapping of
# ':'), so a disk name is only translated when git does not know it as it stands.
_NTFS_ILLEGAL = '\\:*?"<>|'
_FROM_DISK = {0xF000 + ord(c): c for c in _NTFS_ILLEGAL}
_TO_DISK = {ord(c): chr(0xF000 + ord(c)) for c in _NTFS_ILLEGAL if c != "\\"}


def _strip_extended_prefix(target: str) -> str:
    r"""Windows os.readlink gives absolute targets as \\?\C:\... (or \\?\UNC\host\...): drop it."""
    if target.startswith("\\\\?\\UNC\\"):
        return "\\\\" + target[8:]
    if target.startswith("\\\\?\\"):
        return target[4:]
    return target




class AnnexBackend(Backend):
    """git-annex working tree. An annexed file appears in one of three forms:

    - a symlink into .git/annex/objects (POSIX, locked);
    - a small regular file whose bytes are that link target (core.symlinks=false, e.g. Windows
      checkouts of a locked repo);
    - an unlocked pointer file containing "/annex/objects/<key>" (content not populated);
    - a WSL symlink seen from Windows (unreadable reparse point): the target is read from git.

    The target basename is the annex key, so SHA256/SHA256E keys give the content ID without
    reading content. Other key types (MD5E, ...) are hashed on demand when the content is present
    and identity.on_other_backend == "compute".

    `root` may be any directory inside the repo; only that subtree is enumerated, but rel paths
    are always relative to the repo top (the directory holding .git). So profiles see the same
    path, e.g. `<campaign>/<test type>/<run>/<file>`, whether one run or the whole repo is
    scanned, and can match on the directories that name the test type."""

    type = "annex"

    def __init__(self, source: SourceConfig):
        super().__init__(source)
        self.root = Path(source.root).absolute()
        self.top = next((d for d in (self.root, *self.root.parents) if (d / ".git").exists()),
                        self.root)
        self._links: dict[str, str] | None = None
        self._tracked: set[str] = set()
        self._objects: dict[str, Path] | None = None

    def _object(self, key: str) -> Path | None:
        """Path of the local annex object for key, found by listing .git/annex/objects once.
        Used when the pointer does not say where the object is (unlocked pointers, and links
        written as "/annex/objects/<key>")."""
        if self._objects is None:
            self._objects = {}
            try:
                gd = subprocess.run(["git", "-C", str(self.root), "rev-parse",
                                     "--path-format=absolute", "--git-common-dir"],
                                    capture_output=True, check=True, text=True).stdout.strip()
            except (OSError, subprocess.CalledProcessError):
                return None
            objs = Path(gd) / "annex" / "objects"
            for dirpath, _dirs, files in os.walk(objs):
                for f in files:  # .../<key>/<key>
                    if f == os.path.basename(dirpath):
                        self._objects[f] = Path(dirpath) / f
        return self._objects.get(key)

    def _rel(self, p: Path) -> str:
        """Repo-relative POSIX path of p, with WSL character mapping undone where git needs it."""
        rel = p.relative_to(self.top).as_posix()
        if os.name != "nt" or not any(0xF000 < ord(c) < 0xF100 for c in rel):
            return rel
        self._git_links()
        if rel in self._tracked:
            return rel
        alt = rel.translate(_FROM_DISK)
        return alt if alt in self._tracked else rel

    def _disk(self, rel: str) -> Path:
        p = self.top / rel
        if os.name == "nt" and any(c in rel for c in _NTFS_ILLEGAL[1:]):
            p = self.top / rel.translate(_TO_DISK)
        return p

    def _git_links(self) -> dict[str, str]:
        """rel_path (from the repo top) -> symlink target for every symlink in the git index
        under root."""
        if self._links is not None:
            return self._links
        self._links = {}
        sub = self.root.relative_to(self.top).as_posix()
        spec = [] if sub == "." else ["--", sub]
        try:
            ls = subprocess.run(["git", "-C", str(self.top), "ls-files", "-s", "-z", *spec],
                                capture_output=True, check=True).stdout
        except (OSError, subprocess.CalledProcessError):
            return self._links
        links = []  # (rel_path, blob)
        for rec in ls.split(b"\0"):
            if not rec:
                continue
            meta, path = rec.split(b"\t", 1)
            self._tracked.add(path.decode("utf-8", "surrogateescape"))
            if not meta.startswith(b"120000 "):
                continue
            links.append((path.decode("utf-8", "surrogateescape"), meta.split()[1].decode()))
        if not links:
            return self._links
        out = subprocess.run(["git", "-C", str(self.top), "cat-file", "--batch"],
                             input=b"".join(b.encode() + b"\n" for _, b in links),
                             capture_output=True, check=True).stdout
        pos = 0
        for rel, _ in links:  # "<sha> blob <size>\n<content>\n" per entry, in order
            nl = out.index(b"\n", pos)
            size = int(out[pos:nl].split()[2])
            # strip: some repos hold pointer-file text ("/annex/objects/<key>\n") in symlink mode
            self._links[rel] = out[nl + 1:nl + 1 + size].decode("utf-8", "surrogateescape").strip()
            pos = nl + 1 + size + 1
        return self._links

    def _target(self, p: Path, target: str) -> tuple[str, Path | None]:
        key = os.path.basename(target)  # link text may use either separator on Windows
        obj = Path(os.path.normpath(p.parent / target))
        if target.startswith("/annex/objects/") or not obj.exists():
            obj = self._object(key) or obj
        return key, obj

    def _pointer(self, p: Path) -> tuple[str, Path | None] | None:
        """(key, object path or None if unknown) when p is an annex pointer, else None."""
        try:
            tag = getattr(os.lstat(p), "st_reparse_tag", 0)
        except OSError:
            tag = 0
        if tag == _IO_REPARSE_TAG_LX_SYMLINK:
            target = self._git_links().get(self._rel(p))
            if target and "annex/objects/" in target:
                return self._target(p, target)
            return None
        if p.is_symlink():
            target = _strip_extended_prefix(os.readlink(p))
            # A plain git symlink (e.g. alias.txt -> real.txt) is not a pointer: treat it as a file.
            if ("annex/objects/" not in target.replace("\\", "/")
                    or annex_key_info(os.path.basename(target)) is None):
                return None
            return self._target(p, target)
        try:
            if p.stat().st_size > _POINTER_MAX:
                return None
            text = p.read_bytes().decode("ascii").strip()
        except (OSError, UnicodeDecodeError):
            return None
        if "\n" in text or "annex/objects/" not in text:
            return None
        key = posixpath.basename(text)
        if annex_key_info(key) is None:
            return None
        if text.startswith("/annex/objects/"):  # unlocked, unpopulated pointer
            return key, self._object(key)
        return self._target(p, text)

    def enumerate(self) -> Iterator[Entry]:
        if not Path(self.root).is_dir():  # an unmounted share must not look like an empty source
            raise FileNotFoundError(f"source root {self.root} is not a directory")
        for dirpath, dirs, files in os.walk(self.root):
            dirs[:] = [d for d in dirs if d not in (".git", ".datalad")]
            for name in sorted(files):
                p = Path(dirpath) / name
                rel = self._rel(p)
                ptr = self._pointer(p)
                if ptr:
                    key, obj = ptr
                    info = annex_key_info(key)
                    yield Entry(rel, info[1] if info else None, None,
                                content_present=bool(obj and obj.exists()), annex_key=key)
                else:  # regular file: git-tracked, or an unlocked annexed file with content
                    try:
                        st = p.stat()
                    except OSError:  # e.g. a non-annex WSL symlink Windows cannot follow
                        yield Entry(rel, None, None, content_present=False)
                        continue
                    yield Entry(rel, st.st_size, st.st_mtime, content_present=True)

    def content_id(self, entry: Entry) -> str | None:
        p = self._disk(entry.rel_path)
        ptr = self._pointer(p)
        if ptr:
            key, obj = ptr
            parsed = parse_annex_key(key)
            if parsed:
                return parsed[0]
            if (self.identity.get("on_other_backend") == "compute"
                    and obj is not None and obj.exists()):
                return hash_file(obj)
            # a checksum key names the content: a provisional ID until the bytes are hashed
            if self.identity.get("provisional", True):
                return provisional_id(key)
            return None
        # Non-pointer: compute when allowed, otherwise leave pending.
        if not entry.content_present or self.identity.get("pending_ok", True):
            return None
        return hash_file(p)

    def key_id(self, entry: Entry) -> str | None:
        if not self.identity.get("provisional", True):
            return None
        key = entry.annex_key
        if key is None:
            ptr = self._pointer(self._disk(entry.rel_path))
            key = ptr[0] if ptr else None
        return None if key is None or parse_annex_key(key) else provisional_id(key)

    def local_path(self, rel_path: str):
        p = self._disk(rel_path)
        ptr = self._pointer(p)
        if ptr:
            obj = ptr[1]
            return obj if obj is not None and obj.exists() else None
        return p if p.is_file() else None

    def open(self, rel_path: str) -> BinaryIO:
        p = self._disk(rel_path)
        ptr = self._pointer(p)
        if ptr:
            obj = ptr[1]
            if obj is None or not obj.exists():
                raise FileNotFoundError(f"content not present for {rel_path} (try: git annex get)")
            return open(obj, "rb")
        return open(p, "rb")
