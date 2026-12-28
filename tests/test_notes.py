"""Notes: the file format, `labcatalog note` (key checks, git push), ingest, pages, packages."""
import base64
import http.server
import json
import socket
import sqlite3
import subprocess
import threading
import time
from datetime import UTC, datetime

import pytest
from test_datasette_plugin import catalog, serve
from test_extract_discover import RUN

from labcatalog.cli import main
from labcatalog.notes import (
    CatalogChecker,
    DatasetteChecker,
    Note,
    NoteError,
    parse_note,
    tilde_encode,
    write_note,
)

pytestmark = pytest.mark.filterwarnings("ignore::astropy.io.fits.verify.VerifyWarning")


def test_format_round_trip_and_errors():
    n = Note("run", "a/b/run 1", "Light leaks.\n\nStrong ones.", tags=["light-leak"],
             profile="p", author="Someone", created="2026-12-24T10:00:00Z")
    assert parse_note(n.render()) == n
    with pytest.raises(NoteError, match="front matter"):
        parse_note("just text")
    with pytest.raises(NoteError, match="target_type"):
        parse_note("---\ntarget_type: exposure\ntarget_key: x\n---\ntext")
    with pytest.raises(NoteError, match="needs text"):
        parse_note("---\ntarget_type: run\ntarget_key: x\n---\n")
    assert parse_note("---\ntarget_type: run\ntarget_key: x\nkind: tag\ntags: bad-amp\n---\n"
                      ).tags == ["bad-amp"]
    assert tilde_encode("a/b c.d") == "a~2Fb+c~2Ed"


def test_write_checks_the_key_in_a_catalog_file(tmp_path):
    lc, *_ = catalog(tmp_path)
    notes = tmp_path / "notes"
    notes.mkdir()
    chk = CatalogChecker.open(lc.catalog.path)
    when = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)
    p = write_note(notes, RUN, "Run note.", tags=["t1"], checker=chk, author="A", now=when)
    assert p.parent == notes / "2026" and p.name.startswith("20261224-100000-run-note-")
    n = parse_note(p.read_text())
    assert (n.target_type, n.target_key, n.profile, n.author, n.created) == \
        ("run", RUN, "dtu_v0", "A", "2026-12-24T10:00:00Z")
    cid = lc.catalog.db.execute("SELECT content_id FROM dtu_v0__files LIMIT 1").fetchone()[0]
    assert parse_note(write_note(notes, cid, "File note.", checker=chk).read_text()) \
        .target_type == "file"
    with pytest.raises(NoteError, match="no run 'nope/run'"):
        write_note(notes, "nope/run", "x", checker=chk)
    with pytest.raises(NoteError, match="under profile other"):
        write_note(notes, RUN, "x", checker=chk, profile="other")
    write_note(notes, "nope/run", "unchecked", checker=None)          # --no-check
    assert len(list(notes.rglob("*.md"))) == 3


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def test_push_to_the_notes_repository(tmp_path):
    lc, *_ = catalog(tmp_path)
    bare, clone = tmp_path / "notes.git", tmp_path / "clone"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    _git(tmp_path, "clone", "-q", str(bare), str(clone))
    _git(clone, "config", "user.name", "Note Writer")
    _git(clone, "config", "user.email", "writer@example.invalid")
    (clone / "README.md").write_text("notes\n")
    _git(clone, "add", "README.md")
    _git(clone, "commit", "-q", "-m", "start")
    _git(clone, "push", "-q", "origin", "HEAD:main")
    assert main(["note", RUN, "Pushed note.", "--notes", str(clone), "--db",
                 str(lc.catalog.path), "--tag", "x", "--push"]) == 0
    log = subprocess.run(["git", "--git-dir", str(bare), "log", "--format=%an|%s", "main"],
                         capture_output=True, text=True, check=True).stdout
    assert log.splitlines()[0] == f"Note Writer|note on run {RUN}"
    # the server side: a fresh clone, ingested
    server = tmp_path / "server"
    _git(tmp_path, "clone", "-q", str(bare), str(server))
    st = lc.ingest_notes(server)
    assert (st.notes, st.orphans, st.invalid) == (1, [], [])      # README.md is not a note


def test_ingest_search_orphans_and_pages(tmp_path):
    lc, *_ = catalog(tmp_path)
    notes = tmp_path / "notes"
    notes.mkdir()
    db = lc.catalog.db
    cid = db.execute("SELECT content_id FROM dtu_v0__files LIMIT 1").fetchone()[0]
    write_note(notes, RUN, "Strong light leaks in this run.", tags=["light-leak"], author="A")
    write_note(notes, cid, "Amp 3 looks broken.", tags=["bad-amp"], author="B")
    write_note(notes, "gone/run", "About a run that is not catalogued.")
    (notes / "2026").mkdir(exist_ok=True)
    (notes / "2026" / "broken.md").write_text("no front matter")
    (notes / ".git").mkdir()
    (notes / ".git" / "x.md").write_text("ignored")
    st = lc.ingest_notes(notes)
    assert st.notes == 3 and [o[2] for o in st.orphans] == ["gone/run"]
    assert [p for p, _ in st.invalid] == ["2026/broken.md"]
    assert db.execute("SELECT count(*) FROM annotation_fts WHERE annotation_fts MATCH 'leaks'"
                      ).fetchone() == (1,)
    assert db.execute("SELECT count(*) FROM catalog_guide WHERE table_name='annotation'"
                      ).fetchone()[0] >= 1
    get = serve(lc)
    from datasette.utils import tilde_encode as te
    run = get(f"/cat/dtu_v0__runs/{te(RUN)}")
    assert "Strong light leaks" in run and "Amp 3 looks broken" in run   # its file's note too
    assert "labcatalog note" in run and "--catalog-url http://localhost" in run
    page = get(f"/cat/dtu_v0__files/{te(cid)}")
    assert "Amp 3 looks broken" in page and "on its run" in page and "Tiled" not in page
    table = get("/cat/annotation?_search=broken")
    assert "Amp 3 looks broken" in table
    # a note written against a provisional ID (before the file was hashed) follows its alias
    alias = "annex:MD5-s10--0123456789abcdef0123456789abcdef"
    db.execute("INSERT INTO content_alias VALUES (?, ?, '2026-12-24')", (alias, cid))
    db.commit()
    write_note(notes, alias, "Noted before the fetch.", author="C")
    st = lc.ingest_notes(notes)
    assert st.notes == 4 and [o[2] for o in st.orphans] == ["gone/run"]
    assert CatalogChecker(db).profiles_with("file", alias) == ["dtu_v0"]
    get = serve(lc)
    assert "Noted before the fetch" in get(f"/cat/dtu_v0__files/{te(cid)}")
    assert "Noted before the fetch" in get(f"/cat/dtu_v0__runs/{te(RUN)}")
    db.execute("DELETE FROM content_alias")
    for p in notes.rglob("*.md"):
        if "before the fetch" in p.read_text():
            p.unlink()
    lc.ingest_notes(notes)
    # an empty directory never deletes notes; removing a note file does
    empty = tmp_path / "empty"
    empty.mkdir()
    assert lc.ingest_notes(empty).kept
    assert db.execute("SELECT count(*) FROM annotation").fetchone() == (3,)
    (notes / "2026" / "broken.md").unlink()
    for p in notes.rglob("*.md"):
        if "not catalogued" in p.read_text():
            p.unlink()
    assert lc.ingest_notes(notes).notes == 2
    # a run that leaves the catalog orphans its notes at the next resolve
    db.execute("UPDATE annotation SET target_key='moved/run' WHERE target_type='run'")
    db.commit()
    lc.resolve()
    assert db.execute("SELECT note_id FROM annotation WHERE orphan=1").fetchall() != []


def test_notes_in_a_slim_package(tmp_path):
    lc, *_ = catalog(tmp_path)
    notes = tmp_path / "notes"
    notes.mkdir()
    write_note(notes, RUN, "Packaged note about leaks.")
    lc.ingest_notes(notes)
    lc.package(tmp_path / "pkg", "dtu")
    c = sqlite3.connect(tmp_path / "pkg" / "dtu.db")
    assert c.execute("SELECT count(*) FROM annotation_fts WHERE annotation_fts MATCH 'leaks'"
                     ).fetchone() == (1,)
    # the package checks keys too (--db)
    assert CatalogChecker.open(tmp_path / "pkg" / "dtu.db").profiles_with("run", RUN) == ["dtu_v0"]


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_check_against_a_served_catalog(tmp_path):
    """--catalog-url: Datasette's own JSON API (metadata + row URLs), over real HTTP."""
    import uvicorn
    from datasette.app import Datasette

    from labcatalog.browse import DatasetteMetadata
    lc, *_ = catalog(tmp_path)
    md = DatasetteMetadata(lc.catalog, lc.profiles).build("cat")
    ds = Datasette([str(lc.catalog.path)], metadata=md, settings={"allow_sql": False})
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(ds.app(), host="127.0.0.1", port=port,
                                           log_level="error"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        chk = DatasetteChecker(f"http://127.0.0.1:{port}/")
        assert chk.profiles_with("run", RUN) == ["dtu_v0"]
        assert chk.profiles_with("run", "nope/run") == []
        cid = lc.catalog.db.execute("SELECT content_id FROM dtu_v0__files LIMIT 1").fetchone()[0]
        assert chk.profiles_with("file", cid) == ["dtu_v0"]
        notes = tmp_path / "notes"
        notes.mkdir()
        assert main(["note", RUN, "Via HTTP.", "--notes", str(notes), "--catalog-url",
                     f"http://127.0.0.1:{port}"]) == 0
        assert main(["note", "nope/run", "x", "--notes", str(notes), "--catalog-url",
                     f"http://127.0.0.1:{port}"]) == 2
        with pytest.raises(NoteError, match="cannot reach"):
            DatasetteChecker(f"http://127.0.0.1:{_free_port()}/")
    finally:
        server.should_exit = True
        th.join(5)


class _Login(http.server.BaseHTTPRequestHandler):
    """A served catalog's metadata behind basic authentication; /moved redirects elsewhere."""
    seen: list = []
    target = ""

    def do_GET(self):
        auth = self.headers.get("Authorization")
        self.seen.append((self.server.server_port, self.path, auth))
        if self.path.startswith("/moved"):
            self.send_response(302)
            self.send_header("Location", self.target)
        elif auth == "Basic " + base64.b64encode(b"alice:p w:1").decode():
            self.send_response(200)
        else:
            self.send_response(401)
        self.end_headers()
        self.wfile.write(json.dumps({"databases": {"d": {"plugins": {"labcatalog": {
            "profiles": {"p": {"runs": "p__runs"}}}}}}}).encode())

    def log_message(self, *a):
        pass


def test_login_from_netrc(tmp_path, monkeypatch):
    servers = [http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Login) for _ in range(2)]
    for s in servers:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    a, b = (s.server_port for s in servers)
    monkeypatch.setattr(_Login, "seen", [])
    monkeypatch.setattr(_Login, "target", f"http://localhost:{b}/-/metadata.json")
    rc = tmp_path / "netrc"
    monkeypatch.setenv("NETRC", str(rc))
    try:
        with pytest.raises(NoteError, match="needs a login: add `machine"):
            DatasetteChecker(f"http://127.0.0.1:{a}")
        rc.write_text('machine 127.0.0.1 login alice password "p w:1"\n')
        rc.chmod(0o600)
        assert DatasetteChecker(f"http://127.0.0.1:{a}").tables == [("d", "p", {"runs": "p__runs"})]
        # a redirect to another host does not get the password
        with pytest.raises(NoteError, match="refused"):
            DatasetteChecker(f"http://127.0.0.1:{a}/moved")
        assert [auth for port, _, auth in _Login.seen if port == b] == [None]
        with pytest.raises(NoteError, match="refused"):
            DatasetteChecker(f"http://127.0.0.1:{a}", token="t")       # a token comes first
        assert _Login.seen[-1][2] == "Bearer t"
        rc.write_text("machine lab.example login alice password x\n")
        n = len(_Login.seen)
        with pytest.raises(NoteError, match="without https"):
            DatasetteChecker("http://lab.example")
        assert len(_Login.seen) == n
    finally:
        for s in servers:
            s.shutdown()
            s.server_close()
