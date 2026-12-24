"""`labcatalog package`: a self-contained, read-only copy of a catalog to serve elsewhere."""
import asyncio
import json
import sqlite3
import tarfile

import pytest
import yaml

from labcatalog.cli import main

from test_concepts import resolved
from test_extract_discover import PROFILES

pytestmark = pytest.mark.filterwarnings("ignore::astropy.io.fits.verify.VerifyWarning")


def packaged(tmp_path, **kw):
    lc, _ = resolved(tmp_path)
    lc.resolve()
    return lc, lc.package(tmp_path / "pkg", "dtu", **kw)


def test_package_contents(tmp_path):
    lc, res = packaged(tmp_path, include_raw=True, archive=True)
    out = tmp_path / "pkg"
    assert set(res.files) == {"dtu.db", "dtu_raw.db", "metadata.yml", "inspect-data.json",
                              "manifest.json", "README.md"}
    for name in ("dtu.db", "dtu_raw.db"):
        c = sqlite3.connect(out / name)
        assert c.execute("PRAGMA journal_mode").fetchone()[0] == "delete"   # not WAL
        assert c.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        c.close()
    md = yaml.safe_load((out / "metadata.yml").read_text())
    assert "dtu_v0__runs" in md["databases"]["dtu"]["tables"]     # keyed by the package name
    inspect = json.loads((out / "inspect-data.json").read_text())
    assert set(inspect) == {"dtu", "dtu_raw"} and inspect["dtu"]["file"] == "dtu.db"
    c = sqlite3.connect(out / "dtu.db")
    n = c.execute("SELECT count(*) FROM dtu_v0__files").fetchone()[0]
    assert inspect["dtu"]["tables"]["dtu_v0__files"]["count"] == n == 12
    m = res.manifest
    assert m["name"] == "dtu" and m["files"]["dtu.db"]["size"] == (out / "dtu.db").stat().st_size
    tables = m["profiles"]["dtu_v0"]["tables"]
    assert tables["dtu_v0__files"] == {"kind": "files", "rows": 12}
    assert sum(v["files"] for v in m["profiles"]["dtu_v0"]["variants"]) == 12
    assert len(m["profiles"]["dtu_v0"]["config_sha256"]) == 16     # which profile version
    assert list(m["sources"]) == [r[0] for r in c.execute("SELECT DISTINCT source_id FROM file_path")]
    assert "datasette ." in (out / "README.md").read_text()
    with tarfile.open(res.archive) as tar:
        assert "pkg/dtu.db" in tar.getnames()


def test_package_refuses_a_non_empty_directory(tmp_path):
    lc, _ = packaged(tmp_path)
    with pytest.raises(ValueError, match="not empty"):
        lc.package(tmp_path / "pkg", "dtu")
    assert lc.package(tmp_path / "pkg", "dtu", force=True).files["dtu.db"] > 0
    with pytest.raises(ValueError, match="package name"):
        lc.package(tmp_path / "other", "my catalog")


def test_package_serves_immutable(tmp_path):
    datasette_app = pytest.importorskip("datasette.app")
    packaged(tmp_path)
    ds = datasette_app.Datasette(config_dir=tmp_path / "pkg")

    async def check():
        db = ds.get_database("dtu")
        assert not db.is_mutable                                     # from inspect-data.json
        assert (await db.table_counts())["dtu_v0__files"] == 12
        r = await ds.client.get("/dtu/dtu_v0__runs.json?_shape=array")
        assert r.status_code == 200 and len(r.json()) == 1
        assert (await ds.client.get("/")).status_code == 200

    asyncio.run(check())


def test_cli_package(tmp_path, capsys):
    lc, _ = resolved(tmp_path)
    lc.resolve()
    db = tmp_path / "catalog.db"
    lc.catalog.db.execute(f"VACUUM INTO '{db}'")  # the test catalog lives in memory
    out = tmp_path / "pkg"
    assert main(["package", "--db", str(db), "--profiles", str(PROFILES), "--out", str(out)]) == 0
    text = capsys.readouterr().out
    assert f"serve with: datasette {out}" in text and "dtu_v0: 1 runs" in text
    assert (out / "catalog.db").exists()                             # name = the DB file's stem
    assert main(["package", "--db", str(db), "--out", str(out)]) == 2   # not empty


def test_slim_by_default_full_on_request(tmp_path):
    lc, res = packaged(tmp_path)
    c = sqlite3.connect(tmp_path / "pkg" / "dtu.db")
    names = {n for (n,) in c.execute("SELECT name FROM sqlite_master")}
    assert "condition" not in names and "file_concepts" not in names
    assert not any(n.startswith("idx_condition") for n in names)
    assert "dtu_v0__files" in names and "catalog_guide" in names
    guide = {t for (t,) in c.execute("SELECT DISTINCT table_name FROM catalog_guide")}
    assert "condition" not in guide and "dtu_v0__files" in guide      # describes only what is there
    md = yaml.safe_load((tmp_path / "pkg" / "metadata.yml").read_text())
    assert "condition" not in md["databases"]["dtu"]["tables"]
    assert res.manifest["slim"] == {"left_out": ["file_concepts", "condition_all", "condition",
                                                "run_condition"]}
    assert "Slim package" in (tmp_path / "pkg" / "README.md").read_text()
    # the live catalog is untouched
    assert lc.catalog.db.execute("SELECT count(*) FROM condition").fetchone()[0] > 0

    full = lc.package(tmp_path / "full", "dtu", full=True)
    c = sqlite3.connect(tmp_path / "full" / "dtu.db")
    assert c.execute("SELECT count(*) FROM condition").fetchone()[0] > 0
    assert c.execute("SELECT count(*) FROM file_concepts").fetchone()[0] == 12
    assert full.manifest["slim"] is None
    assert full.files["dtu.db"] > res.files["dtu.db"]


def test_package_without_presence(tmp_path):
    """--no-presence: no column says which files had content on the building machine, and
    neither the guide, the metadata nor the dashboards mention one; the live catalog keeps it."""
    import warnings
    lc, _ = packaged(tmp_path)
    with warnings.catch_warnings():
        warnings.simplefilter("error")      # the profile's content_present facet: no warning
        res = lc.package(tmp_path / "bare", "dtu", presence=False)
    c = sqlite3.connect(tmp_path / "bare" / "dtu.db")
    for t in ("dtu_v0__files", "dtu_v0__runs", "dtu_v0__exposures", "file_path", "resolution"):
        cols = {r[1] for r in c.execute(f"PRAGMA table_info({t})")}
        assert not cols & {"content_present", "n_present", "present"}, t
    assert c.execute("SELECT count(*) FROM catalog_guide WHERE column_name IN "
                     "('content_present', 'n_present')").fetchone()[0] == 0
    text = (tmp_path / "bare" / "metadata.yml").read_text()
    assert "content_present" not in text and "n_present" not in text
    md = yaml.safe_load(text)
    q = md["plugins"]["datasette-dashboards"]["dtu_v0-run"]["charts"]["files"]["query"]
    run = c.execute("SELECT run_key FROM dtu_v0__runs").fetchone()[0]
    assert c.execute(q.replace(":run_key", "?"), [run]).fetchall()
    assert res.manifest["presence"] is False
    assert "--no-presence" in (tmp_path / "bare" / "README.md").read_text()
    assert lc.catalog.db.execute("SELECT sum(content_present) FROM dtu_v0__files").fetchone()[0]


def test_package_with_a_data_url(tmp_path):
    lc, res = packaged(tmp_path, data_urls={"*": "https://data.example/dtu"})
    md = yaml.safe_load((tmp_path / "pkg" / "metadata.yml").read_text())
    assert md["databases"]["dtu"]["plugins"]["labcatalog"]["data_urls"] == \
        {"*": "https://data.example/dtu"}
    assert res.manifest["data_urls"] == {"*": "https://data.example/dtu"}
