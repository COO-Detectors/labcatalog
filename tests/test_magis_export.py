"""contrib/magis/export_run_sidecars.py on a synthetic database with the OPMD_dh schema."""
import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest
import yaml

SCRIPT = Path(__file__).resolve().parents[1] / "contrib" / "magis" / "export_run_sidecars.py"
spec = importlib.util.spec_from_file_location("export_run_sidecars", SCRIPT)
ex = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ex)

RUN = "cameras/superflat/240402597/2025-09-12_16-00-00"


def make_db(path):
    db = sqlite3.connect(path)
    db.executescript("""
    CREATE TABLE operators (id INTEGER PRIMARY KEY, name TEXT, email TEXT, upd_local TEXT);
    CREATE TABLE procedure_types (oneword_name TEXT PRIMARY KEY, friendly_name TEXT, notes TEXT,
        procclass TEXT, base_file_path TEXT, module_name TEXT, class_name TEXT,
        code_file_name TEXT, upd_local TEXT);
    CREATE TABLE procedures (id INTEGER PRIMARY KEY, uuid TEXT UNIQUE, operator_id INTEGER,
        notes TEXT, code_git_dirty INTEGER, code_git_commit TEXT, type_name TEXT,
        device_under_test_id TEXT, create_time TEXT, start_time TEXT, end_time TEXT,
        status TEXT, dset_metadata JSON, artifact_path TEXT, intake_catalog_path TEXT,
        status_info JSON, parameter_values JSON, upd_local TEXT);
    CREATE TABLE procedure_steps (id INTEGER PRIMARY KEY, procstepseq INTEGER, starttime TEXT,
        endtime TEXT, status TEXT, plan_data JSON, procedure_id INTEGER, upd_local TEXT);
    CREATE TABLE artifacts (path TEXT PRIMARY KEY, step_id INTEGER, afact_type_id TEXT,
        _afact_metadata JSON, upd_local TEXT);
    INSERT INTO operators VALUES (1, 'A Person', 'a@example.org', NULL);
    INSERT INTO procedure_types VALUES ('MAGISSuperflat', 'Superflat', NULL, NULL,
        'cameras/superflat/{dut}/2024-04-25_11-53-42', NULL, 'MagisSuperflat', NULL, NULL);
    INSERT INTO procedure_types VALUES ('MAGISDark', 'Dark frames', NULL, NULL, NULL, NULL,
        'MagisDarkTest', NULL, NULL);
    """)
    db.execute("INSERT INTO procedures (id, uuid, operator_id, type_name, device_under_test_id, "
               "create_time, status, artifact_path, parameter_values) VALUES "
               "(1, 'u-1', 1, 'MagisSuperflat', '240402597', '2025-09-12 16:00:00', 'TODO', ?, ?)",
               (RUN, json.dumps({"led_channel": 2, "nframes": 10})))
    db.execute("INSERT INTO procedures (id, uuid, type_name, status, artifact_path) VALUES "
               "(2, 'u-2', 'MagisDark', 'TODO', 'cameras/dark/240402597/2025-09-13_10-00-00')")
    db.execute("INSERT INTO procedures (id, uuid, type_name, status, artifact_path) VALUES "
               "(3, 'u-3', 'MagisSuperflat', 'TODO', NULL)")
    db.execute("INSERT INTO procedures (id, uuid, type_name, status, artifact_path) VALUES "
               "(4, 'u-4', 'MagisFlux', 'TODO', 'cameras/misc/240402597/2025-09-14_10-00-00')")
    for sid, seq, status in [(10, 1, "COMPLETE"), (11, 2, "COMPLETE"), (12, 3, "TODO")]:
        db.execute("INSERT INTO procedure_steps VALUES (?, ?, ?, ?, ?, ?, 1, NULL)",
                   (sid, seq, f"2025-09-12 16:0{seq}:00", f"2025-09-12 16:0{seq}:30", status,
                    json.dumps({"gain": 0, "exposure_time": 10000 * seq, "nframes": 10})))
    db.execute("INSERT INTO procedure_steps VALUES (20, 1, NULL, NULL, 'ERROR', '{}', 2, NULL)")
    db.execute("INSERT INTO artifacts VALUES "
               "('MAGISSuperflat-001-0_2025-09-12_17-00-31.H5', 10, 'SuperflatImage', '{}', NULL)")
    db.execute("INSERT INTO artifacts VALUES "
               "('MAGISSuperflat-002-0_2025-09-12_17-01-31.H5', 11, 'SuperflatImage', '{}', NULL)")
    db.commit()
    db.close()


def test_export_writes_one_sidecar_per_run(tmp_path):
    dbf = tmp_path / "db.sqlite"
    make_db(dbf)
    before = dbf.read_bytes()
    out = tmp_path / "out"
    r = ex.export(dbf, out)
    assert r["written"] == 3 and r["no_artifact_path"] == 1
    assert r["type_via_rename"] == 1 and r["type_unresolved"] == 1     # MagisFlux: no type
    assert dbf.read_bytes() == before                       # opened read-only
    doc = yaml.safe_load((out / RUN / "magis_run.yml").read_text())
    assert doc["format"] == "magis-dh-run/2" and doc["source_db"]["name"] == "db.sqlite"
    run = doc["run"]
    assert run["status"] == "partial" and run["db_status"] == "TODO"
    assert run["procedure_type"] == {"name": "MAGISSuperflat", "friendly_name": "Superflat",
                                     "procedure_class": None}
    assert run["id"] == 1 and run["location"] == "Oxford University OPMD Lab"
    assert run["operator"] == {"id": 1, "name": "A Person", "institution": None}
    assert run["parameter_values"] == {"led_channel": 2, "nframes": 10}
    assert "a@example.org" not in json.dumps(doc)          # emails only with operator_email
    assert doc["artifact_types"] == {"SuperflatImage": None}
    assert doc["summary"]["steps"] == {"COMPLETE": 2, "TODO": 1}
    assert doc["summary"]["first_step_start"] == "2025-09-12T16:01:00Z"   # UTC marked
    assert run["create_time"] == "2025-09-12T16:00:00Z"
    assert [s["seq"] for s in doc["steps"]] == [1, 2, 3]
    f = doc["files"]["MAGISSuperflat-002-0_2025-09-12_17-01-31"]
    assert f == {"step": 2, "status": "COMPLETE", "artifact_type": "SuperflatImage",
                 "plan": {"gain": 0, "exposure_time": 20000, "nframes": 10}}
    dark = yaml.safe_load((out / "cameras/dark/240402597/2025-09-13_10-00-00/magis_run.yml")
                          .read_text())
    assert dark["run"]["status"] == "error"
    assert dark["run"]["procedure_type"] == {"name": "MAGISDark", "friendly_name": "Dark frames",
                                             "procedure_class": None,
                                             "matched_via_old_class_name": "MagisDarkTest"}
    assert dark["run"]["operator"] is None
    with_email = ex.export(dbf, None, dry_run=True, operator_email=True)["docs"][RUN]
    assert with_email["run"]["operator"]["email"] == "a@example.org"
    # existing sidecars are kept unless forced; --repo limits to runs present in a checkout
    assert ex.export(dbf, out)["kept_existing"] == 3
    assert ex.export(dbf, out, force=True)["written"] == 3
    repo = tmp_path / "repo"
    (repo / RUN).mkdir(parents=True)
    (repo / RUN / "MAGISSuperflat-001-0_2025-09-12_17-00-31.H5").symlink_to("nowhere")
    r = ex.export(dbf, tmp_path / "out2", repo=repo, source_name="db.sqlite")
    assert r["written"] == 1 and r["not_in_repo"] == 2
    assert r["files_missing_in_repo"] == 1        # an unfetched annex link counts as there
    doc = yaml.safe_load((tmp_path / "out2" / RUN / "magis_run.yml").read_text())
    assert doc["source_db"]["name"] == "db.sqlite"


def test_dry_run_and_json(tmp_path):
    dbf = tmp_path / "db.sqlite"
    make_db(dbf)
    r = ex.export(dbf, None, dry_run=True)
    assert r["would_write"] == 3 and RUN in r["docs"]
    assert ex.main(["--db", str(dbf), "--out", str(tmp_path / "j"), "--json"]) == 0
    doc = json.loads((tmp_path / "j" / RUN / "magis_run.json").read_text())
    assert doc["summary"]["n_files"] == 2
    assert ex.utc("2025-09-03 04:28:22.080069") == "2025-09-03T04:28:22.080069Z"
    assert ex.utc(None) is None and ex.utc("yesterday") == "yesterday"
    assert ex.run_status(ex.Counter()) == "no_steps"
    assert ex.run_status(ex.Counter({"TODO": 3})) == "not_started"
    assert ex.run_status(ex.Counter({"COMPLETE": 3})) == "complete"


def test_locate_finds_runs_moved_inside_the_repo(tmp_path):
    dbf = tmp_path / "db.sqlite"
    make_db(dbf)
    db = sqlite3.connect(dbf)
    db.execute("INSERT INTO artifacts VALUES ('MAGISDark-000-0_2025-09-13_11-00-00.H5', 20, "
               "'DarkImage', '{}', NULL)")
    db.execute("INSERT INTO artifacts VALUES ('MAGISDark-000-1_2025-09-13_11-00-05.H5', 20, "
               "'DarkImage', '{}', NULL)")
    db.commit()
    db.close()
    repo = tmp_path / "repo"
    (repo / RUN).mkdir(parents=True)
    moved = repo / "cameras/dark/240402597/old/testing/2025-09-13_10-00-00"
    moved.mkdir(parents=True)
    (moved / "MAGISDark-000-0_2025-09-13_11-00-00.H5").symlink_to("../annex/object")
    (repo / ".git" / "x").mkdir(parents=True)          # never indexed
    (repo / ".git" / "x" / "MAGISDark-000-1_2025-09-13_11-00-05.H5").write_text("")
    out = tmp_path / "out"
    r = ex.export(dbf, out, repo=repo, locate=True)
    assert r["moved"] == 1 and r["written"] == 2 and r["not_in_repo"] == 1   # misc: no files
    doc = yaml.safe_load((out / moved.relative_to(repo) / "magis_run.yml").read_text())
    assert doc["moved"] == {"original_artifact_path": "cameras/dark/240402597/2025-09-13_10-00-00",
                            "current_path": moved.relative_to(repo).as_posix(),
                            "n_files_recorded": 2, "n_files_found": 1}
    assert not (out / "cameras/dark/240402597/2025-09-13_10-00-00").exists()
    assert r["files_missing_in_repo"] == 3    # 2 superflat files + 1 dark file
    # the same name in two directories is ambiguous: left out
    other = repo / "cameras/dark/elsewhere"
    other.mkdir(parents=True)
    (other / "MAGISDark-000-1_2025-09-13_11-00-05.H5").write_text("")
    r = ex.export(dbf, tmp_path / "out2", repo=repo, locate=True)
    assert r["found_in_several_dirs"] == 1 and r.get("moved", 0) == 0
    with pytest.raises(SystemExit):             # --locate needs --repo
        ex.main(["--db", str(dbf), "--out", str(tmp_path / "o3"), "--locate"])


def test_operator_name_trailing_commas_and_skip_no_files(tmp_path):
    dbf = tmp_path / "db.sqlite"
    make_db(dbf)
    db = sqlite3.connect(dbf)
    db.execute("UPDATE operators SET name = 'A Person,,,'")   # Unix account (GECOS) style
    db.commit()
    db.close()
    r = ex.export(dbf, None, dry_run=True)
    assert r["docs"][RUN]["run"]["operator"]["name"] == "A Person"
    assert r["would_write"] == 3
    # runs whose steps list no files (the dark and misc runs here) are left out on request
    r = ex.export(dbf, None, dry_run=True, skip_no_files=True)
    assert r["skipped_no_files"] == 2 and list(r["docs"]) == [RUN]


def test_runs_sharing_a_folder(tmp_path):
    """Two runs stored with one folder: never two sidecars at one path; with --locate a run
    whose files are all elsewhere follows them (folders split up later)."""
    dbf = tmp_path / "db.sqlite"
    make_db(dbf)
    db = sqlite3.connect(dbf)
    db.execute("INSERT INTO procedures (id, uuid, type_name, status, artifact_path) VALUES "
               "(5, 'u-5', 'MagisSuperflat', 'TODO', ?)", (RUN,))
    db.execute("INSERT INTO procedure_steps VALUES (30, 0, NULL, NULL, 'COMPLETE', '{}', 5, NULL)")
    db.execute("INSERT INTO artifacts VALUES ('MAGISSuperflat-000-0_2025-09-12_18-00-00.H5', 30, "
               "'SuperflatImage', '{}', NULL)")
    db.commit()
    db.close()
    r = ex.export(dbf, tmp_path / "out", force=True)
    assert r["shared_folder_skipped"] == 1 and r["written"] == 3
    doc = yaml.safe_load((tmp_path / "out" / RUN / "magis_run.yml").read_text())
    assert doc["run"]["uuid"] == "u-1"                   # the first run keeps the folder
    repo = tmp_path / "repo"
    (repo / RUN).mkdir(parents=True)
    (repo / RUN / "MAGISSuperflat-001-0_2025-09-12_17-00-31.H5").write_text("")
    split = repo / "cameras/superflat/240402597/2025-09-12_18-00-00"
    split.mkdir(parents=True)
    (split / "MAGISSuperflat-000-0_2025-09-12_18-00-00.H5").write_text("")
    r = ex.export(dbf, tmp_path / "out2", repo=repo, locate=True)
    assert r["moved"] == 1 and r.get("shared_folder_skipped", 0) == 0
    moved = yaml.safe_load((tmp_path / "out2" / split.relative_to(repo) / "magis_run.yml")
                           .read_text())
    assert moved["run"]["uuid"] == "u-5" and moved["moved"]["original_artifact_path"] == RUN
