"""Notes (annotations): what people found out about runs and files, kept as markdown files in a
git repository of their own (the notes repo) and ingested into the catalog.

Informational only: notes never change concept values or analysis. One file per note:

    ---
    target_type: run                 # run | file
    target_key: Oxford/CCD/E2V-CCD250-034/flat/1/20211127-164640   # run key, or content_id
    profile: opmd_teststand          # optional (filled in when the key check finds one)
    kind: note                       # note | tag
    tags: [light-leak]
    author: A. Person
    created: 2026-12-24T10:00:00Z
    ---
    Strong light leaks: the frames look lit although every source was off.

Targets are stable keys (run keys are repository-relative directories; files are content IDs),
never row ids, so a note survives re-scans, other sources and packages.

Writing (`labcatalog note`) works on any machine with a clone of the notes repo: it checks the
key against a catalog first (a served Datasette over its JSON API, a local catalog or package
file, or not at all), writes the file and optionally commits and pushes. The server that builds
the catalog pulls the repo and ingests (`labcatalog notes`): table `annotation` with full-text
search (`annotation_fts`) and an orphan flag for notes whose target the catalog does not know.
"""
from __future__ import annotations

import base64
import json
import netrc
import os
import re
import secrets
import sqlite3
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import yaml

from .identity import PROVISIONAL, is_provisional

TARGETS = ("run", "file")
KINDS = ("note", "tag")
_FRONT = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)(.*)\Z", re.S)
_SAFE = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")
FTS = "annotation_fts"


class NoteError(ValueError):
    pass


@dataclass
class Note:
    target_type: str
    target_key: str
    body: str
    kind: str = "note"
    tags: list[str] = field(default_factory=list)
    profile: str | None = None
    author: str | None = None
    created: str | None = None

    def render(self) -> str:
        front: dict[str, Any] = {"target_type": self.target_type, "target_key": self.target_key}
        if self.profile:
            front["profile"] = self.profile
        front["kind"] = self.kind
        if self.tags:
            front["tags"] = list(self.tags)
        if self.author:
            front["author"] = self.author
        if self.created:
            front["created"] = self.created
        head = yaml.safe_dump(front, sort_keys=False, allow_unicode=True, width=1000)
        return f"---\n{head}---\n{self.body.rstrip()}\n"


def target_type_of(key: str) -> str:
    """A content ID (sha256, or a provisional annex ID) names a file; anything else is a run
    key."""
    return "file" if key.startswith(("sha256:", PROVISIONAL)) else "run"


def parse_note(text: str, where: str = "note") -> Note:
    m = _FRONT.match(text)
    if not m:
        raise NoteError(f"{where}: no front matter (a '---' block at the top)")
    try:
        front = yaml.safe_load(m.group(1)) or {}
    except yaml.YAMLError as e:
        raise NoteError(f"{where}: front matter is not YAML: {e}") from None
    if not isinstance(front, dict):
        raise NoteError(f"{where}: front matter must be a mapping")
    ttype, key = front.get("target_type"), front.get("target_key")
    if ttype not in TARGETS:
        raise NoteError(f"{where}: target_type must be one of {', '.join(TARGETS)}")
    if not isinstance(key, str) or not key.strip():
        raise NoteError(f"{where}: target_key is missing")
    kind = front.get("kind", "note")
    if kind not in KINDS:
        raise NoteError(f"{where}: kind must be one of {', '.join(KINDS)}")
    tags = front.get("tags") or []
    if isinstance(tags, str):
        tags = [tags]
    if not isinstance(tags, list) or not all(isinstance(t, (str, int, float)) for t in tags):
        raise NoteError(f"{where}: tags must be a list of words")
    body = m.group(2).strip()
    if not body and kind == "note":
        raise NoteError(f"{where}: a note needs text below the front matter")
    created = front.get("created")
    return Note(ttype, key.strip(), body, kind, [str(t) for t in tags],
                front.get("profile") or None, front.get("author") or None,
                created.isoformat() if isinstance(created, datetime) else
                (str(created) if created is not None else None))


def tilde_encode(s: str) -> str:
    """Datasette's encoding of a primary key in a row URL (`/` -> `~2F`, space -> `+`)."""
    return "".join(chr(b) if b in _SAFE else "+" if b == 0x20 else f"~{b:02X}"
                   for b in s.encode("utf-8"))


# -- key checks -----------------------------------------------------------------------------

class KeyChecker(Protocol):
    def profiles_with(self, target_type: str, key: str) -> list[str]:
        """The profiles whose runs (or files) include the key; empty if none."""


class CatalogChecker:
    """Checks keys in a catalog or package file (its generated runs and files tables)."""

    def __init__(self, db: sqlite3.Connection):
        self.db = db
        self.tables = {kind: dict(db.execute(
            "SELECT profile, name FROM generated_table WHERE kind=?", (kind,)))
            for kind in ("runs", "files")}
        self.has_alias = bool(db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='content_alias'").fetchone())

    @classmethod
    def open(cls, path: Path | str) -> CatalogChecker:
        path = Path(path)
        if not path.is_file():
            raise NoteError(f"{path}: no such catalog file")
        return cls(sqlite3.connect(f"file:{path}?mode=ro", uri=True))

    def profiles_with(self, target_type: str, key: str) -> list[str]:
        kind, col = ("runs", "run_key") if target_type == "run" else ("files", "content_id")
        if kind == "files" and self.has_alias and is_provisional(key):  # hashed since?
            r = self.db.execute("SELECT content_id FROM content_alias WHERE alias=?",
                                (key,)).fetchone()
            key = r[0] if r else key
        out = []
        for prof, table in sorted(self.tables[kind].items()):
            if self.db.execute(f'SELECT 1 FROM "{table}" WHERE {col}=? LIMIT 1', (key,)).fetchone():
                out.append(prof)
        return out


class DatasetteChecker:
    """Checks keys against a served catalog through Datasette's own JSON API: the labcatalog
    block of /-/metadata.json names each profile's tables, and a row URL answers 404 when the
    key is not there. Read-only; needs no SQL permission. For a server behind a login: a token
    (LABCATALOG_TOKEN) is sent as `Authorization: Bearer`, else a user name and password for the
    host in ~/.netrc (or $NETRC; as curl -n and wget use it) as basic authentication."""

    def __init__(self, url: str, token: str | None = None, timeout: float = 20.0):
        self.url = url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.auth = f"Bearer {token}" if token else self._netrc()
        meta = self._get("/-/metadata.json")
        if meta is None:
            raise NoteError(f"{self.url}: no Datasette metadata here (/-/metadata.json)")
        self.tables: list[tuple[str, str, dict]] = []      # (database, profile, tables)
        for db, d in (meta.get("databases") or {}).items():
            block = ((d or {}).get("plugins") or {}).get("labcatalog") or {}
            for prof, t in (block.get("profiles") or {}).items():
                self.tables.append((db, prof, t))
        if not self.tables:
            raise NoteError(f"{self.url}: serves no labcatalog catalog (no profiles in its "
                            "metadata)")

    def _netrc(self) -> str | None:
        """Basic authentication from the netrc file's entry for this host, if there is one."""
        url = urllib.parse.urlsplit(self.url)
        file = Path(os.environ.get("NETRC") or Path.home() / ".netrc")
        if not url.hostname or not file.is_file():
            return None
        try:
            entry = netrc.netrc(file).hosts.get(url.hostname)   # not the file's `default` entry
        except (netrc.NetrcParseError, OSError) as e:
            raise NoteError(f"{file}: {e}") from None
        if entry is None:
            return None
        if url.scheme != "https" and url.hostname not in ("localhost", "127.0.0.1", "::1"):
            raise NoteError(f"{self.url}: not sending the password in {file} without https")
        user, _, password = entry
        return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()

    def _get(self, path: str) -> Any:
        req = urllib.request.Request(self.url + path, headers={"Accept": "application/json"})
        if self.auth:       # unredirected: never passed on to another host
            req.add_unredirected_header("Authorization", self.auth)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code == 401:
                raise NoteError(f"{self.url}: " + (
                    "the login was refused" if self.auth else
                    "needs a login: add `machine HOST login USER password PASSWORD` to ~/.netrc "
                    "(readable by you only), or set LABCATALOG_TOKEN")) from None
            raise NoteError(f"{self.url}{path}: HTTP {e.code} {e.reason}") from None
        except urllib.error.URLError as e:
            raise NoteError(f"{self.url}: cannot reach it ({e.reason})") from None

    def profiles_with(self, target_type: str, key: str) -> list[str]:
        kind = "runs" if target_type == "run" else "files"
        if kind == "files" and is_provisional(key):  # a provisional ID hashed since: its sha256
            for db in sorted({db for db, _, _ in self.tables}):
                r = self._get(f"/{urllib.parse.quote(db)}/content_alias/{tilde_encode(key)}.json"
                              "?_shape=objects")
                rows = (r or {}).get("rows") or []
                if rows:
                    key = rows[0]["content_id"]
                    break
        out = []
        for db, prof, t in self.tables:
            if t.get(kind) and self._get(f"/{urllib.parse.quote(db)}/"
                                         f"{urllib.parse.quote(t[kind])}/"
                                         f"{tilde_encode(key)}.json?_shape=objects") is not None:
                out.append(prof)
        return out


# -- writing --------------------------------------------------------------------------------

def _git(notes: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(notes), *args], capture_output=True, text=True)
    if r.returncode != 0:
        raise NoteError(f"git {' '.join(args)}: {(r.stderr or r.stdout).strip()}")
    return r.stdout.strip()


def default_author(notes: Path) -> str | None:
    try:
        name = _git(notes, "config", "user.name")
    except (NoteError, OSError):
        name = ""
    return name or os.environ.get("USER") or os.environ.get("USERNAME") or None


def note_path(notes: Path, created: datetime, body: str) -> Path:
    """notes/<year>/<YYYYmmdd-HHMMSS>-<words>-<random>.md: unique, so two people writing at once
    never edit the same file (no merge conflicts)."""
    words = "-".join(re.findall(r"[a-z0-9]+", body.lower())[:5])[:40] or "note"
    return (notes / f"{created:%Y}" /
            f"{created:%Y%m%d-%H%M%S}-{words}-{secrets.token_hex(2)}.md")


def write_note(notes: Path | str, key: str, text: str, *, tags: list[str] | None = None,
               kind: str = "note", profile: str | None = None, author: str | None = None,
               checker: KeyChecker | None = None, push: bool = False,
               now: datetime | None = None) -> Path:
    """Check the key (unless checker is None), write the note into the notes repo clone, and
    with push=True commit and push it."""
    notes = Path(notes).expanduser()
    if not notes.is_dir():
        raise NoteError(f"{notes}: no such directory (clone the notes repository first)")
    key = key.strip()
    ttype = target_type_of(key)
    if checker is not None:
        found = checker.profiles_with(ttype, key)
        if profile and profile not in found:
            found = []
        if not found:
            what = "run" if ttype == "run" else "file (content ID)"
            raise NoteError(f"no {what} {key!r} in the catalog"
                            + (f" under profile {profile}" if profile else "")
                            + "; check the key, or use --no-check to write it anyway")
        if profile is None and len(found) == 1:
            profile = found[0]
    now = now or datetime.now(UTC)
    note = Note(ttype, key, text.strip(), kind, list(tags or []), profile,
                author or default_author(notes),
                now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
    parse_note(note.render(), "the new note")          # same rules as ingest
    path = note_path(notes, now, note.body)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(note.render(), encoding="utf-8")
    if push:
        rel = str(path.relative_to(notes))
        _git(notes, "add", "--", rel)
        _git(notes, "commit", "-q", "-m", f"note on {ttype} {key}", "--", rel)
        _git(notes, "pull", "-q", "--rebase")
        _git(notes, "push", "-q")
    return path


# -- ingest ---------------------------------------------------------------------------------

@dataclass
class IngestStats:
    notes: int = 0
    orphans: list[tuple[str, str, str]] = field(default_factory=list)  # (note_id, type, key)
    invalid: list[tuple[str, str]] = field(default_factory=list)       # (path, error)
    kept: bool = False      # no note files found: the catalog's notes were left as they were


class NoteIngest:
    """Reads every note of a notes repo clone into the catalog's `annotation` table (replacing
    what was there), rebuilds the search index and flags orphans."""

    def __init__(self, db: sqlite3.Connection):
        self.db = db

    def ingest(self, notes: Path | str) -> IngestStats:
        notes = Path(notes).expanduser()
        if not notes.is_dir():
            raise NoteError(f"{notes}: no such directory")
        st = IngestStats()
        rows = []
        for path in sorted(notes.rglob("*.md")):
            rel = path.relative_to(notes).as_posix()
            if any(part.startswith(".") for part in path.relative_to(notes).parts):
                continue
            if "/" not in rel and rel.lower().startswith("readme"):
                continue
            try:
                n = parse_note(path.read_text(encoding="utf-8"), rel)
            except (NoteError, UnicodeDecodeError) as e:
                st.invalid.append((rel, str(e)))
                continue
            rows.append((rel, n.target_type, n.target_key, n.profile, n.kind,
                         json.dumps(n.tags) if n.tags else None, n.author, n.created, n.body))
        if not rows and not st.invalid:
            # an empty directory (wrong path, clone not pulled) never deletes notes, like an
            # empty scan never prunes paths
            st.kept = bool(self.db.execute("SELECT 1 FROM annotation LIMIT 1").fetchone())
            if st.kept:
                return st
        self.db.execute("DELETE FROM annotation")
        self.db.executemany(
            "INSERT INTO annotation(note_id, target_type, target_key, profile, kind, tags, "
            "author, created, body) VALUES (?,?,?,?,?,?,?,?,?)", rows)
        st.notes = len(rows)
        st.orphans = self.mark_orphans()
        rebuild_search(self.db)
        self.db.commit()
        return st

    def mark_orphans(self) -> list[tuple[str, str, str]]:
        """Flag notes whose target the catalog does not know (any profile, or the note's)."""
        checker = CatalogChecker(self.db)
        orphans, flags = [], []
        for nid, ttype, key, prof in self.db.execute(
                "SELECT note_id, target_type, target_key, profile FROM annotation").fetchall():
            found = checker.profiles_with(ttype, key)
            orphan = not found or (prof is not None and prof not in found)
            flags.append((int(orphan), nid))
            if orphan:
                orphans.append((nid, ttype, key))
        self.db.executemany("UPDATE annotation SET orphan=? WHERE note_id=?", flags)
        return orphans


def rebuild_search(db: sqlite3.Connection) -> None:
    """(Re)create the full-text index over annotation (external content: no second copy of the
    text). Datasette finds it by its content="annotation" and offers a search box."""
    db.execute(f'CREATE VIRTUAL TABLE IF NOT EXISTS {FTS} USING fts5('
               'body, tags, author, target_key, content="annotation")')
    db.execute(f"INSERT INTO {FTS}({FTS}) VALUES('rebuild')")
