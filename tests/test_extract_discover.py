import hashlib
import io
import os
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest
import yaml

fits = pytest.importorskip("astropy.io.fits")
pytestmark = pytest.mark.filterwarnings("ignore::astropy.io.fits.verify.VerifyWarning")

from labcatalog import LabCatalog, PluginRegistry, ProfileSet, SourceConfig  # noqa: E402
from labcatalog.backends.annex import AnnexBackend  # noqa: E402
from labcatalog.discover import Registry  # noqa: E402
from labcatalog.extract import FitsHeaderReader  # noqa: E402
from labcatalog.model import UNPROFILED  # noqa: E402

PROFILES = Path(__file__).parent.parent / "profiles"
TS = "2026-10-07T200912.224"
SERIALS = {1: "22452-03-03", 2: "22452-04-01", 3: "22452-05-07"}


def bias_table(seed=0, flip=False):
    """ARCHON_BIASES-shaped table: rows keyed by `name`, label sometimes empty, Vmeas varies per
    file. flip=True stores the same columns in another order, as real DTU flat vs bias frames do."""
    cols = [fits.Column(name="label", format="8A", array=["VDD", ""]),
            fits.Column(name="name", format="8A", array=["XVN1", "XVP2"]),
            fits.Column(name="Vset", format="D", array=[24.0, 12.0]),
            fits.Column(name="Vmeas", format="D", array=[24.0 + 0.01 * seed, 12.0]),
            fits.Column(name="enable", format="L", array=[True, False])]
    return fits.BinTableHDU.from_columns(cols[::-1] if flip else cols, name="ARCHON_BIASES")


def fits_bytes(primary: list[tuple], amps=("AMPE", "AMPF"), seed=0, flip=False) -> bytes:
    """DTU-shaped file: primary header + per-amp (compressed) image + bias table per amp."""
    ph = fits.Header()
    for kw, v in primary:  # Header.append keeps duplicates, as the real files have them
        ph.append((kw, v))
    hdus = [fits.PrimaryHDU(header=ph)]
    for i, amp in enumerate(amps):
        img = fits.CompImageHDU(np.full((4, 6), seed + i, dtype=np.int32), name=amp)
        img.header["TAPCHAN"] = 37 + i
        img.header["TAPGAIN"] = 1.0
        hdus.append(img)
        hdus.append(bias_table(seed, flip))
    buf = io.BytesIO()
    fits.HDUList(hdus).writeto(buf)
    return buf.getvalue()


def dtu_primary(slot, imtype, level, rep, seq):
    return [("CCD_SERN", SERIALS[slot]), ("DTU_POS", slot), ("SEQNUM", f"{seq}    "),
            ("integrate_s", 0 if imtype == "bias" else 120), ("LAMPLVL", level),
            ("integrate_ms", 0), ("integrate_illum_s", int(level)),
            ("integrate_illum_ms", round((level - int(level)) * 1000)),
            ("backbias_volts", "-30.0"), ("LED", "GREEN"),
            ("T_DET_1", -113.0 - 0.01 * seq - slot), ("ILLUM", "False"), ("ILLUM", 0),
            ("TIMEUTC", f"2026-10-07T20:{seq:02d}:12.224")]


RUN = "DTU_fullfp_bringup/PTC/SCI/20261007-200849"  # <campaign>/<testtype>/<fp>/<run>/, as dtu_v0 expects


def make_tree(root: Path, slots=(1, 2, 3), levels=(0.5, 1.0, 1.5, 2.0)) -> Path:
    """DTU-shaped FITS in root/RUN; returns the run directory."""
    root = root / RUN
    root.mkdir(parents=True, exist_ok=True)
    seq = 0
    for rep in range(2):
        for s in slots:
            (root / f"DTU_DT-SCI_{s}_bias_{rep}_{TS}.fits").write_bytes(
                fits_bytes(dtu_primary(s, "bias", 0.0, rep, seq), seed=seq, flip=True))
        seq += 1
    for lv in levels:
        for rep in range(2):
            for s in slots:
                (root / f"DTU_DT-SCI_{s}_flat_{lv:.3f}_{rep}_{TS}.fits").write_bytes(
                    fits_bytes(dtu_primary(s, "flat", lv, rep, seq), seed=seq))
            seq += 1
    # the run plan, shaped like a real DTU PTC metadata.yml (test_metadata keys as recorded)
    (root / "metadata.yml").write_text(
        "test_metadata:\n  LED: GREEN\n  backbias_volts: -30\n  min_etime: 0.0\n"
        f"  max_etime: {max(levels)}\n  n_biases: 2\n  n_pairs: {len(levels)}\n")
    return root


def lab(tmp_path, profiles=True) -> LabCatalog:
    return LabCatalog(":memory:", tmp_path / "raw.db",
                      ProfileSet.load(PROFILES if profiles else None))


def posix(root) -> SourceConfig:
    return SourceConfig(id="lab", type="posix", root=Path(root), identity={"pending_ok": True})


def test_read_headers_keeps_every_card(tmp_path):
    p = tmp_path / "x.fits"
    p.write_bytes(fits_bytes(dtu_primary(1, "flat", 1.0, 0, 3)))
    reader = FitsHeaderReader()
    with open(p, "rb") as f:
        assert reader.can_read(f)
        hdus = reader.read(f)
    assert [h.kind for h in hdus] == ["primary", "compimage", "bintable", "compimage", "bintable"]
    assert [h.extname for h in hdus][:3] == ["PRIMARY", "AMPE", "ARCHON_BIASES"]
    illum = [c for c in hdus[0].cards if c.keyword == "ILLUM"]
    assert [(c.vtype, c.value) for c in illum] == [("str", "False"), ("int", 0)]  # duplicates kept
    seq = next(c for c in hdus[0].cards if c.keyword == "SEQNUM")
    assert seq.value == "3"  # FITS trailing padding stripped
    assert any(c.keyword == "TTYPE1" and c.value == "label" for c in hdus[2].cards)


def test_extract_fills_hashes_and_is_incremental(tmp_path):
    root = tmp_path / "dtu"
    run = make_tree(root, slots=(1,), levels=(1.0,))
    lc, src = lab(tmp_path), posix(root)
    lc.scan(src)
    st = lc.extract(src)
    assert (st.extracted, st.unsupported, st.hashed) == (4, 1, 4)
    p = run / f"DTU_DT-SCI_1_bias_0_{TS}.fits"
    rel = f"{RUN}/{p.name}"
    cid = "sha256:" + hashlib.sha256(p.read_bytes()).hexdigest()
    q = "SELECT content_id, status FROM file_path WHERE rel_path=?"
    assert lc.catalog.db.execute(q, (rel,)).fetchone() == (cid, "indexed")
    assert lc.raw.db.execute("SELECT n_hdus FROM extraction WHERE content_id=?",
                             (cid,)).fetchone() == (5,)
    # rescan keeps the hash (size/mtime unchanged); re-extract skips everything
    lc.scan(src)
    assert lc.catalog.db.execute(q, (rel,)).fetchone()[0] == cid
    st2 = lc.extract(src)
    assert st2.extracted == 0 and st2.skipped_done == 4


def test_discovery_on_dtu_shaped_files(tmp_path):
    root = tmp_path / "dtu"
    make_tree(root)
    lc, src = lab(tmp_path), posix(root)
    lc.scan(src)
    assert lc.extract(src).extracted == 3 * (2 + 4 * 2)
    regs = lc.discover()
    assert set(regs) == {"dtu_v0[ptc]"}  # one registry per variant (test type)
    reg = regs["dtu_v0[ptc]"]
    assert (reg.profile, reg.variant, reg.file_stem) == ("dtu_v0", "ptc", "dtu_v0.ptc")
    assert reg.files == 30 and reg.runs == 1 and reg.extractor == "headers-1"
    assert set(reg.scopes) == {"primary", "AMPE|AMPF", "ARCHON_BIASES", "ARCHON_BIASES.rows"}

    p = reg.scopes["primary"]["keywords"]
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

    amp = reg.scopes["AMPE|AMPF"]
    assert amp["hdus"] == 60 and amp["shapes"] == {"6x4": 60}
    assert amp["keywords"]["TAPCHAN"]["varies"] == "per_hdu"
    assert amp["keywords"]["TAPGAIN"]["varies"] == "constant"
    # bias frames store the columns in another order: still one column set, by name
    tab = reg.scopes["ARCHON_BIASES"]
    assert tab["columns"] == [{"names": ["enable", "label", "name", "Vmeas", "Vset"], "hdus": 60}]
    assert tab["column_orders"] == 2
    # declared table rows: one pseudo-card per (row key, column), the row label as comment
    rows = reg.scopes["ARCHON_BIASES.rows"]["keywords"]
    assert rows["XVN1.Vmeas"]["varies"] == "per_file" and rows["XVN1.Vmeas"]["comment"] == "VDD"
    assert rows["XVN1.Vset"]["varies"] == "constant" and rows["XVP2.enable"]["type"] == "bool"
    assert "comment" not in rows["XVP2.Vset"]  # empty label

    # discover() stored the registry in the attribute table
    assert lc.catalog.db.execute(
        "SELECT varies FROM attribute WHERE keyword='TAPCHAN'").fetchone() == ("per_hdu",)
    assert Registry.from_dict(yaml.safe_load(reg.to_yaml())) == reg

    draft = yaml.safe_load(reg.draft("archon_base").render())   # drafts: test_draft_check.py
    assert draft["extends"] == "archon_base"
    assert draft["constants"]["AMPE|AMPF"]["TAPGAIN"] == 1.0

    # written drafts carry the profile's own `extends`
    _, draft_path = lc.write_discovery(reg, tmp_path / "out")
    assert draft_path.name == "dtu_v0.ptc.draft.yml"
    assert yaml.safe_load(draft_path.read_text())["extends"] == "archon_base"


def test_zero_config_without_profiles(tmp_path):
    root = tmp_path / "dtu"
    make_tree(root, slots=(1, 2), levels=(1.0,))
    lc, src = lab(tmp_path, profiles=False), posix(root)
    lc.scan(src)
    assert lc.extract(src).extracted == 8
    reg = lc.discover()[UNPROFILED]
    assert reg.files == 8 and reg.filename_fields == []
    assert reg.scopes["primary"]["keywords"]["CCD_SERN"]["cardinality"] == 2


def _annex_repo(tmp_path, content: bytes, present: bool):
    """Locked annex file checked out with core.symlinks=false: the file holds the link text."""
    repo = tmp_path / "annex"
    md5 = hashlib.md5(content).hexdigest()
    key = f"MD5E-s{len(content)}--{md5}.fits"
    obj = repo / ".git" / "annex" / "objects" / "qW" / "J0" / key / key
    obj.parent.mkdir(parents=True)
    if present:
        obj.write_bytes(content)
    run = repo / RUN
    run.mkdir(parents=True)
    (run / f"DTU_DT-SCI_1_flat_1.000_0_{TS}.fits").write_bytes(
        f"../../../../.git/annex/objects/qW/J0/{key}/{key}".encode())
    (run / "metadata.yml").write_text("a: 1\n")
    return repo, key


@pytest.mark.parametrize("present", [True, False])
def test_annex_link_text_pointers(tmp_path, present):
    content = fits_bytes(dtu_primary(1, "flat", 1.0, 0, 3))
    repo, key = _annex_repo(tmp_path, content, present)
    lc = lab(tmp_path)
    src = SourceConfig(id="nas", type="annex", root=repo,
                       identity={"pending_ok": True, "on_other_backend": "compute"})
    assert lc.scan(src).matched == 1
    rel = f"{RUN}/DTU_DT-SCI_1_flat_1.000_0_{TS}.fits"
    size, cid = lc.catalog.db.execute(
        "SELECT size, content_id FROM file_path WHERE rel_path=?", (rel,)).fetchone()
    assert size == len(content)  # from the key, not the 100-byte pointer
    want = "sha256:" + hashlib.sha256(content).hexdigest()
    md5 = hashlib.md5(content).hexdigest()
    # never the hash of the link text; unfetched: the provisional ID from the MD5E key
    assert cid == (want if present else f"annex:MD5-s{len(content)}--{md5}")

    ex = lc.extract(src)
    if present:
        assert ex.extracted == 1
        assert lc.raw.db.execute("SELECT kind FROM hdu WHERE content_id=? AND hdu_index=1",
                                 (want,)).fetchone() == ("compimage",)
    else:
        assert ex.absent == 1 and ex.extracted == 0


def test_compressed_and_plain_amps_share_a_scope(tmp_path):
    """Same amplifier HDU written tile-compressed in one file and plain in another (opmd does
    both): one scope, not two scopes whose identical names overwrite each other."""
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
    lc, src = lab(tmp_path, profiles=False), posix(root)
    lc.scan(src)
    lc.extract(src)
    scopes = lc.discover()[UNPROFILED].scopes
    sc = scopes["SEGMENT00|SEGMENT10"]  # astropy upper-cases EXTNAME
    assert (sc["hdus"], sc["files"], sc["kind"]) == (4, 2, "compimage+image")
    assert [s for s in scopes if s.startswith("SEGMENT")] == ["SEGMENT00|SEGMENT10"]


def _git(repo, *args, input=None):
    return subprocess.run(["git", "-C", str(repo), *args], input=input, capture_output=True,
                          check=True).stdout


def test_annex_targets_from_git_index(tmp_path):
    """WSL symlinks cannot be read from Windows, so link targets come from the git index. Covers
    pointer text stored in symlink mode ('/annex/objects/<key>' plus newline) and locating the
    object by key, and ':' in names (stored on NTFS by WSL as U+F03A)."""
    if shutil.which("git") is None:
        pytest.skip("git not installed")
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
    _git(repo, "-c", "core.protectNTFS=false", "update-index", "--add", "--cacheinfo",
         f"120000,{blob},{rel}")

    b = AnnexBackend(SourceConfig(id="r", type="annex", root=repo))
    assert b._git_links() == {rel: f"/annex/objects/{key}"}
    assert rel in b._tracked
    k, o = b._target(repo / "run" / "reductions" / "x.fits", b._git_links()[rel])
    assert k == key and o == obj

    if os.name == "nt":  # WSL's on-disk spelling maps back to the git name, and vice versa
        disk = repo / "run" / "reductions" / "PTC2018-08-10T100821.fits"
        assert b._rel(disk) == rel
        assert b._disk(rel) == disk


# -- plugins --------------------------------------------------------------------------------

class _TxtReader(FitsHeaderReader):
    """A toy reader for '#hdr KEY=VALUE' text files, standing in for a plugin's format."""
    name, version = "toytxt", "toytxt-1"

    def can_read(self, f):
        ok = f.read(4) == b"#hdr"
        f.seek(0)
        return ok

    def read(self, f):
        from labcatalog.model import Card, Hdu
        pairs = [tok.split("=", 1) for tok in f.read().decode().split()[1:]]
        return [Hdu(0, "primary", "PRIMARY", None, [Card(k, "str", v, None) for k, v in pairs])]


class _ToyPlugin:
    name, version = "toy", "0.1"

    def register(self, registry):
        registry.add_reader(_TxtReader())
        registry.add_function("toy.double", lambda x: 2 * x)


def test_plugin_registry_adds_readers_and_functions(tmp_path):
    reg = PluginRegistry.default(load_entry_points=False)
    reg.add_plugin(_ToyPlugin())
    assert reg.plugins == {"toy": "0.1"}
    assert reg.function("toy.double")(21) == 42
    with pytest.warns(UserWarning, match="no plugin provides"):
        assert reg.function("missing.fn") is None
    with pytest.raises(TypeError):
        reg.add_plugin(object())

    root = tmp_path / "txt"
    root.mkdir()
    (root / "a.hdr").write_text("#hdr GAIN=2.5 MODE=fast\n")
    lc = LabCatalog(":memory:", tmp_path / "raw.db", plugins=reg)
    src = posix(root)
    lc.scan(src)
    assert lc.extract(src).extracted == 1
    kws = lc.discover()[UNPROFILED].scopes["primary"]["keywords"]
    assert kws["GAIN"]["type"] == "float" and kws["GAIN"]["stored_as"] == "str"


def test_discovery_splits_test_types(tmp_path):
    """One profile, two test types: one registry each, stored under 'profile[variant]'."""
    root = tmp_path / "dtu"
    ptc = make_tree(root, slots=(1, 2), levels=(1.0,))
    sflat = root / "DTU_fullfp_bringup" / "sflat_SCI_FAR_RED" / "20261217-105726"
    shutil.copytree(ptc, sflat)
    lc, src = lab(tmp_path), posix(root)
    lc.scan(src)
    lc.extract(src)  # same bytes in both runs: one content row each, extracted once
    regs = lc.discover()
    assert set(regs) == {"dtu_v0[ptc]", "dtu_v0[superflat]"}
    assert regs["dtu_v0[superflat]"].files == regs["dtu_v0[ptc]"].files == 8
    names = {r[0] for r in lc.catalog.db.execute("SELECT DISTINCT profile FROM attribute")}
    assert names == {"dtu_v0[ptc]", "dtu_v0[superflat]"}
    paths = [p.name for reg in regs.values() for p in lc.write_discovery(reg, tmp_path / "out")]
    assert sorted(paths) == ["dtu_v0.ptc.draft.yml", "dtu_v0.ptc.registry.yml",
                             "dtu_v0.superflat.draft.yml", "dtu_v0.superflat.registry.yml"]
    assert "variants.cases.superflat" in (tmp_path / "out" / "dtu_v0.superflat.draft.yml").read_text()
    assert Registry.load(tmp_path / "out" / "dtu_v0.superflat.registry.yml").variant == "superflat"


def test_tables_extracted_by_name_and_incrementally(tmp_path):
    root = tmp_path / "dtu"
    run = make_tree(root, slots=(1,), levels=(1.0,))
    lc, src = lab(tmp_path), posix(root)
    lc.scan(src)
    st = lc.extract(src)
    assert (st.tables_read, st.table_errors) == (4, 0)
    bias = run / f"DTU_DT-SCI_1_bias_0_{TS}.fits"
    cid = "sha256:" + hashlib.sha256(bias.read_bytes()).hexdigest()
    tabs = [t for _, t in lc.raw.tables([cid])]
    assert [t.extname for t in tabs] == ["ARCHON_BIASES", "ARCHON_BIASES"]
    t = tabs[0]
    # profile order, not file order (the bias frame stores the columns reversed); the dtu_v0
    # columns this file lacks (Iset, Imeas, order) are left out
    assert (t.key, t.label, t.columns) == ("name", "label", ["enable", "Vset", "Vmeas"])
    assert t.rows[0] == ["XVN1", "VDD", True, 24.0, 24.0 + 0.01 * 0]
    assert t.rows[1][:2] == ["XVP2", ""]

    # nothing changed: neither headers nor tables are re-read
    st2 = lc.extract(src)
    assert (st2.extracted, st2.tables_read, st2.skipped_done) == (0, 0, 4)

    # a changed table spec re-reads only the tables
    pdir = tmp_path / "profiles2"
    shutil.copytree(PROFILES, pdir)
    y = pdir / "dtu_v0.yml"
    y.write_text(y.read_text().replace("columns: [enable, Vset, Vmeas, Iset, Imeas, order]",
                                       "columns: [Vset]"))
    lc.profiles = ProfileSet.load(pdir)
    st3 = lc.extract(src)
    assert (st3.extracted, st3.tables_read) == (0, 4)
    assert [t.columns for _, t in lc.raw.tables([cid])] == [["Vset"], ["Vset"]]


def test_table_errors_are_recorded_and_retried(tmp_path):
    root = tmp_path / "dtu"
    make_tree(root, slots=(1,), levels=(1.0,))
    pdir = tmp_path / "profiles2"
    shutil.copytree(PROFILES, pdir)
    y = pdir / "dtu_v0.yml"
    y.write_text(y.read_text().replace("{extname: ARCHON_BIASES, key: name,",
                                       "{extname: ARCHON_BIASES, key: nosuch,"))
    lc = lab(tmp_path)
    lc.profiles = ProfileSet.load(pdir)
    src = posix(root)
    lc.scan(src)
    st = lc.extract(src)
    assert (st.extracted, st.table_errors) == (4, 4)  # headers still stored
    (_, err), *_ = lc.raw.table_errors()
    assert "key column 'nosuch'" in err
    assert lc.extract(src).table_errors == 4  # failed reads are retried, headers are not
