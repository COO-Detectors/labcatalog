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
    assert files["facets"] == ["test_type", "image_type", "slot", "led"]  # dtu_v0 browse:
    runs = tables["dtu_v0__runs"]
    assert runs["units"]["back_bias_min"] == "V" and "led_n" not in runs["units"]
    assert set(runs["columns"]) == {"n_files", "n_with_headers", "n_exposures"}  # convention in text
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
                                                 "has_headers"]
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
