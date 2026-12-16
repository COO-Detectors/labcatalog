from .annex import AnnexBackend
from .base import Backend, Entry
from .posix import PosixBackend

REGISTRY = {"posix": PosixBackend, "annex": AnnexBackend}


def make_backend(cfg: dict) -> Backend:
    try:
        return REGISTRY[cfg["type"]](cfg)
    except KeyError:
        raise ValueError(f"unknown source type {cfg.get('type')!r}; known: {sorted(REGISTRY)}")
