"""The `present:` concept source (is a declared sidecar there?) and per-run `overrides:`."""
import shutil

import pytest

from labcatalog import ProfileSet
from labcatalog.concepts import MappingError

from test_extract_discover import PROFILES, RUN, lab, posix
from test_sidecars import tree

pytestmark = pytest.mark.filterwarnings("ignore::astropy.io.fits.verify.VerifyWarning")

PRESENT = "  run_complete: {present: run_metadata, type: bool}\n"
DEPENDENT = ('  lit_tenth: {expr: "concept.exposure_time / 10", type: float, unit: s, '
             'description: "test"}\n')


def profiles(tmp_path, concepts="", overrides=""):
    """dtu_v0 with extra concept lines and an `overrides:` block."""
    pdir = tmp_path / "profiles_ov"
    if pdir.exists():
        shutil.rmtree(pdir)
    shutil.copytree(PROFILES, pdir)
    y = pdir / "dtu_v0.yml"
    text = y.read_text().replace("concepts:\n", "concepts:\n" + concepts, 1)
    y.write_text(text + ("\noverrides:\n" + overrides if overrides else ""))
    return ProfileSet.load(pdir)


def setup(tmp_path, **kw):
    root = tree(tmp_path)
    lc, src = lab(tmp_path), posix(root)
    lc.profiles = profiles(tmp_path, **kw)
    lc.scan(src)
    lc.extract(src)
    return lc, src, root


def col(lc, sql):
    return lc.catalog.db.execute(sql).fetchall()


# -- present: -------------------------------------------------------------------------------

def test_present_follows_the_sidecar_file(tmp_path):
    lc, src, root = setup(tmp_path, concepts=PRESENT)
    st = lc.resolve()
    assert st.resolved == 12 and "run_complete" not in st.missing
    assert col(lc, "SELECT DISTINCT run_complete FROM dtu_v0__files") == [(1,)]
    assert col(lc, "SELECT run_complete_min FROM dtu_v0__runs") == [(1,)]
    assert lc.resolve().skipped_done == 12
    # the run loses its metadata.yml: its files re-resolve and say so
    (root / RUN / "metadata.yml").unlink()
    lc.scan(src)
    st = lc.resolve()
    assert st.resolved == 12
    assert col(lc, "SELECT DISTINCT run_complete FROM dtu_v0__files") == [(0,)]


def test_present_needs_a_declared_sidecar_and_a_bool_concept(tmp_path):
    lc, *_ = setup(tmp_path, concepts="  run_complete: {present: nosuch, type: bool}\n")
    with pytest.raises(MappingError, match="sidecar 'nosuch' is present, which the profile"):
        lc.resolve()
    lc.profiles = profiles(tmp_path, concepts="  run_complete: {present: run_metadata, type: str}\n")
    with pytest.raises(MappingError, match="present source needs an unqualified bool"):
        lc.resolve()


# -- overrides: -----------------------------------------------------------------------------

OVERRIDE = f"""\
  - runs: [{RUN}]
    set: {{test_type: ptc_checked, exposure_time: 5, back_bias: null}}
    why: "checked by eye"
"""


def test_override_replaces_and_clears_values(tmp_path):
    lc, src, root = setup(tmp_path, concepts=DEPENDENT, overrides=OVERRIDE)
    st = lc.resolve()
    assert st.resolved == 12 and not st.warnings
    assert col(lc, "SELECT DISTINCT test_type, exposure_time, back_bias FROM dtu_v0__files") \
        == [("ptc_checked", 5.0, None)]
    # a concept computed from an overridden one sees the override
    assert col(lc, "SELECT DISTINCT lit_tenth FROM dtu_v0__files") == [(0.5,)]
    # the applied values and the reason are recorded for run pages
    assert col(lc, "SELECT run_key, concept, value_json, why FROM run_override ORDER BY concept") \
        == [(RUN, "back_bias", None, "checked by eye"),
            (RUN, "exposure_time", "5.0", "checked by eye"),
            (RUN, "test_type", '"ptc_checked"', "checked by eye")]
    assert lc.resolve().skipped_done == 12
    # editing the entry re-resolves its run; removing it restores the recorded values
    lc.profiles = profiles(tmp_path, concepts=DEPENDENT,
                           overrides=OVERRIDE.replace("by eye", "twice"))
    assert lc.resolve().resolved == 12
    assert col(lc, "SELECT DISTINCT why FROM run_override") == [("checked twice",)]
    lc.profiles = profiles(tmp_path, concepts=DEPENDENT)
    assert lc.resolve().resolved == 12
    assert col(lc, "SELECT DISTINCT test_type, back_bias FROM dtu_v0__files") == [("ptc", -30.0)]
    assert col(lc, "SELECT count(*) FROM run_override") == [(0,)]


def test_override_globs_later_entries_win_and_unmatched_keys_warn(tmp_path):
    ov = f"""\
  - runs: ["DTU_fullfp_bringup/PTC/*"]
    set: {{led: BLUE}}
    why: first
  - runs: [{RUN}, DTU_fullfp_bringup/PTC/SCI/nosuch]
    set: {{led: GREEN}}
    why: second
"""
    lc, *_ = setup(tmp_path, overrides=ov)
    st = lc.resolve()
    assert col(lc, "SELECT DISTINCT led FROM dtu_v0__files") == [("GREEN",)]
    assert col(lc, "SELECT why FROM run_override") == [("second",)]
    assert any("'DTU_fullfp_bringup/PTC/SCI/nosuch' matches no run" in w for w in st.warnings)
    assert not any("PTC/*" in w for w in st.warnings)


@pytest.mark.parametrize("entry, message", [
    (f"  - {{runs: [{RUN}], set: {{bias_voltage: 1}}, why: x}}\n", "only unqualified"),
    (f"  - {{runs: [{RUN}], set: {{nosuch: 1}}, why: x}}\n", "unknown concept 'nosuch'"),
    (f"  - {{runs: [{RUN}], set: {{exposure_time: abc}}, why: x}}\n", "exposure_time: 'abc'"),
    (f"  - {{runs: [{RUN}], set: {{led: X}}}}\n", "`why` is required"),
    ("  - {set: {led: X}, why: x}\n", "`runs` must be"),
    (f"  - {{runs: [{RUN}], set: {{led: X}}, why: x, when: y}}\n", "unknown key"),
])
def test_bad_overrides_fail_before_any_file_is_read(tmp_path, entry, message):
    lc, *_ = setup(tmp_path, overrides=entry)
    with pytest.raises(MappingError, match=message):
        lc.resolve()
