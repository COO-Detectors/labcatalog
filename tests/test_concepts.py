"""Concept layer: vocabulary, expressions, units, mapping sources, and the resolve stage."""
import shutil

import pytest
import yaml

from labcatalog import PluginRegistry, ProfileSet
from labcatalog.concepts import ConceptMapping, FileView, MappingError, Vocabulary
from labcatalog.concepts.expr import ExprError, compile_expr
from labcatalog.concepts.units import UnitError, convert
from labcatalog.model import Card, Hdu, TableData

pytestmark = pytest.mark.filterwarnings("ignore::astropy.io.fits.verify.VerifyWarning")

VOCAB = Vocabulary.load()


def hdu(i, cards, extname=None, kind="image"):
    return Hdu(i, "primary" if i == 0 else kind, extname, None,
               [Card(k, "str" if isinstance(v, str) else "float", v, None) for k, v in cards])


def mapping(concept, spec, vocab=VOCAB, functions=None):
    if "type" in spec:
        vocab = vocab.with_profile("p", {concept: spec})
    return ConceptMapping(vocab[concept], spec, functions or {})


# -- expressions and units -------------------------------------------------------------------

def test_expr_names_fields_and_concepts():
    f, names = compile_expr("a + field.level * 2 - kw('MJD-0BS') / max(1, concept.x)")
    vals = {("", "a"): "1.5 ", ("field", "level"): 2, ("", "MJD-0BS"): 4, ("concept", "x"): 2}
    assert f(lambda ns, n: vals[(ns, n)]) == 1.5 + 4 - 2
    assert names == set(vals)


@pytest.mark.parametrize("bad", ["__import__('os')", "a.b", "a if b else c", "a ** 2", "[a]",
                                 "open('x')", "a +"])
def test_expr_rejects_everything_else(bad):
    with pytest.raises(ExprError):
        compile_expr(bad)


def test_units():
    assert convert(-113.15, "degC", "K") == pytest.approx(160.0)
    assert convert(514, "ms", "s") == pytest.approx(0.514)
    assert convert(1.0, "s", "s") == 1.0
    with pytest.raises(UnitError):
        convert(1.0, "V", "s")
    with pytest.raises(UnitError):
        convert(1.0, "furlong", "m")


# -- mapping sources ---------------------------------------------------------------------------

VIEW = FileView(
    fields={"imtype": "flat", "level": 1.514, "slot": 3},
    hdus=[hdu(0, [("integrate_illum_s", 1), ("integrate_illum_ms", "514  "), ("ILLUM", "False"),
                  ("ILLUM", 0), ("T_DET_1", -113.15), ("TIMEUTC", "2026-10-07T20:09:12.224"),
                  ("CCD_SERN", "22452-03-03"), ("SEQNUM", "000_300nm")]),
          hdu(1, [("TAPGAIN", 1.5)], "AMPE"), hdu(2, [("TAPGAIN", 1.7)], "AMPF"),
          hdu(3, [("V_OD1ST", 24.0), ("V_OD2ST", 24.5), ("V_GD1SET", 18.0)], "SS_OXTESTCOND")],
    tables=[TableData(4, "ARCHON_BIASES", "name", "label", ["Vset", "Vmeas"],
                      [["XVN1", "VDD", 24.0, 23.99], ["XVP2", "", 12.0, None], ["", "x", 1, 1]]),
            TableData(7, "ARCHON_BIASES", "name", "label", ["Vset", "Vmeas"],  # second amp
                      [["XVN1", "VDD", 24.0, 23.98]])])


def test_keyword_field_expr_and_units():
    assert mapping("device", {"keyword": "CCD_SERN"}).values(VIEW) == [("", -1, "22452-03-03")]
    assert mapping("image_type", {"field": "imtype", "map": {"flat": "FLAT"}}).values(VIEW) == \
        [("", -1, "FLAT")]
    ((_, _, t),) = mapping("detector_temp", {"keyword": "T_DET_1", "unit": "degC"}).values(VIEW)
    assert t == pytest.approx(160.0)
    ((_, _, e),) = mapping("exposure_time", {
        "expr": "integrate_illum_s + integrate_illum_ms / 1000"}).values(VIEW)
    assert e == pytest.approx(1.514)  # padded string card coerced
    assert mapping("timestamp", {"keyword": "TIMEUTC"}).values(VIEW) == \
        [("", -1, "2026-10-07T20:09:12.224000")]
    # duplicated cards: first by default, last on request
    assert mapping("x", {"keyword": "ILLUM", "type": "bool"}).values(VIEW)[0][2] is False
    assert mapping("x", {"keyword": "ILLUM", "type": "int", "occurrence": "last"}).values(VIEW) == \
        [("", -1, 0)]
    assert mapping("wavelength", {"keyword": "MONOWL"}).values(VIEW) == []  # absent: unset
    # a compact YYYYMMDDhhmmss (filename) time is a datetime too; fallback when a card is absent
    bare = FileView({"ts": "20180903191827"}, [])
    assert mapping("timestamp", {"keyword": "DATE-OBS", "fallback": {"field": "ts"}}).values(
        bare) == [("", -1, "2018-09-03T19:18:27")]


def test_keyword_lists_and_regex():
    m = mapping("device", {"keyword": ["NO_SUCH", "CCD_SERN", "ILLUM"]})
    assert m.values(VIEW) == [("", -1, "22452-03-03")]
    assert mapping("device", {"keyword": ["NO_SUCH", "NOR_THIS"]}).values(VIEW) == []
    lot = {"keyword": "CCD_SERN", "regex": r"(\d+)-\d+-\d+", "type": "int"}
    assert mapping("x", lot).values(VIEW) == [("", -1, 22452)]
    assert mapping("x", {**lot, "map": {"22452": 7}}).values(VIEW) == [("", -1, 7)]
    errors = []                                         # no match: no value, the fallback is tried
    other = {**lot, "regex": r"SN(\d+)"}
    assert mapping("x", other).values(VIEW, errors) == [] and not errors
    assert mapping("x", {**other, "fallback": {"field": "level"}, "type": "float"}).values(VIEW)
    for bad, msg in (({"keyword": []}, "list of names"), ({"keyword": "A", "regex": "("}, "regex"),
                     ({"cases": [{"value": "a"}], "regex": "a"}, "inside a case")):
        with pytest.raises(MappingError, match=msg):
            mapping("device", bad)


def test_qualified_sources():
    gain = mapping("gain", {"keyword": "TAPGAIN", "scope": "AMP.", "unit": "electron/adu"})
    assert gain.values(VIEW) == [("AMPE", 1, 1.5), ("AMPF", 2, 1.7)]
    od = mapping("bias_voltage_setpoint", {"pattern": r"V_OD(?P<q>\d+)ST", "scope": "SS_OXTESTCOND"})
    assert od.values(VIEW) == [("1", -1, 24.0), ("2", -1, 24.5)]
    bv = mapping("bias_voltage", {"table": "ARCHON_BIASES", "column": "Vmeas"})
    # first amp's table wins per row key; an empty value is unset; an empty key is skipped
    assert bv.values(VIEW) == [("XVN1", -1, 23.99)]
    only = mapping("bias_voltage_setpoint", {"table": "ARCHON_BIASES", "column": "Vset",
                                             "rows": "XVP.*"})
    assert only.values(VIEW) == [("XVP2", -1, 12.0)]


def test_bad_values_are_reported_not_raised():
    errors = []
    assert mapping("x", {"keyword": "SEQNUM", "type": "int"}).values(VIEW, errors) == []
    assert "000_300nm" in errors[0]


def test_plugin_source_and_missing_plugin():
    fn = {"lit_on": lambda v: v.fields["level"] if v.card(v.hdus[0], "ILLUM", "last") else None,
          "per_amp": lambda v: {"E": 1.0, "F": 2.0}}
    assert mapping("x", {"plugin": "lit_on", "type": "float"}, functions=fn).values(VIEW) == []
    assert mapping("gain", {"plugin": "per_amp", "unit": "electron/adu"}, functions=fn).values(VIEW) \
        == [("E", -1, 1.0), ("F", -1, 2.0)]
    m = mapping("x", {"plugin": "nosuch", "type": "float"})
    assert not m.available and m.values(VIEW) == []


@pytest.mark.parametrize("concept,spec,msg", [
    ("device", {"keyword": "A", "field": "b"}, "exactly one"),
    ("device", {}, "exactly one"),
    ("device", {"keyword": "A", "colour": 1}, "unknown option"),
    ("exposure_time", {"keyword": "A", "unit": "V"}, "cannot convert"),
    ("device", {"keyword": "A", "unit": "s"}, "unit"),
    ("exposure_time", {"expr": "a ** 2"}, "not allowed"),
    ("back_bias", {"table": "T", "column": "c"}, "qualified"),
    ("bias_voltage", {"table": "T"}, "column"),
    ("device", {"field": "x", "scope": "AMP"}, "scope"),
])
def test_mapping_errors(concept, spec, msg):
    with pytest.raises(MappingError, match=msg):
        mapping(concept, spec)


def test_vocabulary_rules(tmp_path):
    with pytest.raises(ValueError, match="in the vocabulary"):
        VOCAB.with_profile("p", {"exposure_time": {"keyword": "X", "type": "float"}})
    with pytest.raises(ValueError, match="type must be"):
        VOCAB.with_profile("p", {"x": {"keyword": "X", "type": "number"}})
    with pytest.raises(ValueError, match="lower_case"):
        VOCAB.with_profile("p", {"Bad-Name": {"keyword": "X", "type": "float"}})
    extra = tmp_path / "more.yml"
    extra.write_text(yaml.safe_dump({"concepts": {"photodiode_current": {"type": "float",
                                                                         "unit": "A"}}}))
    assert Vocabulary.load(extra)["photodiode_current"].unit == "A"
    extra.write_text(yaml.safe_dump({"concepts": {"device": {"type": "str"}}}))
    with pytest.raises(ValueError, match="already defined"):
        Vocabulary.load(extra)
    core = {n for n, c in VOCAB.items() if c.core}
    assert core == {"device", "image_type", "test_type", "test_run", "timestamp", "exposure_time",
                    "dark_time", "detector_temp"}


# -- resolve on DTU-shaped files ---------------------------------------------------------------

from test_extract_discover import PROFILES, RUN, lab, make_tree, posix  # noqa: E402


def count(db, sql, *args):
    return db.execute(sql, args).fetchone()[0]


def resolved(tmp_path, profiles=None):
    root = tmp_path / "dtu"
    make_tree(root, slots=(1, 2), levels=(0.0, 1.514))
    lc, src = lab(tmp_path), posix(root)
    if profiles is not None:
        lc.profiles = profiles
    lc.scan(src)
    lc.extract(src)
    return lc, src


def test_resolve_dtu(tmp_path):
    lc, _ = resolved(tmp_path)
    st = lc.resolve()
    assert (st.files, st.resolved, st.skipped_done) == (12, 12, 0)
    assert not st.missing and not st.bad
    db = lc.catalog.db
    rows = db.execute("SELECT image_type, test_type, round(exposure_time, 6), "
                      "round(dark_time, 6), round(detector_temp, 2), device FROM file_concepts "
                      "ORDER BY image_type, exposure_time, device").fetchall()
    assert rows[0] == ("bias", "ptc", 0.0, 0.0, rows[0][4], "22452-03-03")
    flats = {r[2:4] for r in rows if r[0] == "exposure"}   # dtu_v0 maps flat -> exposure
    assert flats == {(0.0, 120.0), (1.514, 121.514)}  # lit = level; dark = padding + lit
    # profile-defined and qualified concepts live in the long table
    q = "SELECT value_num, value_text FROM condition WHERE concept=? AND qualifier=? LIMIT 1"
    assert db.execute(q, ("bias_voltage_setpoint", "XVN1")).fetchone() == (24.0, None)
    assert db.execute(q, ("led", "")).fetchone() == (None, "GREEN")
    assert db.execute(q, ("back_bias", "")).fetchone() == (-30.0, None)
    assert db.execute("SELECT origin, unit FROM concept WHERE name='dark_only_time'").fetchone() \
        == ("dtu_v0", "s")
    # nothing changed: nothing re-resolved
    assert lc.resolve().skipped_done == 12


def test_changed_mapping_re_resolves_only_its_variant(tmp_path):
    pdir = tmp_path / "profiles2"
    shutil.copytree(PROFILES, pdir)
    lc, src = resolved(tmp_path, ProfileSet.load(pdir))
    lc.resolve()
    y = pdir / "dtu_v0.yml"
    d = y.read_text().replace("concepts: {plan_n_images: null, plan_n_pairs: null,",
                              "concepts: {led: null, plan_n_images: null, plan_n_pairs: null,")
    y.write_text(d)
    lc.profiles = ProfileSet.load(pdir)
    assert lc.resolve().skipped_done == 12  # only the vcho variant changed; no vcho files here
    y.write_text(d.replace("concepts: {plan_n_images: null, plan_etime: null,",
                        "concepts: {led: null, plan_n_images: null, plan_etime: null,"))
    lc.profiles = ProfileSet.load(pdir)
    st = lc.resolve()
    assert st.resolved == 12
    assert lc.catalog.db.execute("SELECT count(*) FROM condition WHERE concept='led'").fetchone() \
        == (0,)


def test_profile_errors_fail_before_any_file(tmp_path):
    pdir = tmp_path / "profiles2"
    shutil.copytree(PROFILES, pdir)
    y = pdir / "dtu_v0.yml"
    y.write_text(y.read_text().replace("  device: {keyword: CCD_SERN}",
                                       "  device: {keyword: CCD_SERN}\n  colour: {keyword: X}"))
    lc, _ = resolved(tmp_path, ProfileSet.load(pdir))
    with pytest.raises(MappingError, match="unknown concept 'colour'"):
        lc.resolve()
    y.write_text(y.read_text().replace("  colour: {keyword: X}",
                                       "  a1: {expr: concept.a2, type: float}\n"
                                       "  a2: {expr: concept.a1, type: float}"))
    lc.profiles = ProfileSet.load(pdir)
    with pytest.raises(MappingError, match="cycle"):
        lc.resolve()


def test_plugin_version_is_recorded(tmp_path):
    class Plug:
        name, version = "dtu_extra", "1.2"

        def register(self, reg):
            reg.add_function("double_slot", lambda v: v.fields["slot"] * 2)

    pdir = tmp_path / "profiles2"
    shutil.copytree(PROFILES, pdir)
    y = pdir / "dtu_v0.yml"
    y.write_text(y.read_text().replace(
        "  device: {keyword: CCD_SERN}",
        "  device: {keyword: CCD_SERN}\n  slot2: {plugin: double_slot, type: int}\n"
        "  slot3: {plugin: not_installed, type: int}"))
    lc, _ = resolved(tmp_path, ProfileSet.load(pdir))
    lc.plugins = PluginRegistry.default(load_entry_points=False)
    lc.plugins.add_plugin(Plug())
    with pytest.warns(UserWarning, match="not_installed"):
        st = lc.resolve()
    assert "slot3" not in st.missing  # unavailable, reported as a warning instead
    db = lc.catalog.db
    assert db.execute("SELECT DISTINCT plugins_json FROM resolution").fetchall() == \
        [('{"dtu_extra": "1.2"}',)]
    assert {v for (v,) in db.execute(
        "SELECT value_num FROM condition WHERE concept='slot2'")} == {2.0, 4.0}


def test_run_level_values_are_stored_once_per_run(tmp_path):
    lc, _ = resolved(tmp_path)
    lc.resolve()
    db = lc.catalog.db
    # metadata.yml (a run sidecar) gives the run plan: one row per run; header cards stay per file
    assert db.execute("SELECT concept, value_num, value_text FROM run_condition "
                      "ORDER BY concept").fetchall() \
        == [("plan_max_exposure", 1.514, None), ("plan_min_exposure", 0.0, None),
            ("plan_n_biases", 2.0, None), ("plan_n_pairs", 2.0, None),
            ("test_run", None, "20261007-200849"), ("test_type", None, "ptc")]  # directory fields
    assert db.execute("SELECT DISTINCT test_type, test_run FROM file_concepts").fetchall() \
        == [("ptc", "20261007-200849")]
    assert count(db, "SELECT count(*) FROM condition WHERE concept LIKE 'plan_%'") == 0
    assert count(db, "SELECT count(DISTINCT content_id) FROM condition WHERE concept='led'") > 0
    # per file, as before: condition_all, the files table, the run aggregates
    assert count(db, "SELECT count(*) FROM condition_all WHERE concept='plan_n_pairs'") == 12
    assert db.execute("SELECT count(*), min(plan_n_biases), max(plan_n_biases) "
                      "FROM dtu_v0__files").fetchone() == (12, 2, 2)
    assert db.execute("SELECT plan_n_pairs_min FROM dtu_v0__runs").fetchone() == (2,)
    # a changed run plan rewrites the run's row
    meta = tmp_path / "dtu" / RUN / "metadata.yml"
    meta.write_text(meta.read_text().replace("n_pairs: 2", "n_pairs: 3"))
    src = posix(tmp_path / "dtu")
    lc.scan(src)
    lc.extract(src)
    assert lc.resolve().resolved == 12
    assert db.execute("SELECT value_num FROM run_condition WHERE concept='plan_n_pairs'") \
        .fetchall() == [(3.0,)]
    assert db.execute("SELECT DISTINCT plan_n_pairs FROM dtu_v0__files").fetchall() == [(3,)]
