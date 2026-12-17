from .annex import AnnexBackend
from .base import Backend, Entry
from .posix import PosixBackend

BUILTIN: dict[str, type[Backend]] = {"posix": PosixBackend, "annex": AnnexBackend}

__all__ = ["AnnexBackend", "Backend", "BUILTIN", "Entry", "PosixBackend"]
