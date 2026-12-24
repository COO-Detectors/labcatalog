"""Datasette metadata generated from a catalog (browse.py)."""
import shutil

import pytest
import yaml

from labcatalog import ProfileSet
from labcatalog.browse import DatasetteMetadata, datasette_unit
from labcatalog.cli import main

from test_concepts import resolved
from test_extract_discover import PROFILES

pytestmark = pytest.mark.filterwarnings("ignore::astropy.io.fits.verify.VerifyWarning")


def test_datasette_units():
    custom = set()
    assert datasette_unit("s", custom) == "s" and datasette_unit("K", custom) == "K"
    assert datasette_unit("electron/adu", custom) == "electron/adu"
    assert custom == {"electron", "adu"}            # defined as their own base units
    assert datasette_unit("degC", custom) is None   # offset units cannot be rendered
    assert datasette_unit(None, custom) is None


def test_metadata_from_a_resolved_catalog(tmp_path):
    lc, _ = resolved(tmp_path)
    lc.resolve()
    md = DatasetteMetadata(lc.catalog, lc.profiles).build("cat")
    tables = md["databases"]["cat"]["tables"]
    gen = [t for t in tables if t.startswith("dtu_v0__")]
    assert gen == ["dtu_v0__runs", "dtu_v0__exposures", "dtu_v0__files", "dtu_v0__bias_voltage",
                   "dtu_v0__bias_voltage_setpoint"]
    assert tables["generated_table"] == {"hidden": True}
    assert "long table" in tables["condition"]["description"]
    files = tables["dtu_v0__files"]
    assert files["units"]["exposure_time"] == "s" and files["units"]["detector_temp"] == "K"
    assert "defined by profile dtu_v0" in files["columns"]["led"]
    assert files["sort_desc"] == "timestamp"
    assert files["facets"] == ["test_type", "image_type", "light_source", "slot", "led",
                              "content_present"]
    runs = tables["dtu_v0__runs"]
    assert runs["units"]["back_bias_min"] == "V" and "led_n" not in runs["units"]
    assert set(runs["columns"]) == {"n_files", "n_with_headers", "n_present", "n_exposures"}  # convention in text
    assert "<c>_min" in runs["description"] and runs["sort_desc"] == "timestamp_min"
    piv = tables["dtu_v0__bias_voltage"]
    assert piv["units"] == {"XVN1": "V", "XVP2": "V"}
    assert "custom_units" not in md


def test_default_facets_and_bad_browse_entries(tmp_path):
    pdir = tmp_path / "profiles2"
    shutil.copytree(PROFILES, pdir)
    y = pdir / "dtu_v0.yml"
    d = yaml.safe_load(y.read_text())
    d["browse"] = {"facets": {"runs": ["test_type", "nope"]}, "sort_desc": {"files": "nope"}}
    y.write_text(yaml.safe_dump(d))
    lc, _ = resolved(tmp_path, ProfileSet.load(pdir))
    lc.resolve()
    gen = DatasetteMetadata(lc.catalog, lc.profiles)
    tables = gen.build("cat")["databases"]["cat"]["tables"]
    # no browse entry for files/exposures: generic defaults (variant + core text concepts)
    assert tables["dtu_v0__files"]["facets"] == ["variant", "device", "image_type", "test_type",
                                                 "has_headers", "content_present"]
    assert tables["dtu_v0__exposures"]["facets"] == ["variant", "image_type", "test_type"]
    assert tables["dtu_v0__runs"]["facets"] == ["test_type"]
    assert "sort_desc" not in tables["dtu_v0__files"]
    assert len(gen.warnings) == 2 and "nope" in gen.warnings[0]


def test_generated_tables_link_rows(tmp_path):
    lc, _ = resolved(tmp_path)
    lc.resolve()
    fk = {t: [(r[2], r[3], r[4]) for r in lc.catalog.db.execute(f"PRAGMA foreign_key_list({t})")]
          for t in ("dtu_v0__files", "dtu_v0__exposures", "dtu_v0__bias_voltage")}
    assert fk == {"dtu_v0__files": [("dtu_v0__runs", "run_key", "run_key")],
                  "dtu_v0__exposures": [("dtu_v0__runs", "run_key", "run_key")],
                  "dtu_v0__bias_voltage": [("dtu_v0__files", "content_id", "content_id")]}


def test_cli_writes_metadata(tmp_path, capsys):
    lc, _ = resolved(tmp_path)
    lc.resolve()
    db = tmp_path / "catalog.db"
    lc.catalog.db.execute(f"VACUUM INTO '{db}'")  # the test catalog lives in memory
    out = tmp_path / "metadata.yml"
    assert main(["datasette", "--db", str(db), "--profiles", str(PROFILES),
                 "--out", str(out)]) == 0
    assert f"datasette {db} -m {out}" in capsys.readouterr().out
    md = yaml.safe_load(out.read_text())
    assert "dtu_v0__runs" in md["databases"]["catalog"]["tables"]


def test_dashboards_generated_from_the_catalog(tmp_path):
    """datasette-dashboards config per profile: one run (numeric core concepts per file, run
    key filter defaulting to the latest run) and all runs (SQL-binned histograms, run ranges,
    files per run, split by test type); profile `browse.plots` picks concepts or turns it off."""
    import sqlite3
    from test_extract_discover import lab, posix, make_tree
    root = tmp_path / "dtu"
    make_tree(root, slots=(1, 2), levels=(0.0, 1.514))
    lc, src = lab(tmp_path), posix(root)
    lc.scan(src)
    lc.extract(src)
    lc.resolve()
    md = DatasetteMetadata(lc.catalog, lc.profiles).build("cat")
    dash = md["plugins"]["datasette-dashboards"]
    assert set(dash) == {"dtu_v0-run", "dtu_v0-runs"}
    run, runs = dash["dtu_v0-run"], dash["dtu_v0-runs"]
    latest = lc.catalog.db.execute("SELECT run_key FROM dtu_v0__runs").fetchone()[0]
    assert run["filters"]["run_key"]["default"] == latest
    assert {"exposure_time", "detector_temp", "files"} <= set(run["charts"])
    assert "test_type" in runs["filters"]
    assert {"exposure_time_hist", "exposure_time_runs", "n_files"} <= set(runs["charts"])
    t = md["databases"]["cat"]["plugins"]["labcatalog"]["profiles"]["dtu_v0"]
    assert t["dashboards"] == {"run": "dtu_v0-run", "runs": "dtu_v0-runs"}
    # every chart query runs against the catalog, filters filled or left out
    db = lc.catalog.db
    for d in (run, runs):
        for c in d["charts"].values():
            sql = c["query"]
            for opt, val in (('[[ AND "test_type" = :test_type ]]', ""), (":run_key", "?")):
                sql = sql.replace(opt, val)
            rows = db.execute(sql, [latest] if "?" in sql else []).fetchall()
            assert rows, c["title"]
    hist = db.execute(runs["charts"]["exposure_time_hist"]["query"].replace(
        '[[ AND "test_type" = :test_type ]]', "")).fetchall()
    assert sum(r[2] for r in hist) == db.execute(
        "SELECT count(exposure_time) FROM dtu_v0__files").fetchone()[0]
    lc.profiles["dtu_v0"].config.setdefault("browse", {})["plots"] = {"concepts": ["detector_temp", "nope"]}
    gen = DatasetteMetadata(lc.catalog, lc.profiles)
    dash = gen.build("cat")["plugins"]["datasette-dashboards"]
    assert set(dash["dtu_v0-run"]["charts"]) == {"detector_temp", "files"}
    assert any("nope" in w for w in gen.warnings)
    lc.profiles["dtu_v0"].config["browse"]["plots"] = False
    assert "plugins" not in DatasetteMetadata(lc.catalog, lc.profiles).build("cat")
