"""Provisional content IDs for unhashed git-annex checksum keys (MD5E, SHA1, ...): files are
catalogued and resolved before their bytes are read, then rekeyed to sha256 with an alias."""
import hashlib
import shutil

import pytest

from labcatalog.config import SourceConfig
from labcatalog.identity import is_provisional, provisional_id
from labcatalog.notes import CatalogChecker, NoteIngest, target_type_of

from test_extract_discover import RUN, TS, dtu_primary, fits_bytes, lab, posix

pytestmark = pytest.mark.filterwarnings("ignore::astropy.io.fits.verify.VerifyWarning")

NAME = f"DTU_DT-SCI_1_flat_1.000_0_{TS}.fits"
REL = f"{RUN}/{NAME}"


def test_provisional_ids_name_checksum_keys_only():
    h = "6b32d70a11b635a85e0340c50ba89053"
    assert provisional_id(f"MD5E-s10--{h}.fits") == f"annex:MD5-s10--{h}"
    assert provisional_id(f"MD5-s10--{h}") == f"annex:MD5-s10--{h}"   # E and extension ignored
    assert provisional_id("SHA1E-s5--0123abcd.fits.fz") == "annex:SHA1-s5--0123abcd"
    assert provisional_id("WORM-s5-m1700000000--foo.fits") is None     # names no content
    assert provisional_id("URL--http://example.org/x") is None
    assert provisional_id(f"MD5E-s10-S5-C1--{h}.fits") is None         # a chunk key
    assert is_provisional(f"annex:MD5-s10--{h}") and not is_provisional("sha256:ab")
    assert target_type_of(f"annex:MD5-s10--{h}") == "file"


def annex_repo(tmp_path, content: bytes):
    """A locked annex file as link text (core.symlinks=false), content not fetched yet."""
    repo = tmp_path / "annex"
    key = f"MD5E-s{len(content)}--{hashlib.md5(content).hexdigest()}.fits"
    obj = repo / ".git" / "annex" / "objects" / "qW" / "J0" / key / key
    obj.parent.mkdir(parents=True)
    (repo / RUN).mkdir(parents=True)
    (repo / REL).write_bytes(f"../../../../.git/annex/objects/qW/J0/{key}/{key}".encode())
    return repo, obj


def setup(tmp_path, compute=True):
    content = fits_bytes(dtu_primary(1, "flat", 1.0, 0, 3))
    repo, obj = annex_repo(tmp_path, content)
    ident = {"pending_ok": True, **({"on_other_backend": "compute"} if compute else {})}
    src = SourceConfig(id="nas", type="annex", root=repo, identity=ident)
    real = "sha256:" + hashlib.sha256(content).hexdigest()
    prov = f"annex:MD5-s{len(content)}--{hashlib.md5(content).hexdigest()}"
    return lab(tmp_path), src, obj, content, real, prov


def one(lc, sql, *args):
    return lc.catalog.db.execute(sql, args).fetchone()


def test_unfetched_file_is_resolved_under_its_provisional_id(tmp_path):
    lc, src, obj, content, real, prov = setup(tmp_path)
    st = lc.scan(src)
    assert st.provisional == 1 and st.pending_hash == 0
    assert one(lc, "SELECT content_id FROM file_path WHERE rel_path=?", REL) == (prov,)
    assert lc.extract(src).absent == 1
    rs = lc.resolve()
    assert rs.resolved == 1 and rs.headerless == 1
    row = one(lc, "SELECT content_id, has_headers, slot FROM dtu_v0__files")
    assert row == (prov, 0, 1)         # in the tables from its path, before any read


@pytest.mark.parametrize("compute", [True, False])
def test_reading_the_bytes_rekeys_to_sha256(tmp_path, compute):
    """Fetched later: scan (compute) or extract (no compute) hashes it; the provisional ID is
    replaced everywhere and kept as an alias, and resolve re-resolves it with headers."""
    lc, src, obj, content, real, prov = setup(tmp_path, compute)
    lc.scan(src)
    lc.extract(src)
    lc.resolve()
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "n.md").write_text(f"---\ntarget_type: file\ntarget_key: {prov}\nkind: note\n"
                                "---\nwritten before the file was fetched\n")
    lc.ingest_notes(notes)

    obj.write_bytes(content)                 # git annex get
    lc.scan(src)
    ex = lc.extract(src)
    assert ex.extracted == 1
    assert one(lc, "SELECT content_id FROM file_path WHERE rel_path=?", REL) == (real,)
    assert one(lc, "SELECT content_id FROM content_alias WHERE alias=?", prov) == (real,)
    assert one(lc, "SELECT COUNT(*) FROM file_content WHERE content_id=?", prov) == (0,)
    assert one(lc, "SELECT COUNT(*) FROM location WHERE content_id=?", real) == (1,)
    assert one(lc, "SELECT COUNT(*) FROM superseded") == (0,)    # same bytes: not a new file
    rs = lc.resolve()
    assert rs.resolved == 1
    assert lc.catalog.db.execute(
        "SELECT content_id, has_headers FROM dtu_v0__files").fetchall() == [(real, 1)]
    assert one(lc, "SELECT COUNT(*) FROM resolution WHERE content_id=?", prov) == (0,)
    # the note written against the provisional ID still finds its file
    assert CatalogChecker(lc.catalog.db).profiles_with("file", prov) == ["dtu_v0"]
    assert NoteIngest(lc.catalog.db).mark_orphans() == []
    assert [str(p) for p in lc.locator([src]).locations(prov)] != []
    # a later scan sees the provisional key again (e.g. content dropped): the alias keeps the
    # real ID, nothing is superseded
    obj.unlink()
    lc.scan(src)
    assert one(lc, "SELECT content_id FROM file_path WHERE rel_path=?", REL) == (real,)
    assert one(lc, "SELECT COUNT(*) FROM superseded") == (0,)


def test_rekey_merges_with_content_hashed_at_another_source(tmp_path):
    lc, src, obj, content, real, prov = setup(tmp_path)
    lab_root = tmp_path / "labdisk"
    (lab_root / RUN).mkdir(parents=True)
    (lab_root / REL).write_bytes(content)
    lc.scan(src)
    lc.scan(posix(lab_root))
    lc.extract(posix(lab_root))              # the lab copy is hashed: sha256 known
    obj.write_bytes(content)
    lc.scan(src)                             # the annex copy is hashed: merged, not doubled
    assert one(lc, "SELECT COUNT(*) FROM file_content WHERE content_id IN (?, ?)",
               real, prov) == (1,)
    assert lc.catalog.db.execute("SELECT source_id FROM location WHERE content_id=? "
                                 "ORDER BY 1", (real,)).fetchall() == [("lab",), ("nas",)]


def test_provisional_ids_can_be_turned_off(tmp_path):
    lc, src, obj, content, real, prov = setup(tmp_path)
    src.identity["provisional"] = False
    st = lc.scan(src)
    assert st.provisional == 0 and st.pending_hash == 1
    assert one(lc, "SELECT content_id FROM file_path WHERE rel_path=?", REL) == (None,)
    shutil.rmtree(tmp_path / "annex")
