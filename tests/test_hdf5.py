"""The core HDF5 header reader, the datetime mapping options (`epoch`, `format`, `tz`) and the
magis profile on synthetic MAGIS-shaped files."""
import io

import numpy as np
import pytest
from test_extract_discover import lab, posix

from labcatalog.concepts import MappingError
from labcatalog.concepts.sources import ConceptMapping
from labcatalog.concepts.vocabulary import Vocabulary
from labcatalog.extract.hdf5 import Hdf5HeaderReader

h5py = pytest.importorskip("h5py")

SUMMER_RUN = "cameras/MTF/231800583/2025-04-14_08-59-37"
WINTER_RUN = "cameras/bias/230300156/2025-01-10_10-00-00"
T0 = 1744621185130485000  # 2025-04-14T08:59:45.130485 UTC, in ns


def magis_file(path, *, exposure_us=10007.704, frames=3, clock=True, shutter=None,
               wavelen=420.035):
    """A file shaped like an OPMD_dh MAGIS step: camera attributes on the root, one dataset per
    frame with its own attributes, an attribute-less group, a radiometry table group."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with h5py.File(path, "w") as f:
        a = f.attrs
        a["Camera/exposure_time_us"] = exposure_us
        a["Camera/sensor_temperature"] = 27.25
        a["Camera/sensor_temperature_unit"] = "degree_Celsius"
        a["Camera/serial_number"] = "231800583"
        a["Camera/gain"] = np.float64(0.0)
        a["Motion_stage/is_homed"] = np.False_
        a["_File/Name"] = np.bytes_(b"MAGISMTF_10000_0")
        a["shape_hint"] = np.array([4504, 4504])
        a["big"] = np.arange(1000)
        if shutter is not None:  # a QE step: QTH lamp through the monochromator
            a["illuminator/monoch_wavelen"] = wavelen
            a["illuminator/QTH_AmpPreset"] = 10.0
        for i in range(frames):
            d = f.create_dataset(f"arrays/Image_{i:04d}", data=np.zeros((4, 6), np.uint16),
                                 compression="gzip")
            d.attrs["Camera/pressure"] = 99.9 + i / 100
            if clock:
                d.attrs["system_timestamp"] = np.int64(T0 + i * 2_700_000_000)
            if shutter is not None:
                d.attrs["illuminator/monoch_shutter"] = np.bool_(shutter)
                d.attrs["illuminator/QTH_Amps"] = 10.0
        g = f.create_group("tables/Radiometry")
        g.attrs["Start_time"] = "2025-04-14 09:59:44.409471"
        g.create_dataset("Power (W)", data=np.arange(5, dtype=float))
    return path


# -- reader ---------------------------------------------------------------------------------

def test_reader_maps_groups_and_datasets(tmp_path):
    p = magis_file(tmp_path / "x.H5")
    r = Hdf5HeaderReader()
    with open(p, "rb") as f:
        assert r.can_read(f) and f.tell() == 0
        hdus = r.read(f)
    names = [h.extname for h in hdus]
    assert names[0] == "PRIMARY" and hdus[0].index == 0 and hdus[0].kind == "group"
    assert names[1:4] == ["arrays/Image_0000", "arrays/Image_0001", "arrays/Image_0002"]
    # bare groups ("arrays", "tables") are left out; groups with attributes are kept
    assert "arrays" not in names and "tables" not in names
    assert "tables/Radiometry" in names and "tables/Radiometry/Power (W)" in names
    assert [h.index for h in hdus] == list(range(len(hdus)))
    root = {c.keyword: c for c in hdus[0].cards}
    assert root["Camera/exposure_time_us"][1:3] == ("float", 10007.704)
    assert root["Camera/serial_number"][1:3] == ("str", "231800583")
    assert root["_File/Name"][1:3] == ("str", "MAGISMTF_10000_0")      # bytes decoded
    assert root["Motion_stage/is_homed"][1:3] == ("bool", False)
    assert root["shape_hint"][1:3] == ("str", "[4504, 4504]")           # small array: JSON
    assert root["big"][2].startswith("<array 1000")                     # big array: summary
    frame = {c.keyword: c.value for c in hdus[1].cards}
    assert hdus[1].kind == "dataset"
    assert frame["_shape"] == "4x6" and frame["_ndim"] == 2 and frame["_dtype"] == "uint16"
    assert frame["_compression"] == "gzip" and frame["system_timestamp"] == T0


def test_sniff_finds_a_user_block_and_refuses_other_files(tmp_path):
    p = magis_file(tmp_path / "x.H5")
    data = p.read_bytes()
    r = Hdf5HeaderReader()
    assert not r.can_read(io.BytesIO(b"SIMPLE  =" + b" " * 2000))
    q = tmp_path / "ub.h5"
    with h5py.File(q, "w", userblock_size=512) as f:
        f.attrs["a"] = 1
    with open(q, "rb") as f:
        assert r.can_read(f) and f.tell() == 0
        assert {c.keyword for c in r.read(f)[0].cards} == {"a"}
    assert r.can_read(io.BytesIO(data))


# -- datetime options ------------------------------------------------------------------------

def mapping(name, spec):
    return ConceptMapping(Vocabulary.load()[name], spec, {})


def test_datetime_options_are_checked_at_load():
    for bad in ({"keyword": "X", "epoch": "ns"},                   # not a datetime concept
                {"keyword": "X", "format": "%Y"},
                {"keyword": "X", "tz": "UTC"}):
        with pytest.raises(MappingError):
            mapping("exposure_time", {**bad, "unit": "s"})
    with pytest.raises(MappingError, match="epoch"):
        mapping("timestamp", {"keyword": "X", "epoch": "fortnights"})
    with pytest.raises(MappingError, match="time zone"):
        mapping("timestamp", {"keyword": "X", "tz": "Mars/Olympus_Mons"})
    mapping("timestamp", {"field": "ts", "format": "%Y-%m-%d_%H-%M-%S", "tz": "Europe/London"})


# -- magis profile ---------------------------------------------------------------------------

def test_magis_profile_resolves_hdf5_files(tmp_path):
    root = tmp_path / "repo"
    magis_file(root / SUMMER_RUN / "MAGISMTF-000-0_2025-04-14_10-00-13.H5")
    magis_file(root / SUMMER_RUN / "MAGISMTF-001-0_2025-04-14_10-00-43.H5", exposure_us=20012.9)
    # no frame clock: the timestamp falls back to the filename, local (GMT in January) -> UTC
    magis_file(root / WINTER_RUN / "MAGISBias-000-0_2025-01-10_10-00-05.H5", clock=False)
    lc, src = lab(tmp_path), posix(root)
    sc = lc.scan(src)
    assert sc.matched == 3
    ex = lc.extract(src)
    assert ex.extracted == 3 and ex.errors == 0
    st = lc.resolve()
    assert st.resolved == 3 and not st.bad
    rows = lc.catalog.db.execute(
        "SELECT test_type, image_type, procedure, step, device, exposure_time, detector_temp, "
        "timestamp FROM magis__files ORDER BY timestamp").fetchall()
    assert rows[0] == ("bias", "bias", "MAGISBias", 0, "231800583", pytest.approx(0.010007704),
                       pytest.approx(300.4), "2025-01-10T10:00:05")
    assert rows[1][:5] == ("mtf", "exposure", "MAGISMTF", 0, "231800583")
    assert rows[1][7] == "2025-04-14T08:59:45.130485"      # first frame, Unix ns -> UTC
    assert rows[2][5] == pytest.approx(0.0200129)
    runs = lc.catalog.db.execute("SELECT run_key, n_files FROM magis__runs ORDER BY 1").fetchall()
    assert runs == sorted([(WINTER_RUN, 1), (SUMMER_RUN, 2)])


def test_magis_filename_time_is_local(tmp_path):
    """Summer filenames are BST: the fallback converts them to UTC."""
    root = tmp_path / "repo"
    magis_file(root / SUMMER_RUN / "MAGISMTF-000-0_2025-04-14_10-00-13.H5", clock=False)
    lc, src = lab(tmp_path), posix(root)
    lc.scan(src)
    lc.extract(src)
    lc.resolve()
    assert lc.catalog.db.execute("SELECT timestamp FROM magis__files").fetchone() == (
        "2025-04-14T09:00:13",)


def old_magis_file(path, prefix="", exposure_us=1013.824):
    """The layout of August 2023: a `metadata` group, its names sometimes with a frame prefix."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with h5py.File(path, "w") as f:
        f.attrs["NAME"] = "MAGIS_PTC_1000.0"
        f.create_dataset("arrays/Image_0", data=np.zeros((4, 6), np.uint16))
        a = f.create_group("metadata").attrs
        for k, v in {"EXPOSURE_TIME_us": exposure_us, "TEMPERATURE": 40.0, "GAIN": 0.0,
                     "BLACKLEVEL": 50.0, "MODEL_NAME": "TRI204S-M", "PIXEL_FORMAT": "Mono12",
                     "ACQUISITION_MODE": "SingleFrame", "TRIGGER_MODE": "Off",
                     "FRAMERATE": 2.5976, "FIRMWARE_VERSION": "1.63.0.0",
                     "SYSTIMESTAMP": np.int64(1692710800115375000)}.items():
            a[prefix + k] = v


def test_magis_files_with_other_header_names(tmp_path):
    """The files of 2023 and those of the Andor camera, which names only its exposure."""
    root = tmp_path / "repo"
    for i, prefix in enumerate(("", "Image_0_", "Image_1_", "Image_2_", "image0_", "image1_", "image2_")):
        old_magis_file(root / "cameras/PTC/231800583/2023-08-22_14-26-33"
                       / f"MAGIS_PTC-{i}-0_2023-08-22_14-26-40.H5", prefix, 1013.824 + i)
    andor = root / ("cameras/speckle/Andor_iXon/2024-12-09_15-07-31/"
                    "AndorSpeckle-000-0_2024-12-09_15-08-21.H5")
    andor.parent.mkdir(parents=True)
    with h5py.File(andor, "w") as f:
        f.attrs["_File/Name"] = "AndorSpeckle_10000"
        f.create_dataset("arrays/Image_0000", data=np.zeros((4, 4), np.int32))
    lc, src = lab(tmp_path), posix(root)
    lc.scan(src)
    lc.extract(src)
    assert not lc.resolve().bad
    rows = lc.catalog.db.execute(
        "SELECT exposure_time, detector_temp, camera_gain, black_level, camera_model, pixel_format, "
        "acq_mode, trigger_mode, frame_rate, firmware_version, timestamp FROM magis__files "
        "ORDER BY rel_path").fetchall()
    assert len(rows) == 8
    for i, r in enumerate(rows[:7]):
        assert r == (pytest.approx((1013.824 + i) / 1e6), pytest.approx(313.15), 0.0, 50.0,
                     "TRI204S-M", "Mono12", "SingleFrame", "Off", 2.5976, "1.63.0.0",
                     "2023-08-22T13:26:40.115375")
    assert rows[7] == (pytest.approx(0.01), *[None] * 9, "2024-12-09T15:08:21")


def test_magis_bad_monochromator_readings_are_left_empty(tmp_path):
    root = tmp_path / "repo"
    for i, nm in enumerate((-0.057, 420.035, 2687.048)):
        magis_file(root / "cameras/QE/231800584/2025-07-17_08-52-38"
                   / f"MAGISQE-00{i}-0_2025-07-17_09-58-27.H5", shutter=True, wavelen=nm)
    lc, src = lab(tmp_path), posix(root)
    lc.scan(src)
    lc.extract(src)
    st = lc.resolve()
    rows = lc.catalog.db.execute("SELECT light_source, wavelength, monochromator_setting "
                                 "FROM magis__files ORDER BY rel_path").fetchall()
    ok = pytest.approx(420.035)
    assert rows == [("monochromator", None, None), ("monochromator", ok, ok),
                    ("monochromator", None, None)]
    assert "wavelength" not in st.missing               # empty by rule


def test_undecided_case_entries(tmp_path):
    with pytest.raises(MappingError, match="undecided"):
        mapping("light_source", {"cases": [{"undecided": "yes"}]})
    with pytest.raises(MappingError):
        mapping("light_source", {"cases": [{"value": "led", "undecided": True}]})
    root = tmp_path / "repo"
    magis_file(root / WINTER_RUN / "MAGISBias-000-0_2025-01-10_10-00-05.H5", exposure_us=20.0)
    magis_file(root / "cameras/etalon/231800584/2025-05-13_09-06-40/MAGISDark-000-0_2025-05-13_10-07-00.H5")
    lc, src = lab(tmp_path), posix(root)
    lc.scan(src)
    lc.extract(src)
    st = lc.resolve()
    rows = dict(lc.catalog.db.execute("SELECT test_type, light_source FROM magis__files"))
    assert rows == {"bias": "none", "etalon": None}
    # the etalon file's light source is undecided: missing, not empty by rule
    assert st.missing.get("light_source") == 1
    empty = lc.catalog.db.execute(
        "SELECT COUNT(*) FROM condition_all WHERE concept='light_source' "
        "AND value_text IS NULL AND value_num IS NULL").fetchone()[0]
    assert empty == 0


def test_magis_light_source_rules(tmp_path):
    """Header evidence first (QE: shutter and lamp current), then the procedure, else undecided."""
    root = tmp_path / "repo"
    files = {
        "qe_open": ("cameras/QE/230300156/2024-09-20_13-04-17/MAGISQE-000-0_2024-09-20_14-04-56.H5",
                    dict(shutter=True, exposure_us=1.0)),
        "qe_shut": ("cameras/QE/230300156/2024-09-20_13-04-17/MAGISQE-001-0_2024-09-20_14-05-56.H5",
                    dict(shutter=False, exposure_us=2.0)),
        "superflat": ("cameras/superflat/240402597/2025-09-12_10-37-22/"
                      "MAGISSuperflat-000-0_2025-09-12_11-37-30.H5",
                      dict(exposure_us=3.0)),
        "etalon": ("cameras/etalon/231800584/2025-05-13_09-06-40/MAGISDark-000-0_2025-05-13_10-07-00.H5",
                   dict(exposure_us=4.0)),
        "dark": ("cameras/dark/231800584/2025-06-11_10-53-56/MAGISDark-000-0_2025-06-11_11-56-48.H5",
                 dict(exposure_us=5.0)),
        "speckle": ("cameras/speckle/231800583/2023-08-22_14-47-56/"
                    "MAGISSpeckle-000-0_2023-08-22_15-48-30.H5", dict(exposure_us=6.0)),
        "andor": ("cameras/speckle/Andor_iXon/2025-02-28_14-34-13/"
                  "AndorSpeckle-000-0_2025-02-28_14-40-16.H5", dict(exposure_us=7.0)),
        "ptc": ("cameras/PTC/231800583/2023-08-22_14-26-33/MAGIS_PTC-000-0_2023-08-22_15-27-00.H5",
                dict(exposure_us=8.0)),
    }
    for rel, kw in files.values():
        magis_file(root / rel, **kw)
    lc, src = lab(tmp_path), posix(root)
    assert not lc.scan(src).unparsed
    lc.extract(src)
    lc.resolve()
    got = {r[0]: r[1:] for r in lc.catalog.db.execute(
        "SELECT rel_path, light_source, illumination_pattern, wavelength, lamp_current "
        "FROM magis__files")}
    by = {k: got[rel] for k, (rel, _) in files.items()}
    assert by["qe_open"] == ("monochromator", None, pytest.approx(420.035), 10.0)
    assert by["qe_shut"][0] == "none" and by["qe_shut"][2] is None
    assert by["superflat"] == ("led", "flat", None, None)
    assert by["etalon"] == (None, None, None, None)              # undecided: no laser record
    assert by["dark"][:3] == ("none", None, None)
    assert by["speckle"] == by["andor"] == ("laser", "speckle", None, None)
    assert by["ptc"] == (None, None, None, None)                 # undecided
    assert ("ptc",) in lc.catalog.db.execute("SELECT DISTINCT test_type FROM magis__files").fetchall()
    # lamp values outside QE are empty by rule, not missing; the etalon's light is missing
    rows = dict(lc.catalog.db.execute(
        "SELECT concept, COUNT(*) FROM condition_all WHERE concept IN ('lamp_current', 'light_source') "
        "AND value_num IS NULL AND value_text IS NULL GROUP BY concept"))
    assert rows.get("lamp_current") == 6 and "light_source" not in rows


def test_cases_unit_defines_a_profile_concept_unit():
    from labcatalog.concepts.vocabulary import Concept
    own = Concept("lamp_current", "float", "A", description="test")
    m = ConceptMapping(own, {"type": "float", "unit": "A", "cases": [
        {"when": "field.x == 1", "value": {"keyword": "I", "unit": "mA"}}, {"value": None}]}, {})
    assert m.unit == "A"
    with pytest.raises(MappingError, match="inside a case"):
        mapping("exposure_time", {"unit": "s", "cases": [{"value": 1.0}]})
