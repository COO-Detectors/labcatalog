"""Tiled logins from an Apache htpasswd file, e.g. the one a file server beside it already uses.

For a Tiled config file (`tiled serve config`):

    authentication:
      providers:
        - provider: lab
          authenticator: labcatalog.tiled_auth:HtpasswdAuthenticator
          args: {file: /data/auth/htpasswd}
    access_control:
      access_policy: labcatalog.tiled_auth:HtpasswdAccessPolicy
      args: {file: /data/auth/htpasswd, provider: lab}

The authenticator checks a password at login. The policy looks the user up again on every request:
without it, a user taken out of the file keeps working sessions and API keys. It also limits
everybody to reading. Only bcrypt entries (`htpasswd -B`) are accepted; the file is re-read when it
changes, and nobody gets in while it cannot be read.
"""
from __future__ import annotations

import logging
import os
from functools import cache
from pathlib import Path

import bcrypt
from tiled.access_control.access_policies import ALL_ACCESS, NO_ACCESS
from tiled.access_control.protocols import AccessPolicy, normalize_access_tags
from tiled.access_control.scopes import NO_SCOPES, ScopeName
from tiled.server.protocols import InternalAuthenticator, UserSessionState

log = logging.getLogger(__name__)
READ = frozenset({ScopeName.read_metadata, ScopeName.read_data})
BCRYPT = ("$2y$", "$2b$", "$2a$")
BCRYPT_BYTES = 72           # bcrypt uses no more of a password; htpasswd cuts it off there too


class Htpasswd:
    """User names and bcrypt hashes of an htpasswd file, re-read when the file changes."""

    def __init__(self, file: Path | str):
        self.file = Path(file)
        self._seen: tuple[int, int, int] | None = None
        self._users: dict[str, bytes] = {}

    def users(self) -> dict[str, bytes]:
        try:
            st = os.stat(self.file)
            seen = (st.st_mtime_ns, st.st_size, st.st_ino)
            if seen != self._seen:
                self._users = self._parse(self.file.read_text(encoding="utf-8"))
                self._seen = seen
        except (OSError, UnicodeDecodeError) as e:
            log.error("cannot read %s, so nobody can log in: %s", self.file, e)
            self._seen, self._users = None, {}
        return self._users

    def _parse(self, text: str) -> dict[str, bytes]:
        users: dict[str, bytes] = {}
        for line in text.splitlines():
            name, sep, digest = line.strip().partition(":")
            if not sep or not name or name.startswith("#"):
                continue
            if digest.startswith(BCRYPT):
                users.setdefault(name, digest.encode())     # the first entry counts, as in Apache
            else:
                log.warning("%s: %s's password is not stored with bcrypt; ignored", self.file, name)
        return users

    def check(self, name: str, password: str) -> bool:
        digest = self.users().get(name)
        # an unknown name costs the same time as a wrong password, so names cannot be probed
        try:
            ok = bcrypt.checkpw(password.encode()[:BCRYPT_BYTES], digest or self._decoy())
        except ValueError:          # a damaged entry, or a NUL in the password
            return False
        return ok and digest is not None

    def _decoy(self) -> bytes:
        """A hash to check for an unknown name, as costly as the file's own entries."""
        cost = next(iter(self._users.values()), b"")[4:6]
        return _decoy(int(cost) if cost.isdigit() else 5)


@cache
def _decoy(cost: int) -> bytes:
    return bcrypt.hashpw(os.urandom(16).hex().encode(), bcrypt.gensalt(max(4, cost)))


class HtpasswdAuthenticator(InternalAuthenticator):
    """Password login against an htpasswd file."""

    def __init__(self, file: str, confirmation_message: str = ""):
        self.htpasswd = Htpasswd(file)
        self.confirmation_message = confirmation_message

    async def authenticate(self, username: str, password: str) -> UserSessionState | None:
        return UserSessionState(username, {}) if self.htpasswd.check(username, password) else None


class HtpasswdAccessPolicy(AccessPolicy):
    """Read access for users who are in the htpasswd file now, nothing for anybody else."""

    def __init__(self, file: str, provider: str):
        self.htpasswd, self.provider = Htpasswd(file), provider

    def _known(self, principal) -> bool:
        if principal is None:
            return False
        users = self.htpasswd.users()
        return any(i.provider == self.provider and i.id in users for i in principal.identities)

    async def init_node(self, principal, authn_access_tags, authn_scopes, access_tags=None):
        return False, access_tags or normalize_access_tags()

    async def allowed_scopes(self, node, principal, authn_access_tags, authn_scopes):
        return set(READ) if self._known(principal) else NO_SCOPES

    async def filters(self, node, principal, authn_access_tags, authn_scopes, scopes):
        return ALL_ACCESS if self._known(principal) and set(scopes) <= READ else NO_ACCESS
