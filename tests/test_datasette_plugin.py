"""Datasette display (labcatalog.datasette_plugin) and the run-page excerpts resolve stores."""
import asyncio

import pytest
from test_extract_discover import PROFILES, RUN, posix
from test_sidecars import METADATA, profiles_with, tree

from labcatalog import LabCatalog, ProfileSet
from labcatalog.browse import DatasetteMetadata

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


def serve(lc, tiled_url=None):
    """GET pages of the catalog (cat.db, so database "cat") served with generated metadata."""
    md = DatasetteMetadata(lc.catalog, lc.profiles, tiled_url=tiled_url).build("cat")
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


def test_run_page_columns_per_test_type(tmp_path):
    import re

    from datasette.utils import tilde_encode
    lc, *_ = catalog(tmp_path)
    db = lc.catalog.db
    (kind,) = db.execute("SELECT test_type FROM dtu_v0__runs").fetchone()

    def use(run_page):
        d = tmp_path / str(len(list(tmp_path.iterdir())))
        d.mkdir()
        lc.profiles = profiles_with(d, "  run_page:", "  run_page:\n" + run_page + "    #")

    def heads(run_page):
        use(run_page)
        page = serve(lc)(f"/cat/dtu_v0__runs/{tilde_encode(RUN)}")
        table = page[page.index("<h2>Exposures</h2>"):]
        table = table[:table.index("</table>")]
        return re.findall(r"<th [^>]*>([^<]*)</th>", table), table

    own = f"    test_types: {{{kind}: {{exposure_columns: [detector_temp, image_type]}}}}\n"
    db.execute("UPDATE dtu_v0__exposures SET detector_temp_min=160, detector_temp_max=160")
    db.commit()
    cols, table = heads(own)
    assert cols == ["exposure_key", "n_files", "detector_temp", "image_type"]
    assert ">160 K<" in table and " to " not in table
    db.execute("UPDATE dtu_v0__exposures SET detector_temp_max=161.5")
    db.commit()
    assert ">160 to 161.5 K<" in heads(own)[1]
    # another test type's columns do not show here
    other = "    test_types: {nosuch: {exposure_columns: [detector_temp]}}\n"
    assert "detector_temp" not in heads(other)[0] and "image_type" in heads(other)[0]
    for bad, msg in (("{dark: [image_type]}", "must map"),
                     ("{dark: {exposure_columns: [nope]}}", "no column 'nope'")):
        use(f"    test_types: {bad}\n")
        md = DatasetteMetadata(lc.catalog, lc.profiles)
        md.build("cat")
        assert any(msg in w for w in md.warnings)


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


def test_run_keys_shown_without_the_shared_prefix(tmp_path):
    from datasette.utils import tilde_encode

    from labcatalog.datasette_plugin import short_key
    assert short_key("a/b/run1", "a/b/") == "run1"
    assert short_key("a/b/", "a/b/") == "a/b/" and short_key("x/run", "a/b/") == "x/run"
    lc, *_ = catalog(tmp_path)
    md = DatasetteMetadata(lc.catalog, lc.profiles).build("cat")
    prefix = md["databases"]["cat"]["plugins"]["labcatalog"]["profiles"]["dtu_v0"]["run_prefix"]
    assert prefix == RUN.rpartition("/")[0] + "/"     # one run: everything but its own name
    short, link = RUN.rpartition("/")[2], f"/cat/dtu_v0__runs/{tilde_encode(RUN)}"
    get = serve(lc)
    home = get("/")
    assert f'title="{RUN}">{short}</a>' in home and f"run keys below <code>{prefix}" in home
    runs = get("/cat/dtu_v0__runs")                   # the key column (Datasette's row link)
    assert f'href="{link}" title="{RUN}">{short}</a>' in runs
    files = get("/cat/dtu_v0__files")                 # run_key in other tables: link to the run
    assert f'href="{link}" title="{RUN}">{short}</a>' in files
    assert f'"run_key": "{RUN}"' in get("/cat/dtu_v0__files.json?_shape=array&_size=1")  # stored
    # a profile's browse.run_prefix wins; "" shows whole keys
    lc.profiles = profiles_with(tmp_path, "browse:\n", "browse:\n  run_prefix: ''\n")
    md = DatasetteMetadata(lc.catalog, lc.profiles).build("cat")
    assert "run_prefix" not in md["databases"]["cat"]["plugins"]["labcatalog"]["profiles"]["dtu_v0"]


def test_tiled_links_only_with_a_tiled_url(tmp_path):
    from datasette.utils import tilde_encode

    from labcatalog.datasette_plugin import tiled_links
    links = tiled_links("https://t.example", "dtu_v0", run_key="a/b/run 1")
    assert links["files"] == "https://t.example/api/v1/search/dtu_v0/a~b~run%201"
    assert tiled_links("https://t.example", "p", content_id="sha256:ab")["hdus"] \
        == "https://t.example/api/v1/search/by_content/sha256:ab"
    lc, *_ = catalog(tmp_path)
    cid = lc.catalog.db.execute("SELECT content_id FROM dtu_v0__files LIMIT 1").fetchone()[0]
    run_page, file_page = f"/cat/dtu_v0__runs/{tilde_encode(RUN)}", \
        f"/cat/dtu_v0__files/{tilde_encode(cid)}"
    get = serve(lc)                                    # no --tiled-url: no links at all
    for page in ("/cat/dtu_v0__files", run_page, file_page):
        assert "Tiled" not in get(page) and "api/v1" not in get(page)
    get = serve(lc, "https://tiled.example/")
    files = get("/cat/dtu_v0__files")
    assert f'href="https://tiled.example/api/v1/search/by_content/{cid}"' in files
    run = get(run_page)
    assert "Pixels (Tiled)" in run
    assert f'https://tiled.example/api/v1/search/dtu_v0/{RUN.replace("/", "~")}' in run
    page = get(file_page)
    assert "Pixels (Tiled)" in page and f'c[&#34;by_content&#34;][&#34;{cid}&#34;]' in page
    assert "?api_key=" not in files + run + page and "&api_key=" not in files + run + page


def test_presence_shown_in_files_tables_and_plot_links(tmp_path):
    """Files whose content the scan did not find are marked (column + greyed path); run pages
    link their plots when datasette-dashboards is installed."""
    import importlib.util

    from datasette.utils import tilde_encode
    lc, *_ = catalog(tmp_path)
    db = lc.catalog.db
    cid = db.execute("SELECT content_id FROM dtu_v0__files ORDER BY 1 LIMIT 1").fetchone()[0]
    db.execute("UPDATE file_path SET present=0 WHERE content_id=?", (cid,))
    db.commit()
    assert lc.resolve().presence_changed == 1
    get = serve(lc)
    files = get("/cat/dtu_v0__files?_size=max")
    assert files.count(">not fetched</span>") == 1 and "present</span>" in files
    assert files.count('class="lc-absent" title="content not fetched on the machine') == 1
    run = get(f"/cat/dtu_v0__runs/{tilde_encode(RUN)}")
    have = importlib.util.find_spec("datasette_dashboards") is not None
    assert ("plots of this run" in run) == have


def test_download_links_only_with_a_data_url(tmp_path):
    """--data-url: file paths link to the data server (same repository-relative paths); per
    profile or for all; nothing without it."""
    from datasette.utils import tilde_encode

    from labcatalog.datasette_plugin import data_url
    assert data_url({"data_urls": {"*": "https://d.example/repo"}}, "p", "a b/c.fits") \
        == "https://d.example/repo/a%20b/c.fits"
    assert data_url({"data_urls": {"q": "https://q.example"}}, "p", "x") is None
    assert data_url({"data_urls": {"p": "https://p.example", "*": "https://all"}}, "p", "r/",
                    directory=True) == "https://p.example/r/"
    lc, *_ = catalog(tmp_path)
    db = lc.catalog.db
    cid, rel = db.execute("SELECT content_id, rel_path FROM dtu_v0__files LIMIT 1").fetchone()
    pages = ("/cat/dtu_v0__files", f"/cat/dtu_v0__runs/{tilde_encode(RUN)}",
             f"/cat/dtu_v0__files/{tilde_encode(cid)}")
    get = serve(lc)
    assert not any("data.example" in get(p) or ">download<" in get(p) for p in pages)
    md = DatasetteMetadata(lc.catalog, lc.profiles,
                           data_urls={"dtu_v0": "https://data.example/dtu/"}).build("cat")
    from test_datasette_plugin import app
    ds = app()([str(lc.catalog.path)], metadata=md)

    def get(path):
        async def go():
            r = await ds.client.get(path)
            assert r.status_code == 200
            return r.text
        return asyncio.run(go())
    files, run, page = (get(p) for p in pages)
    assert f'href="https://data.example/dtu/{rel}"' in files and ">download</a>" in files
    assert f'href="https://data.example/dtu/{RUN}/"' in run
    assert "<h2>Download</h2>" in page and f'href="https://data.example/dtu/{rel}"' in page


def test_cli_data_url_parsing():
    from labcatalog.cli import _data_urls
    assert _data_urls(["https://a/x?y=1", "dtu_v0=https://b"]) == \
        {"*": "https://a/x?y=1", "dtu_v0": "https://b"}
    with pytest.raises(SystemExit):
        _data_urls(["not-a-url"])
