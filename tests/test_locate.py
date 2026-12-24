import hashlib
import os

import pytest

from labcatalog import LabCatalog, ProfileSet, SourceConfig
from labcatalog.locate import ContentNotAvailable

TS = "20261007200849"


def _lab():
    return LabCatalog(":memory:", profiles=ProfileSet.load(None))


def test_posix_content_is_found_and_opened(tmp_path):
    (tmp_path / "a.fits").write_bytes(b"alpha")
    src = SourceConfig(id="lab", type="posix", root=tmp_path)
    lc = _lab()
    lc.scan(src)
    cid = "sha256:" + hashlib.sha256(b"alpha").hexdigest()
    loc = lc.locator([src])
    assert [(x.source_id, x.rel_path) for x in loc.locations(cid)] == [("lab", "a.fits")]
    assert loc.path(cid) == tmp_path / "a.fits"
    with loc.open(cid) as f:
        assert f.read() == b"alpha"
    (tmp_path / "a.fits").unlink()  # gone since the scan
    with pytest.raises(ContentNotAvailable):
        loc.path(cid)
    with pytest.raises(ContentNotAvailable):
        loc.path("sha256:" + "0" * 64)  # unknown content


def test_annex_object_present_or_not(tmp_path):
    repo = tmp_path / "annex"
    objdir = repo / ".git" / "annex" / "objects" / "xx"
    objdir.mkdir(parents=True)
    h = hashlib.sha256(b"payload").hexdigest()
    key = f"SHA256E-s7--{h}.fits"
    (objdir / key).write_bytes(b"payload")
    h2 = "c" * 64
    try:
        os.symlink(objdir / key, repo / f"present_{TS}.fits")
    except OSError:
        pytest.skip("cannot create symlinks here")
    os.symlink(repo / ".git" / "annex" / "objects" / "yy" / f"SHA256E-s9--{h2}.fits",
               repo / f"missing_{TS}.fits")
    src = SourceConfig(id="nas", type="annex", root=repo)
    lc = _lab()
    lc.scan(src)
    loc = lc.locator([src])
    assert loc.path(f"sha256:{h}") == objdir / key
    assert loc.available(f"sha256:{h}")
    with pytest.raises(ContentNotAvailable) as e:
        loc.path(f"sha256:{h2}")
    assert e.value.locations[0].rel_path == f"missing_{TS}.fits"  # says where it is listed


def test_sources_tried_in_the_given_order(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    for d in (a, b):
        d.mkdir()
        (d / "x.fits").write_bytes(b"same")
    sa = SourceConfig(id="nas", type="posix", root=a)
    sb = SourceConfig(id="lab", type="posix", root=b)
    lc = _lab()
    lc.scan(sa)
    lc.scan(sb)
    cid = "sha256:" + hashlib.sha256(b"same").hexdigest()
    assert lc.locator([sa, sb]).path(cid) == a / "x.fits"
    assert lc.locator([sb, sa]).path(cid) == b / "x.fits"
    assert lc.locator([sb]).path(cid) == b / "x.fits"  # an unconfigured source is skipped


def test_windows_extended_link_prefix_is_dropped():
    # Windows os.readlink returns absolute symlink targets as \\?\C:\... (seen in CI).
    from labcatalog.backends.annex import _strip_extended_prefix
    assert _strip_extended_prefix("\\\\?\\C:\\r\\.git\\annex\\objects\\k") == "C:\\r\\.git\\annex\\objects\\k"
    assert _strip_extended_prefix("\\\\?\\UNC\\nas\\share\\k") == "\\\\nas\\share\\k"
    assert _strip_extended_prefix("../.git/annex/objects/k") == "../.git/annex/objects/k"
