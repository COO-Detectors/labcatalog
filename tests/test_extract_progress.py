"""Progress of `extract`: --verbose, saving by time, stopping and going on."""
import sqlite3

import pytest
from test_extract_discover import dtu_primary, fits_bytes, lab, posix

from labcatalog import cli
from labcatalog.extract import Extractor, ExtractWatcher

RUN = "camp/PTC/SCI/20261007-200849"


@pytest.fixture
def root(tmp_path):
    d = tmp_path / "data" / RUN
    d.mkdir(parents=True)
    for i in range(4):
        (d / f"DTU_DT-SCI_1_bias_{i}_20261007-200900.fits").write_bytes(
            fits_bytes(dtu_primary(1, "bias", 0.0, i, i)))
    return tmp_path / "data"


class Recorder(ExtractWatcher):
    def __init__(self, stop_at=None):
        self.started, self.finished, self.stop_at = [], [], stop_at

    def start(self, n, total, row, hashing):
        if len(self.started) + 1 == self.stop_at:
            raise KeyboardInterrupt
        self.started.append((n, total, hashing))

    def finish(self, outcome, left_files, left_bytes):
        self.finished.append((outcome, left_files, left_bytes))


def test_watcher_hears_of_every_file_read(tmp_path, root):
    lc, src = lab(tmp_path), posix(root)
    lc.scan(src)
    sizes = [p.stat().st_size for p in sorted((root / RUN).iterdir())]
    w = Recorder()
    lc.extract(src, watcher=w)
    assert w.started == [(n, 4, True) for n in (1, 2, 3, 4)]
    assert w.finished == [("ok", 4 - n, sum(sizes[n:])) for n in (1, 2, 3, 4)]
    again = Recorder()
    assert lc.extract(src, watcher=again).skipped_done == 4 and not again.started
    forced = Recorder()                                 # IDs are known: headers only
    lc.extract(src, watcher=forced, force=True)
    assert [s[2] for s in forced.started] == [False] * 4
    assert forced.finished[0] == ("ok", 3, 0)


def test_saves_by_time_as_well_as_by_number(tmp_path, root, monkeypatch):
    lc, src = lab(tmp_path), posix(root)
    lc.scan(src)

    class Look(Recorder):
        def finish(self, *a):
            with sqlite3.connect(tmp_path / "raw.db") as db:        # what is on disk by now
                self.finished.append(db.execute("SELECT COUNT(*) FROM extraction").fetchone()[0])

    monkeypatch.setattr(Extractor, "COMMIT_SECONDS", 0.0)
    w = Look()
    lc.extract(src, watcher=w)
    assert w.finished == [1, 2, 3, 4]


def test_verbose_lines_and_going_on_after_ctrl_c(tmp_path, root, capsys, monkeypatch):
    cmd = ["extract", "--root", str(root), "--db", str(tmp_path / "c.db"),
           "--raw-db", str(tmp_path / "r.db"), "--verbose"]
    start, seen = cli._Verbose.start, []

    def stop_at_third(self, *a):
        start(self, *a)
        seen.append(a)
        if len(seen) == 3:
            raise KeyboardInterrupt

    monkeypatch.setattr(cli._Verbose, "start", stop_at_third)
    assert cli.main([*cmd, "--scan"]) == 130
    err = capsys.readouterr().err
    assert "saved" in err and "3 files left, under 1 min" in err
    monkeypatch.setattr(cli._Verbose, "start", start)
    assert cli.main(cmd) == 0
    out, err = capsys.readouterr()
    assert "extracted=2 skipped_done=2" in out
    lines = [ln for ln in err.splitlines() if ".fits" in ln]
    assert len(lines) == 2 and "] 3/4 " in lines[0] and "MB/s" in lines[0]


def test_sizes_and_durations():
    assert (cli._size(944_749_575), cli._size(1_344_320_013)) == ("944.7 MB", "1.34 GB")
    assert [cli._duration(s) for s in (3, 600, 41_760)] == [
        "under 1 min", "about 10 min", "about 11 h 36 min"]
