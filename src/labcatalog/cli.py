from __future__ import annotations

import argparse
from pathlib import Path

import yaml

from .profiles import load_profiles
from .scan import completeness, open_db, scan_source


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="labcatalog")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sc = sub.add_parser("scan", help="enumerate a source and bind files to profiles")
    sc.add_argument("--sources", required=True, type=Path)
    sc.add_argument("--profiles", required=True, type=Path)
    sc.add_argument("--db", required=True, type=Path)
    sc.add_argument("--source", help="only this source id")
    args = ap.parse_args(argv)

    cfg = yaml.safe_load(args.sources.read_text())
    profiles = load_profiles(args.profiles)
    db = open_db(args.db)
    for src in cfg["sources"]:
        if args.source and src["id"] != args.source:
            continue
        s = scan_source(src, profiles, db)
        print(f"[{src['id']}] files={s['files']} matched={s['matched']} "
              f"unmatched={s['unmatched']} pending_hash={s['pending_hash']}")
        for rel, names in s["overlaps"]:
            print(f"  OVERLAP {rel}: {names}")
        for line in completeness(db, src["id"]):
            print(f"  INCOMPLETE {line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
