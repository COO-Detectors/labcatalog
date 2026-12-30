"""`resolve --verbose`, and catalogs whose resolve was stopped part-way."""
import sqlite3

import pytest
from test_extract_discover import dtu_primary, fits_bytes, posix

from labcatalog import cli
from labcatalog.app import LabCatalog
from labcatalog.concepts import ResolveWatcher, resolver
from labcatalog.config import ProfileSet

PROFILE = r"""
profile: p
match: {{rel_path_regex: 'fits$'}}
filename:
  - {{name: f, regex: '^DTU_DT-SCI_(?P<slot>\d)_bias_(?P<rep>\d)_(?P<ts>[\d-]+)\.fits$'}}
concepts:
  device: {{cases: [{{value: '{device}'}}]}}
  slot: {{type: int, field: slot}}
  exposure_time: {{expr: 'field.rep * {factor}', unit: s}}
"""


@pytest.fixture
def root(tmp_path):
    for slot, run in enumerate(("a", "b"), 1):
        d = tmp_path / "data" / run
        d.mkdir(parents=True)
        for i in range(3):
            (d / f"DTU_DT-SCI_{slot}_bias_{i}_20261007-20090{i}.fits").write_bytes(
                fits_bytes(dtu_primary(slot, "bias", 0.0, i, i)))
    return tmp_path / "data"


def profiles(tmp_path, factor, device="d"):
    d = tmp_path / "profiles"
    d.mkdir(exist_ok=True)
    (d / "p.yml").write_text(PROFILE.format(factor=factor, device=device))
    return d


def open_lab(tmp_path, d, db="c.db"):
    return LabCatalog(tmp_path / db, tmp_path / (db + ".raw"), ProfileSet.load(d))


def tables(path):
    with sqlite3.connect(path) as db:
        assert not db.execute("SELECT 1 FROM generated_table WHERE built_at=''").fetchall()
        return {t: db.execute(f"SELECT * FROM {t} ORDER BY 1, 2").fetchall()
                for t in ("p__files", "p__exposures", "p__runs")}


class StopAt(ResolveWatcher):
    def __init__(self, at):
        self.at = at

    def step(self, what):
        if what.startswith(str(self.at)):
            raise KeyboardInterrupt

    def files(self, n, total):
        if n == self.at:
            raise KeyboardInterrupt


@pytest.mark.parametrize("at", [2, 4, 6, "comparing", "updating p__files", "updating p__runs"])
def test_tables_are_right_after_a_stopped_resolve(tmp_path, root, monkeypatch, at):
    monkeypatch.setattr(resolver, "BATCH", 2)
    for db in ("c.db", "clean.db"):
        with open_lab(tmp_path, profiles(tmp_path, 1), db) as lc:
            lc.scan(posix(root))
            lc.extract(posix(root))
            lc.resolve()
    before = tables(tmp_path / "c.db")
    d = profiles(tmp_path, 10, "e")
    with pytest.raises(KeyboardInterrupt), open_lab(tmp_path, d) as lc:
        lc.resolve(watcher=StopAt(at))
    with open_lab(tmp_path, d) as lc:
        lc.resolve()
    with open_lab(tmp_path, d, "clean.db") as lc:
        lc.resolve()
    after = tables(tmp_path / "c.db")
    assert after == tables(tmp_path / "clean.db") != before
    with open_lab(tmp_path, d) as lc:           # finished: nothing left to rebuild
        st = lc.resolve()
    assert st.skipped_done == 6 and not st.tables.rebuilt and not st.tables.updated


def test_verbose_and_ctrl_c(tmp_path, root, capsys, monkeypatch):
    monkeypatch.setattr(resolver, "BATCH", 2)
    d = profiles(tmp_path, 1)
    with open_lab(tmp_path, d) as lc:
        lc.scan(posix(root))
        lc.extract(posix(root))
    cmd = ["resolve", "--db", str(tmp_path / "c.db"), "--raw-db", str(tmp_path / "c.db.raw"),
           "--profiles", str(d)]
    files = cli._VerboseResolve.files

    def stop(self, n, total):
        files(self, n, total)
        if n == 4:
            raise KeyboardInterrupt

    monkeypatch.setattr(cli._VerboseResolve, "files", stop)
    assert cli.main([*cmd, "-v"]) == 130
    err = capsys.readouterr().err
    assert "resolving files: 4/6, under 1 min left" in err and "run the same command again" in err
    monkeypatch.setattr(cli._VerboseResolve, "files", files)
    assert cli.main([*cmd, "-v"]) == 0
    out, err = capsys.readouterr()
    assert "resolved=2 skipped_done=4" in out
    assert "resolving files: 2/2" in err and "building p__runs  " in err
    assert cli.main(cmd) == 0
    assert capsys.readouterr().err == ""
