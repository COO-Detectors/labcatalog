import hashlib
from pathlib import Path

import numpy as np
import pytest
import yaml

fits = pytest.importorskip("astropy.io.fits")
pytestmark = pytest.mark.filterwarnings("ignore::astropy.io.fits.verify.VerifyWarning")

from labcatalog.discover import discover, draft_profile, store_registry  # noqa: E402
from labcatalog.extract import extract_source, open_raw_db, read_headers  # noqa: E402
from labcatalog.profiles import load_profiles  # noqa: E402
from labcatalog.scan import open_db, scan_source  # noqa: E402

PROFILES = Path(__file__).parent.parent / "profiles"
TS = "2026-10-07T200912.224"
SERIALS = {1: "22452-03-03", 2: "22452-04-01", 3: "22452-05-07"}


def fits_bytes(primary: list[tuple], amps=("AMPE", "AMPF"), seed=0) -> bytes:
    """DTU-shaped file: primary header + per-amp (compressed) image + bias table per amp."""
    import io

    ph = fits.Header()
    for kw, v in primary:  # Header.append keeps duplicates, as the real files have them
        ph.append((kw, v))
    hdus = [fits.PrimaryHDU(header=ph)]
    for i, amp in enumerate(amps):
        img = fits.CompImageHDU(np.full((4, 6), seed + i, dtype=np.int32), name=amp)
        img.header["TAPCHAN"] = 37 + i
        img.header["TAPGAIN"] = 1.0
        hdus.append(img)
        cols = [fits.Column(name="label", format="8A", array=["VDD", "VRD"]),
                fits.Column(name="Vset", format="D", array=[24.0, 12.0])]
        hdus.append(fits.BinTableHDU.from_columns(cols, name="ARCHON_BIASES"))
    buf = io.BytesIO()
    fits.HDUList(hdus).writeto(buf)
    return buf.getvalue()


def dtu_primary(slot, imtype, level, rep, seq):
    return [("CCD_SERN", SERIALS[slot]), ("DTU_POS", slot), ("SEQNUM", f"{seq}    "),
            ("integrate_s", 0 if imtype == "bias" else 120), ("LAMPLVL", level),
            ("T_DET_1", -113.0 - 0.01 * seq - slot), ("ILLUM", "False"), ("ILLUM", 0),
            ("TIMEUTC", f"2026-10-07T20:{seq:02d}:12.224")]


def make_tree(root: Path, slots=(1, 2, 3), levels=(0.5, 1.0, 1.5, 2.0)):
    root.mkdir(parents=True, exist_ok=True)
    seq = 0
    for rep in range(2):
        for s in slots:
            (root / f"DTU_DT-SCI_{s}_bias_{rep}_{TS}.fits").write_bytes(
                fits_bytes(dtu_primary(s, "bias", 0.0, rep, seq), seed=seq))
        seq += 1
    for lv in levels:
        for rep in range(2):
            for s in slots:
                (root / f"DTU_DT-SCI_{s}_flat_{lv:.3f}_{rep}_{TS}.fits").write_bytes(
                    fits_bytes(dtu_primary(s, "flat", lv, rep, seq), seed=seq))
            seq += 1
    (root / "metadata.yml").write_text("a: 1\n")


def test_read_headers_keeps_every_card(tmp_path):
    p = tmp_path / "x.fits"
    p.write_bytes(fits_bytes(dtu_primary(1, "flat", 1.0, 0, 3)))
    with open(p, "rb") as f:
        hdus = read_headers(f)
    assert [h["kind"] for h in hdus] == ["primary", "compimage", "bintable", "compimage", "bintable"]
    assert [h["extname"] for h in hdus][:3] == ["PRIMARY", "AMPE", "ARCHON_BIASES"]
    illum = [c for c in hdus[0]["cards"] if c[0] == "ILLUM"]
    assert [(c[1], c[2]) for c in illum] == [("str", "False"), ("int", 0)]  # duplicates kept
    seq = next(c for c in hdus[0]["cards"] if c[0] == "SEQNUM")
    assert seq[2] == "3"  # FITS trailing padding stripped
    assert any(c[0] == "TTYPE1" and c[2] == "label" for c in hdus[2]["cards"])


def _run(root, tmp_path, cfg_extra=None):
    db, raw = open_db(":memory:"), open_raw_db(tmp_path / "raw.db")
    cfg = {"id": "lab", "type": "posix", "root": str(root), "identity": {"pending_ok": True}}
    cfg.update(cfg_extra or {})
    scan_source(cfg, load_profiles(PROFILES), db)
    st = extract_source(cfg, db, raw)
    return db, raw, st


def test_extract_fills_hashes_and_is_incremental(tmp_path):
    root = tmp_path / "dtu"
    make_tree(root, slots=(1,), levels=(1.0,))
    db, raw, st = _run(root, tmp_path)
    assert st["extracted"] == 4 and st["not_fits"] == 1 and st["hashed"] == 4
    p = root / f"DTU_DT-SCI_1_bias_0_{TS}.fits"
    cid = "sha256:" + hashlib.sha256(p.read_bytes()).hexdigest()
    row = db.execute("SELECT content_id, status FROM file_path WHERE rel_path=?", (p.name,)).fetchone()
    assert row == (cid, "indexed")
    assert raw.execute("SELECT n_hdus FROM extraction WHERE content_id=?", (cid,)).fetchone() == (5,)
    # rescan keeps the hash (size/mtime unchanged); re-extract skips everything
    cfg = {"id": "lab", "type": "posix", "root": str(root), "identity": {"pending_ok": True}}
    scan_source(cfg, load_profiles(PROFILES), db)
    assert db.execute("SELECT content_id FROM file_path WHERE rel_path=?", (p.name,)).fetchone()[0] == cid
    st2 = extract_source(cfg, db, raw)
    assert st2["extracted"] == 0 and st2["skipped_done"] == 4


def test_discovery_on_dtu_shaped_files(tmp_path):
    root = tmp_path / "dtu"
    make_tree(root)
    db, raw, st = _run(root, tmp_path)
    assert st["extracted"] == 3 * (2 + 4 * 2)
    regs = discover(db, raw)
    assert set(regs) == {"dtu_ptc_v0"}
    reg = regs["dtu_ptc_v0"]
    assert reg["files"] == 30 and reg["runs"] == 1
    assert set(reg["scopes"]) == {"primary", "AMPE|AMPF", "ARCHON_BIASES"}

    p = reg["scopes"]["primary"]["keywords"]
    assert p["LAMPLVL"]["filename_relations"]["level"] == "equals"
    assert p["CCD_SERN"]["filename_relations"]["slot"] == "one_to_one"
    assert p["DTU_POS"]["filename_relations"]["slot"] == "equals"
    assert p["integrate_s"]["filename_relations"]["imtype"] == "one_to_one"
    assert p["integrate_s"]["unit_guess"] == "s"
    # level only exists on flats; exposure time does not change with it
    assert p["integrate_s"]["filename_relations"]["level"] == "constant_across"
    assert (p["SEQNUM"]["type"], p["SEQNUM"]["stored_as"]) == ("int", "str")
    assert p["TIMEUTC"]["type"] == "datetime"
    assert p["ILLUM"]["duplicates"] == {"hdus": 30, "conflicting": 30, "example": ["False", 0]}
    assert p["ILLUM"]["varies"] == "constant"
    assert p["T_DET_1"]["varies"] == "per_file" and p["T_DET_1"]["type"] == "float"

    amp = reg["scopes"]["AMPE|AMPF"]
    assert amp["hdus"] == 60 and amp["shapes"] == {"6x4": 60}
    assert amp["keywords"]["TAPCHAN"]["varies"] == "per_hdu"
    assert amp["keywords"]["TAPGAIN"]["varies"] == "constant"
    assert reg["scopes"]["ARCHON_BIASES"]["columns"][0]["names"] == ["label", "Vset"]

    store_registry(db, reg)
    assert db.execute("SELECT varies FROM attribute WHERE keyword='TAPCHAN'").fetchone() == ("per_hdu",)

    draft = yaml.safe_load(draft_profile(reg, "archon_base"))
    assert draft["extends"] == "archon_base"
    assert draft["fields"]["lamplvl"] == {"scope": "primary", "keyword": "LAMPLVL", "type": "float",
                                          "level": "file"}
    assert draft["fields"]["seqnum"]["coerce"] is True
    assert draft["fields"]["tapchan"]["level"] == "hdu"
    assert draft["constants"]["AMPE|AMPF"]["TAPGAIN"] == 1.0
    assert draft["fields"]["dtu_pos"]["keyword"] == "DTU_POS"


def test_zero_config_without_profiles(tmp_path):
    root = tmp_path / "dtu"
    make_tree(root, slots=(1, 2), levels=(1.0,))
    db, raw = open_db(":memory:"), open_raw_db(tmp_path / "raw.db")
    cfg = {"id": "lab", "type": "posix", "root": str(root), "identity": {"pending_ok": True}}
    scan_source(cfg, {}, db)
    assert extract_source(cfg, db, raw)["extracted"] == 8
    reg = discover(db, raw)["_unprofiled"]
    assert reg["files"] == 8 and reg["filename_fields"] == []
    assert reg["scopes"]["primary"]["keywords"]["CCD_SERN"]["cardinality"] == 2


def _annex_repo(tmp_path, content: bytes, present: bool):
    """Locked annex file checked out with core.symlinks=false: the file holds the link text."""
    repo = tmp_path / "annex"
    md5 = hashlib.md5(content).hexdigest()
    key = f"MD5E-s{len(content)}--{md5}.fits"
    obj = repo / ".git" / "annex" / "objects" / "qW" / "J0" / key / key
    obj.parent.mkdir(parents=True)
    if present:
        obj.write_bytes(content)
    run = repo / "PTC" / "SCI" / "20261007-200849"
    run.mkdir(parents=True)
    (run / f"DTU_DT-SCI_1_flat_1.000_0_{TS}.fits").write_bytes(
        f"../../../.git/annex/objects/qW/J0/{key}/{key}".encode())
    (run / "metadata.yml").write_text("a: 1\n")
    return repo, key


@pytest.mark.parametrize("present", [True, False])
def test_annex_link_text_pointers(tmp_path, present):
    content = fits_bytes(dtu_primary(1, "flat", 1.0, 0, 3))
    repo, key = _annex_repo(tmp_path, content, present)
    db, raw = open_db(":memory:"), open_raw_db(tmp_path / "raw.db")
    cfg = {"id": "nas", "type": "annex", "root": str(repo),
           "identity": {"pending_ok": True, "on_other_backend": "compute"}}
    st = scan_source(cfg, load_profiles(PROFILES), db)
    assert st["matched"] == 1
    rel = f"PTC/SCI/20261007-200849/DTU_DT-SCI_1_flat_1.000_0_{TS}.fits"
    size, cid = db.execute("SELECT size, content_id FROM file_path WHERE rel_path=?", (rel,)).fetchone()
    assert size == len(content)  # from the key, not the 100-byte pointer
    want = "sha256:" + hashlib.sha256(content).hexdigest()
    assert cid == (want if present else None)  # never the hash of the link text

    ex = extract_source(cfg, db, raw)
    if present:
        assert ex["extracted"] == 1
        assert raw.execute("SELECT kind FROM hdu WHERE content_id=? AND hdu_index=1",
                           (want,)).fetchone() == ("compimage",)
    else:
        assert ex["absent"] == 1 and ex["extracted"] == 0


def test_compressed_and_plain_amps_share_a_scope(tmp_path):
    """Same amplifier HDU written tile-compressed in one file and plain in another (opmd does
    both): one scope, not two scopes whose identical names overwrite each other."""
    import io

    root = tmp_path / "mixed"
    root.mkdir()
    for i, comp in enumerate((True, False)):
        cls = fits.CompImageHDU if comp else fits.ImageHDU
        amps = []
        for seg in ("Segment00", "Segment10"):
            h = cls(np.zeros((4, 6), dtype=np.int32), name=seg)
            h.header["CHANNEL"] = 1 if seg.endswith("00") else 9
            amps.append(h)
        buf = io.BytesIO()
        fits.HDUList([fits.PrimaryHDU(), *amps]).writeto(buf)
        (root / f"f{i}.fits").write_bytes(buf.getvalue())
    db, raw = open_db(":memory:"), open_raw_db(tmp_path / "raw.db")
    cfg = {"id": "lab", "type": "posix", "root": str(root), "identity": {"pending_ok": True}}
    scan_source(cfg, {}, db)
    extract_source(cfg, db, raw)
    scopes = discover(db, raw)["_unprofiled"]["scopes"]
    sc = scopes["SEGMENT00|SEGMENT10"]  # astropy upper-cases EXTNAME
    assert (sc["hdus"], sc["files"], sc["kind"]) == (4, 2, "compimage+image")
    assert [s for s in scopes if s.startswith("SEGMENT")] == ["SEGMENT00|SEGMENT10"]


def _git(repo, *args, input=None):
    import subprocess
    return subprocess.run(["git", "-C", str(repo), *args], input=input, capture_output=True,
                          check=True).stdout


def test_annex_targets_from_git_index(tmp_path):
    """WSL symlinks cannot be read from Windows, so link targets come from the git index. Covers
    pointer text stored in symlink mode ('/annex/objects/<key>' plus newline) and locating the
    object by key, and ':' in names (stored on NTFS by WSL as U+F03A)."""
    import shutil
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    from labcatalog.backends.annex import AnnexBackend

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    content = b"SIMPLE  =                    T" + b" " * 50
    key = f"SHA256E-s{len(content)}--{hashlib.sha256(content).hexdigest()}.fits"
    obj = repo / ".git" / "annex" / "objects" / "g6" / "j2" / key / key
    obj.parent.mkdir(parents=True)
    obj.write_bytes(content)
    rel = "run/reductions/PTC2018-08-10T10:08:21.fits"
    blob = _git(repo, "hash-object", "-w", "--stdin",
                input=f"/annex/objects/{key}\n".encode()).decode().strip()
    _git(repo, "-c", "core.protectNTFS=false", "update-index", "--add", "--cacheinfo", f"120000,{blob},{rel}")

    b = AnnexBackend({"id": "r", "type": "annex", "root": str(repo), "identity": {}})
    assert b._git_links() == {rel: f"/annex/objects/{key}"}
    assert rel in b._tracked
    k, o = b._target(repo / "run" / "reductions" / "x.fits", b._git_links()[rel])
    assert k == key and o == obj

    import os
    if os.name == "nt":  # WSL's on-disk spelling maps back to the git name, and vice versa
        disk = repo / "run" / "reductions" / "PTC2018-08-10T10\uf03a08\uf03a21.fits"
        assert b._rel(disk) == rel
        assert b._disk(rel) == disk
