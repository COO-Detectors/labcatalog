"""Known values of text concepts: the vocabulary's open lists, profile-declared extras, the
`concept_value` table and what `labcatalog check` reports."""
import pytest
from test_concepts import VOCAB, mapping
from test_extract_discover import lab, posix
from test_overrides import profiles
from test_sidecars import profiles_with, tree

from labcatalog.concepts import MappingError
from labcatalog.concepts.vocabulary import Concept

pytestmark = pytest.mark.filterwarnings("ignore::astropy.io.fits.verify.VerifyWarning")


def test_vocabulary_lists_known_values():
    assert dict(VOCAB["image_type"].values).keys() == {"bias", "exposure", "ppump"}
    assert "none" in dict(VOCAB["light_source"].values)
    assert "speckle" in dict(VOCAB["illumination_pattern"].values)
    # documentation only: editing values or range never changes a mapping hash
    assert "values" not in VOCAB["image_type"].as_dict()


@pytest.mark.parametrize("d, message", [
    ({"type": "float", "values": {"a": "x"}}, "only text concepts"),
    ({"type": "str", "values": ["a", "b"]}, "maps each value"),
])
def test_values_must_be_a_mapping_on_a_text_concept(d, message):
    with pytest.raises(ValueError, match=message):
        Concept.from_dict("c", d)


def test_mapping_values_option():
    m = mapping("image_type", {"field": "imtype", "values": {"spectrum": "a spectrum"}})
    assert m.known_values == {"spectrum": "a spectrum"}
    with pytest.raises(MappingError, match="only text concepts"):
        mapping("exposure_time", {"keyword": "EXPTIME", "values": {"a": "b"}})


def setup(tmp_path, concepts=""):
    lc, src = lab(tmp_path), posix(tree(tmp_path))
    lc.profiles = profiles(tmp_path, concepts=concepts)
    lc.scan(src)
    lc.extract(src)
    lc.resolve()
    return lc


def report(lc, concept):
    (rep,) = [r for r in lc.check() if r.profile == "dtu_v0"]
    return next(c for c in rep.concepts if c.concept == concept)


def test_values_are_stored_and_undeclared_ones_reported(tmp_path):
    lc = setup(tmp_path)
    db = lc.catalog.db
    assert db.execute("SELECT origin, description FROM concept_value WHERE concept='image_type' "
                      "AND value='bias'").fetchall() == [("vocabulary", "Read out with no integration")]
    img = report(lc, "image_type")
    assert img.known_values == 3 and img.unknown_values == [] and not img.problems
    # empty-by-rule values are counted and summarised, not reported as missing
    pattern = report(lc, "illumination_pattern")
    assert pattern.empty == 8 and pattern.with_value == 12 and not pattern.problems
    assert "(8 empty by rule)" in pattern.summary()


def test_unmapped_daq_strings_are_reported_until_declared(tmp_path):
    shared = "  image_type: {field: imtype, map: {flat: exposure, dark: exposure, image: exposure}}\n"
    lc, src = lab(tmp_path), posix(tree(tmp_path))
    lc.profiles = profiles_with(tmp_path, shared, "  image_type: {field: imtype}\n")
    lc.scan(src)
    lc.extract(src)
    lc.resolve()
    img = report(lc, "image_type")
    assert img.unknown_values == [["flat", 8]]
    assert any("'flat' (8 files)" in p for p in img.problems)
    # declaring the value in the profile makes it known, without re-resolving anything
    second = tmp_path / "second"                      # profiles_with copies into tmp/profiles2
    second.mkdir()
    lc.profiles = profiles_with(second, shared,
                                "  image_type: {field: imtype, values: {flat: 'DTU flat'}}\n")
    assert lc.resolve().skipped_done == 12
    assert report(lc, "image_type").unknown_values == []
    assert lc.catalog.db.execute("SELECT origin FROM concept_value "
                                 "WHERE concept='image_type' AND value='flat'"
                                 ).fetchall() == [("dtu_v0",)]
