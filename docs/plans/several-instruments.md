# Plan: serving several instruments (`labcatalog site`)

Status (2026-12-27): **steps 1 to 3, and the code of step 4, are built** (`site.py`, the `site` command, `data_note`, a
shorter home page, several catalogs on one Tiled server; see docs/usage.md, "Several instruments
on one server" and "Several catalogs", "Logins from an htpasswd file"). The login has not been tried beside
coo_dataserver, and nothing is deployed (step 5). Delete this file when they are.

## Requirements (from the user, 2026-12-27)

- Several instrument catalogs, with no search across them.
- Probably the same access rules for all of them.
- The first deployment hosts the **full data for some instruments and only a catalog package for
  others**.
- The catalog pages **need a login**. The catalog will run beside **coo_dataserver** (repo
  ~/Software/coo_dataserver, developed in its own session), so its htpasswd logins may be reused
  (see "Login").
- The first server's instruments:

| Instrument | Data here | Served as | Catalog updates | Profile today |
|---|---|---|---|---|
| DTU | full | Tiled and files over HTTP | ongoing | `dtu_v0` |
| HISPEC-ATC | full (new data; perhaps plain files for now, not git-annex) | Tiled and files over HTTP | ongoing | none yet |
| LRIS-2 | full (new data; git-annex) | files over HTTP (comes with coo_dataserver); Tiled to be decided | ongoing | none yet |
| MAGIS-100 | none | catalog only | frozen | `magis` |
| OPMD_LSST_134 (called `opmd` so far) | none | catalog only | frozen | `opmd_teststand` |

  "At least" these: more may follow. Frozen = no new data: packaged once, then only for new notes
  and metadata fixes.

## Design

One Datasette server with one database file per instrument. Each catalog is still scanned,
resolved and packaged on its own; only the serving is shared. One Tiled server, for the
instruments whose data is on this server.

Considered and set aside:

- One Datasette per instrument: full isolation, but more services and proxy rules, and a landing
  page to build. Still the better choice for an instrument that later needs different access
  rules, another site or another software version. A package also serves alone, so moving one out
  needs no rebuild.
- One database for all instruments: only useful for cross search, and it makes updates block each
  other.

Every instrument is served from a **package**, including those with data here: update the live
catalog, run `labcatalog package`, rebuild the site, restart Datasette. There is one procedure,
and users never see a half-finished update.

### Command

    labcatalog site --config site.yml --out site/

```yaml
title: Lab detector test data
catalogs:
  dtu:                                  # database name, so also the URL: /dtu/...
    package: /srv/packages/dtu
    tiled_url: https://tiled.example.org/api/v1/metadata/dtu
    data_url: https://data.example.org/dtu      # or a mapping, one URL per profile
    notes: /srv/notes/dtu               # clone of this instrument's notes (optional)
  magis:
    package: /srv/packages/magis
    notes: /srv/notes/magis
    data_note: "Catalog only: the data is not on this server"
```

The output is a Datasette configuration directory, like a package: `datasette site/`.

### What it does

1. Reads each package's `manifest.json`, `metadata.yml` and `inspect-data.json`, and checks the
   database files against the manifest's sha256.
2. Puts the database files (and `_raw.db`, if packaged) in the output directory.
3. Merges the metadata: `databases` (one block per catalog), `custom_units` and
   `plugins.datasette-dashboards`; writes the site's own title and description.
4. Merges `inspect-data.json`, so that Datasette serves every file as immutable.
5. Sets the links from the site config, **replacing** what the package was built with: `tiled_url`
   and `data_urls` in the plugin block. Not given = no links. The link settings belong to the
   server, because whoever made a package cannot know our addresses.
6. Writes `data_note` to the plugin block. The home, run and file pages show it, so that a
   missing pixel link does not look like a fault.
7. With `notes:`, reads the notes into the site's copy of the database (`NoteIngest`), so notes
   never need a new package: this is what keeps the frozen instruments' packages one-time. The
   package itself is not changed; row counts and hashes in the site's `inspect-data.json` are
   computed after this step.
8. Writes a site manifest (each package's manifest, in brief) and a README.

Build into a temporary directory and swap it in at the end, so a failed build leaves the old site.

Errors: duplicate database or dashboard names, one custom unit defined in two ways, a sha256
mismatch. Warnings: a package made by another labcatalog version than the server's display plugin;
a catalog without `tiled_url` or `data_url` whose package still has presence columns.

## Beside coo_dataserver

From its docs and compose file (branch `fix/windows-pull`, 898b84c, 2026-12-27; it is still
changing, so read docs/implementation.md there again before building):

- gitolite over ssh holds the git-annex datasets. A worker keeps a plain, read-only copy of each
  under `data/www/<dataset>`; rclone serves that over WebDAV/HTTP on localhost, and a reverse proxy
  (Synology DSM's or the bundled Caddy) adds HTTPS.
- Logins are gitolite user names with bcrypt passwords in `data/auth/htpasswd`, which users set
  themselves (`tdata web-password`). rclone checks them. Everyone with a web password can read
  every dataset, which matches our "same access rules".
- A folder in `data/www` that is not a dataset is served too ("HTTP-only folder").
- Likely host: a Synology DiskStation (x86_64, containers), not deployed there yet.

What that gives us:

- **Downloads need nothing new.** Files are served at `https://HOST/<dataset>/<path in the repo>`,
  exactly what `--data-url` expects: `data_url: https://HOST/<dataset>`. Annex datasets come for
  free (DTU, LRIS-2). HISPEC-ATC as plain files would be an HTTP-only folder.
- **Tiled and the scans can read `data/www`**, mounted read-only, so no second copy of the data.
  To try: labcatalog's annex backend on such a copy (read-only, owned by another user, so git may
  refuse it as unsafe; content only of the latest version).
- When to update a catalog: a cron job at first; later perhaps a trigger after the worker's
  refresh.

## Login

Proposal: **the same user names and passwords everywhere**, by reading the same `htpasswd` file,
mounted read-only. No identity provider, no new accounts.

| Service | How it checks the password | Work |
|---|---|---|
| File downloads | rclone, as today | none |
| Datasette | an nginx container in front of it, with `auth_basic_user_file` on the same file | configuration |
| Tiled | its own login, through a small authenticator class that reads the file | about 30 lines + tests, needs a bcrypt library |

- Why nginx for Datasette: DSM's reverse proxy screen has no such login, and Caddy does not read
  htpasswd files. The alternative in Caddy is `forward_auth` to rclone, which already checks
  passwords. A check inside our Datasette plugin would work behind any proxy too, but then we
  maintain security code. To check first: that the nginx image accepts bcrypt entries.
- Tiled must not sit behind the basic-auth proxy: both use the `Authorization` header. After
  logging in with the password, users make Tiled API keys for scripts.
- Tiled's authenticator is generic (any htpasswd file), so it may live in labcatalog's core.
- Scripts on Datasette use basic auth (`curl -u`, `.netrc`). `labcatalog note --catalog-url` sends
  only `Authorization: Bearer` today, so it needs a user name and password option (environment or
  `.netrc`, never the command line).
- Datasette, rclone and Tiled listen on localhost only; HTTPS is the outer proxy's job.

Traps:

- **Removing a user**: deleting the htpasswd line stops all three at once, but for Tiled only with
  `HtpasswdAccessPolicy` configured (tested); without it, old sessions and API keys keep working.
- **The password file is mode 0640, owned by coo_dataserver's `git` user** (its `GIT_UID:GIT_GID`,
  default 1000:1000): our containers must run as that user or group.
- **Addresses**: rclone serves every dataset name at the top level, so `/catalog` or `/tiled` on the
  same host name would hide a dataset of that name. Use separate host names or ports.
- The browser asks for the password once per host name.
- The catalog is only as private as the password list: anyone with a web password also sees the
  run notes.

If coo_dataserver changes its login later (e.g. to single sign-on), all three follow it: Tiled
supports OIDC, and the proxy in front of Datasette can be exchanged.

## What already works (read in the code, 2026-12-27)

- `datasette_plugin`: settings are per database, and the home page loops over all databases.
- `tiled_url` and `data_urls` sit in each database's plugin block (`browse.py`, `_plugin`), so they
  can differ per instrument without touching the database file.
- `notes.py`, `DatasetteChecker`: `labcatalog note --catalog-url` looks through all databases.
- Datasette 0.65 serves every `*.db` in a configuration directory, and as immutable those that
  `inspect-data.json` names by file.

## Traps

- **Database names are in more than the metadata keys.** Dashboard charts and filters carry
  `db: <name>`. A catalog key that differs from the package's database name means renaming the
  file and rewriting those too. First version: require them to match (`package --name`).
- **Dashboard names are global** (`<profile>-run`, `<profile>-runs`), so two catalogs that use
  the same profile collide. First version: an error. Later: prefix them with the database name,
  and update the `dashboards` entries in the plugin block to match.
- **Presence columns are in the database**, so `site` cannot remove them. For catalog-only
  instruments the package must be made with `--no-presence`; otherwise "present" means the machine
  that built it.
- **`tiled_url` on a server with several catalogs is `https://HOST/api/v1/metadata/<catalog>`**
  (Tiled's own URL, which `from_uri` opens), not `https://HOST/<catalog>`, which could be a Tiled
  server behind a proxy path.
- Notes show up at the next site build (a cron job: pull the notes, build, restart if anything
  changed), not at once.
- **Notes of several instruments must not share one directory.** Ingest reads every note it finds
  and flags those whose target the catalog lacks, so each catalog would show the others' notes as
  orphans. One repository or one subdirectory per instrument.
- **Frozen is not finished**: a metadata fix (profile edit, override) needs a new `resolve`, which
  needs the working catalog **and the raw header DB**, not only the package. Keep both, backed up,
  for MAGIS and LSST; with them no FITS or HDF5 file has to be read again.
- No instrument knowledge in core code: `data_note` is free text from the site config.

## Steps

1. **Built.** `site.py` (class `SiteBuilder`), the `site` command, the merge rules and `notes:`. Tests: two
   synthetic packages with different profiles; the collisions; links set, replaced and removed;
   notes added to a slim package; version warning.
2. **Built.** Display plugin: `data_note` on the home, run and file pages; a shorter home page (per
   instrument: name, counts, data note, a few latest runs).
3. **Built.** Several catalogs on one Tiled server: one config with a `from_config` tree per
   catalog works (tried with DTU and OPMD: pixels, runs, searches, 401 without a key), and
   the pages' links and snippets take the catalog's Tiled URL.
4. Login. **Built:** `tiled_auth.py` (Tiled password check + access policy that looks the user up at
   every request), `~/.netrc` in `labcatalog note`, `contrib/login/nginx.conf` for Datasette.
   **Not tried yet:** the nginx config (run `contrib/login/test_nginx.sh`), and all of it
   beside coo_dataserver. Containers for Datasette and Tiled: agree with the coo_dataserver session
   whether they go in its compose file or in one of ours that mounts its `data/www` and
   `data/auth` read-only (proposed: ours, so the two can be released separately).
5. First deployment. Tried so far on this machine: DTU with links, MAGIS and OPMD as catalog only
   (home, run and file pages, dashboards, the `labcatalog note` key check, a note ingested).
6. Docs: usage.md (building, updating and restarting a site; login), architecture.md, CLAUDE.md.

Separately, HISPEC-ATC and LRIS-2 need profiles. Both can be catalogued without one, but then
have no units, concepts or per-run tables. Needs a few sample files of each.

## Open questions

- Is the first server the DiskStation? How much memory does it have? Datasette and Tiled run there
  beside coo_dataserver, and Tiled decompresses pixels.
- LRIS-2: Tiled as well as files?
- HISPEC-ATC, if plain files: how many, how large, and on which disk? They have no content ID until
  they are read once, so they stay out of the browse tables until `extract` has read them. The
  background hasher (roadmap item 3) helps only if that is too slow. It may move to git-annex
  later: IDs are the files' SHA-256, so catalogued files keep them.
- HISPEC-ATC and LRIS-2: file formats and acquisition software? Sample files are needed.
- OPMD_LSST_134: the database name fixes the URL, so rename before the first deployment. The files
  and paths all say `E2V-CCD250-034`, not 134: which is right? Renaming the profile
  (`opmd_teststand`) as well would change table names and need a new resolve.
- Where are the working catalogs and raw header DBs of the frozen instruments kept?
