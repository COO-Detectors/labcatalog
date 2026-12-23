"""Datasette display (labcatalog.datasette_plugin) and the run-page excerpts resolve stores."""
import asyncio

import pytest

from labcatalog import LabCatalog, ProfileSet
from labcatalog.browse import DatasetteMetadata

from test_extract_discover import PROFILES, RUN, posix
from test_sidecars import METADATA, profiles_with, tree

pytestmark = pytest.mark.filterwarnings("ignore::astropy.io.fits.verify.VerifyWarning")


def catalog(tmp_path, profiles=None):
    root = tree(tmp_path)
    # a catalog file, not :memory:, so Datasette can open it
    lc = LabCatalog(tmp_path / "cat.db", tmp_path / "raw.db", profiles or ProfileSet.load(PROFILES))
    src = posix(root)
    lc.scan(src)
    lc.extract(src)
    st = lc.resolve()
    return lc, src, root, st


def excerpts(lc):
    return lc.catalog.db.execute(
        "SELECT run_key, name, path, value_json FROM run_sidecar ORDER BY name").fetchall()


def test_resolve_copies_run_page_excerpts(tmp_path):
    lc, src, root, st = catalog(tmp_path)
    rows = excerpts(lc)
    assert [(r[0], r[1], r[2]) for r in rows] == [(RUN, "procedure_log", ""),
                                                   (RUN, "run_metadata", "test_metadata")]
    assert '"FAR_RED"' in rows[1][3] and "file_manifest" not in rows[1][3]
    # a changed sidecar refreshes its excerpt
    (root / RUN / "metadata.yml").write_text(METADATA.replace("FAR_RED", "GREEN"))
    lc.scan(src)
    lc.extract(src)
    lc.resolve()
    assert '"GREEN"' in excerpts(lc)[1][3]
    # a gone sidecar removes it
    (root / RUN / "procedure_log.txt").unlink()
    lc.scan(src)
    lc.extract(src)
    lc.resolve()
    assert [r[1] for r in excerpts(lc)] == ["run_metadata"]


def test_bad_run_page_entries_warn(tmp_path):
    profiles = profiles_with(tmp_path, "      - {sidecar: procedure_log}\n",
                             "      - {sidecar: procedure_log}\n      - {sidecar: nope}\n"
                             "      - {sidecar: run_metadata, path: file_manifest}\n")
    lc, _, _, st = catalog(tmp_path, profiles)
    assert sum("browse.run_page" in w for w in st.warnings) == 2
    assert len(excerpts(lc)) == 2


def app():
    """Datasette (the `serve` extra); the tests that serve pages skip without it."""
    return pytest.importorskip("datasette.app").Datasette


def serve(lc):
    """GET pages of the catalog (cat.db, so database "cat") served with generated metadata."""
    md = DatasetteMetadata(lc.catalog, lc.profiles).build("cat")
    ds = app()([str(lc.catalog.path)], metadata=md)

    def get(path):
        async def go():
            r = await ds.client.get(path)
            assert r.status_code == 200, r.text[-500:]
            return r.text
        return asyncio.run(go())
    return get


def test_plugin_pages(tmp_path):
    lc, *_ = catalog(tmp_path)
    get = serve(lc)
    home = get("/")
    assert "dtu_v0" in home and "1 runs" in home and "12 files" in home
    assert RUN in home
    from datasette.utils import tilde_encode
    run = get(f"/cat/dtu_v0__runs/{tilde_encode(RUN)}")
    assert "Exposures" in run and "imtype=bias" in run
    assert "run_metadata: test_metadata" in run and "FAR_RED" in run   # mapping excerpt
    assert "taking biases" in run                                      # text lines
    files = get("/cat/dtu_v0__files")
    assert "1.514&nbsp;s" in files and 'title="1.514"' in files       # unit + full value


def test_plugin_leaves_other_databases_alone(tmp_path):
    ds_app = app()
    from labcatalog.datasette_plugin import fmt
    assert fmt(0.1 + 0.2, 6, "s") == "0.3 s" and fmt(None, 6) == "" and fmt("x", 6) == "x"
    lc, *_ = catalog(tmp_path)
    ds = ds_app([str(lc.catalog.path)])                      # no labcatalog plugin settings

    async def go():
        return await ds.client.get("/")
    r = asyncio.run(go())
    assert r.status_code == 200 and "Latest" not in r.text and "exposures</a>" not in r.text
