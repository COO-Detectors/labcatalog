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
