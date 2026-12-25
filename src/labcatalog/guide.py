"""The catalog's own documentation, stored in the catalog DB (`catalog_guide`), so any client
sees it through plain SQL: Datasette pages, its JSON and SQL API, GraphQL, MCP tools, scripts.

One row per table and per column worth explaining: the overview (table_name = ''), core tables,
and every generated per-profile table with each of its columns (concept description, unit, and
for aggregates what _min / _max / _n mean). Rewritten by `resolve` and `labcatalog datasette`
from the same sources as the Datasette metadata (concept vocabulary, `generated_table`).
"""
from __future__ import annotations

import json

from .concepts.tables import table_name
from .store import Catalog, DbView

FIXED = {
    "content_id": ("File identity: sha256 of its bytes, or until they are read a provisional "
                   "annex:<BACKEND>-s<size>--<hex> from a git-annex checksum key (then replaced; "
                   "see content_alias)"),
    "variant": "Profile variant (the profile's `variants.by` value, e.g. the test type)",
    "rel_path": "A path of the file, relative to its repository / source root",
    "run_key": "Test run: the directory of the run (profile grouping)",
    "exposure_key": "Exposure within the run: the profile's grouping.exposure_key fields",
    "has_headers": ("1 if the file's headers were read; 0 if its content is not here (e.g. "
                    "annex content not fetched): only path and sidecar values are filled"),
    "content_present": ("1 if the file's content was readable at the last scan of the machine "
                        "that built the catalog (annex: fetched there); 0 if only listed (annex "
                        "content not fetched, `git annex get` it); empty if never scanned since"),
    "n_files": "Files in the group",
    "n_with_headers": "Files in the group whose headers were read (the others: path and "
                      "sidecar values only)",
    "n_present": "Files in the group whose content was readable at the last scan",
    "n_exposures": "Exposures in the run",
}

CORE_TABLES = {
    "catalog_guide": ("This table: what every table and column of the catalog means, with units. "
                      "Start with the row whose table_name is empty."),
    "file_path": ("One row per path in a source; content_id is NULL until hashed. profile = "
                  "the profile that matched, fields_json = values parsed from the path."),
    "file_content": "One row per distinct content (sha256).",
    "annotation": ("Notes people wrote about runs and files (informational: they change no "
                   "values). target_type run | file, target_key = run_key or content_id; "
                   "tags a JSON list; orphan 1 = no such run or file in this catalog. "
                   "Full-text search: annotation_fts."),
    "location": "Where each content is: one row per (content, source).",
    "superseded": "Content that used to be at a path and was replaced.",
    "content_alias": ("Provisional content IDs (annex:..., from git-annex checksum keys such as "
                      "MD5E) that were replaced by the sha256 content_id once the bytes were "
                      "read. Look a provisional ID up here to find the file now."),
    "attribute": ("Discovered attribute registry (proposals): per profile, HDU scope and "
                  "keyword, its type, unit guess, presence, cardinality, range and variation."),
    "concept": ("The concept vocabulary in use: name, type, unit, description, and whether it "
                "is qualified (one value per bias line, amplifier, ...)."),
    "concept_value": ("Known values of text concepts (image_type, light_source, ...) and what "
                      "they mean: from the vocabulary, or declared by a profile (origin). Other "
                      "values can occur; `labcatalog check` reports them."),
    "condition": ("Resolved concept values that can differ per file (long table): one row per "
                  "content, profile, concept, qualifier and HDU. Numbers in the concept's unit "
                  "(value_num), text and ISO datetimes in value_text. Run-level values are in "
                  "run_condition; condition_all has both, per file. The per-profile tables are "
                  "built from them."),
    "run_condition": ("Run-level concept values (run notes, run plans, values set by `overrides:` "
                      "alone), stored once per profile, run_key and variant instead of per file: "
                      "concepts whose mapping reads only run sidecars."),
    "condition_all": ("Every concept value per file, file-level (condition) and run-level "
                      "(run_condition) alike, in condition's columns (view)."),
    "resolution": ("What resolved each content under a profile: mapping hash, plugin versions, "
                   "grouping keys (rel_path, run_key, exposure_key)."),
    "sidecar_link": ("Profile-declared sidecars (run plans, logs) linked to their run or file; "
                     "parsed data is in the raw DB."),
    "run_sidecar": ("Parts of run sidecars a profile shows on run pages (browse.run_page): "
                    "value_json per profile, run_key, sidecar name and key path."),
    "run_override": ("Values a profile sets by hand for named runs (`overrides:`), because "
                     "the instrument did not record them or recorded them wrongly, with the "
                     "reason (why). These values replace the recorded ones in the profile's "
                     "tables; value_json null = cleared."),
    "file_concepts": "Core concepts per file, across profiles (view over condition_all).",
}
BOOKKEEPING = {
    "profile_concept": "Bookkeeping: the concepts each profile maps (columns of its tables).",
    "concept_qualifier": "Bookkeeping: qualifiers seen per profile and qualified concept.",
    "generated_table": ("The generated per-profile tables: name, profile, kind (files, "
                        "exposures, runs, pivot) and for a pivot the concept it spreads out."),
    "sqlite_stat1": "SQLite query-planner statistics.",
}

OVERVIEW = """\
Lab detector test data catalog. Start here.
Per profile (one instrument) there are tables <profile>__runs (one row per test run), \
<profile>__exposures (files of a run taken together, e.g. all CCDs of a focal plane) and \
<profile>__files (one row per file), plus <profile>__<concept> tables spreading a qualified \
concept (one value per bias line, amplifier, ...) into one column per qualifier. \
`SELECT * FROM generated_table` lists them.
Columns named after a concept hold its value in the concept's unit (`SELECT * FROM concept`: \
type, unit, description). In __runs and __exposures, numbers and times give <concept>_min and \
<concept>_max over the group; text gives <concept> (the value when every file of the group \
agrees, else NULL) and <concept>_n (number of distinct values).
Joins: __files.run_key = __runs.run_key; __files (run_key, exposure_key) = __exposures \
(run_key, exposure_key); <profile>__<concept>.content_id = __files.content_id.
The catalog is read-only metadata: file contents are not stored; rel_path locates a file in \
its source. Every column of every generated table is described in this table."""

TABLE_WHAT = {
    "files": "One row per {p} file, a column per concept the profile maps.",
    "exposures": "One row per {p} exposure: the files of a run that share the exposure key.",
    "runs": "One row per {p} test run (directory).",
}


class CatalogGuide:
    def __init__(self, catalog: Catalog | DbView):
        self.catalog, self.db = catalog, catalog.db

    def rows(self) -> list[tuple[str, str, str, str | None, str]]:
        """(table_name, column_name, kind, unit, description); column '' = the table itself."""
        concepts = {n: {"type": t, "unit": u, "description": d, "origin": o}
                    for n, t, u, d, o in self.db.execute(
                        "SELECT name, type, unit, description, origin FROM concept")}
        existing = {n for (n,) in self.db.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")}
        out: list[tuple[str, str, str, str | None, str]] = [("", "", "overview", None, OVERVIEW)]
        for name, desc in CORE_TABLES.items():
            if name in existing:
                out.append((name, "", "core", None, desc))
        for name, desc in BOOKKEEPING.items():
            if name in existing:
                out.append((name, "", "bookkeeping", None, desc))
        for name, p, kind, concept in self.db.execute(
                "SELECT name, profile, kind, concept FROM generated_table ORDER BY name"):
            if name in existing:
                out += self._generated(name, p, kind, concept, concepts)
        return out

    def write(self) -> int:
        rows = self.rows()
        self.db.execute("DELETE FROM catalog_guide")
        self.db.executemany("INSERT OR REPLACE INTO catalog_guide(table_name, column_name, kind, "
                            "unit, description) VALUES (?,?,?,?,?)", rows)
        return len(rows)

    # -- generated tables -------------------------------------------------------------------

    def _generated(self, name: str, p: str, kind: str, concept: str | None,
                   concepts: dict[str, dict]) -> list[tuple]:
        cols = [r[1] for r in self.db.execute(f"PRAGMA table_info({json.dumps(name)})")]
        files = table_name(p, "files")
        if kind == "pivot":
            c = concepts.get(concept or "", {})
            out = [(name, "", "pivot", c.get("unit"),
                    f"{concept} of each {p} file, one column per qualifier"
                    + (f": {c['description']}" if c.get("description") else "")
                    + f". content_id joins {files}.")]
            out.append((name, "content_id", "key", None,
                        FIXED["content_id"] + f" (row in {files})"))
            out += [(name, col, "value", c.get("unit"), f"{concept} for qualifier {col}")
                    for col in cols if col != "content_id"]
            return out
        agg = kind != "files"
        what = TABLE_WHAT[kind].format(p=p)
        if agg:
            what += (f" Per concept of {files}: <c>_min / <c>_max for numbers and times; <c> = "
                     "the value when the whole group agrees (else NULL) and <c>_n = its number "
                     "of distinct values, for text.")
        out = [(name, "", kind, None, what + " Values in the concept's unit.")]
        for col in cols:
            if col in FIXED:
                out.append((name, col, "key", None, FIXED[col]))
                continue
            base, how = col, ""
            if col not in concepts:
                for suffix in ("_min", "_max", "_n"):
                    if col.endswith(suffix) and col[:-len(suffix)] in concepts:
                        base, how = col[:-len(suffix)], suffix
                        break
            if base not in concepts:
                continue
            c = concepts[base]
            d = c["description"] or base
            if c["origin"] != "vocabulary":
                d += f" (defined by profile {c['origin']})"
            unit = c["unit"]
            if how == "_min":
                d = f"Smallest {base} in the group. {base}: {d}"
            elif how == "_max":
                d = f"Largest {base} in the group. {base}: {d}"
            elif how == "_n":
                d, unit = f"Number of distinct {base} values in the group", None
            elif agg:
                d = f"{base} when every file of the group agrees, else NULL. {base}: {d}"
            out.append((name, col, "value", unit, d))
        return out

