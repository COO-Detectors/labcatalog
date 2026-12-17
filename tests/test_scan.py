import hashlib
import json
import os
from pathlib import Path

import pytest

from labcatalog.identity import parse_annex_key
from labcatalog.profiles import load_profiles, parse_filename
from labcatalog.scan import completeness, open_db, scan_source

PROFILES = Path(__file__).parent.parent / "profiles"
TS = "2026-10-07T200912.224"


def make_dtu(root: Path, slots=range(1, 9), levels=(0.0, 0.5), skip=None):
    root.mkdir(parents=True, exist_ok=True)
    for s in slots:
        for rep in range(2):
            (root / f"DTU_DT-SCI_{s}_bias_{rep}_{TS}.fits").write_bytes(b"b%d%d" % (s, rep))
        for lv in levels:
            for rep in range(2):
                name = f"DTU_DT-SCI_{s}_flat_{lv:.3f}_{rep}_{TS}.fits"
                if skip and (s, name) == skip:
                    continue
                (root / name).write_bytes(f"f{s}{lv}{rep}".encode())
    (root / "metadata.yml").write_text("a: 1\n")


def test_parse_filenames():
    profs = load_profiles(PROFILES)
    p = profs["dtu_ptc_v0"]
    flat = parse_filename(p, f"DTU_DT-SCI_3_flat_1.030_1_{TS}.fits")
    assert flat["slot"] == 3 and flat["level"] == 1.03 and flat["rep"] == 1
    assert flat["imtype"] == "flat"
    bias = parse_filename(p, f"sub/DTU_DT-SCI_7_bias_4_{TS}.fits")
    assert bias["imtype"] == "bias" and "level" not in bias
    assert parse_filename(p, "metadata.yml") is None


def test_extends_merges():
    profs = load_profiles(PROFILES)
    assert "fields" in profs["dtu_ptc_v0"]  # inherited from archon_base


def test_annex_key_parsing():
    h = "a" * 64
    assert parse_annex_key(f"SHA256E-s1234--{h}.fits") == (f"sha256:{h}", 1234)
    assert parse_annex_key(f"SHA256-s9--{h}") == (f"sha256:{h}", 9)
    assert parse_annex_key("MD5E-s5--" + "b" * 32 + ".fits") is None
    assert parse_annex_key("URL--http&c%%example") is None


def test_posix_scan_and_hashing(tmp_path):
    root = tmp_path / "dtu"
    make_dtu(root)
    profs = load_profiles(PROFILES)
    db = open_db(":memory:")
    cfg = {"id": "lab", "type": "posix", "root": str(root),
           "identity": {"strategy": "compute", "pending_ok": False}}
    st = scan_source(cfg, profs, db)
    assert st["files"] == 8 * (2 + 4) + 1
    assert st["unmatched"] == 1  # metadata.yml has no filename pattern
    assert st["pending_hash"] == 0
    cid = db.execute("SELECT content_id FROM file_path WHERE rel_path LIKE '%_1_bias_0_%'").fetchone()[0]
    assert cid == "sha256:" + hashlib.sha256(b"b10").hexdigest()
    assert completeness(db, "lab", profs) == []


def test_pending_hash(tmp_path):
    root = tmp_path / "dtu"
    make_dtu(root, slots=[1])
    db = open_db(":memory:")
    cfg = {"id": "lab", "type": "posix", "root": str(root),
           "identity": {"pending_ok": True}}
    st = scan_source(cfg, load_profiles(PROFILES), db)
    assert st["pending_hash"] == st["files"]
    assert db.execute("SELECT COUNT(*) FROM file_content").fetchone()[0] == 0


def test_completeness_flags_missing_file(tmp_path):
    root = tmp_path / "dtu"
    make_dtu(root, skip=(5, f"DTU_DT-SCI_5_flat_0.500_1_{TS}.fits"))
    db = open_db(":memory:")
    cfg = {"id": "lab", "type": "posix", "root": str(root), "identity": {"pending_ok": False}}
    profs = load_profiles(PROFILES)
    scan_source(cfg, profs, db)
    assert completeness(db, "lab", profs) == ["dtu_ptc_v0: slot 5: 5 files (expected 6)"]
    assert completeness(db, "lab", {}) == []  # no profile, no instrument assumptions


def test_same_content_two_sources_share_id(tmp_path):
    """Migration: identical bytes at two sources give one file_content row, two locations."""
    a, b = tmp_path / "a", tmp_path / "b"
    make_dtu(a, slots=[1]); make_dtu(b, slots=[1])
    db = open_db(":memory:")
    profs = load_profiles(PROFILES)
    for sid, r in (("a", a), ("b", b)):
        scan_source({"id": sid, "type": "posix", "root": str(r),
                     "identity": {"pending_ok": False}}, profs, db)
    n_content = db.execute("SELECT COUNT(*) FROM file_content").fetchone()[0]
    n_paths = db.execute("SELECT COUNT(*) FROM file_path").fetchone()[0]
    n_loc = db.execute("SELECT COUNT(*) FROM location").fetchone()[0]
    assert n_paths == 2 * n_content and n_loc == n_paths


def test_annex_symlinks(tmp_path):
    repo = tmp_path / "annex"
    objdir = repo / ".git" / "annex" / "objects" / "xx"
    objdir.mkdir(parents=True)
    h = hashlib.sha256(b"payload").hexdigest()
    key = f"SHA256E-s7--{h}.fits"
    (objdir / key).write_bytes(b"payload")
    present = repo / f"DTU_DT-SCI_1_bias_0_{TS}.fits"
    try:
        os.symlink(objdir / key, present)
    except OSError:  # Windows without symlink privilege; link-text form is tested elsewhere
        pytest.skip("cannot create symlinks here")
    h2 = "c" * 64  # content not fetched: dangling symlink
    missing = repo / f"DTU_DT-SCI_2_bias_0_{TS}.fits"
    os.symlink(repo / ".git" / "annex" / "objects" / "yy" / f"SHA256E-s9--{h2}.fits", missing)

    db = open_db(":memory:")
    cfg = {"id": "nas", "type": "annex", "root": str(repo), "identity": {"pending_ok": True}}
    st = scan_source(cfg, load_profiles(PROFILES), db)
    assert st["files"] == 2 and st["pending_hash"] == 0  # IDs come from keys, no hashing
    ids = {r[0] for r in db.execute("SELECT content_id FROM file_path")}
    assert ids == {f"sha256:{h}", f"sha256:{h2}"}
    # same bytes hashed by the posix backend match the annex-derived ID
    assert f"sha256:{hashlib.sha256(b'payload').hexdigest()}" in ids
