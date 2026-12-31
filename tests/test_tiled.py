"""Tiled tree over a resolved catalog (tiled_tree.py; optional extra `tiled`)."""
import sqlite3

import numpy as np
import pytest

pytest.importorskip("tiled.server.app")

from test_extract_discover import PROFILES, RUN, make_tree, posix  # noqa: E402
from tiled.client import Context, from_context  # noqa: E402
from tiled.client.utils import ClientError  # noqa: E402
from tiled.queries import Comparison, Eq, In  # noqa: E402
from tiled.server.app import build_app  # noqa: E402

from labcatalog import LabCatalog, ProfileSet  # noqa: E402
from labcatalog.tiled_tree import CatalogTree, _common_dir, _image_structure  # noqa: E402

pytestmark = pytest.mark.filterwarnings("ignore::astropy.io.fits.verify.VerifyWarning")


@pytest.fixture
def catalog(tmp_path):
    root = tmp_path / "dtu"
    make_tree(root, slots=(1, 2), levels=(0.0, 1.514))
    src = posix(root)
    with LabCatalog(tmp_path / "cat.db", tmp_path / "raw.db", ProfileSet.load(PROFILES)) as lc:
        lc.scan(src)
        lc.extract(src)
        lc.resolve()
        backend = lc.backend(src)
    return tmp_path, root, backend


def client(tree):
    return from_context(Context.from_app(build_app(tree)))


def test_navigate_read_and_search(catalog):
    tmp, root, backend = catalog
    c = client(CatalogTree(tmp / "cat.db", tmp / "raw.db", [backend]))
    assert list(c) == ["dtu_v0", "by_content"]
    p = c["dtu_v0"]
    assert p.metadata["n_runs"] == 1
    run = c["dtu_v0/" + RUN[len(p.metadata["run_prefix"]):]]  # runs nested by directory
    assert run.metadata["run_key"] == RUN and run.metadata["n_files"] == len(run) == 12
    assert c["dtu_v0"][RUN.replace("/", "~")].metadata["run_key"] == RUN  # whole key (links)
    name = sorted(run)[0]
    f = run[name]
    assert f.metadata["rel_path"] == f"{RUN}/{name}" and f.metadata["content_present"]
    assert list(f) == ["PRIMARY", "AMPE", "ARCHON_BIASES-2", "AMPF", "ARCHON_BIASES-4"]
    assert f["PRIMARY"].item["attributes"]["structure_family"] == "container"  # NAXIS=0
    assert f["ARCHON_BIASES-2"].metadata["kind"] == "bintable"
    amp = f["AMPF"]
    assert amp.shape == (4, 6) and amp.dtype == np.int32  # from the stored cards
    full = amp.read()
    assert (full == full[0, 0]).all() and (amp[1:3, 2:4] == full[1:3, 2:4]).all()
    assert amp.metadata["header"]["TAPCHAN"] == 38
    same = c["by_content"][f.metadata["content_id"]]["AMPF"].read()
    assert (same == full).all()
    alias = "annex:MD5-s10--0123456789abcdef0123456789abcdef"   # an old provisional ID
    db = sqlite3.connect(tmp / "cat.db")
    db.execute("INSERT INTO content_alias VALUES (?, ?, '2026-12-24')",
               (alias, f.metadata["content_id"]))
    db.commit()
    db.close()
    assert (c["by_content"][alias]["AMPF"].read() == full).all()

    hits = p.search(Eq("test_type", "ptc")).search(Comparison("ge", "n_files", 12))
    assert len(hits) == 1
    assert hits[list(hits)[0]].metadata["run_key"] == RUN
    assert len(p.search(In("test_type", ["dark", "superflat"]))) == 0
    assert len(run.search(Eq("image_type", "bias"))) == 4
    with pytest.raises(ClientError, match="unknown column"):
        len(p.search(Eq("no_such_column", 1)))


def test_files_without_a_profile(tmp_path):
    """No profile at all: files by source and directory, and by content_id."""
    root = tmp_path / "dtu"
    make_tree(root, slots=(1,), levels=(0.0,))
    extra = root / "top.fits"
    some = sorted((root / RUN).glob("*.fits"))
    extra.write_bytes(some[0].read_bytes() + b"\0" * 2880)
    src = posix(root)
    with LabCatalog(tmp_path / "cat.db", tmp_path / "raw.db") as lc:
        lc.scan(src)
        lc.extract(src)
        lc.resolve()                                        # nothing to resolve
        backend = lc.backend(src)
    c = client(CatalogTree(tmp_path / "cat.db", tmp_path / "raw.db", [backend]))
    assert list(c) == ["by_content", "_unprofiled"]
    top = c["_unprofiled"]["lab"]
    assert list(c["_unprofiled"]) == ["lab"]
    assert list(top) == [RUN.split("/")[0], "top.fits"] and len(top) == 2
    run = c["_unprofiled/lab/" + RUN]
    assert list(run) == [p.name for p in some] and len(run) == len(some)   # no sidecar files
    assert list(run)[1:3] == [p.name for p in some[1:3]]
    f = run[some[1].name]
    assert f.metadata["rel_path"] == f"{RUN}/{some[1].name}" and f.metadata["content_present"]
    assert f["AMPF"].metadata["header"]["TAPCHAN"] == 38
    pixels = f["AMPF"].read()
    assert pixels.shape == (4, 6)
    assert len(c["by_content"]) == len(some) + 1
    assert (c["by_content"][f.metadata["content_id"]]["AMPF"].read() == pixels).all()
    listed = f"{some[1].name}~{f.metadata['content_id']}"   # file names for Tiled's web pages
    assert listed in list(c["by_content"])
    assert (c["by_content"][listed]["AMPF"].read() == pixels).all()
    for missing in ("_unprofiled/nosuch", f"_unprofiled/lab/{RUN}/no.fits", "by_content/sha256:0"):
        with pytest.raises(KeyError):
            c[missing]


def test_unprofiled_files_beside_a_profile(catalog):
    """Only what no resolve covers is listed; a later resolve moves files to their profile."""
    tmp, root, backend = catalog
    (root / "other").mkdir()
    name = sorted((root / RUN).glob("*.fits"))[0]
    (root / "other" / "image.fits").write_bytes(name.read_bytes() + b"\0" * 2880)
    c = client(CatalogTree(tmp / "cat.db", tmp / "raw.db", [backend]))
    assert list(c) == ["dtu_v0", "by_content"] and len(c["by_content"]) == 12
    with LabCatalog(tmp / "cat.db", tmp / "raw.db", ProfileSet.load(PROFILES)) as lc:
        lc.scan(posix(root))
        lc.extract(posix(root))
        lc.resolve()
    assert list(c) == ["dtu_v0", "by_content", "_unprofiled"] and len(c["by_content"]) == 13
    assert list(c["_unprofiled/lab"]) == ["other"]
    assert list(c["_unprofiled/lab/other"]) == ["image.fits"]
    ids = [k.rsplit("~", 1)[1] for k in c["by_content"]]
    assert ids == sorted(ids) and len(ids) == 13
    with sqlite3.connect(tmp / "cat.db") as db:             # as before any resolve
        db.execute("DELETE FROM resolution")
        db.execute("DELETE FROM generated_table")
    assert len(c["_unprofiled/lab/" + RUN]) == 12


def test_content_not_present_is_a_clear_404(catalog):
    tmp, root, backend = catalog
    c = client(CatalogTree(tmp / "cat.db", tmp / "raw.db"))  # no sources: structure only
    run = c["dtu_v0"].search(Eq("test_type", "ptc"))
    f = run[list(run)[0]][sorted(run[list(run)[0]])[0]]
    assert f["AMPE"].shape == (4, 6)
    with pytest.raises(ClientError, match="404.*reads no sources"):
        f["AMPE"].read()
    c2 = client(CatalogTree(tmp / "cat.db", tmp / "raw.db", [backend]))
    run2 = c2["dtu_v0"].search(Eq("test_type", "ptc"))
    name = sorted(run2[list(run2)[0]])[0]
    (root / RUN / name).unlink()  # gone since the scan
    f2 = run2[list(run2)[0]][name]
    assert f2.metadata["content_present"] is False
    with pytest.raises(ClientError, match=f"404.*listed at lab:{RUN}/{name}"):
        f2["AMPE"].read()


def test_tree_follows_catalog_updates(catalog):
    tmp, _, _ = catalog
    c = client(CatalogTree(tmp / "cat.db", tmp / "raw.db"))
    assert c["dtu_v0"].metadata["n_runs"] == 1
    with sqlite3.connect(tmp / "cat.db") as db:  # another connection, e.g. a resolve
        db.execute("INSERT INTO dtu_v0__runs(run_key, n_files) VALUES ('elsewhere/run2', 0)")
    p = c["dtu_v0"]
    assert p.metadata["n_runs"] == 2 and p.metadata["run_prefix"] == ""


def test_common_dir_and_image_structure():
    assert _common_dir(["a/b/r1", "a/b/r2", "a/c/r3"]) == "a/"
    assert _common_dir(["a/b/r1"]) == "a/b/"  # a lone run keeps its own name
    assert _common_dir(["r1", "r2"]) == ""
    img = {"NAXIS": 2, "NAXIS1": 550, "NAXIS2": 2080, "BITPIX": 16, "BZERO": 32768}
    assert _image_structure("compimage", img) == ((2080, 550), np.dtype("uint16"))
    assert _image_structure("image", {**img, "BSCALE": 2.0})[1] == np.dtype("float32")
    assert _image_structure("image", {"NAXIS": 2, "NAXIS1": 4, "NAXIS2": 3, "BITPIX": -64}) \
        == ((3, 4), np.dtype("float64"))
    raw = {"ZNAXIS": 2, "ZNAXIS1": 6, "ZNAXIS2": 4, "ZBITPIX": 32, "NAXIS": 2, "BITPIX": 8}
    assert _image_structure("compimage", raw) == ((4, 6), np.dtype("int32"))
    assert _image_structure("primary", {"NAXIS": 0, "BITPIX": 8}) is None
    assert _image_structure("bintable", img) is None


@pytest.mark.parametrize("node", ["", "first", "group/second"])
def test_page_links_reach_the_catalog(catalog, node):
    """The links Datasette's pages show, on a server with one catalog or several."""
    from fastapi.testclient import TestClient
    from tiled.server.app import build_app_from_config

    from labcatalog.datasette_plugin import tiled_links
    tmp, root, _ = catalog
    args = {"db": str(tmp / "cat.db"), "raw_db": str(tmp / "raw.db"), "root": str(root), "source": "lab"}
    trees = [{"path": f"/{p}", "tree": "labcatalog.tiled_tree:from_config", "args": args}
             for p in ([""] if not node else ["first", "group/second"])]
    config = {"trees": trees, "authentication": {"allow_anonymous_access": True}}
    with sqlite3.connect(tmp / "cat.db") as db:
        cid = db.execute("SELECT content_id FROM dtu_v0__files LIMIT 1").fetchone()[0]
    server = "http://testserver"
    base = f"{server}/api/v1/metadata/{node}" if node else server
    run = tiled_links(base, "dtu_v0", run_key=RUN)
    file = tiled_links(base, "dtu_v0", content_id=cid)
    with TestClient(build_app_from_config(config), base_url=server) as c:
        def get(url):
            r = c.get(url)
            assert r.status_code == 200, (url, r.text)
            return r.json()["data"]
        assert get(run["metadata"])["attributes"]["metadata"]["run_key"] == RUN
        assert len(get(run["files"])) == 12
        assert get(file["metadata"])["attributes"]["metadata"]["content_id"] == cid
        assert "AMPE" in [h["id"] for h in get(file["hdus"])]


def test_tiled_config_with_logins(catalog):
    """from_config under a Tiled config with a login provider: anonymous access refused."""
    from fastapi.testclient import TestClient
    from tiled.server.app import build_app_from_config
    tmp, root, _ = catalog
    config = {
        "authentication": {
            "secret_keys": ["0123456789abcdef0123456789abcdef"],
            "allow_anonymous_access": False,
            "providers": [{"provider": "local",
                           "authenticator": "tiled.authenticators:DictionaryAuthenticator",
                           "args": {"users_to_passwords": {"alice": "pw1"}}}]},
        "database": {"uri": f"sqlite:///{tmp}/auth.db", "init_if_not_exists": True},
        "trees": [{"path": "/", "tree": "labcatalog.tiled_tree:from_config",
                   "args": {"db": str(tmp / "cat.db"), "raw_db": str(tmp / "raw.db"),
                            "root": str(root), "source": "lab"}}],
    }
    with sqlite3.connect(tmp / "cat.db") as db:
        cid = db.execute("SELECT content_id FROM dtu_v0__files LIMIT 1").fetchone()[0]
    with TestClient(build_app_from_config(config)) as c:
        url = f"/api/v1/array/full/by_content/{cid}/AMPE"
        assert c.get(url).status_code == 401
        assert c.post("/api/v1/auth/provider/local/token",
                      data={"username": "alice", "password": "nope"}).status_code == 401
        tok = c.post("/api/v1/auth/provider/local/token",
                     data={"username": "alice", "password": "pw1"}).json()["access_token"]
        r = c.get(url, headers={"Authorization": f"Bearer {tok}"},
                  params={"format": "application/json", "slice": "0:2,0:3"})
        assert r.status_code == 200 and np.asarray(r.json()).shape == (2, 3)


@pytest.mark.parametrize("sl", [
    np.s_[::4, ::4], np.s_[:, ::4], np.s_[::4, :], np.s_[..., ::3], np.s_[2:9, 1:14:5],
    np.s_[:, ::-1], np.s_[:, 12:2:-3], np.s_[3, ::2], np.s_[::2], np.s_[:, 5], np.s_[...],
    np.s_[:, 5:5:2], np.s_[1:3, 2:4]])
def test_stepped_reads_never_step_along_a_row_in_astropy(tmp_path, sl):
    """astropy reads an uncompressed image pixel by pixel for a step on the last axis."""
    from astropy.io import fits

    from labcatalog.tiled_tree import _read_section
    data = np.arange(11 * 17, dtype=">i2").reshape(11, 17)
    fits.PrimaryHDU(data).writeto(tmp_path / "a.fits")
    asked = []

    class Spy:
        def __getitem__(self, key):
            asked.append(key)
            return hdul[0].section[key]

    sl = sl if isinstance(sl, tuple) else (sl,)
    with fits.open(tmp_path / "a.fits", memmap=False) as hdul:
        got = _read_section(Spy(), sl, data.shape)
    np.testing.assert_array_equal(got, data[sl])
    if len(sl) == 2 and isinstance(sl[1], slice):
        assert asked[0][1].step in (None, 1)


def test_present_only(catalog):
    """List only files a source had at its last scan; links to the others still answer."""
    tmp, root, backend = catalog
    files = sorted((root / RUN).glob("*.fits"))
    far = root / "other" / "far.fits"                       # no profile, not present
    far.parent.mkdir()
    far.write_bytes(files[0].read_bytes() + b"\0" * 2880)
    with LabCatalog(tmp / "cat.db", tmp / "raw.db", ProfileSet.load(PROFILES)) as lc:
        lc.scan(posix(root))
        lc.extract(posix(root))
        lc.resolve()
    here = [p.name for p in files[1:3]]

    def present(names):
        with sqlite3.connect(tmp / "cat.db") as db:         # as an annex scan records it
            db.execute("UPDATE file_path SET present = 0")
            db.executemany("UPDATE file_path SET present = 1 WHERE rel_path = ?",
                           [(n,) for n in names])

    present([f"{RUN}/{n}" for n in here])
    every = client(CatalogTree(tmp / "cat.db", tmp / "raw.db", [backend]))
    c = client(CatalogTree(tmp / "cat.db", tmp / "raw.db", [backend], present_only=True))
    assert list(every) == ["dtu_v0", "by_content", "_unprofiled"]
    assert list(c) == ["dtu_v0", "by_content"]
    p = c["dtu_v0"]
    assert p.metadata["run_prefix"] == every["dtu_v0"].metadata["run_prefix"]  # same paths
    run = c["dtu_v0/" + RUN[len(p.metadata["run_prefix"]):]]
    assert list(run) == here and len(run) == 2
    assert len(run.search(Eq("image_type", "bias"))) <= 2 < len(
        every["dtu_v0"][RUN.replace("/", "~")].search(Eq("image_type", "bias")))
    assert len(p.search(Eq("test_type", "ptc"))) == 1
    assert sorted(k.split("~")[0] for k in c["by_content"]) == here and len(c["by_content"]) == 2
    with sqlite3.connect(tmp / "cat.db") as db:
        cid = db.execute("SELECT content_id FROM file_path WHERE rel_path = ?",
                         (f"{RUN}/{files[0].name}",)).fetchone()[0]
    assert "AMPF" in c["by_content"][cid]                   # not listed, but links work

    present(["other/far.fits"])                             # noticed without a restart
    assert list(c) == ["by_content", "_unprofiled"]
    assert list(c["_unprofiled/lab/other"]) == ["far.fits"]
    with pytest.raises(ValueError, match="needs the sources"):
        CatalogTree(tmp / "cat.db", present_only=True)
    with sqlite3.connect(tmp / "cat.db") as db:
        db.execute("ALTER TABLE file_path DROP COLUMN present")
    with pytest.raises(ValueError, match="does not record"):
        CatalogTree(tmp / "cat.db", None, [backend], present_only=True)


def test_by_content_lists_every_file(tmp_path):
    """More than Tiled's exact_count_limit (100), after which it would take a lower bound."""
    with LabCatalog(tmp_path / "cat.db", tmp_path / "raw.db"):
        pass
    with sqlite3.connect(tmp_path / "cat.db") as db:
        for i in range(250):
            cid = f"sha256:{i:064x}"
            db.execute("INSERT INTO file_content (content_id, size, extracted_at) VALUES (?, 1, 'x')", (cid,))
            db.execute("INSERT INTO file_path (source_id, rel_path, content_id) VALUES ('s', ?, ?)",
                       (f"f{i}.fits", cid))
    c = client(CatalogTree(tmp_path / "cat.db"))
    assert len(c["by_content"]) == len(list(c["by_content"])) == 250


def test_hdf5_datasets(tmp_path):
    h5py = pytest.importorskip("h5py")
    root = tmp_path / "cam"
    root.mkdir()
    image = np.arange(30 * 40, dtype="uint16").reshape(30, 40)
    with h5py.File(root / "a.H5", "w") as f:
        f.attrs["Camera/gain"] = 2.0
        f["top"] = np.arange(5.0)
        d = f.create_dataset("arrays/Image_0000", data=image, chunks=(7, 7), compression="gzip")
        d.attrs["temperature"] = -20.5
        f["arrays/deep/cube"] = np.arange(24, dtype=">i4").reshape(2, 3, 4)
        f["other/note"] = "text"
        f["other/one"] = 3
        f["other/pairs"] = np.zeros(2, dtype=[("a", "i4"), ("b", "f8")])
        f.create_group("info").attrs["who"] = "x"
    src = posix(root)
    src.include = ["**/*.H5"]
    with LabCatalog(tmp_path / "cat.db", tmp_path / "raw.db") as lc:
        lc.scan(src)
        lc.extract(src)
        backend = lc.backend(src)
    c = client(CatalogTree(tmp_path / "cat.db", tmp_path / "raw.db", [backend]))
    f = c["_unprofiled/lab/a.H5"]
    assert list(f) == ["PRIMARY", "arrays", "info", "other", "top"]
    assert f["PRIMARY"].metadata["header"]["Camera/gain"] == 2.0
    assert f["info"].metadata["header"] == {"who": "x"} and len(f["info"]) == 0
    assert list(f["arrays"]) == ["Image_0000", "deep"]
    a = f["arrays"]["Image_0000"]
    assert a.shape == (30, 40) and a.dtype == np.uint16
    assert a.metadata["header"]["temperature"] == -20.5
    np.testing.assert_array_equal(a.read(), image)
    np.testing.assert_array_equal(a[3:9, ::4], image[3:9, ::4])
    cube = f["arrays/deep/cube"]
    np.testing.assert_array_equal(cube[1], np.arange(12, 24).reshape(3, 4))
    np.testing.assert_array_equal(f["top"].read(), np.arange(5.0))
    for name in ("note", "one", "pairs"):                   # no numeric array: attributes only
        assert f["other"][name].item["attributes"]["structure_family"] == "container"
    for missing in ("arrays/no", "arr", "arrays/Image_0000/x"):
        with pytest.raises((KeyError, TypeError)):
            f[missing]
    (root / "a.H5").unlink()
    with pytest.raises(ClientError, match="not present"):
        a.read()


@pytest.mark.parametrize("sl", [
    np.s_[...], np.s_[::-1], np.s_[1, ::-2], np.s_[..., ::-1], np.s_[:, 2:0:-1, 1:3], np.s_[0, ..., 1],
    np.s_[:, 1:1:-1], np.s_[1], np.s_[::-1, 1, ::-3], np.s_[:, -2:, -1]])
def test_hdf5_slices(tmp_path, sl):
    h5py = pytest.importorskip("h5py")
    from labcatalog.tiled_tree import _read_dataset
    data = np.arange(2 * 3 * 7).reshape(2, 3, 7)
    with h5py.File(tmp_path / "a.h5", "w") as f:
        f["x"] = data
        got = _read_dataset(f["x"], sl if isinstance(sl, tuple) else (sl,))
    np.testing.assert_array_equal(got, data[sl])
