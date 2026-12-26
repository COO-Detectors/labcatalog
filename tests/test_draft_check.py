"""Discovery drafts in profile syntax, and `labcatalog check` (concepts/check.py)."""
import shutil

import pytest
import yaml
from test_concepts import resolved
from test_extract_discover import PROFILES, fits_bytes, lab, make_tree, posix

from labcatalog import LabCatalog, ProfileSet
from labcatalog.cli import main
from labcatalog.concepts import Vocabulary
from labcatalog.concepts.vocabulary import Concept

pytestmark = pytest.mark.filterwarnings("ignore::astropy.io.fits.verify.VerifyWarning")


def proposals(text):
    """The commented-out concept proposals of a draft, parsed: name -> mapping."""
    out = {}
    for line in text.splitlines():
        if line.startswith("  # ") and ": {" in line:
            body = line[4:].split("  # ")[0]
            out.update(yaml.safe_load(body))
    return out


def profiles_with(tmp_path, olds, news):
    """A copy of the profiles with dtu_v0.yml edited (each old text replaced by its new one)."""
    pdir = tmp_path / "profiles2"
    shutil.copytree(PROFILES, pdir)
    y = pdir / "dtu_v0.yml"
    text = y.read_text()
    for old, new in zip(olds, news, strict=True):
        assert old in text
        text = text.replace(old, new)
    y.write_text(text)
    return ProfileSet.load(pdir)


# -- drafts -----------------------------------------------------------------------------------

def test_draft_shows_mappings_and_proposes_what_nothing_reads(tmp_path):
    lc, _ = resolved(tmp_path)
    reg = lc.discover()["dtu_v0[ptc]"]
    _, path = lc.write_discovery(reg, tmp_path / "out")
    text = path.read_text()
    d = yaml.safe_load(text)
    c = d["concepts"]
    # mapped concepts as the profile maps them (copy-safe); unmapped vocabulary ones are null
    assert c["detector_temp"] == {"keyword": "T_DET_1", "unit": "degC"}
    assert c["slot"]["type"] == "int" and c["wavelength"] is None
    assert "canonical" not in d and "fields" not in d
    p = proposals(text)
    # varying keywords nothing reads; a keyword read by a mapping is not proposed again
    assert p["lamplvl"] == {"keyword": "LAMPLVL", "type": "float"}
    assert p["seqnum"] == {"keyword": "SEQNUM", "type": "int"}
    assert p["tapchan"] == {"keyword": "TAPCHAN", "scope": "AMPE|AMPF", "type": "int",
                            "qualified": True}
    assert not any(m.get("keyword") in ("T_DET_1", "CCD_SERN", "integrate_illum_ms")
                   for m in p.values())
    # declared table columns: those no mapping reads (Vmeas/Vset are bias_voltage(_setpoint))
    assert p["archon_biases_enable"] == {"table": "ARCHON_BIASES", "column": "enable",
                                         "type": "bool", "qualified": True}
    assert not any(m.get("column") in ("Vmeas", "Vset") for m in p.values())
    # every proposal is a valid mapping for the profile's own concepts
    Vocabulary.load().with_profile("x", p)


def test_draft_finds_numbered_families_and_unit_hints(tmp_path):
    root = tmp_path / "opmd"
    root.mkdir()
    for i in range(4):
        cards = [(f"V_OD{n}ST", 25.0 + 0.1 * n + i) for n in range(1, 6)]
        cards += [("EXPTIME", 1.5 * i), ("DATE-OBS", f"2026-01-0{i + 1}T00:00:00")]
        (root / f"frame_{i}.fits").write_bytes(fits_bytes(cards, amps=(), seed=i))
    lc, src = lab(tmp_path, profiles=False), posix(root)
    lc.scan(src)
    lc.extract(src)
    reg = next(iter(lc.discover().values()))
    text = reg.draft(None, None, Vocabulary.load()).render()
    p = proposals(text)
    fam = next(m for m in p.values() if "pattern" in m)
    assert fam == {"pattern": "V_OD(?P<q>\\d+)ST", "type": "float", "qualified": True}
    assert "5 keywords V_OD1ST..V_OD5ST" in text
    assert not any(m.get("keyword", "").startswith("V_OD") for m in p.values())
    lines = {ln.split(":")[0].strip(): ln for ln in text.splitlines() if ": null" in ln}
    assert "unit fits: " not in lines["detector_temp"]
    assert "DATE-OBS" in lines["timestamp"]          # a datetime fits a datetime concept


# -- vocabulary ranges -----------------------------------------------------------------------

def test_ranges_are_validated_and_stay_out_of_the_mapping_hash():
    c = Concept.from_dict("t", {"type": "float", "unit": "K", "range": [1, 400]})
    assert c.range == (1.0, 400.0) and "range" not in c.as_dict()
    for bad in ([400, 1], [1], "1..400"):
        with pytest.raises(ValueError, match="range"):
            Concept.from_dict("t", {"type": "float", "range": bad})
    with pytest.raises(ValueError, match="range"):
        Concept.from_dict("t", {"type": "str", "range": [0, 1]})
    assert Vocabulary.load()["detector_temp"].range == (1.0, 400.0)


# -- check -----------------------------------------------------------------------------------

def report(lc):
    (r,) = lc.check()
    return r, {c.concept: c for c in r.concepts}


def test_check_measures_mappings(tmp_path):
    lc, _ = resolved(tmp_path)
    lc.resolve()
    r, c = report(lc)
    assert (r.name, r.files) == ("dtu_v0[ptc]", 12)
    assert all(not x.problems for x in r.concepts)
    et = c["exposure_time"]
    assert (et.with_value, et.min, et.max, et.distinct) == (12, 0.0, 1.514, 2)
    # lit time = the filename level, compared on the flats (biases have no level)
    assert et.relations == {"level": {"relation": "equals", "files": 8}}
    assert "equals field level (in the 8 of 12 files with it)" in et.summary()
    assert c["slot"].relations == {"slot": {"relation": "equals", "files": 12}}
    assert c["device"].relations == {}    # one-to-one with slot, but 2 slots is too few to say
    assert c["bias_voltage"].qualifiers == 2 and c["bias_voltage"].relations == {}
    assert c["led"].examples == ["GREEN"]


def test_check_reports_missing_values_and_implausible_ones(tmp_path):
    # a wrong unit (degC read as K) gives temperatures below absolute zero;
    # a keyword the files lack gives no value
    profiles = profiles_with(tmp_path, ("detector_temp: {keyword: T_DET_1, unit: degC}",
                                        "led: {keyword: LED,"),
                             ("detector_temp: {keyword: T_DET_1, unit: K}",
                              "led: {keyword: NO_LED,"))
    lc, _ = resolved(tmp_path, profiles)
    lc.resolve()
    r, c = report(lc)
    t = c["detector_temp"]
    assert t.out_of_range == 12 and len(t.out_of_range_examples) == 3
    assert "outside the plausible [1, 400] K" in t.problems[0]
    assert c["led"].with_value == 0 and len(c["led"].missing_examples) == 3
    assert "no value in 12 of 12 files" in c["led"].problems[0]


def test_check_measures_only_files_with_headers_but_lists_unknown_values_of_all(tmp_path):
    lc, _ = resolved(tmp_path)
    lc.resolve()
    db = lc.catalog.db
    bare = [r for (r,) in db.execute("SELECT content_id FROM resolution ORDER BY rel_path LIMIT 5")]
    for cid in bare:    # as if their content was never extracted
        db.execute("UPDATE resolution SET headers=0 WHERE content_id=?", (cid,))
        db.execute("UPDATE condition SET value_num=99 WHERE concept='exposure_time' "
                   "AND content_id=?", (cid,))
    db.execute("UPDATE condition SET value_text='martian' WHERE concept='light_source' "
               "AND content_id=?", (bare[0],))
    r, c = report(lc)
    assert (r.files, r.without_headers) == (7, 5)
    assert c["exposure_time"].with_value == 7 and c["exposure_time"].max == 1.514
    assert c["light_source"].unknown_values == [["martian", 1]]
    assert db.execute("SELECT name FROM sqlite_temp_master WHERE name LIKE 'check%'").fetchall() == []


def test_check_cli(tmp_path, capsys):
    root = tmp_path / "dtu"
    make_tree(root, slots=(1, 2), levels=(0.0, 1.514))
    db = tmp_path / "cat.db"
    with LabCatalog(db, tmp_path / "raw.db", ProfileSet.load(PROFILES)) as lc:
        src = posix(root)
        lc.scan(src)
        lc.extract(src)
        lc.resolve()
    out = tmp_path / "check.yml"
    assert main(["check", "--db", str(db), "--profiles", str(PROFILES), "--out", str(out)]) == 0
    text = capsys.readouterr().out
    assert "== dtu_v0[ptc]: 12 files" in text and "no problems found" in text
    d = yaml.safe_load(out.read_text())
    assert d[0]["concepts"]["slot"]["relations"] == {"slot": {"relation": "equals", "files": 12}}
