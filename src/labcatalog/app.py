"""LabCatalog: the one object a script or the CLI needs. Holds the profiles, the plugin registry
and both databases, and runs the pipeline stages (scan -> extract -> discover; extract -> resolve)."""
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from .backends.base import Backend
from .browse import DatasetteMetadata
from .concepts import Resolver, ResolveStats, ResolveWatcher, Vocabulary
from .concepts.check import MappingCheck, VariantReport
from .config import ProfileSet, SourceConfig
from .discover import Discoverer, Registry
from .extract import Extractor, ExtractStats
from .extract.extractor import ExtractWatcher
from .guide import CatalogGuide
from .notes import IngestStats, NoteIngest
from .package import Packager, PackageResult
from .plugins import PluginRegistry
from .scan import Scanner, ScanStats
from .sidecars import SidecarReader
from .store import Catalog, RawHeaderStore


class LabCatalog:
    def __init__(self, db: str | Path, raw_db: str | Path | None = None,
                 profiles: ProfileSet | None = None, plugins: PluginRegistry | None = None,
                 vocabulary: Vocabulary | None = None):
        self.profiles = profiles if profiles is not None else ProfileSet()
        self.vocabulary = vocabulary if vocabulary is not None else Vocabulary.load()
        self.plugins = plugins if plugins is not None else PluginRegistry.default()
        self.catalog = Catalog(db)
        self._raw_path = raw_db
        self._raw: RawHeaderStore | None = None

    @property
    def raw(self) -> RawHeaderStore:
        """The raw-header DB, opened on first use (scan alone does not need it)."""
        if self._raw is None:
            if self._raw_path is None:
                raise ValueError("this step needs a raw-header DB (raw_db=...)")
            self._raw = RawHeaderStore(self._raw_path)
        return self._raw

    def backend(self, source: SourceConfig) -> Backend:
        return self.plugins.backend(source)

    def locator(self, sources: list[SourceConfig]):
        """content_id -> readable file over these sources (tried in this order)."""
        from .locate import ContentLocator
        db = self.catalog.db
        return ContentLocator(lambda sql, args: db.execute(sql, args).fetchall(),
                              [self.backend(s) for s in sources])

    # -- pipeline ---------------------------------------------------------------------------

    def scan(self, source: SourceConfig) -> ScanStats:
        return Scanner(self.catalog, self.profiles).scan(self.backend(source))

    def completeness(self, source: SourceConfig) -> list[str]:
        return self.catalog.completeness(source.id, self.profiles)

    def extract(self, source: SourceConfig, *, limit: int | None = None, force: bool = False,
                only_profiled: bool = False, hash: bool = False,
                watcher: ExtractWatcher | None = None) -> ExtractStats:
        """Headers and declared tables of every file, then the profile-declared sidecars of
        the source's profiled files (st.sidecars). hash: also read files with an annex key other
        than SHA256 in full, to learn their SHA256."""
        self._adopt()
        backend = self.backend(source)
        ex = Extractor(self.catalog, self.raw, self.plugins.readers, self.profiles)
        st = ex.run(backend, limit=limit, force=force, only_profiled=only_profiled,
                    hash=hash, watcher=watcher)
        self._adopt()
        st.sidecars = SidecarReader(self.catalog, self.raw, self.profiles,
                                    self.plugins).run(backend, force=force)
        return st

    def _adopt(self) -> None:
        """Bring the raw DB in step with IDs the catalog has replaced (after a hash)."""
        self.catalog.commit()
        self.raw.adopt(self.catalog)

    def discover(self, profile: str | None = None, source_id: str | None = None,
                 store: bool = True) -> dict[str, Registry]:
        """Registry per profile; stored in the catalog's attribute table unless store=False."""
        self._adopt()
        version = "+".join(r.version for r in self.plugins.readers)
        regs = Discoverer(self.catalog, self.raw, version, self.profiles).run(profile, source_id)
        if store:
            for reg in regs.values():
                self.catalog.store_registry(reg)
        return regs

    def resolve(self, profile: str | None = None, source_id: str | None = None,
                force: bool = False, watcher: ResolveWatcher | None = None) -> ResolveStats:
        """Fill concepts from raw headers, tables and path fields (profile `concepts:`)."""
        self._adopt()
        st = Resolver(self.catalog, self.raw, self.profiles, self.plugins,
                      self.vocabulary).run(profile, source_id, force, watcher)
        if self.catalog.db.execute("SELECT 1 FROM annotation LIMIT 1").fetchone():
            NoteIngest(self.catalog.db).mark_orphans()     # runs and files come and go
        CatalogGuide(self.catalog).write()
        self.catalog.commit()
        return st

    def ingest_notes(self, notes: Path | str) -> IngestStats:
        """Read the notes repository clone into the catalog (table annotation, replaced)."""
        st = NoteIngest(self.catalog.db).ingest(notes)
        CatalogGuide(self.catalog).write()
        self.catalog.commit()
        return st

    def check(self, profile: str | None = None) -> list[VariantReport]:
        """Measure each profile's concept mappings against the stored values (catalog DB only:
        reflects the last resolve)."""
        return MappingCheck(self.catalog, self.profiles, self.vocabulary).run(profile)

    def datasette_metadata(self, out: Path | str, db_name: str | None = None,
                           title: str = "labcatalog", float_digits: int = 6,
                           tiled_url: str | None = None,
                           data_urls: Mapping[str, str] | None = None) -> Path:
        """Write Datasette metadata (descriptions, units, facets, sort) for this catalog DB.
        db_name: the database name Datasette serves it under (default: the DB file's stem)."""
        if db_name is None:
            db_name = Path(self.catalog.path).stem
        CatalogGuide(self.catalog).write()
        self.catalog.commit()
        return DatasetteMetadata(self.catalog, self.profiles, float_digits, tiled_url,
                                 data_urls).write(out, db_name, title)

    def package(self, out_dir: Path | str, name: str | None = None, *, include_raw: bool = False,
                title: str = "labcatalog", float_digits: int = 6, archive: bool = False,
                force: bool = False, full: bool = False,
                tiled_url: str | None = None, presence: bool = True,
                data_urls: Mapping[str, str] | None = None) -> PackageResult:
        """Write a self-contained, read-only copy of this catalog to serve elsewhere (a
        Datasette configuration directory: `datasette DIR`). See package.py."""
        return Packager(self).write(out_dir, name, include_raw=include_raw, title=title,
                                    float_digits=float_digits, archive=archive, force=force,
                                    full=full, tiled_url=tiled_url, presence=presence,
                                    data_urls=data_urls)

    def write_discovery(self, reg: Registry, out_dir: Path | str) -> tuple[Path, Path]:
        """Write <profile>[.<variant>].registry.yml and .draft.yml; returns both paths."""
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        prof = self.profiles.get(reg.profile)
        reg_path, draft_path = out / f"{reg.file_stem}.registry.yml", out / f"{reg.file_stem}.draft.yml"
        reg_path.write_text(reg.to_yaml())
        concepts, vocab = None, self.vocabulary
        if prof is not None:
            by = (prof.get("variants") or {}).get("by")
            eff = prof.effective({by: reg.variant} if by and reg.variant else None)
            concepts = eff.get("concepts") or {}
            vocab = self.vocabulary.with_profile(prof.name, concepts)
        draft_path.write_text(reg.draft(prof.extends if prof else None, concepts, vocab).render())
        return reg_path, draft_path

    # -- lifecycle --------------------------------------------------------------------------

    def close(self) -> None:
        self.catalog.close()
        if self._raw is not None:
            self._raw.close()

    def __enter__(self) -> LabCatalog:
        return self

    def __exit__(self, *exc) -> None:
        self.catalog.commit()
        if self._raw is not None:
            self._raw.commit()
        self.close()
