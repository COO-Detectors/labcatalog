"""Tiled logins and access from an htpasswd file (tiled_auth.py)."""
import logging
import os
import sqlite3

import pytest

bcrypt = pytest.importorskip("bcrypt")
pytest.importorskip("tiled.server")
from test_tiled import catalog  # noqa: E402, F401

from labcatalog.tiled_auth import Htpasswd  # noqa: E402

pytestmark = pytest.mark.filterwarnings("ignore::astropy.io.fits.verify.VerifyWarning")


def entry(name, password, prefix=b"2y"):
    return f"{name}:{bcrypt.hashpw(password.encode(), bcrypt.gensalt(5, prefix=b'2b')).decode()}\n" \
        .replace("$2b$", f"${prefix.decode()}$")


def test_htpasswd_file(tmp_path, caplog):
    f = tmp_path / "htpasswd"
    h = Htpasswd(f)
    with caplog.at_level(logging.WARNING):
        assert not h.check("alice", "pw")               # no file: nobody
        assert "nobody can log in" in caplog.text
        f.write_text("# comment\n\n" + entry("alice", "pw") + entry("bob", "x" * 72)
                     + "old:$apr1$abc$def\nplain:pw\nbroken:$2y$05$short\n")
        assert h.check("alice", "pw") and not h.check("alice", "PW") and not h.check("alice", "")
        assert "old's password is not stored with bcrypt" in caplog.text
    assert h.check("bob", "x" * 80)                     # htpasswd cuts at 72 bytes as well
    for name, pw in [("old", "pw"), ("plain", "pw"), ("broken", "pw"), ("nobody", "pw"),
                     ("alice", "pw\0"), ("", "")]:
        assert not h.check(name, pw), name
    f.write_text(entry("alice", "changed"))
    os.utime(f, ns=(1, 1))
    assert h.check("alice", "changed") and not h.check("bob", "x" * 72)
    f.unlink()
    assert not h.check("alice", "changed")              # gone: fails closed


def test_removed_users_lose_access_at_once(catalog, tmp_path):  # noqa: F811
    from fastapi.testclient import TestClient
    from tiled.server.app import build_app_from_config
    tmp, root, _ = catalog
    f = tmp_path / "htpasswd"
    f.write_text(entry("alice", "pw1") + entry("bob", "pw2"))
    config = {
        "authentication": {
            "secret_keys": ["0123456789abcdef0123456789abcdef"],
            "allow_anonymous_access": False,
            "providers": [{"provider": "lab", "authenticator":
                           "labcatalog.tiled_auth:HtpasswdAuthenticator", "args": {"file": str(f)}}]},
        "access_control": {"access_policy": "labcatalog.tiled_auth:HtpasswdAccessPolicy",
                           "args": {"file": str(f), "provider": "lab"}},
        "database": {"uri": f"sqlite:///{tmp_path}/auth.db", "init_if_not_exists": True},
        "trees": [{"path": "/dtu", "tree": "labcatalog.tiled_tree:from_config",
                   "args": {"db": str(tmp / "cat.db"), "raw_db": str(tmp / "raw.db"),
                            "root": str(root), "source": "lab"}}],
    }
    with sqlite3.connect(tmp / "cat.db") as db:
        cid = db.execute("SELECT content_id FROM dtu_v0__files LIMIT 1").fetchone()[0]
    pixels = f"/api/v1/array/full/dtu/by_content/{cid}/AMPE"
    q = {"format": "application/json", "slice": "0:2,0:3"}
    with TestClient(build_app_from_config(config)) as c:
        def login(user, pw):
            return c.post("/api/v1/auth/provider/lab/token", data={"username": user, "password": pw})

        assert login("alice", "nope").status_code == login("eve", "pw1").status_code == 401
        head = {}
        for user, pw in (("alice", "pw1"), ("bob", "pw2")):
            bearer = {"Authorization": f"Bearer {login(user, pw).json()['access_token']}"}
            r = c.post("/api/v1/auth/apikey", headers=bearer, json={"expires_in": None, "scopes": None})
            head[user] = [bearer, {"Authorization": f"Apikey {r.json()['secret']}"}]
        c.cookies.clear()
        assert c.get(pixels, params=q).status_code == 401           # anonymous
        for h in head["alice"] + head["bob"]:
            assert c.get(pixels, params=q, headers=h).status_code == 200
        f.write_text(entry("bob", "pw2"))                           # alice is taken out
        for h in head["alice"]:         # her session and the key she made earlier
            assert c.get(pixels, params=q, headers=h).status_code == 404
            r = c.get("/api/v1/search/dtu", headers=h)
            assert r.status_code == 404 or r.json()["data"] == []
            r = c.get("/api/v1/metadata/dtu", headers=h)
            assert r.status_code == 404
        for h in head["bob"]:
            assert c.get(pixels, params=q, headers=h).status_code == 200
        r = c.request("DELETE", "/api/v1/metadata/dtu", headers=head["bob"][1])
        assert r.status_code in (403, 404, 405)                     # reading only
