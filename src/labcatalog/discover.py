"""Discovery: build the attribute registry for a profile from extracted raw headers, and a draft
profile for a human to review. Discovery proposes; nothing here is used until a person copies it
into a real profile.

Everything here is generic FITS / statistics. No instrument knowledge: keyword names are never
special-cased except for FITS-standard structural keywords.
"""
from __future__ import annotations

import json
import math
import posixpath
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timezone

import yaml

from .extract import EXTRACTOR

UNPROFILED = "_unprofiled"
MAX_DISTINCT = 10_000
MIN_ALIAS_FILES = 20  # below this, identical value vectors are often coincidence: annotate only  # stop tracking distinct values beyond this (reported as a lower bound)

_STRUCTURAL = re.compile(
    r"^(SIMPLE|BITPIX|NAXIS\d*|EXTEND|XTENSION|PCOUNT|GCOUNT|GROUPS|TFIELDS|THEAP|"
    r"T(TYPE|FORM|UNIT|NULL|SCAL|ZERO|DISP|DIM|BCOL)\d+|BSCALE|BZERO|BLANK|CHECKSUM|DATASUM|"
    r"EXTNAME|EXTVER|EXTLEVEL|END|"
    r"ZIMAGE|ZSIMPLE|ZEXTEND|ZTENSION|ZBITPIX|ZNAXIS\d*|ZTILE\d+|ZCMPTYPE|ZNAME\d+|ZVAL\d+|"
    r"ZMASKCMP|ZQUANTIZ|ZDITHER0|ZBLANK|ZBLOCKED|ZPCOUNT|ZGCOUNT|ZHECKSUM|ZDATASUM|ZSCALE|ZZERO)$"
)
_INT = re.compile(r"^[+-]?\d+$")
_FLOAT = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eEdD][+-]?\d+)?$")
_BOOLSTR = {"true": True, "false": False, "t": True, "f": False}
_DATETIME = re.compile(
    r"^\d{4}-\d{2}-\d{2}([T ]\d{2}:?\d{2}(:?\d{2}(\.\d+)?)?)?(Z|[+-]\d{2}:?\d{2})?$")
# Generic unit hints: a FITS-convention "[unit]" comment, or a unit token at the end of the name.
_COMMENT_UNIT = re.compile(r"^\s*\[([^\]]+)\]|\[([^\]]+)\]\s*$")
_NAME_UNITS = [(re.compile(p, re.I), u) for p, u in (
    (r"(_|(?<=[a-z]))msecs?$|_ms$", "ms"), (r"(_|(?<=[a-z]))secs?$|_s$", "s"),
    (r"_us$", "us"), (r"_ns$", "ns"), (r"(_|(?<=[a-z]))pct$|_percent$", "%"),
)]


def is_structural(kw: str) -> bool:
    return bool(_STRUCTURAL.match(kw))


def classify(vtype: str, value) -> str:
    if vtype != "str":
        return vtype
    v = value.strip()
    if v == "":
        return "str:empty"
    if _INT.match(v):
        return "str:int"
    if _FLOAT.match(v):
        return "str:float"
    if v.lower() in _BOOLSTR:
        return "str:bool"
    if _DATETIME.match(v):
        return "str:datetime"
    return "str"


def norm(value):
    """Normalise for comparisons across types: numbers (and numeric strings) -> float,
    booleans (and 'True'/'F' strings) -> 'True'/'False', everything else -> str."""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        v = value.strip()
        if _INT.match(v) or _FLOAT.match(v):
            return float(v.replace("d", "e").replace("D", "E"))
        if v.lower() in _BOOLSTR:
            return str(_BOOLSTR[v.lower()])
        return v
    return json.dumps(value)


def infer_type(classes: Counter) -> tuple[str, bool]:
    """(type, coerce): coerce=True when the value is stored as a string but is really typed."""
    c = set(classes) - {"str:empty", "undef"}
    if not c:
        return "empty", False
    if c <= {"int"}:
        return "int", False
    if c <= {"int", "float"}:
        return "float", False
    if c <= {"bool"}:
        return "bool", False
    if c <= {"str:int"}:
        return "int", True
    if c <= {"str:int", "str:float"}:
        return "float", True
    if c <= {"str:bool"}:
        return "bool", True
    # Same value stored natively in some files and as a string in others.
    if c <= {"int", "str:int"}:
        return "int", True
    if c <= {"int", "float", "str:int", "str:float"}:
        return "float", True
    if c <= {"bool", "str:bool"}:
        return "bool", True
    if c <= {"str:datetime"}:
        return "datetime", False
    if all(x.startswith("str") for x in c):
        return "str", False
    return "mixed", False


def guess_unit(keyword: str, comments: Counter) -> str | None:
    for comment, _ in comments.most_common(3):
        m = _COMMENT_UNIT.search(comment or "")
        if m:
            return (m[1] or m[2]).strip()
    for rx, unit in _NAME_UNITS:
        if rx.search(keyword):
            return unit
    return None


def field_name(keyword: str) -> str:
    return re.sub(r"[^0-9a-zA-Z]+", "_", keyword).strip("_").lower() or "kw"


# ---------------------------------------------------------------------------------------------
# loading

def load_files(db: sqlite3.Connection, raw: sqlite3.Connection, profile: str | None,
               source: str | None = None) -> list[dict]:
    """One record per distinct content: content_id, rel_path, run, fields, profile."""
    ok = {r[0] for r in raw.execute(
        "SELECT content_id FROM extraction WHERE error IS NULL")}
    q = "SELECT source_id, rel_path, content_id, profile, fields_json FROM file_path " \
        "WHERE content_id IS NOT NULL"
    args: list = []
    if profile == UNPROFILED:
        q += " AND profile IS NULL"
    elif profile:
        q += " AND profile=?"; args.append(profile)
    if source:
        q += " AND source_id=?"; args.append(source)
    seen, files = set(), []
    for sid, rel, cid, prof, fj in db.execute(q + " ORDER BY source_id, rel_path", args):
        if cid not in ok or (prof, cid) in seen:
            continue
        seen.add((prof, cid))
        fields = {k: v for k, v in json.loads(fj).items() if not k.startswith("_")} if fj else {}
        files.append({"content_id": cid, "rel_path": rel, "source_id": sid,
                      "run": f"{sid}:{posixpath.dirname(rel) or '.'}",
                      "profile": prof or UNPROFILED, "fields": fields})
    return files


def load_hdus(raw: sqlite3.Connection, content_ids: list[str]):
    for i in range(0, len(content_ids), 500):
        batch = content_ids[i:i + 500]
        q = ("SELECT content_id, hdu_index, kind, extname, cards_json FROM hdu WHERE content_id IN "
             f"({','.join('?' * len(batch))}) ORDER BY content_id, hdu_index")
        for cid, idx, kind, extname, cj in raw.execute(q, batch):
            yield cid, idx, kind, extname, json.loads(cj)


# ---------------------------------------------------------------------------------------------
# analysis

class _Kw:
    __slots__ = ("classes", "values", "comments", "present", "dup", "conflict", "conflict_ex",
                 "per_file", "per_run", "by_file", "nums", "dt", "overflow")

    def __init__(self):
        self.classes = Counter(); self.values = Counter(); self.comments = Counter()
        self.present = self.dup = self.conflict = 0
        self.conflict_ex = None
        self.per_file = defaultdict(set)   # content_id -> normalised values across HDUs
        self.per_run = defaultdict(set)
        self.by_file = {}                   # content_id -> first normalised value (first HDU)
        self.nums: list[float] = []
        self.dt: list[str] = []
        self.overflow = False


_FAMILY = {"compimage": "image"}  # same pixels whether or not tile-compressed


def _natural(name: str):
    """Sort key that puts #2 before #10 and Segment2 before Segment10."""
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", name)]


def _scope_of(idx: int, kind: str, extname: str | None) -> str:
    return "primary" if idx == 0 else f"{kind}:{extname or f'#{idx}'}"


def analyse(files: list[dict], hdus) -> dict:
    """Return the registry dict for one profile's files."""
    by_cid = {f["content_id"]: f for f in files}
    raw_scope_kws: dict[str, set] = defaultdict(set)
    stats: dict[str, dict[str, _Kw]] = defaultdict(lambda: defaultdict(_Kw))
    scope_meta: dict[str, dict] = defaultdict(lambda: {
        "kind": None, "members": Counter(), "hdus": 0, "files": set(), "shapes": Counter(),
        "columns": Counter(), "commentary": 0})

    for cid, idx, kind, extname, cards in hdus:
        f = by_cid.get(cid)
        if f is None:
            continue
        sc = _scope_of(idx, kind, extname)
        m = scope_meta[sc]
        m["kind"] = kind; m["members"][extname or f"#{idx}"] += 1; m["hdus"] += 1
        m["files"].add(cid)
        occ: dict[str, list] = defaultdict(list)
        hdr = {}
        for kw, vtype, value, comment in cards:
            if vtype == "commentary":
                m["commentary"] += 1
                continue
            hdr.setdefault(kw, value)
            if is_structural(kw):
                continue
            occ[kw].append((vtype, value, comment))
        if kind in ("image", "compimage") and "NAXIS1" in hdr:
            m["shapes"]["x".join(str(hdr.get(f"NAXIS{i}")) for i in (1, 2) if f"NAXIS{i}" in hdr)] += 1
        if kind in ("bintable", "table"):
            cols = tuple(hdr.get(f"TTYPE{i}") for i in range(1, int(hdr.get("TFIELDS", 0) or 0) + 1))
            m["columns"][cols] += 1
        raw_scope_kws[sc].update(occ)
        for kw, obs in occ.items():
            s = stats[sc][kw]
            vtype, value, comment = obs[0]
            s.present += 1
            s.classes[classify(vtype, value)] += 1
            s.comments[comment] += 1
            if len(obs) > 1:
                s.dup += 1
                distinct = {json.dumps(o[1]) for o in obs}
                if len(distinct) > 1:
                    s.conflict += 1
                    s.conflict_ex = s.conflict_ex or [o[1] for o in obs]
            n = norm(value)
            key = json.dumps(value)
            if key in s.values or len(s.values) < MAX_DISTINCT:
                s.values[key] += 1
            else:
                s.overflow = True
            s.per_file[cid].add(n)
            s.per_run[f["run"]].add(n)
            s.by_file.setdefault(cid, n)
            if isinstance(n, float) and not isinstance(value, bool) and math.isfinite(n):
                s.nums.append(n)
            if isinstance(value, str) and _DATETIME.match(value.strip()):
                s.dt.append(value.strip())

    # Merge extension scopes of the same family that carry exactly the same keyword set
    # (e.g. one image HDU per amplifier; tile-compressed and plain images of the same amplifier).
    # Merged scope name: member extnames joined by '|', qualified by kind only if names collide.
    groups: dict[tuple, list[str]] = defaultdict(list)
    for sc in scope_meta:
        if sc == "primary":
            groups[("primary",)].append(sc)
        else:
            m = scope_meta[sc]
            fam = _FAMILY.get(m["kind"], m["kind"])
            groups[(fam, frozenset(raw_scope_kws[sc]), frozenset(m["columns"]))].append(sc)
    merged: dict[str, list[str]] = {}
    for members in groups.values():
        if members == ["primary"]:
            merged["primary"] = members
            continue
        name = "|".join(sorted({sc.split(":", 1)[1] for sc in members}, key=_natural))
        if name in merged:
            kinds = "+".join(sorted({sc.split(":", 1)[0] for sc in members}))
            name = f"{name} [{kinds}]"
        while name in merged:
            name += "'"
        merged[name] = members

    n_files = len(files)
    runs = {f["run"] for f in files}
    field_names = sorted({k for f in files for k in f["fields"]})
    out_scopes = {}
    for name, members in sorted(merged.items(), key=lambda kv: (kv[0] != "primary", kv[0])):
        kws = _merge_kw_stats([stats[m] for m in members])
        meta = _merge_meta([scope_meta[m] for m in members])
        out_scopes[name] = _scope_report(meta, kws, files, field_names, n_files)
    return {"files": n_files, "runs": len(runs), "filename_fields": field_names,
            "scopes": out_scopes}


def _merge_kw_stats(dicts: list[dict[str, _Kw]]) -> dict[str, _Kw]:
    if len(dicts) == 1:
        return dicts[0]
    out: dict[str, _Kw] = {}
    for d in dicts:
        for kw, s in d.items():
            t = out.setdefault(kw, _Kw())
            t.classes += s.classes; t.values += s.values; t.comments += s.comments
            t.present += s.present; t.dup += s.dup; t.conflict += s.conflict
            t.conflict_ex = t.conflict_ex or s.conflict_ex
            for cid, v in s.per_file.items():
                t.per_file[cid] |= v
            for r, v in s.per_run.items():
                t.per_run[r] |= v
            for cid, v in s.by_file.items():
                t.by_file.setdefault(cid, v)
            t.nums += s.nums; t.dt += s.dt; t.overflow |= s.overflow
    return out


def _merge_meta(metas: list[dict]) -> dict:
    out = {"kind": "+".join(sorted({m["kind"] for m in metas})), "members": Counter(), "hdus": 0, "files": set(),
           "shapes": Counter(), "columns": Counter(), "commentary": 0}
    for m in metas:
        out["members"] += m["members"]; out["hdus"] += m["hdus"]; out["files"] |= m["files"]
        out["shapes"] += m["shapes"]; out["columns"] += m["columns"]
        out["commentary"] += m["commentary"]
    return out


def _relations(s: _Kw, files: list[dict], field_names: list[str], n_files: int) -> dict:
    """Functional dependencies between a file-level keyword and each filename field."""
    rel = {}
    for fn in field_names:
        pairs = [(norm(f["fields"][fn]), s.by_file[f["content_id"]]) for f in files
                 if fn in f["fields"] and f["content_id"] in s.by_file]
        if len(pairs) < 2:
            continue
        fvals = {p[0] for p in pairs}; avals = {p[1] for p in pairs}
        # A field that (nearly) identifies the file determines everything: uninformative.
        if len(fvals) < 2 or len(fvals) > 0.5 * len(pairs):
            continue
        if len(avals) == 1:  # keyword varies overall, but not while this field varies
            rel[fn] = "constant_across"
            continue
        f2a, a2f = defaultdict(set), defaultdict(set)
        for fv, av in pairs:
            f2a[fv].add(av); a2f[av].add(fv)
        fd = all(len(v) == 1 for v in f2a.values())
        rd = all(len(v) == 1 for v in a2f.values())
        if fd and all(fv == av for fv, av in pairs):
            rel[fn] = "equals"
        elif fd and rd:
            rel[fn] = "one_to_one"
        elif fd:
            rel[fn] = "determined_by"
        elif rd:
            rel[fn] = "determines"
    return rel


def _scope_report(meta: dict, kws: dict[str, _Kw], files: list[dict], field_names: list[str],
                  n_files: int) -> dict:
    n_hdus = meta["hdus"]
    in_scope = [f for f in files if f["content_id"] in meta["files"]]
    report = {
        "kind": meta["kind"],
        "members": dict(meta["members"]),
        "hdus": n_hdus,
        "files": len(meta["files"]),
        "presence": round(len(meta["files"]) / n_files, 4) if n_files else 0,
    }
    if meta["shapes"]:
        report["shapes"] = dict(meta["shapes"].most_common())
    if meta["columns"]:
        report["columns"] = [{"names": list(c), "hdus": n} for c, n in meta["columns"].most_common()]
    if meta["commentary"]:
        report["commentary_cards"] = meta["commentary"]

    entries: dict[str, dict] = {}
    fingerprints: dict[str, list[str]] = defaultdict(list)
    for kw in sorted(kws, key=str.lower):
        s = kws[kw]
        typ, coerce = infer_type(s.classes)
        card = len(s.values)
        if card == 1:
            varies = "constant"
        elif any(len(v) > 1 for v in s.per_file.values()):
            varies = "per_hdu"
        elif any(len(v) > 1 for v in s.per_run.values()):
            varies = "per_file"
        else:
            varies = "per_run"
        e: dict = {"type": typ}
        if coerce:
            e["stored_as"] = "str" if all(c.startswith("str") for c in s.classes) else "mixed"
        unit = guess_unit(kw, s.comments) if typ in ("int", "float") else None
        if unit:
            e["unit_guess"] = unit
        e["presence"] = round(s.present / n_hdus, 4) if n_hdus else 0
        e["cardinality"] = f">{MAX_DISTINCT}" if s.overflow else card
        e["varies"] = varies
        if typ in ("int", "float") and s.nums:
            e["min"], e["max"] = _num(min(s.nums)), _num(max(s.nums))
        elif typ == "datetime" and s.dt:
            e["min"], e["max"] = min(s.dt), max(s.dt)
        e["examples"] = [[json.loads(k), n] for k, n in s.values.most_common(5)]
        top_comment = next((c for c, _ in s.comments.most_common() if c), None)
        if top_comment:
            e["comment"] = top_comment
        if s.dup:
            d = {"hdus": s.dup, "conflicting": s.conflict}
            if s.conflict_ex:
                d["example"] = s.conflict_ex[:4]
            e["duplicates"] = d
        if varies in ("per_file", "per_run"):
            rel = _relations(s, in_scope, field_names, n_files)
            if rel:
                e["filename_relations"] = rel
        if varies != "constant":
            fp = json.dumps([sorted(map(str, s.per_file.get(f["content_id"], ())))
                             for f in in_scope])
            fingerprints[fp].append(kw)
        entries[kw] = e
    for group in fingerprints.values():
        if len(group) > 1:
            for kw in group:
                entries[kw]["same_values_as"] = [k for k in group if k != kw]
    report["keywords"] = entries
    return report


def _num(x: float):
    return int(x) if float(x).is_integer() and abs(x) < 2**53 else x


# ---------------------------------------------------------------------------------------------
# outputs

def discover(db: sqlite3.Connection, raw: sqlite3.Connection, profile: str | None = None,
             source: str | None = None) -> dict[str, dict]:
    """Registry per profile name. profile=None: every profile present (and _unprofiled)."""
    files = load_files(db, raw, profile, source)
    by_prof: dict[str, list[dict]] = defaultdict(list)
    for f in files:
        by_prof[f["profile"]].append(f)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    out = {}
    for prof, pf in sorted(by_prof.items()):
        reg = analyse(pf, load_hdus(raw, [f["content_id"] for f in pf]))
        out[prof] = {"profile": prof, "generated": now, "extractor": EXTRACTOR, **reg}
    return out


def store_registry(db: sqlite3.Connection, reg: dict) -> None:
    prof = reg["profile"]
    db.execute("DELETE FROM attribute WHERE profile=?", (prof,))
    for scope, sr in reg["scopes"].items():
        for kw, e in sr["keywords"].items():
            db.execute(
                "INSERT INTO attribute(profile, scope, keyword, type, unit_guess, presence, "
                "cardinality, vmin, vmax, varies, info_json, discovered_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (prof, scope, kw, e["type"], e.get("unit_guess"), e["presence"],
                 e["cardinality"] if isinstance(e["cardinality"], int) else None,
                 _s(e.get("min")), _s(e.get("max")), e["varies"],
                 json.dumps(e, default=str), reg["generated"]))
    db.commit()


def _s(v):
    return None if v is None else str(v)


def _flow(d) -> str:
    return yaml.safe_dump(d, default_flow_style=True, width=10_000, sort_keys=False).strip()


def draft_profile(reg: dict, extends: str | None = None) -> str:
    """A reviewable draft profile (YAML with comments). Proposals only."""
    prof = reg["profile"]
    lines = [
        f"# DRAFT generated by `labcatalog discover` at {reg['generated']}",
        f"# from {reg['files']} files in {reg['runs']} run(s). Discovery proposes; a human approves.",
        f"# Review, edit, and copy what you accept into profiles/{prof}.yml. Not loaded as a profile.",
        f"profile: {prof}",
    ]
    if extends:
        lines.append(f"extends: {extends}")

    every = [(sc, kw, e) for sc, sr in reg["scopes"].items() for kw, e in sr["keywords"].items()]
    varying = [(sc, kw, e) for sc, kw, e in every if e["varies"] != "constant"]

    def cands(pred, limit=6):
        c = [f"{kw}" + (f" ({sc})" if sc != "primary" else "") for sc, kw, e in every if pred(e)]
        return ", ".join(c[:limit]) + (" ..." if len(c) > limit else "") if c else "none found"

    def rel_any(e, kinds):
        return any(v in kinds for v in e.get("filename_relations", {}).values())

    lines += [
        "",
        "# Canonical core: pick one source per item (keyword or filename field). Candidates are",
        "# generic hints from types, units and filename relations; they are not decisions.",
        "canonical:",
        f"  device: null          # one_to_one with a filename field: "
        f"{cands(lambda e: e['type'] == 'str' and rel_any(e, {'one_to_one', 'equals'}))}",
        f"  image_type: null      # str/bool related to a filename field: "
        f"{cands(lambda e: e['type'] in ('str', 'bool') and rel_any(e, {'one_to_one', 'equals', 'determined_by'}))}",
        f"  exposure_time: null   # time unit: "
        f"{cands(lambda e: e.get('unit_guess') in ('s', 'ms', 'us', 'ns') and e['varies'] != 'constant')}",
        f"  timestamp: null       # datetime-typed: {cands(lambda e: e['type'] == 'datetime')}",
        f"  detector_temp: null   # continuous float telemetry: "
        f"{cands(lambda e: e['type'] == 'float' and e['varies'] in ('per_file', 'per_hdu') and isinstance(e['cardinality'], int) and e['cardinality'] > 0.2 * reg['files'])}",
        "  test_run: directory   # default grouping used by discovery",
        "",
        "# Varying keywords -> typed columns. level: run|file|hdu says where the value lives.",
        f"# Keywords identical to an earlier one are commented out (only with >= {MIN_ALIAS_FILES} files).",
        "fields:",
    ]
    taken: set[str] = set()
    names: dict[tuple, str] = {}
    for sc, kw, e in varying:
        n = field_name(kw)
        if n in taken:
            n = f"{field_name(sc)}_{n}"
        taken.add(n); names[(sc, kw)] = n
    emitted: set[tuple] = set()
    for sc, kw, e in varying:
        alias_of = next((a for a in e.get("same_values_as", []) if (sc, a) in emitted), None)
        entry = {"scope": sc, "keyword": kw, "type": e["type"]}
        if e.get("stored_as"):
            entry["coerce"] = True
        if e.get("unit_guess"):
            entry["unit"] = e["unit_guess"]
        entry["level"] = {"per_run": "run", "per_file": "file", "per_hdu": "hdu"}[e["varies"]]
        notes = [f"card={e['cardinality']}"]
        if "min" in e:
            notes.append(f"range {e['min']}..{e['max']}")
        if e.get("filename_relations"):
            notes.append(" ".join(f"{r} {f}" for f, r in e["filename_relations"].items()))
        if e.get("duplicates", {}).get("conflicting"):
            notes.append(f"CONFLICTING duplicates in {e['duplicates']['conflicting']} HDUs")
        if e["presence"] < 1:
            notes.append(f"presence {e['presence']}")
        prefix = "  "
        if alias_of and reg["files"] >= MIN_ALIAS_FILES:
            prefix = "  # "
            notes.insert(0, f"same values as {alias_of}")
        else:
            if alias_of:
                notes.insert(0, f"same values as {alias_of} in {reg['files']} files (weak)")
            emitted.add((sc, kw))
        lines.append(f"{prefix}{names[(sc, kw)]}: {_flow(entry)}  # {'; '.join(notes)}")
    if not varying:
        lines.append("  {}")

    lines += ["", "# Identical in every file seen. Run-level metadata, not columns (yet).",
              "constants:"]
    for sc, sr in reg["scopes"].items():
        consts = {kw: e["examples"][0][0] for kw, e in sr["keywords"].items()
                  if e["varies"] == "constant" and e["examples"]}
        if consts:
            lines.append(f"  {_flow([sc])[1:-1]}:")
            for kw, v in consts.items():
                lines.append(f"    {_flow({kw: v})[1:-1]}")
    return "\n".join(lines) + "\n"


def summary(reg: dict) -> list[str]:
    """Human-readable inventory for the terminal."""
    out = [f"== {reg['profile']}: {reg['files']} files, {reg['runs']} run(s); "
           f"filename fields: {', '.join(reg['filename_fields']) or '-'}"]
    for sc, sr in reg["scopes"].items():
        kws = sr["keywords"]
        by = Counter(e["varies"] for e in kws.values())
        out.append(f"-- scope {sc} [{sr['kind']}] hdus={sr['hdus']} files={sr['files']} "
                   f"presence={sr['presence']} keywords={len(kws)} "
                   + " ".join(f"{k}={by[k]}" for k in ("constant", "per_run", "per_file", "per_hdu")))
        if sr.get("shapes"):
            out.append(f"   shapes: {sr['shapes']}")
        for c in sr.get("columns", [])[:2]:
            out.append(f"   table columns ({c['hdus']} hdus): {', '.join(map(str, c['names']))}")
        for kw, e in kws.items():
            if e["varies"] == "constant":
                continue
            bits = [f"{e['type']}" + ("(str)" if e.get("stored_as") else ""),
                    e["varies"], f"card={e['cardinality']}"]
            if e.get("unit_guess"):
                bits.append(f"[{e['unit_guess']}]")
            if "min" in e:
                bits.append(f"{e['min']}..{e['max']}")
            if e.get("filename_relations"):
                bits.append(",".join(f"{r}:{f}" for f, r in e["filename_relations"].items()))
            if e.get("same_values_as"):
                bits.append("=" + ",".join(e["same_values_as"]))
            if e.get("duplicates", {}).get("conflicting"):
                bits.append(f"CONFLICT x{e['duplicates']['conflicting']}")
            out.append(f"   {kw:<28} " + "  ".join(bits))
        dups = [kw for kw, e in kws.items() if e.get("duplicates")]
        if dups:
            out.append(f"   duplicated keywords: {len(dups)} "
                       f"({sum(1 for k in dups if kws[k]['duplicates']['conflicting'])} conflicting)")
    return out
