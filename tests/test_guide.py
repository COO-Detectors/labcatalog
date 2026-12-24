"""The catalog's own documentation table (guide.py)."""
import pytest

from labcatalog.browse import DatasetteMetadata

from test_concepts import resolved

pytestmark = pytest.mark.filterwarnings("ignore::astropy.io.fits.verify.VerifyWarning")


def guide(db, table):
    return {c: (k, u, d) for c, k, u, d in db.execute(
        "SELECT column_name, kind, unit, description FROM catalog_guide WHERE table_name=?",
        (table,))}


def test_resolve_writes_the_guide(tmp_path):
    lc, _ = resolved(tmp_path)
    lc.resolve()
    db = lc.catalog.db
    overview = guide(db, "")[""]
    assert overview[0] == "overview" and "Start here" in overview[2]
    assert guide(db, "concept")[""][0] == "core"
    assert guide(db, "generated_table")[""][0] == "bookkeeping"
    # every column of every generated table is described
    for (t,) in db.execute("SELECT name FROM generated_table"):
        cols = {r[1] for r in db.execute(f"PRAGMA table_info({t})")}
        assert cols == set(guide(db, t)) - {""}, t
    files = guide(db, "dtu_v0__files")
    assert files["exposure_time"] == ("value", "s", "Time the detector was exposed to light")
    assert files["led"][2].endswith("(defined by profile dtu_v0)")
    runs = guide(db, "dtu_v0__runs")
    assert runs[""][0] == "runs" and "<c>_min" in runs[""][2]
    assert runs["detector_temp_min"][:2] == ("value", "K")
    assert runs["detector_temp_min"][2].startswith("Smallest detector_temp in the group")
    assert runs["led_n"] == ("value", None, "Number of distinct led values in the group")
    assert runs["led"][2].startswith("led when every file of the group agrees")
    piv = guide(db, "dtu_v0__bias_voltage")
    assert piv["XVN1"] == ("value", "V", "bias_voltage for qualifier XVN1")
    assert piv["content_id"][0] == "key"


def test_generated_ddl_points_at_the_guide(tmp_path):
    lc, _ = resolved(tmp_path)
    lc.resolve()
    db = lc.catalog.db
    for (t,) in db.execute("SELECT name FROM generated_table"):
        sql = db.execute("SELECT sql FROM sqlite_master WHERE name=?", (t,)).fetchone()[0]
        assert f"SELECT * FROM catalog_guide WHERE table_name = '{t}'" in sql
    sql = db.execute("SELECT sql FROM sqlite_master WHERE name='catalog_guide'").fetchone()[0]
    assert "START HERE" in sql


def test_guide_follows_the_tables(tmp_path):
    lc, _ = resolved(tmp_path)
    lc.resolve()
    db = lc.catalog.db
    n = db.execute("SELECT count(*) FROM catalog_guide").fetchone()[0]
    lc.resolve()
    assert db.execute("SELECT count(*) FROM catalog_guide").fetchone()[0] == n   # rewritten
    md = DatasetteMetadata(lc.catalog, lc.profiles).build("cat")
    t = md["databases"]["cat"]["tables"]
    assert t["catalog_guide"]["facets"] == ["table_name", "kind"]
    assert list(t)[0] == "catalog_guide"      # listed first


def test_zero_config_catalog_gets_a_guide_from_datasette(tmp_path):
    from test_extract_discover import lab, make_tree, posix
    root = tmp_path / "dtu"
    make_tree(root, slots=(1,), levels=(1.0,))
    lc, src = lab(tmp_path, profiles=False), posix(root)
    lc.scan(src)
    lc.datasette_metadata(tmp_path / "md.yml", db_name="cat")
    rows = guide(lc.catalog.db, "file_path")
    assert rows[""][0] == "core"
    assert lc.catalog.db.execute(
        "SELECT count(*) FROM catalog_guide WHERE kind IN ('files', 'runs')").fetchone()[0] == 0
