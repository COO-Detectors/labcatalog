from __future__ import annotations

import argparse
import sys
from pathlib import Path

import yaml

from .profiles import load_profiles
from .scan import completeness, open_db, scan_source


def _sources(args) -> list[dict]:
    """Sources from --sources, or one ad-hoc source from --root (zero-config)."""
    if args.root:
        root = Path(args.root).resolve()
        in_annex = any((p / ".git" / "annex").is_dir() for p in (root, *root.parents))
        src = {"id": args.source or root.name, "type": "annex" if in_annex else "posix",
               "root": str(root),
               "identity": {"pending_ok": True, "on_other_backend": "compute"}}
        return [src]
    if not args.sources:
        sys.exit("labcatalog: give --sources FILE or --root DIR")
    cfg = yaml.safe_load(args.sources.read_text())
    return [s for s in cfg["sources"] if not args.source or s["id"] == args.source]


def _add_common(p, profiles=True):
    g = p.add_argument_group("sources")
    g.add_argument("--sources", type=Path, help="sources.yml")
    g.add_argument("--root", type=Path, help="zero-config: scan this directory as one source")
    g.add_argument("--source", help="only this source id (with --root: the id to use)")
    if profiles:
        p.add_argument("--profiles", type=Path, help="profiles directory (optional)")
    p.add_argument("--db", required=True, type=Path, help="catalog DB")


def cmd_scan(args) -> int:
    profiles = load_profiles(args.profiles) if args.profiles else {}
    db = open_db(args.db)
    for src in _sources(args):
        s = scan_source(src, profiles, db)
        print(f"[{src['id']}] files={s['files']} matched={s['matched']} "
              f"unmatched={s['unmatched']} pending_hash={s['pending_hash']}")
        for rel, names in s["overlaps"]:
            print(f"  OVERLAP {rel}: {names}")
        for line in completeness(db, src["id"], profiles):
            print(f"  INCOMPLETE {line}")
    return 0


def cmd_extract(args) -> int:
    from .extract import extract_source, open_raw_db

    db, raw = open_db(args.db), open_raw_db(args.raw_db)
    for src in _sources(args):
        if args.scan:
            profiles = load_profiles(args.profiles) if args.profiles else {}
            scan_source(src, profiles, db)

        def progress(n, total):
            if n % 100 == 0 or n == total:
                print(f"\r[{src['id']}] {n}/{total}", end="", file=sys.stderr, flush=True)

        s = extract_source(src, db, raw, limit=args.limit, force=args.force,
                           only_profiled=args.only_profiled, progress=progress)
        print(file=sys.stderr)
        print(f"[{src['id']}] " + " ".join(f"{k}={v}" for k, v in s.items()))
        if s["absent"]:
            print(f"  {s['absent']} files have no local content (annex: `git annex get` them)")
        if s["errors"]:
            for cid, err in raw.execute(
                    "SELECT content_id, error FROM extraction WHERE error IS NOT NULL LIMIT 5"):
                print(f"  ERROR {cid}: {err}")
    return 0


def cmd_discover(args) -> int:
    from .discover import discover, draft_profile, store_registry, summary
    from .extract import open_raw_db

    db, raw = open_db(args.db), open_raw_db(args.raw_db)
    regs = discover(db, raw, profile=args.profile, source=args.source)
    if not regs:
        print("nothing to discover: run `labcatalog extract` first")
        return 1
    profiles = load_profiles(args.profiles) if args.profiles else {}
    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
    for name, reg in regs.items():
        store_registry(db, reg)
        print("\n".join(summary(reg)))
        if args.out:
            (args.out / f"{name}.registry.yml").write_text(
                yaml.safe_dump(reg, sort_keys=False, allow_unicode=True, width=120))
            extends = profiles.get(name, {}).get("extends")
            (args.out / f"{name}.draft.yml").write_text(draft_profile(reg, extends))
            print(f"wrote {args.out / (name + '.registry.yml')} and {name}.draft.yml")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="labcatalog")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sc = sub.add_parser("scan", help="enumerate a source and bind files to profiles")
    _add_common(sc)
    sc.set_defaults(func=cmd_scan)

    ex = sub.add_parser("extract", help="read every FITS header (headers only) into the raw DB")
    _add_common(ex)
    ex.add_argument("--raw-db", required=True, type=Path, help="raw header DB")
    ex.add_argument("--scan", action="store_true", help="scan the source first")
    ex.add_argument("--limit", type=int, help="stop after N files extracted")
    ex.add_argument("--force", action="store_true", help="re-extract already extracted content")
    ex.add_argument("--only-profiled", action="store_true", help="skip files no profile matched")
    ex.set_defaults(func=cmd_extract)

    di = sub.add_parser("discover", help="keyword inventory, type inference, draft profile")
    _add_common(di)
    di.add_argument("--raw-db", required=True, type=Path, help="raw header DB")
    di.add_argument("--profile", help="only this profile (_unprofiled for unmatched files)")
    di.add_argument("--out", type=Path, help="write <profile>.registry.yml and .draft.yml here")
    di.set_defaults(func=cmd_discover)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
