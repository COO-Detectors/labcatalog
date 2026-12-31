"""Command line: argument parsing and printing only. The work is done by LabCatalog."""
from __future__ import annotations

import argparse
import os
import re
import sys
import time
from pathlib import Path

from .app import LabCatalog
from .concepts import MappingError, ResolveWatcher, Vocabulary
from .config import ProfileSet, SourceConfig
from .extract import ExtractWatcher


def _sources(args) -> list[SourceConfig]:
    """Sources from --sources, or one ad-hoc source from --root (zero-config)."""
    if args.root:
        return [SourceConfig.zero_config(args.root, args.source)]
    if not args.sources:
        sys.exit("labcatalog: give --sources FILE or --root DIR")
    return SourceConfig.load_file(args.sources, only=args.source)


def _open(args) -> LabCatalog:
    concepts = getattr(args, "concepts", None)
    return LabCatalog(args.db, getattr(args, "raw_db", None), ProfileSet.load(args.profiles),
                      vocabulary=Vocabulary.load(concepts) if concepts else None)


def _add_common(p):
    g = p.add_argument_group("sources")
    g.add_argument("--sources", type=Path, help="sources.yml")
    g.add_argument("--root", type=Path, help="zero-config: scan this directory as one source")
    g.add_argument("--source", help="only this source id (with --root: the id to use)")
    p.add_argument("--profiles", type=Path, help="profiles directory (optional)")
    p.add_argument("--db", required=True, type=Path, help="catalog DB")


def cmd_scan(args) -> int:
    with _open(args) as lc:
        for src in _sources(args):
            s = lc.scan(src)
            print(f"[{src.id}] files={s.files} matched={s.matched} "
                  f"unmatched={s.unmatched} pending_hash={s.pending_hash} provisional={s.provisional} "
                  f"no_content={s.no_content} removed={s.removed}")
            for rel, names in s.overlaps:
                print(f"  OVERLAP {rel}: {names}")
            for rel, prof in s.unparsed[:20]:
                print(f"  UNPARSED {rel}: matches {prof} but none of its path/filename patterns")
            if len(s.unparsed) > 20:
                print(f"  ... {len(s.unparsed) - 20} more unparsed")
            for line in lc.completeness(src):
                print(f"  INCOMPLETE {line}")
    return 0


class _Counter(ExtractWatcher):
    """A counter on one line, updated every 100 files."""

    def __init__(self, source_id: str):
        self.id = source_id

    def step(self, n, total):
        if n % 100 == 0 or n == total:
            print(f"\r[{self.id}] {n}/{total}", end="", file=sys.stderr, flush=True)


class _Verbose(ExtractWatcher):
    """One line per file read: written when the reading starts, completed when it ends."""

    def __init__(self, source_id: str, limited: bool):
        self.id, self.limited = source_id, limited      # --limit: no time left to tell
        self.files = self.bytes = self.size = 0
        self.began = self.busy = self.busy_hashing = 0.0

    def start(self, n, total, row, hashing):
        self.size = (row.size or 0) if hashing else 0
        self.began = time.monotonic()
        size = f" ({_size(row.size)})" if row.size else ""
        print(f"[{self.id}] {n}/{total} {row.rel_path}{size}", end="", file=sys.stderr, flush=True)

    def finish(self, outcome, left_files, left_bytes):
        dt = time.monotonic() - self.began
        self.files, self.busy = self.files + 1, self.busy + dt
        text = f"  {dt:.1f} s"
        if self.size:
            self.bytes, self.busy_hashing = self.bytes + self.size, self.busy_hashing + dt
            text += f", {self.size / 1e6 / max(dt, 1e-3):.0f} MB/s"
        if outcome != "ok":
            text += f", {outcome}"
        if left_files and not self.limited:
            seconds = (left_bytes / self.bytes * self.busy_hashing if left_bytes and self.bytes
                       else left_files * self.busy / self.files)
            text += f"; {left_files} file{'s' * (left_files > 1)} left, {_duration(seconds)}"
        print(text, file=sys.stderr, flush=True)


class _VerboseResolve(ResolveWatcher):
    """A line per part of the work with the time it took, and a running count of the files."""

    def __init__(self):
        self.began = None

    def step(self, what):
        self.close()
        self.began = time.monotonic()
        print(what, end="", file=sys.stderr, flush=True)

    def files(self, n, total):
        if n == 0:
            self.step(f"resolving {total} files")
        elif self.began is not None:
            left = (time.monotonic() - self.began) / n * (total - n)
            text = f"resolving files: {n}/{total}" + (f", {_duration(left)} left" if n < total else "")
            print(f"\r{text:<60}", end="", file=sys.stderr, flush=True)

    def close(self):
        if self.began is not None:
            print(f"  {time.monotonic() - self.began:.1f} s", file=sys.stderr, flush=True)
            self.began = None


def _size(n: int) -> str:
    return f"{n / 1e9:.2f} GB" if n >= 1e9 else f"{n / 1e6:.1f} MB"


def _duration(seconds: float) -> str:
    m = round(seconds / 60)
    if not m:
        return "under 1 min"
    return f"about {m // 60} h {m % 60:02d} min" if m >= 60 else f"about {m} min"


def cmd_extract(args) -> int:
    try:
        return _extract(args)
    except KeyboardInterrupt:
        print("\nlabcatalog: stopped. The files read so far are saved; run the same command again "
              "to go on", file=sys.stderr)
        return 130


def _extract(args) -> int:
    with _open(args) as lc:
        for src in _sources(args):
            if args.scan:
                if args.verbose:
                    print(f"[{src.id}] scanning {src.root}", file=sys.stderr, flush=True)
                lc.scan(src)
            watcher = _Verbose(src.id, args.limit is not None) if args.verbose else _Counter(src.id)
            s = lc.extract(src, limit=args.limit, force=args.force,
                           only_profiled=args.only_profiled, hash=args.hash, watcher=watcher)
            if not args.verbose:
                print(file=sys.stderr)
            print(f"[{src.id}] " + " ".join(f"{k}={v}" for k, v in s.as_dict().items()))
            if s.absent:
                print(f"  {s.absent} files have no local content (annex: `git annex get` them)")
            if s.errors:
                for cid, err in lc.raw.errors():
                    print(f"  ERROR {cid}: {err}")
            if s.table_errors:
                for cid, err in lc.raw.table_errors():
                    print(f"  TABLE ERROR {cid}: {err}")
            sc = s.sidecars
            if sc is not None and sc.declared:
                print("  sidecars: " + " ".join(f"{k}={v}" for k, v in sc.as_dict().items()))
                if sc.errors:
                    for cid, err in lc.raw.sidecar_errors():
                        print(f"  SIDECAR ERROR {cid}: {err}")
    return 0


def cmd_discover(args) -> int:
    with _open(args) as lc:
        regs = lc.discover(profile=args.profile, source_id=args.source)
        if not regs:
            print("nothing to discover: run `labcatalog extract` first")
            return 1
        for reg in regs.values():
            print("\n".join(reg.summary()))
            if args.out:
                reg_path, draft_path = lc.write_discovery(reg, args.out)
                print(f"wrote {reg_path} and {draft_path.name}")
    return 0


def cmd_check(args) -> int:
    from .concepts.check import check_report
    with _open(args) as lc:
        try:
            reports = lc.check(profile=args.profile)
        except ValueError as e:
            print(f"labcatalog: {e}", file=sys.stderr)
            return 2
        if not reports:
            print("nothing to check: run `labcatalog resolve` first")
            return 0
        print("\n".join(check_report(reports)))
        if args.out:
            import yaml
            args.out.write_text(yaml.safe_dump([r.to_dict() for r in reports], sort_keys=False,
                                               allow_unicode=True, width=120))
            print(f"wrote {args.out}")
    return 0


def cmd_resolve(args) -> int:
    try:
        return _resolve(args)
    except KeyboardInterrupt:
        print("\nlabcatalog: stopped. The catalog is not complete until resolve has finished: run "
              "the same command again, it goes on with the files that are left", file=sys.stderr)
        return 130


def _resolve(args) -> int:
    watcher = _VerboseResolve() if args.verbose else None
    with _open(args) as lc:
        try:
            st = lc.resolve(profile=args.profile, source_id=args.source, force=args.force,
                            watcher=watcher)
        except MappingError as e:
            print(f"labcatalog: {e}", file=sys.stderr)
            return 2
        if watcher:
            watcher.close()
        print(" ".join(f"{k}={v}" for k, v in st.as_dict().items()))
        if not st.files:
            print("nothing to resolve: no extracted file has a profile with `concepts:`")
        for c, n in sorted(st.missing.items()):
            print(f"  {c}: no value in {n} files")
        for c, n in sorted(st.bad.items()):
            print(f"  {c}: unusable value in {n} files, e.g. {st.bad_examples[c]}")
        for label, names in (("tables rebuilt", st.tables.rebuilt),
                             ("tables updated", st.tables.updated),
                             ("tables dropped", st.tables.dropped),
                             ("indexes created", st.tables.indexed),
                             ("indexes dropped", st.tables.unindexed)):
            if names:
                print(f"  {label}: {', '.join(names)}")
        for w in st.warnings:
            print(f"  WARNING {w}")
    return 0


def _data_urls(values: list[str]) -> dict[str, str]:
    """--data-url URL (every profile) or PROFILE=URL, repeatable."""
    out = {}
    for v in values or []:
        m = re.match(r"^([\w.-]+)=(.+)$", v)
        prof, url = (m.group(1), m.group(2)) if m else ("*", v)
        if not re.match(r"^[a-z][a-z0-9+.-]*://", url, re.I):
            sys.exit(f"labcatalog: --data-url {v!r}: give a URL (https://...), optionally "
                     "as PROFILE=URL")
        out[prof] = url
    return out


def cmd_datasette(args) -> int:
    with _open(args) as lc:
        out = lc.datasette_metadata(args.out, args.name, args.title, args.digits,
                                    args.tiled_url, _data_urls(args.data_url))
    name = args.name or args.db.stem
    print(f"wrote {out}; serve with: datasette {args.db} -m {out}"
          + (f"  (database name {name})" if args.name else ""))
    return 0


def cmd_package(args) -> int:
    with _open(args) as lc:
        try:
            res = lc.package(args.out, args.name, include_raw=args.raw_db is not None,
                             title=args.title, float_digits=args.digits, archive=args.archive,
                             force=args.force, full=args.full, tiled_url=args.tiled_url,
                             data_urls=_data_urls(args.data_url),
                             presence=not args.no_presence)
        except ValueError as e:
            print(f"labcatalog: {e}", file=sys.stderr)
            return 2
    for f, size in res.files.items():
        print(f"  {f}  {size / 1e6:.1f} MB")
    for prof, p in res.manifest["profiles"].items():
        rows = {t["kind"]: t["rows"] for t in p["tables"].values()}
        print(f"  {prof}: {rows.get('runs')} runs, {rows.get('exposures')} exposures, "
              f"{rows.get('files')} files")
    if res.manifest.get("slim"):
        print(f"  slim: left out {', '.join(res.manifest['slim']['left_out'])} (--full keeps them)")
    if not res.manifest.get("presence", True):
        print("  presence columns left out (--no-presence)")
    print(f"wrote {res.out_dir}; serve with: datasette {res.out_dir}")
    if res.archive:
        print(f"wrote {res.archive} ({res.archive.stat().st_size / 1e6:.1f} MB)")
    return 0


def cmd_site(args) -> int:
    from .site import SiteBuilder, SiteConfig, SiteError
    try:
        res = SiteBuilder(SiteConfig.load(args.config)).write(args.out)
    except SiteError as e:
        print(f"labcatalog: {e}", file=sys.stderr)
        return 2
    for name, c in res.manifest["catalogs"].items():
        counts = "; ".join(f"{p}: {k.get('runs')} runs, {k.get('files')} files"
                           for p, k in c["profiles"].items())
        links = [w for w, on in (("Tiled", c["tiled_url"]), ("downloads", c["data_urls"])) if on]
        print(f"  {name}  {counts}; links: {', '.join(links) or 'none'}"
              + (f"; {c['notes']} notes" if "notes" in c else ""))
    for w in res.warnings:
        print(f"  WARNING {w}")
    print(f"wrote {res.out_dir}; serve with: datasette {res.out_dir} (restart it if it is running)")
    return 0


def cmd_tiled(args) -> int:
    try:
        from .tiled_tree import serve
    except ImportError as e:
        sys.exit(f"labcatalog: the tiled command needs the `tiled` extra ({e})")
    srcs = _sources(args) if (args.sources or args.root) else []
    with _open(args) as lc:
        backends = [lc.backend(s) for s in srcs]
    if args.present_only and not srcs:
        sys.exit("labcatalog: --present-only needs --sources or --root")
    if not srcs:
        print("no --sources/--root: serving metadata and array structure only (no pixels)")
    try:
        serve(args.db, args.raw_db, backends, host=args.host, port=args.port,
              public=args.public, api_key=args.api_key, present_only=args.present_only)
    except ValueError as e:
        sys.exit(f"labcatalog: {e}")
    return 0


def cmd_note(args) -> int:
    from .notes import CatalogChecker, DatasetteChecker, KeyChecker, NoteError, write_note
    text = sys.stdin.read() if args.text == "-" else args.text
    notes = args.notes or os.environ.get("LABCATALOG_NOTES")
    if not notes:
        sys.exit("labcatalog: give --notes DIR (a clone of the notes repository) or set "
                 "LABCATALOG_NOTES")
    checker: KeyChecker | None
    try:
        if args.catalog_url:
            checker = DatasetteChecker(args.catalog_url, os.environ.get("LABCATALOG_TOKEN"))
        elif args.db:
            checker = CatalogChecker.open(args.db)
        else:
            checker = None
        path = write_note(notes, args.key, text, tags=args.tag, kind=args.kind,
                          profile=args.profile, author=args.author, checker=checker,
                          push=args.push)
    except NoteError as e:
        print(f"labcatalog: {e}", file=sys.stderr)
        return 2
    print(f"wrote {path}" + ("; committed and pushed" if args.push else
                             "; commit and push it (or use --push) to submit it"))
    return 0


def cmd_notes(args) -> int:
    from .notes import NoteError
    with _open(args) as lc:
        try:
            st = lc.ingest_notes(args.notes)
        except NoteError as e:
            print(f"labcatalog: {e}", file=sys.stderr)
            return 2
    if st.kept:
        print(f"no notes found in {args.notes}: kept the catalog's notes as they were")
        return 1
    print(f"notes={st.notes} orphans={len(st.orphans)} invalid={len(st.invalid)}")
    for nid, ttype, key in st.orphans:
        print(f"  ORPHAN {nid}: no {ttype} {key} in this catalog")
    for _path, err in st.invalid:
        print(f"  INVALID {err}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="labcatalog")
    from . import __version__
    ap.add_argument("--version", action="version", version=f"labcatalog {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sc = sub.add_parser("scan", help="enumerate a source and bind files to profiles")
    _add_common(sc)
    sc.set_defaults(func=cmd_scan)

    ex = sub.add_parser("extract", help="read every header (headers only) into the raw DB")
    _add_common(ex)
    ex.add_argument("--raw-db", required=True, type=Path, help="raw header DB")
    ex.add_argument("--scan", action="store_true", help="scan the source first")
    ex.add_argument("--limit", type=int, help="stop after N files extracted")
    ex.add_argument("--force", action="store_true", help="re-extract already extracted content")
    ex.add_argument("--only-profiled", action="store_true", help="skip files no profile matched")
    ex.add_argument("--hash", action="store_true",
                    help="also read annex files with MD5, SHA1, ... keys in full, to learn their "
                         "SHA256 (default: headers only)")
    ex.add_argument("-v", "--verbose", action="store_true",
                    help="a line per file read: size, time, speed and about how long is left")
    ex.set_defaults(func=cmd_extract)

    di = sub.add_parser("discover", help="keyword inventory, type inference, draft profile")
    _add_common(di)
    di.add_argument("--raw-db", required=True, type=Path, help="raw header DB")
    di.add_argument("--profile", help="only this profile (_unprofiled for unmatched files)")
    di.add_argument("--out", type=Path, help="write <profile>.registry.yml and .draft.yml here")
    di.set_defaults(func=cmd_discover)

    rs = sub.add_parser("resolve", help="fill concepts (profile `concepts:`) into the catalog")
    _add_common(rs)
    rs.add_argument("--raw-db", required=True, type=Path, help="raw header DB")
    rs.add_argument("--profile", help="only this profile")
    rs.add_argument("--concepts", type=Path, help="extra vocabulary file (adds concepts)")
    rs.add_argument("--force", action="store_true", help="re-resolve already resolved files")
    rs.add_argument("-v", "--verbose", action="store_true",
                    help="show each part of the work, the files done and about how long is left")
    rs.set_defaults(func=cmd_resolve)

    ck = sub.add_parser("check", help="measure concept mappings against the resolved values")
    ck.add_argument("--db", required=True, type=Path, help="catalog DB")
    ck.add_argument("--profiles", type=Path, help="profiles directory")
    ck.add_argument("--profile", help="only this profile")
    ck.add_argument("--concepts", type=Path, help="extra vocabulary file (as for resolve)")
    ck.add_argument("--out", type=Path, help="also write the report as YAML")
    ck.set_defaults(func=cmd_check)

    ds = sub.add_parser("datasette", help="write Datasette metadata (descriptions, units, facets)")
    ds.add_argument("--db", required=True, type=Path, help="catalog DB")
    ds.add_argument("--profiles", type=Path, help="profiles directory (browse: overrides)")
    ds.add_argument("--out", type=Path, default=Path("metadata.yml"), help="output file")
    ds.add_argument("--name", help="database name in Datasette (default: the DB file's stem)")
    ds.add_argument("--title", default="labcatalog", help="site title")
    ds.add_argument("--tiled-url", help="base URL of a `labcatalog tiled` server (with several "
                    "catalogs: URL/api/v1/metadata/CATALOG): file and run pages link to it (no links "
                    "without this)")
    ds.add_argument("--data-url", action="append", default=[], metavar="[PROFILE=]URL",
                    help="base URL serving the files at their repository-relative paths: file "
                    "paths become download links (repeatable; PROFILE=URL for one profile)")
    ds.add_argument("--digits", type=int, default=6,
                    help="significant digits shown for numbers (stored values are exact)")
    ds.set_defaults(func=cmd_datasette)

    pk = sub.add_parser("package", help="write a self-contained, read-only copy to serve elsewhere")
    pk.add_argument("--db", required=True, type=Path, help="catalog DB")
    pk.add_argument("--raw-db", type=Path, help="also include this raw header DB")
    pk.add_argument("--profiles", type=Path, help="profiles directory (browse: overrides)")
    pk.add_argument("--out", required=True, type=Path, help="output directory")
    pk.add_argument("--name", help="database name (default: the DB file's stem)")
    pk.add_argument("--title", default="labcatalog", help="site title")
    pk.add_argument("--digits", type=int, default=6,
                    help="significant digits shown for numbers (stored values are exact)")
    pk.add_argument("--archive", action="store_true", help="also write <out>.tar.gz")
    pk.add_argument("--tiled-url", help="base URL of a `labcatalog tiled` server (with several "
                    "catalogs: URL/api/v1/metadata/CATALOG): file and run pages link to it (no links "
                    "without this)")
    pk.add_argument("--data-url", action="append", default=[], metavar="[PROFILE=]URL",
                    help="base URL serving the files at their repository-relative paths: file "
                    "paths become download links (repeatable; PROFILE=URL for one profile)")
    pk.add_argument("--force", action="store_true", help="write into a non-empty directory")
    pk.add_argument("--full", action="store_true",
                    help="keep the long condition table and file_concepts view (default: left out)")
    pk.add_argument("--no-presence", action="store_true",
                    help="leave out which files had their content here (content_present, "
                    "n_present): for a package served on its own, with no file content")
    pk.set_defaults(func=cmd_package)

    st = sub.add_parser("site", help="merge packages into one Datasette site, one database each")
    st.add_argument("--config", required=True, type=Path, help="site config (YAML): the packages, "
                    "their links, data notes and notes directories")
    st.add_argument("--out", required=True, type=Path,
                    help="output directory (an earlier site there is replaced)")
    st.set_defaults(func=cmd_site)

    tl = sub.add_parser("tiled", help="serve the catalog and file pixels with Tiled (spike)")
    tl.add_argument("--db", required=True, type=Path, help="catalog DB")
    tl.add_argument("--raw-db", type=Path, help="raw header DB (HDU names, headers, shapes)")
    g = tl.add_argument_group("sources whose content can be read here, tried in order")
    g.add_argument("--sources", type=Path, help="sources.yml")
    g.add_argument("--root", type=Path, help="one directory as a zero-config source")
    g.add_argument("--source", help="only this source id (with --root: the id to use)")
    tl.add_argument("--present-only", action="store_true",
                    help="list only files these sources had at their last scan")
    tl.add_argument("--profiles", type=Path, help=argparse.SUPPRESS)
    tl.add_argument("--host", default="127.0.0.1")
    tl.add_argument("--port", type=int, default=8000)
    tl.add_argument("--public", action="store_true", help="allow anonymous read access")
    tl.add_argument("--api-key", help="API key clients must send (default: generated)")
    tl.set_defaults(func=cmd_tiled)

    nt = sub.add_parser("note", help="write a note about a run or file into the notes repository")
    nt.add_argument("key", help="run key (as in the runs table, whole) or a file's content_id")
    nt.add_argument("text", help="the note (markdown); '-' reads it from stdin")
    nt.add_argument("--notes", type=Path,
                    help="clone of the notes repository (default: $LABCATALOG_NOTES)")
    chk = nt.add_mutually_exclusive_group(required=True)
    chk.add_argument("--catalog-url", help="check the key on this served catalog (Datasette "
                     "URL; if it needs a login: ~/.netrc, or a token in $LABCATALOG_TOKEN)")
    chk.add_argument("--db", type=Path, help="check the key in this catalog or package file")
    chk.add_argument("--no-check", action="store_true", help="write without checking the key")
    nt.add_argument("--tag", action="append", default=[], help="a tag (repeatable)")
    nt.add_argument("--kind", choices=("note", "tag"), default="note",
                    help="tag: tags only, the text may be empty")
    nt.add_argument("--profile", help="the profile the key belongs to (default: found by the check)")
    nt.add_argument("--author", help="default: git config user.name of the notes repository")
    nt.add_argument("--push", action="store_true", help="git commit and push the note")
    nt.set_defaults(func=cmd_note)

    ns = sub.add_parser("notes", help="ingest the notes repository into the catalog")
    ns.add_argument("--db", required=True, type=Path, help="catalog DB")
    ns.add_argument("--notes", required=True, type=Path, help="clone of the notes repository")
    ns.add_argument("--profiles", type=Path, help=argparse.SUPPRESS)
    ns.set_defaults(func=cmd_notes)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
