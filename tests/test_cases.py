"""Conditions in expressions (comparisons, three-valued and/or, coalesce) and the `cases:`
concept source."""
import pytest
from test_concepts import VOCAB, hdu, mapping

from labcatalog.concepts import FileView, MappingError
from labcatalog.concepts.expr import UNKNOWN, ExprError, Missing, compile_condition, compile_expr

pytestmark = pytest.mark.filterwarnings("ignore::astropy.io.fits.verify.VerifyWarning")


def run(text, **vals):
    """Evaluate a condition; names are header keywords, `field_x` = field.x, `c_x` = concept.x."""
    f, _ = compile_condition(text)

    def lk(ns, name):
        key = {"": name, "field": f"field_{name}", "concept": f"c_{name}"}[ns]
        if key not in vals:
            raise Missing(name)
        return vals[key]
    return f(lk)


# -- conditions -----------------------------------------------------------------------------

@pytest.mark.parametrize("text, vals, expected", [
    ("A == 1", {"A": 1}, True),
    ("A == 1", {"A": " 1 "}, True),             # padded DAQ number
    ("A == 'flat'", {"A": "flat "}, True),       # text compares stripped
    ("A == 'flat'", {"A": 3}, False),
    ("A != 'flat'", {"A": "bias"}, True),
    ("0 < A <= 5", {"A": 5}, True),
    ("0 < A <= 5", {"A": 6}, False),
    ("A > 1", {"A": "abc"}, False),              # ordering non-numeric text: never true
    ("field_t in ('fe55', 'dark')", {"field_t": "dark"}, True),
    ("A not in (1, 2)", {"A": 3}, True),
    ("A", {"A": "False"}, False),
    ("A", {"A": "T"}, True),
    ("not A", {"A": 0}, True),
    ("A + 1 > 2", {"A": "1.5"}, True),
])
def test_conditions(text, vals, expected):
    assert run(text, **vals) is expected


def test_missing_names_make_conditions_unknown_not_false():
    assert run("A == 1") is UNKNOWN
    assert run("not A") is UNKNOWN
    # or: a true operand decides; and: a false operand decides; else unknown
    assert run("A == 1 or B == 1", B=1) is True
    assert run("A == 1 or B == 1", B=0) is UNKNOWN
    assert run("A == 1 and B == 1", B=0) is False
    assert run("A == 1 and B == 1", B=1) is UNKNOWN
    # coalesce says what a missing name counts as
    assert run("coalesce(A, 0) == 1 or B == 1", B=0) is False
    assert run("coalesce(A, B, 7) == 7") is True
    assert run("coalesce(A, B) == 1") is UNKNOWN
    # arithmetic still needs every name
    f, _ = compile_expr("A + 1")
    with pytest.raises(Missing):
        f(lambda ns, n: (_ for _ in ()).throw(Missing(n)))


@pytest.mark.parametrize("bad", ["A in B", "A is None", "A if B else C", "[A]", "A in (B, 1)",
                                 "lambda: 1", "A ** 2"])
def test_conditions_reject_everything_else(bad):
    with pytest.raises(ExprError):
        compile_expr(bad)


# -- the cases: source ----------------------------------------------------------------------

SOURCE = [
    {"when": "field.imtype == 'bias'", "value": "none"},
    {"when": "coalesce(LED, 0) == 1 or coalesce(field.plan_led, False)", "value": "led"},
    {"when": "LIGHT == 1 and LAMPCUR > 0", "value": "monochromator"},
    {"value": "none"},
]


def view(fields, cards):
    return FileView(fields=fields, hdus=[hdu(0, list(cards.items()))])


@pytest.mark.parametrize("fields, cards, expected", [
    ({"imtype": "bias"}, {}, ["none"]),
    ({"imtype": "flat"}, {"LED": 1, "LIGHT": 0, "LAMPCUR": 0}, ["led"]),
    ({"imtype": "flat", "plan_led": True}, {"LIGHT": 0, "LAMPCUR": 0}, ["led"]),  # no LED card
    ({"imtype": "flat"}, {"LIGHT": 1, "LAMPCUR": 10.5}, ["monochromator"]),
    ({"imtype": "flat"}, {"LIGHT": 1, "LAMPCUR": 0}, ["none"]),   # lamp selected, no current
    ({"imtype": "flat"}, {}, []),   # nothing recorded: undecided, not a later case's `none`
])
def test_first_matching_case_and_undecided_stops(fields, cards, expected):
    m = mapping("light_source", {"cases": SOURCE})
    assert [v for _, _, v in m.values(view(fields, cards))] == expected


def test_case_value_can_be_a_mapping_with_unit_and_fallback():
    m = mapping("wavelength", {"cases": [
        {"when": "concept.light_source == 'monochromator'",
         "value": {"keyword": "MONOWL", "unit": "um", "fallback": {"field": "wl", "unit": "nm"}}},
        {"when": "concept.light_source == 'led'",
         "value": {"field": "channel", "map": {1: 625, 3: 460, 4: None}, "unit": "nm"}},
    ]})
    assert m.needs == {"light_source"}

    def with_source(src, fields, cards):
        v = view(fields, cards)
        v.concept = lambda name: [("", -1, src)] if name == "light_source" else []
        return [x for _, _, x in m.values(v)]

    assert with_source("monochromator", {}, {"MONOWL": 0.55}) == [pytest.approx(550.0)]
    assert with_source("monochromator", {"wl": 300}, {}) == [300.0]
    assert with_source("led", {"channel": 3}, {}) == [460.0]
    assert with_source("led", {"channel": 4}, {}) == []        # white: mapped to null
    assert with_source("none", {}, {"MONOWL": 0.55}) == [None]  # no case: decided empty


def test_null_value_and_dependencies():
    m = mapping("illumination_pattern", {"cases": [
        {"when": "concept.light_source in ('none', 'fe55')", "value": None},
        {"when": "field.test_type == 'spot'", "value": "spot"},
        {"value": "flat"}]})
    assert m.needs == {"light_source"}
    v = view({"test_type": "spot"}, {})
    v.concept = lambda name: [("", -1, "none")]
    assert m.values(v) == [("", -1, None)]     # value: null = decided empty, stored as such
    v.concept = lambda name: [("", -1, "led")]
    assert [x for _, _, x in m.values(v)] == ["spot"]


@pytest.mark.parametrize("concept, spec, message", [
    ("light_source", {"cases": []}, "non-empty list"),
    ("light_source", {"cases": [{"value": "a"}, {"when": "A", "value": "b"}]}, "only the last"),
    ("light_source", {"cases": [{"when": "A", "then": "b"}]}, "an entry is"),
    ("light_source", {"cases": [{"when": "A **", "value": "b"}]}, "cases\\[0\\]"),
    ("wavelength", {"cases": [{"value": "blue"}]}, "wavelength: 'blue'"),
    ("wavelength", {"cases": [{"value": 500}], "unit": "nm"}, "inside a case's mapping"),
    ("wavelength", {"cases": [{"value": {"field": "x", "type": "float"}}]}, "cannot define"),
])
def test_bad_cases_are_profile_errors(concept, spec, message):
    with pytest.raises(MappingError, match=message):
        mapping(concept, spec)


def test_vocabulary_has_the_illumination_concepts():
    for name, t in [("light_source", "str"), ("illumination_pattern", "str"),
                    ("wavelength", "float"), ("bandwidth", "float"), ("color", "str")]:
        assert VOCAB[name].type == t
    assert VOCAB["bandwidth"].unit == "nm"


# -- end to end -----------------------------------------------------------------------------

def test_resolve_orders_cases_after_the_concepts_they_read(tmp_path):
    from test_extract_discover import lab, posix
    from test_overrides import profiles
    from test_sidecars import tree
    concepts = (
        "  my_color:\n"       # listed first, but needs my_source, which needs exposure_time
        "    type: str\n"
        "    cases:\n"
        "      - {when: \"concept.my_source == 'led'\", value: {keyword: LED, map: {GREEN: green}}}\n"
        "  my_source:\n"
        "    type: str\n"
        "    cases:\n"
        "      - {when: \"field.imtype == 'bias'\", value: none}\n"
        "      - {when: \"concept.exposure_time > 0\", value: led}\n"
        "      - {value: none}\n")
    lc, src = lab(tmp_path), posix(tree(tmp_path))
    lc.profiles = profiles(tmp_path, concepts=concepts)
    lc.scan(src)
    lc.extract(src)
    lc.resolve()
    rows = lc.catalog.db.execute(
        "SELECT daq_image_type, exposure_time > 0, my_source, my_color, count(*) "
        "FROM dtu_v0__files GROUP BY 1, 2, 3, 4 ORDER BY 1, 2").fetchall()
    assert rows == [("bias", 0, "none", None, 4), ("flat", 0, "none", None, 4),
                    ("flat", 1, "led", "green", 4)]
    # dtu_v0's own rules: the same answer in the vocabulary concepts; shared image types
    rows = lc.catalog.db.execute(
        "SELECT image_type, light_source, illumination_pattern, color, count(*) "
        "FROM dtu_v0__files GROUP BY 1, 2, 3, 4 ORDER BY 1, 2").fetchall()
    assert rows == [("bias", "none", None, None, 4), ("exposure", "led", "flat", "green", 4),
                    ("exposure", "none", None, None, 4)]
    st = lc.resolve(force=True)
    assert not st.missing      # decided-empty values are not missing


def test_opmd_spectrum_frames_are_the_monochromator():
    import yaml
    from test_extract_discover import PROFILES
    concepts = yaml.safe_load((PROFILES / "opmd_teststand.yml").read_text())["concepts"]
    src = mapping("light_source", concepts["light_source"])
    pat = mapping("illumination_pattern", concepts["illumination_pattern"])

    def decide(fields, source=None):
        v = view(fields, {})     # spectrum frames: SS_OXTIMING empty, no LIGHT/LED_ENABLE
        v.concept = lambda name: [("", -1, source)] if name == "light_source" and source else []
        return [x for _, _, x in (pat if source else src).values(v)]

    spectrum = {"imtype": "spectrum", "test_type": "flat"}
    assert decide(spectrum) == ["monochromator"]
    assert decide({"imtype": "flat", "test_type": "flat"}) == []     # a flat still waits for headers
    assert decide(spectrum, source="monochromator") == [None]        # no detector image: no pattern


@pytest.mark.parametrize("fields, exposure, dark", [
    ({"imtype": "bias"}, [0], [0]),
    ({"imtype": "flat", "level": 1.514}, [1.514], []),    # dark padding is not in the name
    ({"imtype": "image", "level": 0.06}, [0.06], []),
    ({"imtype": "dark", "level": 20.0}, [0], [20.0]),     # darks have no lit time
])
def test_dtu_times_without_headers_come_from_the_filename(fields, exposure, dark):
    import yaml
    from test_extract_discover import PROFILES
    concepts = yaml.safe_load((PROFILES / "dtu_v0.yml").read_text())["concepts"]
    lit, total = (mapping(n, concepts[n]) for n in ("exposure_time", "dark_time"))
    v = FileView(fields=fields, hdus=[])
    assert [x for _, _, x in lit.values(v)] == exposure
    assert [x for _, _, x in total.values(v)] == dark
    # headers win over the filename when they are there
    cards = {"integrate_s": 1, "integrate_ms": 500, "integrate_illum_s": 0, "integrate_illum_ms": 250}
    v = view(fields, cards)
    assert [x for _, _, x in lit.values(v)] == [0.25]
    assert [x for _, _, x in total.values(v)] == [1.75]


def test_dtu_tdi_images_have_a_flat_exposure_and_a_time_per_line():
    from test_extract_discover import PROFILES

    from labcatalog.config import ProfileSet
    prof = ProfileSet.load(PROFILES)["dtu_v0"]
    concepts = prof.effective({"test_type": "tdi"})["concepts"]
    cards = {f"integrate_{x}": 0 for x in ("s", "ms", "illum_s", "illum_ms")} | {"TDI_TIME": "930"}

    def values(name, imtype, cards):
        v = view({"mode": "TDI", "imtype": imtype, "tdi_n": 930}, cards)
        v.concept = lambda n: [("", -1, 0.0)] if n == "exposure_time" else []
        return [x for _, _, x in mapping(name, concepts[name]).values(v)]

    for c in (cards, {}):          # with and without headers
        assert values("light_source", "image", c) == ["led"]     # lit in readout, exposure 0
        assert values("light_source", "bias", c) == ["none"]
        assert values("tdi_illumination_time", "image", c) == [930]
        assert values("tdi_illumination_time", "bias", c) == [0]
    assert values("exposure_time", "image", cards) == [0]
    assert values("exposure_time", "image", {}) == []            # not in the filename
    assert prof.effective({"test_type": "ptc"})["concepts"]["tdi_illumination_time"] is None  # unmapped


@pytest.mark.parametrize("local, utc", [
    ("2026-10-11T01:19:05.729529", "2026-10-11T08:19:05.729529"),  # PDT
    ("2026-12-17T11:00:06.757753", "2026-12-17T19:00:06.757753"),  # PST
])
def test_dtu_timestamps_are_pacific_local_time(local, utc):
    """TIMEUTC and the filename time are both Pacific local time; the catalog stores UTC."""
    import yaml
    from test_extract_discover import PROFILES
    concepts = yaml.safe_load((PROFILES / "dtu_v0.yml").read_text())["concepts"]
    m = mapping("timestamp", concepts["timestamp"])
    name = local[:11] + local[11:23].replace(":", "")
    assert [t for _, _, t in m.values(view({"ts": name}, {"TIMEUTC": local}))] == [utc]
    [(_, _, from_name)] = m.values(view({"ts": name}, {}))
    assert from_name[:23] == utc[:23]
