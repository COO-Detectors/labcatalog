"""`labcatalog site`: several packages merged into one Datasette directory."""
import asyncio
import json
import sqlite3

import pytest
import yaml
from test_concepts import resolved
from test_extract_discover import RUN, lab, posix
from test_hdf5 import WINTER_RUN, magis_file

from labcatalog.cli import main
from labcatalog.notes import Note
from labcatalog.site import SiteBuilder, SiteConfig, SiteError

pytestmark = pytest.mark.filterwarnings("ignore::astropy.io.fits.verify.VerifyWarning")

PKG_LINKS = {"tiled_url": "https://elsewhere.example", "data_urls": {"*": "https://old.example"}}


def dtu(tmp_path, out="dtu_pkg", name="dtu", **kw):
    d = tmp_path / f"src_{out}"
    d.mkdir()
    lc, _ = resolved(d)
    lc.resolve()
    lc.package(tmp_path / out, name, **kw)


def magis(tmp_path, **kw):
    d = tmp_path / "src_magis"
    root = d / "repo"
    magis_file(root / WINTER_RUN / "MAGISBias-000-0_2025-01-10_10-00-05.H5", clock=False)
    lc, src = lab(d), posix(root)
    lc.scan(src)
    lc.extract(src)
    lc.resolve()
    lc.package(tmp_path / "magis_pkg", "magis", **kw)


def config(tmp_path, **catalogs):
    p = tmp_path / "site.yml"
    p.write_text(yaml.safe_dump({"title": "Test data", "catalogs": catalogs}))
    return p


def build(tmp_path, **catalogs):
    return SiteBuilder(SiteConfig.load(config(tmp_path, **catalogs))).write(tmp_path / "site")


def two(tmp_path):
    dtu(tmp_path, **PKG_LINKS)
    magis(tmp_path, presence=False, **PKG_LINKS)
    return {"dtu": {"package": "dtu_pkg", "tiled_url": "https://tiled.example/",
                    "data_url": {"dtu_v0": "https://data.example/dtu/"}},
            "magis": {"package": "magis_pkg", "data_note": "Catalog only: data elsewhere"}}


def test_site_merges_packages_and_sets_the_links(tmp_path):
    res = build(tmp_path, **two(tmp_path))
    site = tmp_path / "site"
    assert res.warnings == []
    md = yaml.safe_load((site / "metadata.yml").read_text())
    assert md["title"] == "Test data" and list(md["databases"]) == ["dtu", "magis"]
    block = {n: d["plugins"]["labcatalog"] for n, d in md["databases"].items()}
    # this server's links, never the ones the packages were built with
    assert block["dtu"]["tiled_url"] == "https://tiled.example"
    assert block["dtu"]["data_urls"] == {"dtu_v0": "https://data.example/dtu"}
    assert not {"tiled_url", "data_urls"} & set(block["magis"])
    assert block["magis"]["data_note"] == "Catalog only: data elsewhere"
    assert "elsewhere.example" not in (site / "metadata.yml").read_text()
    assert {"dtu_v0-run", "magis-run"} <= set(md["plugins"]["datasette-dashboards"])
    assert set(json.loads((site / "inspect-data.json").read_text())) == {"dtu", "magis"}
    m = json.loads((site / "site.json").read_text())
    assert m["catalogs"]["dtu"]["profiles"]["dtu_v0"]["files"] == 12
    assert sorted(p.name for p in site.iterdir()) == m["files"]
    assert not list(tmp_path.glob(".site*"))


def test_site_pages(tmp_path):
    app = pytest.importorskip("datasette.app").Datasette
    build(tmp_path, **two(tmp_path))
    ds = app(config_dir=tmp_path / "site")

    def get(path):
        r = asyncio.run(ds.client.get(path))
        assert r.status_code == 200, r.text[-500:]
        return r.text

    assert not ds.get_database("dtu").is_mutable and not ds.get_database("magis").is_mutable
    home = get("/")
    assert 0 < home.index("<h2>dtu (dtu_v0)</h2>") < home.index("<h2>magis</h2>")      # the config's order
    assert home.count('<p class="lc-data-note">Catalog only: data elsewhere') == 1
    page = {}
    for db, prof in (("dtu", "dtu_v0"), ("magis", "magis")):
        c = sqlite3.connect(tmp_path / "site" / f"{db}.db")
        key = {"runs": c.execute(f"SELECT run_key FROM {prof}__runs").fetchone()[0],
               "files": c.execute(f"SELECT content_id FROM {prof}__files").fetchone()[0]}
        for kind, k in key.items():
            page[db, kind] = get(ds.urls.row(db, f"{prof}__{kind}",
                                             pytest.importorskip("datasette.utils").tilde_encode(k)))
    assert "--catalog-url http://localhost --push" in page["dtu", "runs"]
    (tmp_path / "site" / "settings.json").write_text('{"force_https_urls": true}')   # behind a proxy
    ds = app(config_dir=tmp_path / "site")
    c = sqlite3.connect(tmp_path / "site" / "dtu.db")
    run = pytest.importorskip("datasette.utils").tilde_encode(
        c.execute("SELECT run_key FROM dtu_v0__runs").fetchone()[0])
    assert "--catalog-url https://localhost --push" in get(f"/dtu/dtu_v0__runs/{run}")
    for kind in ("runs", "files"):
        assert "https://tiled.example" in page["dtu", kind] and "lc-data-note\">" not in page["dtu", kind]
        assert "Catalog only: data elsewhere" in page["magis", kind]
        assert "Pixels (Tiled)" not in page["magis", kind]


def test_site_reads_notes_into_its_own_copy(tmp_path):
    dtu(tmp_path)
    notes = tmp_path / "notes" / "2026"
    notes.mkdir(parents=True)
    (notes / "a.md").write_text(Note("run", RUN, "Light leak seen.", profile="dtu_v0").render())
    (notes / "b.md").write_text(Note("run", "no/such/run", "Lost.").render())
    cat = {"package": "dtu_pkg", "notes": "notes", "data_url": "https://data.example"}
    res = build(tmp_path, dtu=cat)
    assert res.manifest["catalogs"]["dtu"]["notes"] == 2
    assert len(res.warnings) == 1 and "no run no/such/run" in res.warnings[0]
    count = "SELECT count(*) FROM annotation"
    site_db = tmp_path / "site" / "dtu.db"
    c = sqlite3.connect(site_db)
    assert c.execute(count).fetchone() == (2,)
    assert c.execute("SELECT count(*) FROM annotation_fts WHERE annotation_fts MATCH 'leak'"
                     ).fetchone() == (1,)
    c.close()
    assert sqlite3.connect(tmp_path / "dtu_pkg" / "dtu.db").execute(count).fetchone() == (0,)
    inspect = json.loads((tmp_path / "site" / "inspect-data.json").read_text())["dtu"]
    assert inspect["tables"]["annotation"]["count"] == 2
    assert inspect["size"] == site_db.stat().st_size
    build(tmp_path, dtu=cat)        # the package is unchanged, so it can be used again


def test_rebuild_keeps_added_files_and_a_failed_build_changes_nothing(tmp_path):
    cats = two(tmp_path)
    build(tmp_path, **cats)
    site = tmp_path / "site"
    (site / "settings.json").write_text("{}")
    (site / "static").mkdir()
    (site / "static" / "logo.svg").write_text("<svg/>")
    build(tmp_path, dtu=cats["dtu"])
    build(tmp_path, dtu=cats["dtu"])                # kept again, not only once
    assert (site / "static" / "logo.svg").exists() and (site / "settings.json").exists()
    assert not (site / "magis.db").exists()         # a catalog taken out of the config goes
    before = (site / "site.json").read_text()
    with (tmp_path / "magis_pkg" / "magis.db").open("ab") as fp:
        fp.write(b"x")
    with pytest.raises(SiteError, match="does not match"):
        build(tmp_path, **cats)
    (tmp_path / "empty").mkdir()
    with pytest.raises(SiteError, match="notes"):
        build(tmp_path, dtu=cats["dtu"] | {"notes": "nowhere"})     # fails while writing
    assert (site / "site.json").read_text() == before
    assert not list(tmp_path.glob(".site*"))
    other = tmp_path / "other"
    other.mkdir()
    (other / "mine.txt").write_text("keep")
    with pytest.raises(SiteError, match="not a site"):
        SiteBuilder(SiteConfig.load(config(tmp_path, dtu=cats["dtu"]))).write(other)
    assert (other / "mine.txt").exists()


def test_site_collisions_and_warnings(tmp_path):
    dtu(tmp_path)
    dtu(tmp_path, out="dtu2_pkg", name="dtu2")
    link = {"data_url": "https://data.example"}
    with pytest.raises(SiteError, match="both have a dashboard dtu_v0-run"):
        build(tmp_path, dtu={"package": "dtu_pkg"}, dtu2={"package": "dtu2_pkg"})
    with pytest.raises(SiteError, match="database is called 'dtu'.*--name other"):
        build(tmp_path, other={"package": "dtu_pkg"})
    same = {"tiled_url": "https://tiled.example"}
    with pytest.raises(SiteError, match="same tiled_url.*api/v1/metadata/CATALOG"):
        build(tmp_path, dtu={"package": "dtu_pkg"} | same, dtu2={"package": "dtu2_pkg"} | same)
    with pytest.raises(SiteError, match="unknown profile.*nope"):
        build(tmp_path, dtu={"package": "dtu_pkg", "data_url": {"nope": "https://x.example"}})
    assert any("--no-presence" in w for w in build(tmp_path, dtu={"package": "dtu_pkg"}).warnings)

    md = tmp_path / "dtu2_pkg" / "metadata.yml"      # another profile, the same unit differently
    text = yaml.safe_load(md.read_text())
    text.pop("plugins")
    text["custom_units"] = ["electron = 2 * count"]
    md.write_text(yaml.safe_dump(text))
    one = tmp_path / "dtu_pkg" / "metadata.yml"
    text = yaml.safe_load(one.read_text())
    text["custom_units"] = ["electron = [electron]"]
    one.write_text(yaml.safe_dump(text))
    with pytest.raises(SiteError, match="define the unit electron differently"):
        build(tmp_path, dtu={"package": "dtu_pkg"}, dtu2={"package": "dtu2_pkg"})

    m = tmp_path / "dtu_pkg" / "manifest.json"
    m.write_text(json.dumps(json.loads(m.read_text()) | {"labcatalog_version": "0.0.1"}))
    (w,) = build(tmp_path, dtu={"package": "dtu_pkg"} | link).warnings
    assert "packaged by labcatalog 0.0.1" in w


@pytest.mark.parametrize("text, message", [
    ("title: x", "needs `catalogs:`"),
    ("catalogs: {a: {}}", "give `package: DIR`"),
    ("catalogs: {a: {package: p, tiled: x}}", "unknown key.*tiled"),
    ("catalogs: {a: {package: p, tiled_url: host}}", "not a URL"),
    ("catalogs: {a: {package: p}}\nport: 1", "unknown key.*port"),
    ("catalogs: [", "site.yml"),
])
def test_bad_site_configs(tmp_path, text, message):
    p = tmp_path / "site.yml"
    p.write_text(text)
    with pytest.raises(SiteError, match=message):
        SiteConfig.load(p)


def test_cli_site(tmp_path, capsys):
    dtu(tmp_path)
    cfg = config(tmp_path, dtu={"package": "dtu_pkg", "data_url": "https://data.example"})
    out = tmp_path / "site"
    assert main(["site", "--config", str(cfg), "--out", str(out)]) == 0
    text = capsys.readouterr().out
    assert "dtu_v0: 1 runs, 12 files; links: downloads" in text and f"datasette {out}" in text
    cfg.write_text(cfg.read_text().replace("dtu_pkg", "gone"))
    assert main(["site", "--config", str(cfg), "--out", str(out)]) == 2
    assert "no package directory" in capsys.readouterr().err
