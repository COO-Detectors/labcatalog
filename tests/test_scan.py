import hashlib
import json
import os
from pathlib import Path

import pytest

from labcatalog import LabCatalog, ProfileSet, SourceConfig
from labcatalog.config import Profile
from labcatalog.identity import parse_annex_key

PROFILES = Path(__file__).parent.parent / "profiles"
TS = "2026-10-07T200912.224"


RUN = "DTU_fullfp_bringup/PTC/SCI/20261007-200849"  # <campaign>/<testtype>/<fp>/<run>/, as dtu_v0 expects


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


CAMP = "DTU_fullfp_bringup"
SFLAT = f"{CAMP}/sflat_SCI_FAR_RED/20261217-105726"


@pytest.mark.parametrize("rel, want", [
    (f"{RUN}/DTU_DT-SCI_3_flat_1.030_1_{TS}.fits",
     {"campaign": CAMP, "test_type": "ptc", "fp": "SCI", "slot": 3, "imtype": "flat",
      "level": 1.03, "rep": 1}),
    (f"{SFLAT}/DTU_DT-SCI_7_bias_4_{TS}.fits",
     {"test_type": "superflat", "led": "FAR_RED", "fp": "SCI", "imtype": "bias", "rep": 4}),
    (f"{CAMP}/flat/VBBsweep/SCI/20260601-120000/DTU_DT-SCI_2_flat_VBB-30.0_1.000_0_{TS}.fits",
     {"test_type": "flat", "subtest": "VBBsweep", "vbb": -30.0, "level": 1.0, "rep": 0}),
    (f"DTU_singledet_acceptance/dark/Tsweep/SCI/20251017-124812/DTU_DT-SCI_2_darkbin5x5_T150_450.000_0_{TS}.fits",
     {"test_type": "dark", "subtest": "Tsweep", "imtype": "dark", "binning": "5x5",
      "temp_tag": 150.0, "level": 450.0}),
    (f"{CAMP}/TDI/IPhisweep/SCI/20260601-120000/DTU_DT-SCI_1_TDIbias128_VIPhi2.5_3_{TS}.fits",
     {"test_type": "tdi", "mode": "TDI", "imtype": "bias", "tdi_n": 128, "viphi": 2.5}),
    (f"{CAMP}/TDI/IPhisweep/SCI/20260601-120000/DTU_DT-SCI_1_TDI128_VIPhi2.5_3_{TS}.fits",
     {"mode": "TDI", "imtype": "image"}),  # derive default: no "bias" in the name
    (f"{CAMP}/VCHO/SCI/20260601-120000/DTU_DT-SCI_4_VCHOBias_VRD12.0_VOG-2.0_0_{TS}.fits",
     {"test_type": "vcho", "imtype": "bias", "vrd": 12.0, "vog": -2.0}),  # map Bias -> bias
    (f"{CAMP}/bintest/SCI/20260722-140543/DTU_DT-SCI_1_TDCser2dump_0.500_0_{TS}.fits",
     {"test_type": "bintest", "mode": "TDCser", "mode_n": 2, "dump": "dump", "level": 0.5}),
    (f"{CAMP}/manual/bias_image_with_grounding/DTU_DT-SCI_1_bias_VBB-50.0_0_{TS}.fits",
     {"test_type": "manual", "run": "bias_image_with_grounding", "vbb": -50.0}),
])
def test_dtu_path_and_filename_fields(rel, want):
    p = ProfileSet.load(PROFILES)["dtu_v0"]
    assert p.matches(rel)
    got = p.parse_path(rel)
    assert {k: got.get(k) for k in want} == want


OPMD = "Oxford/CCD/E2V-CCD250-034"


@pytest.mark.parametrize("rel,want", [
    (f"{OPMD}/flat/1/20200316-175238/E2V-CCD250-034_flat_flat_002.51_flat1_20200316191439.fits",
     {"test_type": "flat", "run": "20200316-175238", "imtype": "flat", "level": 2.51,
      "flatseq": 1, "seq": None}),
    (f"{OPMD}/sflat_%03d/1/20180925-161415/E2V-CCD250-034_sflat_%03d_bias_000_20180925161545.fits",
     {"test_type": "superflat", "sflat_tag": "%03d", "testname": "sflat_%03d", "imtype": "bias",
      "seq": 0}),
    (f"{OPMD}/sflat_460/2/20240224-051314/E2V-CCD250-034_sflat_460_flat_050_20240224052751.fits",
     {"test_type": "superflat", "sflat_tag": "460", "imtype": "flat", "seq": 50}),
    (f"{OPMD}/lambda/1/20180903-191818/E2V-CCD250-034_lambda_flat_001_720nm_20180903195128.fits",
     {"test_type": "lambda", "imtype": "flat", "seq": 1, "wl_tag": 720.0}),
    (f"{OPMD}/trap/temps/20190323-091144/E2V-CCD250-034_trap_ppump_021_20190323102133.fits",
     {"test_type": "trap", "subtest": "temps", "imtype": "ppump", "seq": 21}),
    (f"{OPMD}/speckle/1/20240301-074803/E2V-CCD250-034_speckle_speckle_00.200_flat3_20240301081845.fits",
     {"test_type": "speckle", "imtype": "speckle", "level": 0.2, "flatseq": 3}),
])
def test_opmd_path_and_filename_fields(rel, want):
    p = ProfileSet.load(PROFILES)["opmd_teststand"]
    assert p.matches(rel)
    got = p.parse_path(rel)
    assert {k: got.get(k) for k in want} == want


def test_opmd_skips_reductions():
    p = ProfileSet.load(PROFILES)["opmd_teststand"]
    assert not p.matches(f"{OPMD}/flat/3/20240224-210820/reductions/20240224-210820_PTC_stage1.fits")


def test_parse_path_rejects():
    p = ProfileSet.load(PROFILES)["dtu_v0"]
    assert p.parse_path(f"{RUN}/metadata.yml") is None                      # no filename pattern
    assert p.parse_path(f"PTC/SCI/run/DTU_DT-SCI_1_bias_0_{TS}.fits") is None  # no campaign level
    assert p.parse_path(f"{RUN}/DTU_DT-SCI_1_mystery_0_{TS}.fits") is None    # unknown tag


def test_extends_and_variants():
    p = ProfileSet.load(PROFILES)["dtu_v0"]
    assert "fields" in p.config and p.extends == "archon_base"
    assert p.complete_by == "slot"
    ptc = p.parse_path(f"{RUN}/DTU_DT-SCI_1_flat_1.500_0_{TS}.fits")
    sfl = p.parse_path(f"{SFLAT}/DTU_DT-SCI_1_flat_0.800_0_{TS}.fits")
    dark = p.parse_path(f"{CAMP}/dark/SCI/20260527-155859/DTU_DT-SCI_1_dark_30.000_0_{TS}.fits")
    assert (p.variant(ptc), p.variant(sfl), p.variant(dark)) == ("ptc", "superflat", "dark")
    assert p.effective(ptc)["grouping"]["independent_variable"] == "level"
    assert p.effective(ptc)["grouping"]["complete_by"] == "slot"      # defaults kept under a case
    assert p.effective(sfl)["grouping"]["exposure_key"] == ["imtype", "rep", "ts"]
    assert p.effective(dark)["grouping"] == p.config["grouping"]      # case without grouping
    assert p.variant(None) is None


def test_derive_and_variants_generic():
    """The mechanisms themselves, with no DTU knowledge."""
    p = Profile.from_dict({
        "profile": "x", "match": {"rel_path_regex": r"\.dat$"},
        "path": [{"regex": r"^(?P<kind>[a-z]+)/"}],
        "filename": [{"regex": r"^(?P<n>\d+)(?:_(?P<tag>[A-Z]))?\.dat$"}],
        "field_types": {"n": "int"},
        "derive": {"family": {"from": "kind", "map": {"qe": "optical"}},
                   "tag": {"default": "none"}},
        "grouping": {"complete_by": "n"},
        "variants": {"by": "family", "cases": {"optical": {"grouping": {"complete_by": "tag"}}}}})
    f = p.parse_path("qe/7.dat")
    assert f == {"kind": "qe", "n": 7, "family": "optical", "tag": "none",
                 "_path": "0", "_pattern": "0"}
    assert p.effective(f)["grouping"]["complete_by"] == "tag"
    g = p.parse_path("dark/8_B.dat")
    assert g["family"] == "dark" and g["tag"] == "B"                    # unmapped value passes
    assert p.effective(g)["grouping"]["complete_by"] == "n"
    assert p.parse_path("8.dat") is None                                # path pattern required
    bad = Profile.from_dict({"profile": "y", "filename": [{"regex": r"^(?P<n>\w+)$"}],
                             "field_types": {"n": "int"}})
    assert bad.parse_path("abc") is None                                # cast failure: no match


def test_test_types_are_told_apart_by_directory(tmp_path):
    """Same filenames in every test type: the directory gives test_type, one profile, no overlap."""
    root = tmp_path / "repo"
    make_dtu(root, slots=[1], levels=(1.5,))
    make_dtu(root, slots=[1], levels=(0.8,), run=SFLAT)
    make_dtu(root, slots=[1], levels=(), run=f"{CAMP}/dark/SCI/20260527-155859")
    (root / CAMP / "odd").mkdir()
    (root / CAMP / "odd" / f"DTU_DT-SCI_1_bias_0_{TS}.fits").write_bytes(b"x")  # no layout
    lc = lab()
    st = lc.scan(posix(root, pending_ok=True))
    assert st.overlaps == []
    assert st.unparsed == [(f"{CAMP}/odd/DTU_DT-SCI_1_bias_0_{TS}.fits", "dtu_v0")]
    tt = {}
    for rel, fj in lc.catalog.db.execute(
            "SELECT rel_path, fields_json FROM file_path WHERE profile='dtu_v0' AND fields_json IS NOT NULL"):
        tt[rel.rsplit("/", 2)[0]] = json.loads(fj)["test_type"]
    assert tt == {f"{CAMP}/PTC/SCI": "ptc", f"{CAMP}/sflat_SCI_FAR_RED": "superflat",
                  f"{CAMP}/dark/SCI": "dark"}


def test_annex_rel_paths_are_repo_relative(tmp_path):
    """Scanning one run of an annex repo still gives paths from the repo top, so profiles that
    match on the test-type directory work whatever root was given."""
    repo = tmp_path / "annex"
    (repo / ".git" / "annex" / "objects").mkdir(parents=True)
    run = make_dtu(repo, slots=[1], levels=(), run=SFLAT)
    lc = lab()
    src = SourceConfig(id="nas", type="annex", root=run, identity={"pending_ok": False})
    st = lc.scan(src)
    assert st.matched == 2
    rels = {r[0] for r in lc.catalog.db.execute("SELECT rel_path FROM file_path WHERE profile=?",
                                                ("dtu_v0",))}
    assert rels == {f"{SFLAT}/DTU_DT-SCI_1_bias_{r}_{TS}.fits" for r in (0, 1)}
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
    assert lc.completeness(src) == [f"dtu_v0: {RUN}: slot 5: 5 files (expected 6)"]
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
    gaps = {("20260101-000000", 1, 1), ("20260102-000000", 2, 1)}
    for run in ("20260101-000000", "20260102-000000"):
        d = root / "DTU_fullfp_bringup" / "PTC" / "SCI" / run
        d.mkdir(parents=True)
        for s in (1, 2):
            for rep in range(2):
                if (run, s, rep) not in gaps:
                    (d / f"DTU_DT-SCI_{s}_bias_{rep}_{TS}.fits").write_bytes(
                        f"{run}{s}{rep}".encode())
    lc = lab()
    src = posix(root, pending_ok=True)
    lc.scan(src)
    assert lc.completeness(src) == ["dtu_v0: DTU_fullfp_bringup/PTC/SCI/20260101-000000: slot 1: 1 files (expected 2)",
                                    "dtu_v0: DTU_fullfp_bringup/PTC/SCI/20260102-000000: slot 2: 1 files (expected 2)"]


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


@pytest.mark.parametrize("mark", [None, "annex_dir", "branch", "remote_branch", "packed"])
def test_zero_config_detects_annex_repos(tmp_path, mark):
    """git-annex need not have run in a clone (or be installed) for its links to carry keys:
    a git-annex branch, local, remote-tracking or packed, marks an annex repo too."""
    from labcatalog import SourceConfig
    git = tmp_path / "repo" / ".git"
    (git / "refs" / "heads").mkdir(parents=True)
    run = tmp_path / "repo" / "Oxford" / "run1"
    run.mkdir(parents=True)
    if mark == "annex_dir":
        (git / "annex").mkdir()
    elif mark == "branch":
        (git / "refs" / "heads" / "git-annex").write_text("0" * 40 + "\n")
    elif mark == "remote_branch":
        (git / "refs" / "remotes" / "origin").mkdir(parents=True)
        (git / "refs" / "remotes" / "origin" / "git-annex").write_text("0" * 40 + "\n")
    elif mark == "packed":
        (git / "packed-refs").write_text(f"{'1' * 40} refs/remotes/origin/master\n"
                                         f"{'2' * 40} refs/remotes/origin/git-annex\n")
    want = "posix" if mark is None else "annex"
    assert SourceConfig.zero_config(run).type == want      # from a directory inside the repo


def test_directory_fields_come_from_path_patterns_only():
    p = Profile.from_dict({
        "profile": "p", "match": {"rel_path_regex": r"\.fits$"},
        "path": [{"regex": r"^(?P<campaign>[^/]+)/(?P<testdir>[^/]+)/(?P<run>[^/]+)/(?P<stem>[^/]+)$"}],
        "filename": [{"regex": r"^(?P<imtype>[a-z]+)_(?P<campaign>\d+)\.fits$"}],
        "derive": {"test_type": {"from": "testdir"}, "kind": {"from": "imtype"}}})
    # stem is the filename part; campaign is also a filename field; kind derives from imtype
    assert p.directory_fields == {"testdir", "run", "test_type"}
