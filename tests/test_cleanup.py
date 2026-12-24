"""Files that leave a source or a profile leave the resolved rows and generated tables too."""
import shutil

import pytest
import yaml

from labcatalog import ProfileSet

from test_concepts import resolved
from test_extract_discover import PROFILES, RUN

pytestmark = pytest.mark.filterwarnings("ignore::astropy.io.fits.verify.VerifyWarning")


def count(db, sql, *args):
    return db.execute(sql, args).fetchone()[0]


def rescan(lc, src):
    lc.scan(src)      # a full scan prunes paths the source no longer has
    lc.extract(src)
    return lc.resolve()


def test_deleted_files_leave_the_tables(tmp_path):
    lc, src = resolved(tmp_path)
    lc.resolve()
    for f in (tmp_path / "dtu" / RUN).glob("DTU_DT-SCI_2_*.fits"):
        f.unlink()
    st = rescan(lc, src)
    assert (st.removed, st.resolved, st.skipped_done) == (6, 0, 6)
    db = lc.catalog.db
    assert count(db, "SELECT count(*) FROM resolution") == 6
    assert count(db, "SELECT count(DISTINCT content_id) FROM condition") == 6
    assert count(db, "SELECT count(*) FROM dtu_v0__files") == 6
    assert count(db, "SELECT count(*) FROM dtu_v0__bias_voltage") == 6
    assert db.execute("SELECT count(*), max(n_files), max(device_n) FROM dtu_v0__exposures") \
        .fetchone() == (6, 1, 1)
    assert db.execute("SELECT n_files, device_n FROM dtu_v0__runs").fetchone() == (6, 1)
    assert lc.resolve().removed == 0


def test_moved_run_leaves_no_old_run_row(tmp_path):
    lc, src = resolved(tmp_path)
    lc.resolve()
    old = tmp_path / "dtu" / RUN
    old.rename(old.with_name("20261008-031855"))
    st = rescan(lc, src)
    assert (st.removed, st.regrouped) == (0, 12)  # same bytes at a new path: regrouped only
    db = lc.catalog.db
    assert [r[0].rsplit("/", 1)[-1] for r in db.execute(
        "SELECT run_key FROM dtu_v0__runs")] == ["20261008-031855"]
    # the run-level values moved with the run, not re-resolved
    assert {r[0].rsplit("/", 1)[-1] for r in db.execute("SELECT run_key FROM run_condition")} \
        == {"20261008-031855"}
    assert db.execute("SELECT count(*), min(plan_n_pairs) FROM dtu_v0__files").fetchone() \
        == (12, 2)


def test_emptied_source_empties_the_tables(tmp_path):
    lc, src = resolved(tmp_path)
    lc.resolve()
    run = tmp_path / "dtu" / RUN
    shutil.move(run, tmp_path / "away")
    assert rescan(lc, src).removed == 0  # an empty enumeration (unmounted?) never prunes
    run.mkdir(parents=True)
    (run / "notes.txt").write_text("all frames deleted\n")
    st = rescan(lc, src)
    assert st.removed == 12
    db = lc.catalog.db
    for t in ("resolution", "condition", "run_condition", "dtu_v0__files", "dtu_v0__exposures",
              "dtu_v0__runs"):
        assert count(db, f"SELECT count(*) FROM {t}") == 0, t


def test_gone_or_unmapped_profile_drops_its_tables(tmp_path):
    pdir = tmp_path / "profiles2"
    shutil.copytree(PROFILES, pdir)
    lc, src = resolved(tmp_path, ProfileSet.load(pdir))
    lc.resolve()
    y = pdir / "dtu_v0.yml"
    d = yaml.safe_load(y.read_text())
    del d["concepts"]  # the profile still matches the files but maps nothing
    y.write_text(yaml.safe_dump(d))
    lc.profiles = ProfileSet.load(pdir)
    st = lc.resolve()
    assert st.removed == 12
    assert "dtu_v0__files" in st.tables.dropped
    db = lc.catalog.db
    assert count(db, "SELECT count(*) FROM generated_table") == 0
    assert count(db, "SELECT count(*) FROM sqlite_master WHERE name LIKE 'dtu_v0__%'") == 0

    lc2, _ = resolved(tmp_path / "again")
    lc2.resolve()
    lc2.profiles = ProfileSet()  # the profile itself is gone
    st = lc2.resolve()
    assert st.removed == 12 and len(st.tables.dropped) == 5
    assert count(lc2.catalog.db, "SELECT count(*) FROM profile_concept") == 0


def test_gone_sidecar_is_unlinked(tmp_path):
    lc, src = resolved(tmp_path)
    assert len(lc.catalog.sidecar_links()) == 1  # metadata.yml of the run
    (tmp_path / "dtu" / RUN / "metadata.yml").unlink()
    lc.scan(src)
    sc = lc.extract(src).sidecars
    assert (sc.linked, sc.unlinked, sc.pruned) == (0, 1, 1)
    assert not lc.catalog.sidecar_links()
    assert count(lc.raw.db, "SELECT count(*) FROM sidecar") == 0
