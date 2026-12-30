# Plan: alternate content IDs, and headers without a full read

Status (2026-12-30): **steps 1 and 2 are built**, 3 and 4 are not. "Today" below describes the code
before step 1. Asked for by the user after the MAGIS extract at Oxford,
which must read 4.25 TB (~12 h) only to get SHA256 IDs. Delete this file when it is built and
documented.

## Goal

- A file in git-annex under any checksum key (MD5E, SHA1, ...) gets its headers read **without
  hashing the whole file**.
- A file has one main ID and any number of alternate IDs. Every lookup accepts any of them.
- Learning another hash of a file never changes its main ID.

Not a goal: finding out that an MD5 and a SHA256 name the same bytes without reading them. That
needs one full read of one copy; the table only remembers the answer.

| Case | Full read |
|---|---|
| All copies have MD5 keys (MAGIS clones) | none |
| All copies have SHA256 keys (OPMD) | none |
| The same file under different key types (DTU: only if it was re-added or migrated) | one copy, once |
| Plain files, WORM and URL keys | every file: they have no ID otherwise |

## Measured (2026-12-30, this machine)

- HDF5 header read of the 12 MAGIS files present here: 12 MB read of 2.1 GB (0.5%), at most
  2.6 MB and 0.2 s per file. Expect more on the Oxford disks, where seeks dominate.
- Hashing in memory: SHA256 1,416 MB/s, MD5 560 MB/s, both in one pass 374 MB/s. Both together do
  not matter on a 100 MB/s disk but would be the limit on fast storage.

## Today

- `file_content.content_id` is `sha256:<hex>`, or a provisional `annex:<BACKEND>-s<size>--<hex>`.
- `content_alias` (alias -> content_id) is written only by `Catalog.rekey`, which replaces the
  provisional ID by the SHA256 in every catalog table.
- `Extractor.run` hashes any file whose ID is provisional before it reads the headers.
- Aliases are already accepted by notes (key check, ingest, pages), `ContentLocator` and Tiled
  `by_content`, but only for IDs starting with `annex:`: `Catalog.canonical` returns every
  other ID unchanged.
- The raw DB is keyed by content_id and `rekey` does not touch it. That is safe only because
  nothing is extracted under a provisional ID today.
- **Existing flaw, confirmed:** `Catalog.upsert_path` takes any change from a provisional to a real ID
  at a path as "the same bytes, now hashed". If an annexed file was replaced between two scans and
  the second scan has `on_other_backend: compute`, the old MD5 becomes an alias of the **new**
  file's SHA256, and nothing goes to `superseded`. The same follows from the code when a
  replacement has a SHA256 key. Without `compute` the scan sees the new key first and gets it
  right.

## Design

**Main ID** = the first ID the catalog learns for the content, and it stays:
- `sha256:<hex>` from a SHA256 key, or from hashing a file that has no checksum key;
- `annex:MD5-s<size>--<hex>` (or SHA1, ...) from another checksum key. No longer "provisional".

The spelling of IDs stays as it is, so existing catalogs, notes and links remain valid. Catalogs
that already hold SHA256 IDs with MD5 aliases also stay valid: the lookup works in both directions.

**`content_alias`** holds every other known ID, with how it was learned (`computed` here, or
`migrated` from the present behaviour). A row is written only when one read of the bytes produced
both IDs, or the hash just computed belongs to the key the file has now. Never from "this path used
to have another ID".

**`canonical(id)`** looks up any ID, whatever its kind, and is applied to every ID a scan finds.
So a SHA256-keyed copy of a file already known by MD5 joins it, once the pair is known.

**Full reads** (plain files, or asked for) compute SHA256 and MD5 in one pass and store the one that
is not the main ID as an alias. A later MD5-keyed copy then matches with no read.

**Merging:** when a hash shows that two contents in the catalog are the same, one is kept. Rule:
the one with extracted headers; if both or neither, the SHA256 one. `rekey` becomes
`merge(keep, drop)`:
- catalog: as `rekey` does now, plus the aliases that pointed at `drop`;
- raw DB: rows of `drop` move to `keep` if it has none, otherwise they are deleted. Tables: `hdu`,
  `extraction`, `table_data`, `table_extraction`, `sidecar`;
- resolved rows go stale and the next resolve cleans them, as now.

The catalog and raw DB are separate files and cannot commit together. Move the raw rows first and
the catalog last, and make the step repeatable: after a crash the next extract finds the pair
again and finishes, or at worst reads those headers again.

**Interface**
- `extract` stops hashing files that have a checksum key. This becomes the default.
- `extract --hash` also hashes them and records the aliases. Running it later on an extracted
  catalog only adds aliases: no headers re-read, nothing re-resolved unless contents merge.
- The scan setting `on_other_backend: compute` keeps working, but adds an alias instead of
  replacing the ID.
- `scan` and `extract` stop saying `provisional`; they report how many files have no SHA256 known.

## What we give up

- **The same file can have different main IDs in two catalogs** (SHA256 in one, MD5 in another).
  Within a catalog all known IDs work; between catalogs a match needs the alias in one of them.
  A note written against an MD5 ID is an orphan in a catalog that knows the file only by SHA256.
- **No integrity check.** Hashing during extract does not compare with the annex key today either,
  but it does read every byte, so an unreadable disk block shows up. `git annex fsck` is the tool.
- **MD5 can be forged on purpose.** Accidental collisions are not a concern (the size is part of
  the ID too); do not use these IDs as proof against tampering.

## Steps

1. **Fix the wrong alias** (small, useful alone). `upsert_path` and `record_content` need the annex key the
   file has now: alias only if it equals the old ID, otherwise supersede. Test: replace a file's
   bytes and key between two `compute` scans.
2. **Headers without hashing.** Extractor keeps a checksum-key ID; raw rows stored under it;
   `--hash` for the old behaviour. Until step 3, `--hash` must also move the raw rows when it
   changes the ID, or headers already read would be read again. This step alone turns the MAGIS job from
   hours into a header read.
3. **General alternate IDs.** `canonical` for every kind of ID; the main ID stays; both hashes on a
   full read; `merge` with the raw DB; a column for how an alias was learned (added on open, as
   `Catalog.ADDED_COLUMNS` does).
4. **Lookups and display.** Drop the `annex:`-only conditions in notes (local and HTTP check);
   file pages list a file's other IDs; reword catalog_guide, `schema.sql`, `identity.py`,
   docs/usage.md ("Provisional IDs"), docs/architecture.md and CLAUDE.md ("Identity and storage").

Tests: tests/test_provisional.py covers the present behaviour and changes with steps 2 and 3. Add:
headers read under an MD5 ID (count the bytes read), later `--hash` keeps the ID and does not re-read
headers, MD5 clone + SHA256 clone of one file before and after the pair is known, plain file then
MD5 clone, merge when both have headers, a crash between the two DBs, notes on either ID, and an old
catalog with migrated aliases.

## Effect on existing work

- **MAGIS at Oxford:** let the running extract finish. Its SHA256 IDs and MD5 aliases stay valid.
- **DTU:** build steps 1 and 2 before extracting its MD5 part (most runs since June 2026).
- **Background hasher** (CLAUDE.md roadmap): becomes `extract --hash` run in the background for annex
  files; still needed as such for plain files, which have no ID before hashing.

## Decisions

1. **A file's main ID may be MD5-based for good** (decided by the user, 2026-12-30). This replaces
   the rule in CLAUDE.md ("Identity and storage") that identity is always SHA256; change that text
   when step 3 is built. Set aside: keeping SHA256 as the main ID and changing it when a file is
   hashed, as now. Every later hash would rename raw rows, re-resolve the file and change its page
   address.
2. **`extract` does not hash by default**; `--hash` asks for it (decided by the user, 2026-12-30).
   Until step 3, `--hash` still replaces the MD5-based ID by the SHA256 one.
