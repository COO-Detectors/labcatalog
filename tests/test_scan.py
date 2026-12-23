import hashlib
import os
from pathlib import Path

import pytest

from labcatalog import LabCatalog, ProfileSet, SourceConfig
from labcatalog.config import Profile
from labcatalog.identity import parse_annex_key

PROFILES = Path(__file__).parent.parent / "profiles"
TS = "2026-10-07T200912.224"


RUN = "PTC/SCI/20261007-200849"  # DTU layout: <testtype>/<fp>/<run>/; the profile matches on it


def make_dtu(root: Path, slots=range(1, 9), levels=(0.0, 0.5), skip=None, run=RUN) -> Path:
    """DTU-named files in root/<run>; returns the run directory."""
    d = root / run
    d.mkdir(parents=True, exist_ok=True)
    for s in slots:
        for rep in range(2):
            (d / f"DTU_DT-SCI_{s}_bias_{rep}_{TS}.fits").write_bytes(b"b%d%d" % (s, rep))
        for lv in levels:
            for rep in range(2):
                name = f"DTU_DT-SCI_{s}_flat_{lv:.3f}_{rep}_{TS}.fits"
                if skip and (s, name) == skip:
                    continue
                (d / name).write_bytes(f"f{s}{lv}{rep}".encode())
    (d / "metadata.yml").write_text("a: 1\n")
    return d


def lab(profiles=True) -> LabCatalog:
    return LabCatalog(":memory:", profiles=ProfileSet.load(PROFILES if profiles else None))


def posix(root, id="lab", **identity) -> SourceConfig:
    return SourceConfig(id=id, type="posix", root=Path(root), identity=identity)


def count(lc, table) -> int:
    return lc.catalog.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def test_parse_filenames():
    p = ProfileSet.load(PROFILES)["dtu_ptc_v0"]
    flat = p.parse_filename(f"DTU_DT-SCI_3_flat_1.030_1_{TS}.fits")
    assert flat["slot"] == 3 and flat["level"] == 1.03 and flat["rep"] == 1
    assert flat["imtype"] == "flat"
    bias = p.parse_filename(f"sub/DTU_DT-SCI_7_bias_4_{TS}.fits")
    assert bias["imtype"] == "bias" and "level" not in bias
    assert p.parse_filename("metadata.yml") is None


def test_extends_merges():
    p = ProfileSet.load(PROFILES)["dtu_ptc_v0"]
    assert "fields" in p.config  # inherited from archon_base, through dtu_base
    assert p.extends == "dtu_base"
    assert p.complete_by == "slot"  # from dtu_base, merged with the PTC's own grouping
    assert p.grouping["test_run"] == {"rule": "one_directory", "type": "ptc"}
    assert len(p.patterns) == 2  # filename patterns from dtu_base
    assert not ProfileSet.load(PROFILES)["dtu_base"].matches(f"{RUN}/DTU_DT-SCI_1_bias_0_{TS}.fits")


def test_ptc_and_superflat_are_told_apart_by_directory(tmp_path):
    """Same filenames in both test types: the directory decides, and never both."""
    root = tmp_path / "repo" / "DTU_fullfp_bringup"
    make_dtu(root, slots=[1], levels=(1.5,))
    make_dtu(root, slots=[1], levels=(0.8,), run="sflat_SCI_FAR_RED/20261217-105726")
    make_dtu(root, slots=[1], levels=(), run="dark/SCI/20260527-155859")  # no profile yet
    lc = lab()
    st = lc.scan(posix(root, pending_ok=True))
    assert st.overlaps == []
    got = dict(lc.catalog.db.execute(
        "SELECT rel_path, profile FROM file_path WHERE rel_path LIKE '%_1_flat_%'"))
    assert got == {f"{RUN}/DTU_DT-SCI_1_flat_1.500_0_{TS}.fits": "dtu_ptc_v0",
                   f"{RUN}/DTU_DT-SCI_1_flat_1.500_1_{TS}.fits": "dtu_ptc_v0",
                   f"sflat_SCI_FAR_RED/20261217-105726/DTU_DT-SCI_1_flat_0.800_0_{TS}.fits": "dtu_sflat_v0",
                   f"sflat_SCI_FAR_RED/20261217-105726/DTU_DT-SCI_1_flat_0.800_1_{TS}.fits": "dtu_sflat_v0"}
    assert lc.catalog.db.execute(
        "SELECT COUNT(*) FROM file_path WHERE rel_path LIKE 'dark/%' AND profile IS NULL").fetchone()[0] == 3


def test_annex_rel_paths_are_repo_relative(tmp_path):
    """Scanning one run of an annex repo still gives paths from the repo top, so profiles that
    match on the test-type directory work whatever root was given."""
    repo = tmp_path / "annex"
    (repo / ".git" / "annex" / "objects").mkdir(parents=True)
    run = make_dtu(repo / "DTU_fullfp_bringup", slots=[1], levels=(),
                   run="sflat_SCI_FAR_RED/20261217-105726")
    lc = lab()
    src = SourceConfig(id="nas", type="annex", root=run, identity={"pending_ok": False})
    st = lc.scan(src)
    assert st.matched == 2
    rels = {r[0] for r in lc.catalog.db.execute("SELECT rel_path FROM file_path WHERE profile=?",
                                                ("dtu_sflat_v0",))}
    assert rels == {f"DTU_fullfp_bringup/sflat_SCI_FAR_RED/20261217-105726/DTU_DT-SCI_1_bias_{r}_{TS}.fits"
                    for r in (0, 1)}
    with lc.backend(src).open(sorted(rels)[0]) as f:  # opened through the repo top
        assert f.read() == b"b10"


def test_annex_key_parsing():
    h = "a" * 64
    assert parse_annex_key(f"SHA256E-s1234--{h}.fits") == (f"sha256:{h}", 1234)
    assert parse_annex_key(f"SHA256-s9--{h}") == (f"sha256:{h}", 9)
    assert parse_annex_key("MD5E-s5--" + "b" * 32 + ".fits") is None
    assert parse_annex_key("URL--http&c%%example") is None


def test_posix_scan_and_hashing(tmp_path):
    root = tmp_path / "dtu"
    make_dtu(root)
    lc = lab()
    src = posix(root, strategy="compute", pending_ok=False)
    st = lc.scan(src)
    assert st.files == 8 * (2 + 4) + 1
    assert st.unmatched == 1  # metadata.yml has no filename pattern
    assert st.pending_hash == 0
    cid = lc.catalog.db.execute(
        "SELECT content_id FROM file_path WHERE rel_path LIKE '%_1_bias_0_%'").fetchone()[0]
    assert cid == "sha256:" + hashlib.sha256(b"b10").hexdigest()
    assert lc.completeness(src) == []


def test_pending_hash(tmp_path):
    root = tmp_path / "dtu"
    make_dtu(root, slots=[1])
    lc = lab()
    st = lc.scan(posix(root, pending_ok=True))
    assert st.pending_hash == st.files
    assert count(lc, "file_content") == 0


def test_completeness_flags_missing_file(tmp_path):
    root = tmp_path / "dtu"
    make_dtu(root, skip=(5, f"DTU_DT-SCI_5_flat_0.500_1_{TS}.fits"))
    lc = lab()
    src = posix(root, pending_ok=False)
    lc.scan(src)
    assert lc.completeness(src) == [f"dtu_ptc_v0: {RUN}: slot 5: 5 files (expected 6)"]
    # no profile, no instrument assumptions
    assert lc.catalog.completeness(src.id, ProfileSet()) == []


def test_same_content_two_sources_share_id(tmp_path):
    """Migration: identical bytes at two sources give one file_content row, two locations."""
    a, b = tmp_path / "a", tmp_path / "b"
    make_dtu(a, slots=[1]); make_dtu(b, slots=[1])
    lc = lab()
    for sid, r in (("a", a), ("b", b)):
        lc.scan(posix(r, id=sid, pending_ok=False))
    n_content, n_paths, n_loc = (count(lc, t) for t in ("file_content", "file_path", "location"))
    assert n_paths == 2 * n_content and n_loc == n_paths


def test_overlapping_profiles_are_reported(tmp_path):
    root = tmp_path / "dtu"
    make_dtu(root, slots=[1], levels=())
    a = Profile.from_dict({"profile": "a", "match": {"rel_path_regex": "bias"}})
    b = Profile.from_dict({"profile": "b", "match": {"rel_path_regex": "DTU"}})
    lc = LabCatalog(":memory:", profiles=ProfileSet({"a": a, "b": b}))
    st = lc.scan(posix(root, pending_ok=True))
    assert len(st.overlaps) == 2 and st.overlaps[0][1] == ["a", "b"]
    assert st.matched == 0  # never silently resolved


def test_unknown_source_type():
    with pytest.raises(ValueError, match="unknown source type"):
        lab().backend(SourceConfig(id="x", type="s3", root=Path(".")))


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

    lc = lab()
    st = lc.scan(SourceConfig(id="nas", type="annex", root=repo, identity={"pending_ok": True}))
    assert st.files == 2 and st.pending_hash == 0  # IDs come from keys, no hashing
    ids = {r[0] for r in lc.catalog.db.execute("SELECT content_id FROM file_path")}
    assert ids == {f"sha256:{h}", f"sha256:{h2}"}
    # same bytes hashed by the posix backend match the annex-derived ID
    assert f"sha256:{hashlib.sha256(b'payload').hexdigest()}" in ids


def test_completeness_is_per_run(tmp_path):
    """A gap in one run must not be hidden by a different gap in another run."""
    root = tmp_path / "data"
    gaps = {("runA", 1, 1), ("runB", 2, 1)}
    for run in ("runA", "runB"):
        d = root / "PTC" / "SCI" / run
        d.mkdir(parents=True)
        for s in (1, 2):
            for rep in range(2):
                if (run, s, rep) not in gaps:
                    (d / f"DTU_DT-SCI_{s}_bias_{rep}_{TS}.fits").write_bytes(
                        f"{run}{s}{rep}".encode())
    lc = lab()
    src = posix(root, pending_ok=True)
    lc.scan(src)
    assert lc.completeness(src) == ["dtu_ptc_v0: PTC/SCI/runA: slot 1: 1 files (expected 2)",
                                    "dtu_ptc_v0: PTC/SCI/runB: slot 2: 1 files (expected 2)"]


def test_rescan_prunes_and_supersedes(tmp_path):
    root = tmp_path / "dtu"
    run = make_dtu(root, slots=[1], levels=())
    changed = run / f"DTU_DT-SCI_1_bias_0_{TS}.fits"
    gone = run / f"DTU_DT-SCI_1_bias_1_{TS}.fits"
    changed_rel = f"{RUN}/{changed.name}"
    lc = lab()
    src = posix(root, pending_ok=False)
    lc.scan(src)
    old = lc.catalog.db.execute("SELECT content_id FROM file_path WHERE rel_path=?",
                                (changed_rel,)).fetchone()[0]
    gone.unlink()
    changed.write_bytes(b"new bytes")
    st = lc.scan(src)
    assert st.removed == 1
    paths = {r[0] for r in lc.catalog.db.execute("SELECT rel_path FROM file_path")}
    assert f"{RUN}/{gone.name}" not in paths and changed_rel in paths
    # every location points at content some current path holds, at a path that exists
    assert lc.catalog.db.execute(
        "SELECT COUNT(*) FROM location l LEFT JOIN file_path p ON p.source_id=l.source_id "
        "AND p.content_id=l.content_id AND p.rel_path=l.uri WHERE p.rel_path IS NULL").fetchone()[0] == 0
    assert lc.catalog.db.execute("SELECT rel_path, content_id FROM superseded").fetchall() == [
        (changed_rel, old)]


def test_touched_unchanged_file_is_not_superseded(tmp_path):
    root = tmp_path / "dtu"
    f = make_dtu(root, slots=[1], levels=()) / f"DTU_DT-SCI_1_bias_0_{TS}.fits"
    lc = lab()
    src = posix(root, pending_ok=False)
    lc.scan(src)
    os.utime(f, (1, 1))  # same bytes, new mtime
    lc.scan(posix(root, pending_ok=True))  # pending: the id is cleared until re-hashed
    assert count(lc, "superseded") == 1
    lc.scan(src)  # hashed again: same content, so not superseded after all
    assert count(lc, "superseded") == 0


def test_empty_or_missing_root_does_not_wipe(tmp_path):
    root = tmp_path / "dtu"
    make_dtu(root, slots=[1], levels=())
    lc = lab()
    lc.scan(posix(root, pending_ok=True))
    n = count(lc, "file_path")
    with pytest.raises(FileNotFoundError):
        lc.scan(posix(tmp_path / "unmounted", id="lab", pending_ok=True))
    assert count(lc, "file_path") == n


def test_posix_dangling_symlink(tmp_path):
    root = tmp_path / "p"
    root.mkdir()
    (root / "a.fits").write_bytes(b"x")
    try:
        os.symlink(root / "gone", root / "dangling")
    except OSError:
        pytest.skip("cannot create symlinks here")
    (root / ".git").mkdir()
    (root / ".git" / "HEAD").write_text("ref")
    lc = lab()
    st = lc.scan(posix(root, pending_ok=False))
    assert st.files == 2 and st.no_content == 1  # .git skipped, dangling listed without content
    rows = dict(lc.catalog.db.execute("SELECT rel_path, content_id FROM file_path"))
    assert rows["dangling"] is None and rows["a.fits"].startswith("sha256:")


def test_annex_plain_symlink_is_a_file(tmp_path):
    repo = tmp_path / "annex"
    (repo / ".git" / "annex" / "objects").mkdir(parents=True)
    (repo / "real.txt").write_text("hello")
    try:
        os.symlink("real.txt", repo / "alias.txt")
    except OSError:
        pytest.skip("cannot create symlinks here")
    lc = lab()
    lc.scan(SourceConfig(id="nas", type="annex", root=repo, identity={"pending_ok": False}))
    rows = {r[0]: r[1:] for r in lc.catalog.db.execute("SELECT rel_path, size, content_id FROM file_path")}
    h = "sha256:" + hashlib.sha256(b"hello").hexdigest()
    assert rows["alias.txt"] == (5, h) and rows["real.txt"] == (5, h)
