# Querying the catalog from code and AI tools

Besides the web pages, a served catalog can be queried by scripts and AI tools in four ways.
All are read-only. Everything below was tried against the real DTU catalog with Datasette 0.65.7
(December 2026).

| interface | how | good for | limits |
|---|---|---|---|
| JSON | any page URL + `.json` | filtered listings, pagination | one table per request |
| SQL | `/<db>.json?sql=SELECT ...` | anything, joins, aggregates | SELECT only, time limit |
| GraphQL | plugin `datasette-graphql` | nested queries along foreign keys | no descriptions; float filters need `where:` |
| MCP | plugin `datasette-mcp` 0.3 | AI assistants (Claude, ...) | schema is bare SQL; no descriptions |

## What a client needs to know first

The catalog documents itself in the table `catalog_guide`, which every interface can read with
plain SQL:

```sql
SELECT description FROM catalog_guide WHERE table_name = '';          -- overview: start here
SELECT column_name, unit, description FROM catalog_guide
 WHERE table_name = 'dtu_v0__runs';                                   -- one table's columns
```

It has a row per table and per column of every generated table: what it holds, its unit, and for
aggregates what `_min` / `_max` / `_n` mean (e.g. `back_bias_min`, V: "Smallest back_bias in the
group. back_bias: Substrate (back) bias voltage"). `resolve` and `labcatalog datasette` rewrite
it. Tools that only read the schema are pointed at it too: the `CREATE` statements of
`catalog_guide` and of every generated table open with a comment naming the query to run.

Two other tables back it:

- `concept`: every concept with its `type`, `unit`, `description` and whether it is
  `qualified` (one value per bias line, amplifier, ...). Column names in the per-profile tables
  are concept names, and numbers are in the concept's unit.
- `generated_table`: the per-profile tables and their `kind` (`files`, `exposures`, `runs`, or
  `pivot` with the qualified `concept` it spreads into columns).

The naming convention of the aggregate tables (`<profile>__exposures`, `<profile>__runs`):
numbers and times give `<concept>_min` and `<concept>_max`; text gives `<concept>` (the value
when every file of the group agrees, else empty) and `<concept>_n` (number of distinct values).
`run_key` is the run's directory; `exposure_key` lists the filename fields shared by the files
of an exposure.

Datasette's own metadata (`/-/metadata.json`) carries the same descriptions for the web pages.

## JSON

Every table and row page has a JSON version: append `.json`.

```bash
B=http://127.0.0.1:8001/dtu
curl "$B/dtu_v0__runs.json?_shape=array&_col=variant&_col=n_files&_col=back_bias_min"
curl "$B/dtu_v0__files.json?_shape=objects&image_type=flat&detector_temp__gt=159.9&_size=100"
```

- Filters: `column=value`, `column__gt=`, `__gte`, `__lt`, `__lte`, `__contains`, `__in`, ...
- `_shape=array` gives a plain list of rows; `_col=` picks columns; `_sort` / `_sort_desc`.
- Pages hold up to `_size` rows (max 1,000 by default); follow `next` for the rest.

## SQL

```bash
curl -G "http://127.0.0.1:8001/dtu.json" --data-urlencode _shape=array --data-urlencode \
  "sql=select r.run_key, e.exposure_key, e.n_files from dtu_v0__runs r
       join dtu_v0__exposures e using (run_key) where e.exposure_time_max > 0.05"
```

Only `SELECT` is accepted ("Statement must be a SELECT" otherwise), and queries over the time
limit (`sql_time_limit_ms`, default 1 s) are stopped. The indexed columns
(`browse.indexes`) keep range queries fast.

## GraphQL

`pip install datasette-graphql` (2.2 works with Datasette 0.65) adds `/graphql` with a schema
generated from the tables, including nesting along the catalog's foreign keys:

```graphql
{
  dtu_v0__runs {
    nodes {
      run_key variant n_files
      dtu_v0__exposures_list(first: 2) { totalCount nodes { exposure_key exposure_time_max } }
      dtu_v0__files_list(first: 2, filter: {image_type: {eq: "flat"}}) {
        nodes { device exposure_time detector_temp
                dtu_v0__bias_voltage_list { nodes { XVN1 } } }
      }
    }
  }
}
```

Links available: run -> its exposures and files, file -> its run and its per-line tables
(`dtu_v0__bias_voltage`, ...). Not available: exposure -> its files (the exposure key is two
columns; filter files by `run_key` and `exposure_key` instead).

Caveats seen:

- Filters on REAL columns are typed as integers: `{exposure_time: {gt: 0.5}}` is rejected. Use
  the `where:` argument instead: `dtu_v0__exposures(where: "exposure_time_max > 0.5")`.
- The schema carries no descriptions or units: read the `concept` table (also exposed as a
  GraphQL root) for those.
- Mutations are not offered.

## MCP (for AI assistants)

`pip install 'datasette-mcp==0.3'` adds a Model Context Protocol endpoint at `/-/mcp` (HTTP).
Version 0.4 requires the Datasette 1.0 alpha; 0.3 works with 0.65. It offers three tools:
`list_databases`, `get_database_schema` (the SQL schema) and `execute_sql` (one read-only SQL
statement, rows as JSON), with the instruction to call them in that order.

```bash
claude mcp add --transport http labcatalog http://127.0.0.1:8001/-/mcp
```

What a model sees: the `CREATE TABLE` statements of every table (about 14 KB for the DTU
catalog), including bookkeeping tables the web pages hide. Those statements carry the pointers
to `catalog_guide` (`-- START HERE` in its own), and one `execute_sql` call on it gives a table's
units and meanings. Checked against the DTU catalog through the MCP endpoint.

## Assessment

For AI tools, MCP plus SQL is the most direct route: one plugin, no code, and SQL lets a model
answer questions the pages never anticipated ("which runs at -70 V back bias had flats above
2 s?"). GraphQL adds little over SQL for a model and its float filters are awkward. The context
a model needs (table and column meanings, units, the aggregate naming) is in `catalog_guide`,
reachable from the schema alone.

Not built: an extra MCP tool (`describe_catalog`) through `datasette-mcp`'s
`register_mcp_tools` hook (not checked whether 0.3 has it); revisiting `datasette-mcp` 0.4 and
`datasette-graphql` when Datasette 1.0 is stable.

Sources: [datasette-mcp on PyPI](https://pypi.org/project/datasette-mcp/),
[datasette-mcp announcement](https://simonwillison.net/2026/Sep/1/datasette-mcp/).
