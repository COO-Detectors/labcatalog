"""Per-profile tables generated from resolved concepts (concepts/tables.py)."""
import shutil

import pytest

from labcatalog.concepts.tables import _columns
from labcatalog.config import Profile, ProfileSet

from test_concepts import resolved
from test_extract_discover import PROFILES, make_tree

pytestmark = pytest.mark.filterwarnings("ignore::astropy.io.fits.verify.VerifyWarning")

RUN = "DTU_fullfp_bringup/PTC/SCI/20261007-200849"


def one(db, sql, *args):
    return db.execute(sql, args).fetchone()


def test_tables_after_resolve(tmp_path):
    lc, _ = resolved(tmp_path)
    st = lc.resolve()
    assert st.tables.rebuilt == ["dtu_v0__files", "dtu_v0__bias_voltage",
                                 "dtu_v0__bias_voltage_setpoint", "dtu_v0__exposures",
                                 "dtu_v0__runs"]
    db = lc.catalog.db
    cols = [r[1] for r in db.execute("PRAGMA table_info(dtu_v0__files)")]
    # vocabulary concepts first (vocabulary order), then the profile's own
    assert cols[:10] == ["content_id", "variant", "rel_path", "run_key", "exposure_key",
                         "has_headers", "content_present", "device", "image_type", "test_type"]
    own = cols[cols.index("dark_only_time"):]
    assert own[:2] == ["dark_only_time", "led"] and own[-1] == "slot" and "plan_n_pairs" in own
    assert one(db, "SELECT count(*), count(DISTINCT run_key) FROM dtu_v0__files") == (12, 1)
    assert one(db, "SELECT typeof(slot), typeof(exposure_time), typeof(timestamp) "
                   "FROM dtu_v0__files LIMIT 1") == ("integer", "real", "text")
    # one exposure = the slots sharing imtype/level/rep/ts (ptc variant's exposure_key)
    exps = db.execute("SELECT exposure_key, n_files, device, device_n, image_type, "
                      "exposure_time_min, exposure_time_max FROM dtu_v0__exposures "
                      "ORDER BY exposure_key").fetchall()
    assert len(exps) == 6
    assert exps[0] == ("imtype=bias,rep=0,ts=2026-10-07T200912.224", 2, None, 2, "bias", 0.0, 0.0)
    assert exps[-1][0] == "imtype=flat,level=1.514,rep=1,ts=2026-10-07T200912.224"
    assert exps[-1][5:] == (1.514, 1.514)
    assert one(db, "SELECT run_key, variant, n_files, n_exposures, image_type, image_type_n, "
                   "test_type, exposure_time_max FROM dtu_v0__runs") \
        == (RUN, "ptc", 12, 6, None, 2, "ptc", 1.514)
    # qualified concept: one column per qualifier
    assert [r[1] for r in db.execute("PRAGMA table_info(dtu_v0__bias_voltage_setpoint)")] \
        == ["content_id", "XVN1", "XVP2"]
    assert one(db, "SELECT count(*), min(XVN1) FROM dtu_v0__bias_voltage_setpoint") == (12, 24.0)
    assert {r[0] for r in db.execute("SELECT kind FROM generated_table")} \
        == {"files", "pivot", "exposures", "runs"}
    # nothing changed: nothing touched
    st = lc.resolve()
    assert (st.tables.rebuilt, st.tables.updated) == ([], [])


def test_new_files_update_incrementally(tmp_path):
    lc, src = resolved(tmp_path)
    lc.resolve()
    make_tree(tmp_path / "dtu", slots=(1, 2, 3), levels=(0.0, 1.514))  # adds slot 3
    lc.scan(src)
    lc.extract(src)
    st = lc.resolve()
    assert (st.resolved, st.skipped_done) == (6, 12)
    assert st.tables.rebuilt == []
    assert set(st.tables.updated) == {"dtu_v0__files", "dtu_v0__bias_voltage",
                                      "dtu_v0__bias_voltage_setpoint", "dtu_v0__exposures",
                                      "dtu_v0__runs"}
    db = lc.catalog.db
    assert one(db, "SELECT count(*) FROM dtu_v0__files") == (18,)
    assert one(db, "SELECT count(*), min(n_files), max(device_n) FROM dtu_v0__exposures") \
        == (6, 3, 3)
    assert one(db, "SELECT n_files, n_exposures FROM dtu_v0__runs") == (18, 6)


def test_changed_grouping_regroups_without_re_resolving(tmp_path):
    pdir = tmp_path / "profiles2"
    shutil.copytree(PROFILES, pdir)
    lc, _ = resolved(tmp_path, ProfileSet.load(pdir))
    lc.resolve()
    y = pdir / "dtu_v0.yml"
    y.write_text(y.read_text().replace("exposure_key: [imtype, level, rep, ts]",
                                       "exposure_key: [imtype, rep]"))
    lc.profiles = ProfileSet.load(pdir)
    st = lc.resolve()
    assert (st.resolved, st.regrouped) == (0, 12)
    assert st.tables.rebuilt == []
    db = lc.catalog.db
    assert db.execute("SELECT exposure_key, n_files FROM dtu_v0__exposures "
                      "ORDER BY exposure_key").fetchall() == [
        ("imtype=bias,rep=0", 2), ("imtype=bias,rep=1", 2),
        ("imtype=flat,rep=0", 4), ("imtype=flat,rep=1", 4)]
    assert one(db, "SELECT n_exposures FROM dtu_v0__runs") == (4,)


def test_changed_concepts_rebuild_and_drop(tmp_path):
    pdir = tmp_path / "profiles2"
    shutil.copytree(PROFILES, pdir)
    lc, _ = resolved(tmp_path, ProfileSet.load(pdir))
    lc.resolve()
    y = pdir / "dtu_v0.yml"
    y.write_text(y.read_text().replace(
        "  bias_voltage: {table: ARCHON_BIASES, column: Vmeas, unit: V}\n",
        "  seq: {keyword: SEQNUM, type: int}\n"))
    lc.profiles = ProfileSet.load(pdir)
    st = lc.resolve()
    assert st.resolved == 12
    assert "dtu_v0__files" in st.tables.rebuilt and "dtu_v0__exposures" in st.tables.rebuilt
    assert st.tables.dropped == ["dtu_v0__bias_voltage"]
    db = lc.catalog.db
    assert one(db, "SELECT count(*), max(seq) FROM dtu_v0__files")[0] == 12
    assert "seq_max" in [r[1] for r in db.execute("PRAGMA table_info(dtu_v0__exposures)")]
    assert one(db, "SELECT count(*) FROM sqlite_master WHERE name='dtu_v0__bias_voltage'") == (0,)


def test_group_keys():
    p = Profile.from_dict({"profile": "x", "grouping": {"exposure_key": ["imtype", "ts"]},
                           "variants": {"by": "t", "cases": {"a": {"grouping": {
                               "exposure_key": "rep"}}}}})
    assert p.group_keys({"imtype": "flat", "ts": "T1", "slot": 3}, "c/run1/f.fits") \
        == ("c/run1", "imtype=flat,ts=T1")
    assert p.group_keys({"t": "a", "rep": 2}, "f.fits") == (".", "rep=2")
    assert p.group_keys({}, "r/f.fits") == ("r", "f.fits")  # none of the fields: on its own
    assert p.variant_fields() == [None, {"t": "a"}]
    with pytest.raises(ValueError, match="unknown grouping.test_run rule"):
        Profile.from_dict({"profile": "y", "grouping": {"test_run": {"rule": "by_time"}}}) \
            .group_keys({}, "f.fits")


def test_pivot_columns_are_unique_ignoring_case():
    assert _columns(["XVN1", "xvn1", "content_id", ""]) \
        == [["XVN1", "XVN1"], ["xvn1", "xvn1_2"], ["content_id", "content_id_2"], ["", "_"]]


def test_older_catalog_gets_the_new_resolution_columns(tmp_path):
    import sqlite3

    from labcatalog.store import Catalog
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE resolution (content_id TEXT NOT NULL, profile TEXT NOT NULL, "
               "variant TEXT, mapping_hash TEXT NOT NULL, plugins_json TEXT, resolved_at TEXT "
               "NOT NULL, n_values INTEGER NOT NULL, PRIMARY KEY (content_id, profile)) "
               "WITHOUT ROWID")
    db.execute("INSERT INTO resolution VALUES ('sha256:a', 'p', NULL, 'h', NULL, 't', 0)")
    db.commit()
    db.close()
    cat = Catalog(path)
    assert cat.resolutions() == {("sha256:a", "p"): ("h", (None, None, None))}
    cat.close()


def indexes(db, table):
    return sorted(n for (n,) in db.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name=? AND name LIKE '%__ix_%'",
        (table,)))


def browse_indexes(tmp_path, value):
    import yaml
    pdir = tmp_path / "profiles_ix"
    shutil.rmtree(pdir, ignore_errors=True)
    shutil.copytree(PROFILES, pdir)
    y = pdir / "dtu_v0.yml"
    d = yaml.safe_load(y.read_text())
    d.setdefault("browse", {})["indexes"] = value
    y.write_text(yaml.safe_dump(d))
    return ProfileSet.load(pdir)


def test_indexes_default_and_declared(tmp_path):
    lc, _ = resolved(tmp_path, browse_indexes(tmp_path, None))   # dtu_v0 without its indexes
    st = lc.resolve()
    db = lc.catalog.db
    # by default only the sort column of each kind
    assert indexes(db, "dtu_v0__files") == ["dtu_v0__files__ix_timestamp"]
    assert indexes(db, "dtu_v0__runs") == ["dtu_v0__runs__ix_timestamp_min"]
    assert len(st.tables.indexed) == 3
    assert lc.resolve().tables.indexed == []            # in step: nothing to do
    # a list applies to every kind; on aggregates a number concept means its _min and _max
    lc.profiles = browse_indexes(tmp_path, ["exposure_time", "led"])
    st = lc.resolve()
    assert indexes(db, "dtu_v0__files") == ["dtu_v0__files__ix_exposure_time",
                                            "dtu_v0__files__ix_led",
                                            "dtu_v0__files__ix_timestamp"]
    assert indexes(db, "dtu_v0__exposures") == [
        "dtu_v0__exposures__ix_exposure_time_max", "dtu_v0__exposures__ix_exposure_time_min",
        "dtu_v0__exposures__ix_led", "dtu_v0__exposures__ix_timestamp_min"]
    plan = " ".join(r[3] for r in db.execute(
        "EXPLAIN QUERY PLAN SELECT * FROM dtu_v0__files WHERE exposure_time BETWEEN 1 AND 2"))
    assert "dtu_v0__files__ix_exposure_time" in plan
    # a mapping per kind; indexes no longer wanted are dropped; unknown names warn
    lc.profiles = browse_indexes(tmp_path, {"runs": ["back_bias", "nope"], "bogus": []})
    st = lc.resolve()
    assert indexes(db, "dtu_v0__files") == ["dtu_v0__files__ix_timestamp"]
    assert indexes(db, "dtu_v0__runs") == ["dtu_v0__runs__ix_back_bias_max",
                                           "dtu_v0__runs__ix_back_bias_min",
                                           "dtu_v0__runs__ix_timestamp_min"]
    assert len(st.tables.unindexed) == 8      # files 2, exposures 3, runs 3
    assert sum("browse.indexes" in w for w in st.warnings) == 2
    # a rebuilt table gets its indexes back
    st = lc.resolve(force=True)
    assert indexes(db, "dtu_v0__runs")[0] == "dtu_v0__runs__ix_back_bias_max"


def test_files_without_headers(tmp_path):
    """A profiled file whose content was not extracted still gets a row, from its path fields
    (and sidecars): header concepts empty, has_headers 0. It is re-resolved once extracted."""
    from test_extract_discover import lab, posix
    root = tmp_path / "dtu"
    make_tree(root, slots=(1, 2), levels=(0.0, 1.514))
    lc, src = lab(tmp_path), posix(root)
    lc.scan(src)
    lc.extract(src)
    # as if 8 files' content were not here (annex, not fetched): hashes known, not extracted
    raw = lc.raw.db
    later = [cid for (cid,) in raw.execute("SELECT content_id FROM extraction ORDER BY 1")][4:]
    saved = {t: raw.execute(f"SELECT * FROM {t} WHERE content_id IN "
                            f"({','.join('?' * len(later))})", later).fetchall()
             for t in ("extraction", "hdu")}
    for t in saved:
        raw.execute(f"DELETE FROM {t} WHERE content_id IN ({','.join('?' * len(later))})", later)
    raw.commit()
    st = lc.resolve()
    assert (st.files, st.resolved, st.headerless) == (12, 12, 8)
    assert not st.missing                                      # header-less: not "missing"
    db = lc.catalog.db
    assert one(db, "SELECT count(*), sum(has_headers), count(image_type), count(test_run), "
                   "count(detector_temp) FROM dtu_v0__files") == (12, 4, 12, 12, 4)
    assert one(db, "SELECT n_files, n_with_headers FROM dtu_v0__runs") == (12, 4)
    assert one(db, "SELECT count(*) FROM dtu_v0__bias_voltage") == (4,)
    rep = lc.check()[0]
    assert (rep.files, rep.without_headers) == (4, 8)        # check reads headered files only
    for t, rows in saved.items():                              # the rest arrives
        raw.executemany(f"INSERT INTO {t} VALUES ({','.join('?' * len(rows[0]))})", rows)
    raw.commit()
    st = lc.resolve()
    assert (st.resolved, st.skipped_done, st.headerless) == (8, 4, 0)
    assert one(db, "SELECT sum(has_headers), count(detector_temp) FROM dtu_v0__files") == (12, 12)
    assert one(db, "SELECT n_with_headers FROM dtu_v0__runs") == (12,)


def test_presence_follows_the_scan_without_re_resolving(tmp_path):
    """content_present / n_present show whether the scan found the content (annex: fetched).
    A changed presence (git annex get/drop, then a scan) updates the tables, re-resolving
    nothing."""
    from test_extract_discover import lab, posix
    root = tmp_path / "dtu"
    make_tree(root, slots=(1, 2), levels=(0.0, 1.514))
    lc, src = lab(tmp_path), posix(root)
    lc.scan(src)
    lc.extract(src)
    db = lc.catalog.db
    assert one(db, "SELECT count(*), sum(present) FROM file_path WHERE profile IS NOT NULL") \
        == (12, 12)
    st = lc.resolve()
    assert (st.resolved, st.presence_changed) == (12, 12)     # new rows get theirs
    assert one(db, "SELECT sum(content_present) FROM dtu_v0__files") == (12,)
    assert one(db, "SELECT n_files, n_present FROM dtu_v0__runs") == (12, 12)
    # as a scan would record after `git annex drop` of 5 files
    dropped = [r[0] for r in db.execute("SELECT content_id FROM dtu_v0__files ORDER BY 1 LIMIT 5")]
    db.executemany("UPDATE file_path SET present=0 WHERE content_id=?", [(c,) for c in dropped])
    db.commit()
    st = lc.resolve()
    assert (st.resolved, st.presence_changed) == (0, 5)
    assert one(db, "SELECT sum(content_present) FROM dtu_v0__files") == (7,)
    assert one(db, "SELECT n_present FROM dtu_v0__runs") == (7,)
    assert one(db, "SELECT sum(n_present) FROM dtu_v0__exposures") == (7,)
    assert lc.resolve().presence_changed == 0                 # nothing new: nothing to do
    lc.scan(src)                                              # a real scan finds them again
    st = lc.resolve()
    assert (st.resolved, st.presence_changed) == (0, 5)
    assert one(db, "SELECT n_present FROM dtu_v0__runs") == (12,)
