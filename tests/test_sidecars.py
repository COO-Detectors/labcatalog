"""Sidecars: profile declarations, the extract pass, parsers from plugins, the `sidecar:` concept
source and `fallback:`."""
import shutil

import pytest

from labcatalog import PluginRegistry, ProfileSet
from labcatalog.concepts import FileView, MappingError
from labcatalog.config import Profile
from labcatalog.sidecars import SidecarSpec, lookup, sidecar_specs

from test_concepts import mapping
from test_extract_discover import PROFILES, RUN, lab, make_tree, posix

pytestmark = pytest.mark.filterwarnings("ignore::astropy.io.fits.verify.VerifyWarning")

METADATA = """\
archon_moduleprops:
  1:
  - {chan: 1, label: PCLK_B3_2}
file_manifest:
- a.fits
- b.fits
test_metadata:
  LED: FAR_RED
  backbias_volts: -70.0
  n_biases: 10
  min_etime: 0.0
  max_etime: 1.514
  n_pairs: 2
"""


def tree(tmp_path, metadata=METADATA, log=True):
    root = tmp_path / "dtu"
    run = make_tree(root, slots=(1, 2), levels=(0.0, 1.514))
    (run / "metadata.yml").write_text(metadata)
    if log:
        (run / "procedure_log.txt").write_text("10:57 setting back bias\n10:58 taking biases\n")
    return root


def profiles_with(tmp_path, old, new):
    pdir = tmp_path / "profiles2"
    shutil.copytree(PROFILES, pdir)
    y = pdir / "dtu_v0.yml"
    text = y.read_text()
    assert old in text
    y.write_text(text.replace(old, new))
    return ProfileSet.load(pdir)


# -- declarations and lookups ----------------------------------------------------------------

def test_specs_and_target_paths():
    run = SidecarSpec.from_dict("p", {"name": "m", "rel_path": "metadata.yml", "parser": "yaml"})
    assert run.scope == "run"
    assert run.target_path({}, "c/r1/x.fits", "c/r1") == "c/r1/metadata.yml"
    assert run.target_path({}, "x.fits", ".") == "metadata.yml"
    per = SidecarSpec.from_dict("p", {"name": "f", "rel_path": "{stem}_{slot}.json",
                                      "parser": "json", "scope": "file"})
    assert per.target_path({"slot": 3}, "c/r1/x.fits", "c/r1") == "c/r1/x_3.json"
    assert per.target_path({}, "c/r1/x.fits", "c/r1") is None  # field missing: no sidecar
    with pytest.raises(ValueError, match="scope must be"):
        SidecarSpec.from_dict("p", {"name": "m", "rel_path": "x", "parser": "yaml",
                                    "scope": "time"})
    with pytest.raises(ValueError, match="needs parser"):
        SidecarSpec.from_dict("p", {"name": "m", "rel_path": "x"})
    dup = Profile.from_dict({"profile": "p", "sidecars": [
        {"name": "m", "rel_path": "a", "parser": "yaml"},
        {"name": "m", "rel_path": "b", "parser": "yaml"}]})
    with pytest.raises(ValueError, match="declared twice"):
        sidecar_specs(dup, None)


def test_lookup():
    data = {"a": {"b": [10, 20]}, "m": {"1": "x"}}
    assert lookup(data, "a.b.1") == 20
    assert lookup(data, "m.1") == "x"
    assert lookup({1: "y"}, "1") == "y"  # YAML integer keys before a JSON round trip
    for bad in ("a.c", "a.b.5", "a.b.x"):
        with pytest.raises(KeyError):
            lookup(data, bad)


def test_sidecar_source_and_fallback():
    view = FileView({}, [], sidecars={"run": {"plan": {"vbb": -70, "led": "RED",
                                                       "etimes": [0.002, 0.06]}}})
    bb = mapping("back_bias", {"sidecar": "run", "path": "plan.vbb"})
    assert bb.values(view) == [("", -1, -70.0)]
    assert bb.sidecars == {"run"}
    assert mapping("back_bias", {"sidecar": "run", "path": "plan.nope"}).values(view) == []
    assert mapping("back_bias", {"sidecar": "other", "path": "plan.vbb"}).values(view) == []
    # a list or mapping needs a qualified concept
    errs = []
    assert mapping("back_bias", {"sidecar": "run", "path": "plan"}).values(view, errs) == []
    assert "is a mapping" in errs[0]
    et = mapping("et", {"sidecar": "run", "path": "plan.etimes", "type": "float", "unit": "s",
                        "qualified": True})
    assert et.values(view) == [("0", -1, 0.002), ("1", -1, 0.06)]
    # fallback: used only when the first source gives nothing
    fb = mapping("back_bias", {"keyword": "VBB", "fallback": {"sidecar": "run",
                                                              "path": "plan.vbb"}})
    assert fb.values(view) == [("", -1, -70.0)]
    assert fb.sidecars == {"run"} and [s.kind for s in fb.sources()] == ["keyword", "sidecar"]
    errs = []  # a bad first value is not reported when the fallback fills the concept
    bad_first = mapping("back_bias", {"field": "v", "fallback": {"sidecar": "run",
                                                                 "path": "plan.vbb"}})
    assert bad_first.values(FileView({"v": "x"}, [], sidecars=view.sidecars), errs) \
        == [("", -1, -70.0)]
    assert errs == []
    with pytest.raises(MappingError, match="needs `path:`"):
        mapping("back_bias", {"sidecar": "run"})
    with pytest.raises(MappingError, match="`path` only applies"):
        mapping("back_bias", {"keyword": "VBB", "path": "a"})
    with pytest.raises(MappingError, match="cannot define"):
        mapping("back_bias", {"keyword": "VBB", "fallback": {"keyword": "X", "type": "float"}})


# -- extract and resolve ---------------------------------------------------------------------

def test_extract_reads_run_sidecars_once(tmp_path):
    root = tree(tmp_path)
    lc, src = lab(tmp_path), posix(root)
    lc.scan(src)
    sc = lc.extract(src).sidecars
    assert (sc.declared, sc.parsed, sc.absent, sc.errors, sc.linked) == (2, 2, 0, 0, 2)
    links = lc.catalog.sidecar_links()
    assert set(links) == {("dtu_v0", RUN)}
    assert set(links[("dtu_v0", RUN)]) == {"run_metadata", "procedure_log"}
    cid, parser, tag = links[("dtu_v0", RUN)]["run_metadata"]
    assert parser.startswith("yaml~") and tag == "core:core-1"  # dtu_v0 drops file_manifest
    data = lc.raw.sidecar_data(cid, parser)
    assert data["test_metadata"]["backbias_volts"] == -70.0
    assert data["archon_moduleprops"]["1"][0]["label"] == "PCLK_B3_2"  # int keys -> JSON strings
    assert lc.raw.sidecar_data(links[("dtu_v0", RUN)]["procedure_log"][0], "text")[1] \
        == "10:58 taking biases"
    # the sidecar's content is catalogued like any file (unprofiled)
    assert lc.catalog.db.execute("SELECT profile FROM file_path WHERE rel_path=?",
                                 (f"{RUN}/metadata.yml",)).fetchone() == (None,)
    lc.scan(src)
    sc = lc.extract(src).sidecars
    assert (sc.parsed, sc.skipped_done) == (0, 2)


def test_missing_sidecar_and_missing_parser(tmp_path):
    root = tree(tmp_path, log=False)
    pset = profiles_with(tmp_path, "parser: text, scope: run}", "parser: dtu_log, scope: run}")
    lc, src = lab(tmp_path), posix(root)
    lc.profiles = pset
    lc.scan(src)
    with pytest.warns(UserWarning, match="no plugin provides sidecar parser 'dtu_log'"):
        sc = lc.extract(src).sidecars
    assert (sc.declared, sc.parsed, sc.linked) == (2, 1, 1)


def test_plugin_parser_is_versioned(tmp_path):
    class Plug:
        name, version = "dtu_extra", "0.3"

        def register(self, reg):
            reg.add_parser("dtu_log", lambda data, path: {"lines": len(data.splitlines())})

    root = tree(tmp_path)
    lc, src = lab(tmp_path), posix(root)
    lc.profiles = profiles_with(tmp_path, "parser: text, scope: run}",
                                "parser: dtu_log, scope: run}")
    lc.plugins = PluginRegistry.default(load_entry_points=False)
    lc.plugins.add_plugin(Plug())
    lc.scan(src)
    lc.extract(src)
    cid, parser, tag = lc.catalog.sidecar_links()[("dtu_v0", RUN)]["procedure_log"]
    assert tag == "dtu_extra:0.3"
    assert lc.raw.sidecar_data(cid, parser) == {"lines": 2}
    Plug.version = "0.4"  # a new parser version re-parses
    lc.plugins = PluginRegistry.default(load_entry_points=False)
    lc.plugins.add_plugin(Plug())
    assert lc.extract(src).sidecars.parsed == 1


def test_resolve_falls_back_to_the_run_sidecar(tmp_path):
    root = tree(tmp_path)
    # headers always carry backbias_volts (-30) in the synthetic files: point the keyword at a
    # card they lack, so every file takes the run's value from metadata.yml
    lc, src = lab(tmp_path), posix(root)
    lc.profiles = profiles_with(tmp_path, "    keyword: backbias_volts\n",
                                "    keyword: NO_SUCH_CARD\n")
    lc.scan(src)
    lc.extract(src)
    st = lc.resolve()
    assert st.resolved == 12 and "back_bias" not in st.missing
    db = lc.catalog.db
    assert db.execute("SELECT DISTINCT back_bias FROM dtu_v0__files").fetchall() == [(-70.0,)]
    assert lc.resolve().skipped_done == 12
    # a changed sidecar re-resolves the files of its run
    (root / RUN / "metadata.yml").write_text(METADATA.replace("-70.0", "-50.0 "))
    lc.scan(src)
    lc.extract(src)
    st = lc.resolve()
    assert st.resolved == 12
    assert db.execute("SELECT DISTINCT back_bias_min FROM dtu_v0__runs").fetchall() == [(-50.0,)]


def test_header_value_wins_over_the_fallback(tmp_path):
    root = tree(tmp_path)
    lc, src = lab(tmp_path), posix(root)
    lc.scan(src)
    lc.extract(src)
    lc.resolve()
    assert lc.catalog.db.execute("SELECT DISTINCT back_bias FROM dtu_v0__files").fetchall() \
        == [(-30.0,)]


def test_undeclared_sidecar_is_a_profile_error(tmp_path):
    root = tree(tmp_path)
    lc, src = lab(tmp_path), posix(root)
    lc.profiles = profiles_with(tmp_path, "fallback: {sidecar: run_metadata,",
                                "fallback: {sidecar: run_meta,")
    lc.scan(src)
    lc.extract(src)
    with pytest.raises(MappingError, match="sidecar 'run_meta', which the profile does not"):
        lc.resolve()


def test_yaml_parser_reads_unknown_tags_as_plain_data():
    from labcatalog.sidecars import parse_yaml
    text = b"cfg:\n- !!python/tuple\n  - BIGBUF\n  - '0'\nobj: !!python/object:os.system {a: 1}\n" \
           b"s: !custom 5\nn: 3\n"
    assert parse_yaml(text, "m.yml") == {"cfg": [["BIGBUF", "0"]], "obj": {"a": 1}, "s": "5",
                                         "n": 3}


# -- drop: what a declaration does not keep ---------------------------------------------------

def test_drop_path():
    from labcatalog.sidecars import drop_path
    d = {"a": {"x": 1, "y": 2}, "m": {1: [{"k": 1, "v": 2}, {"k": 3, "v": 4}]}, "l": [1, 2, 3]}
    drop_path(d, "a.x")
    drop_path(d, "m.*.*.v")      # wildcard over keys and list items; integer key by its string
    drop_path(d, "l.-1")
    drop_path(d, "nope.deeper")  # absent: ignored
    assert d == {"a": {"y": 2}, "m": {1: [{"k": 1}, {"k": 3}]}, "l": [1, 2]}


def test_drop_declarations():
    base = {"name": "m", "rel_path": "metadata.yml", "parser": "yaml"}
    keep = SidecarSpec.from_dict("p", base)
    some = SidecarSpec.from_dict("p", {**base, "drop": ["file_manifest", "cfg.*.slew"]})
    none = SidecarSpec.from_dict("p", {**base, "drop": "all"})
    assert keep.form == "yaml" and some.form.startswith("yaml~") and none.form == "yaml~all"
    assert SidecarSpec.from_dict("p", {**base, "drop": ["cfg.*.slew", "file_manifest"]}).form \
        == some.form  # order does not matter
    assert some.dropped("file_manifest.3") and some.dropped("cfg.1.slew")
    assert not some.dropped("cfg.1.label") and not some.dropped("test_metadata.LED")
    assert none.dropped("test_metadata.LED") and not keep.dropped("file_manifest")
    # drop: all parses nothing, so it needs no parser
    bare = SidecarSpec.from_dict("p", {"name": "patch", "rel_path": "x.patch", "drop": "all"})
    assert bare.drop_all and bare.form == "none~all"
    with pytest.raises(ValueError, match="needs parser"):
        SidecarSpec.from_dict("p", {"name": "patch", "rel_path": "x.patch"})
    for bad in ("file_manifest", ["a..b"], [""], [3]):
        with pytest.raises(ValueError, match="drop must be"):
            SidecarSpec.from_dict("p", {**base, "drop": bad})


def sidecar_rows(lc):
    return lc.raw.db.execute("SELECT parser, tag, data_json IS NULL FROM sidecar "
                             "ORDER BY parser").fetchall()


def test_drop_shrinks_what_is_stored_and_prunes_old_forms(tmp_path):
    root = tree(tmp_path)
    lc, src = lab(tmp_path), posix(root)  # dtu_v0 drops file_manifest
    lc.scan(src)
    sc = lc.extract(src).sidecars
    cid, form, _ = lc.catalog.sidecar_links()[("dtu_v0", RUN)]["run_metadata"]
    assert form.startswith("yaml~")
    data = lc.raw.sidecar_data(cid, form)
    assert "file_manifest" not in data and data["test_metadata"]["n_biases"] == 10
    assert sc.stored_bytes > 0 and sc.pruned == 0
    # a new drop list is a new form: re-parsed, and the old one pruned
    lc.profiles = profiles_with(tmp_path, "drop: [file_manifest]",
                                "drop: [file_manifest, archon_moduleprops.*.*.label]")
    lc.scan(src)
    sc = lc.extract(src).sidecars
    assert (sc.parsed, sc.skipped_done, sc.pruned) == (1, 1, 1)
    cid2, form2, _ = lc.catalog.sidecar_links()[("dtu_v0", RUN)]["run_metadata"]
    assert cid2 == cid and form2 != form
    assert lc.raw.sidecar_data(cid, form2)["archon_moduleprops"]["1"] == [{"chan": 1}]
    assert [r[0] for r in sidecar_rows(lc)] == sorted([form2, "text"])


def test_drop_all_keeps_the_link_only(tmp_path):
    root = tree(tmp_path)
    lc, src = lab(tmp_path), posix(root)
    # no parser needed when nothing is kept; the back_bias fallback must go with the data
    lc.profiles = profiles_with(tmp_path, "parser: text, scope: run}",
                                "parser: nobody_has_this, scope: run, drop: all}")
    lc.scan(src)
    sc = lc.extract(src).sidecars
    assert sc.linked == 2 and sc.errors == 0
    cid, form, tag = lc.catalog.sidecar_links()[("dtu_v0", RUN)]["procedure_log"]
    assert (form, tag) == ("nobody_has_this~all", "none")
    assert lc.raw.sidecar_data(cid, form) is None
    assert ("nobody_has_this~all", "none", 1) in sidecar_rows(lc)
    assert lc.extract(src).sidecars.skipped_done == 2


def test_reading_a_dropped_key_is_a_profile_error(tmp_path):
    root = tree(tmp_path)
    lc, src = lab(tmp_path), posix(root)
    lc.profiles = profiles_with(tmp_path, "drop: [file_manifest]", "drop: [test_metadata]")
    lc.scan(src)
    lc.extract(src)
    with pytest.raises(MappingError, match="test_metadata.backbias_volts of sidecar "
                                           "'run_metadata', which its `drop:` does not keep"):
        lc.resolve()


def test_failed_parse_is_kept_for_the_report(tmp_path):
    root = tree(tmp_path, metadata="a: [unclosed\n")
    lc, src = lab(tmp_path), posix(root)
    lc.scan(src)
    sc = lc.extract(src).sidecars
    assert (sc.errors, sc.linked, sc.pruned) == (1, 1, 0)
    assert len(lc.raw.sidecar_errors()) == 1


PTC_PLAN = """\
test_metadata:
  LED: GREEN
  backbias_volts: -30.0
  min_etime: 0.0
  max_etime: 3.0
  n_biases: 5
  n_pairs: 100
  n_images: 7
"""


def test_dtu_run_plan_concepts_per_test_type(tmp_path):
    # the synthetic run is a PTC: its plan keys fill the plan_ concepts; keys the profile unmaps
    # for PTC (n_images here) stay unmapped, not missing
    root = tree(tmp_path, PTC_PLAN, log=False)
    lc, src = lab(tmp_path), posix(root)
    lc.scan(src)
    lc.extract(src)
    st = lc.resolve()
    assert not any(c.startswith("plan_") for c in st.missing)
    row = lc.catalog.db.execute(
        "SELECT plan_n_biases_min, plan_n_pairs_min, plan_min_exposure_min, plan_max_exposure_max, "
        "plan_n_images_min FROM dtu_v0__runs").fetchone()
    assert row == (5, 100, 0.0, 3.0, None)
    units = dict(lc.catalog.db.execute("SELECT name, unit FROM concept WHERE name LIKE 'plan_%'"))
    assert units["plan_max_exposure"] == "s" and units["plan_tdi_time"] == "us"


def test_dtu_back_bias_from_header_filename_then_run_plan():
    spec = ProfileSet.load(PROFILES)["dtu_v0"].config["concepts"]["back_bias"]
    m = mapping("back_bias", spec)
    plan = {"run_metadata": {"test_metadata": {"backbias_volts": -70.0}}}
    assert m.values(FileView({"vbb": -30.0}, [], sidecars=plan)) == [("", -1, -30.0)]  # sweep point
    assert m.values(FileView({}, [], sidecars=plan)) == [("", -1, -70.0)]             # run plan
    assert m.values(FileView({}, [], sidecars={"run_metadata": {}})) == []
