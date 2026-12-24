"""labcatalog: metadata catalog for lab detector test data."""
from .app import LabCatalog
from .config import Profile, ProfileSet, SourceConfig
from .plugins import Plugin, PluginRegistry
from .store import Catalog, RawHeaderStore

try:                                      # written by setuptools-scm from the git tags
    from ._version import version as __version__
except ImportError:                       # running from a tree that was never installed
    __version__ = "0.0.0"

__all__ = ["Catalog", "LabCatalog", "Plugin", "PluginRegistry", "Profile", "ProfileSet",
           "RawHeaderStore", "SourceConfig", "__version__"]
