# migproof

Run a PostgreSQL migration against hostile, production-sized data before you merge it.

[See six example migrations with real output](https://a-kash-singh.github.io/migproof/)

CI usually runs migrations on an empty database, so it only proves that the SQL parses. migproof fills a
throwaway database with the worst rows your schema allows (NULLs, duplicates, largest values, full-width
strings), runs the migration for real, and reports what went wrong.

![migproof finds a table lock and rounded values in a short migration](https://a-kash-singh.github.io/migproof/demo.gif)

```
$ migproof stats "$PRODUCTION_URL" > stats.json        # row counts only, no values
$ migproof check migrations/0042_tax.sql --base migrations/ --stats stats.json --queries app.sql

ERROR [blocks] 0042_tax.sql
  public.invoices (14,300,000 rows): reads and writes blocked for about 8.4 s at production size ...
```

The exit code is 1 when there is an error, so it can gate a pull request. `--format markdown` prints a table
for a pull request comment, `--format json` is for other tools and coding agents.

## What it finds

| Code | Meaning |
|---|---|
| `fails` | the migration does not run at all |
| `fails-on-data` | it passes on an empty database and fails on rows the schema allows |
| `blocks` | a table is locked longer than `--max-block-ms`, counted until the transaction ends |
| `orphan-rows` | a warning: a new foreign key fails if the table holds rows without a parent, with a query to check production |
| `data-loss` | rows, columns or tables disappear, or values are rounded or cut |
| `rollback` | the down migration fails, or up then down leaves a different schema |
| `breaks-query` | a query from `--queries` stops working, as it would for old code during a deploy |
| `slower-query` | such a query no longer uses an index |
| `json-null` | a warning: the migration fails if a row holds a JSON null, which NOT NULL does not prevent |
| `untested` | a warning: no test rows could be made for a table, so problems with its rows do not show |
| `rename`, `dropped-view`, `rewrite`, `no-lock-timeout` | warnings |

Accept a finding on purpose with a comment in the migration: `-- migproof: allow data-loss`

Two more commands:

- `migproof drift "$URL" --base migrations/` compares a live database with what the migrations build.
- `migproof order migrations/ --against origin/main` finds new files that reuse a version, or sort before one
  that is already merged.

## On every pull request

```yaml
# .github/workflows/migrations.yml
on:
  pull_request:
    paths: ["migrations/**"]
permissions:
  contents: read
  pull-requests: write
jobs:
  migproof:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - uses: a-kash-singh/migproof@v1
        with:
          migrations: migrations
          image: postgres:16        # your production version
          stats: migproof-stats.json  # optional, from `migproof stats`, committed to the repository
```

It checks the migrations that are not on the target branch yet and keeps one comment on the pull request up to
date. The job fails when there is an error. Other inputs: `base`, `queries`, `max-block-ms`, `comment`, `token`.
Pull requests from forks get the report in the job summary, because GitHub gives them no permission to comment.
An already merged migration that the pull request edits is not checked again.

The same check without GitHub: `migproof check --base migrations/ --against origin/main`

## Input

`--base` is a migrations directory or a `pg_dump --schema-only --no-owner --no-privileges` file. goose, dbmate,
golang-migrate, Prisma, Diesel and plain numbered `.sql` files are understood, with their down migrations.

Run it with [uv](https://docs.astral.sh/uv/): `uvx migproof check ...`, or install it with `pip install migproof`

It needs Python 3.10+ and Docker, or `--server` with a throwaway PostgreSQL superuser URL. Pass `--image` to match
your production version. Tested on PostgreSQL 15, 16 and 17.

## Safety

- `check` never connects to production. It creates databases named `migproof_<random>` and drops only those.
- `stats` and `drift` use a read-only transaction. `stats` stores row counts, the share of NULLs and the number of
  distinct values per column. It never reads values.

[BACKTEST.md](BACKTEST.md) shows it on 32 migrations of open source projects that had to be fixed: it finds the problem in 17.

## Limits

- Times are estimates: the measured time scaled by row count. On one machine, estimates from 20,000 rows were
  within about 25% of a real run on 3 million rows, for a type change, an index build, an update and a CHECK.
  Your production hardware, wide rows and concurrent traffic will differ.
- `fails-on-data` means the schema allows such rows, not that you have them. With `--stats`, columns that have no
  NULLs or no duplicates in production are generated that way too.
- `orphan-rows` only appears when the generated values happen to have no parent. Always check production before adding a
  foreign key to a column that had none.
- Some tables cannot be filled: intricate CHECK constraints, partitioned tables without partitions, required columns of
  extension types. A note lists them. For those tables, no findings means little.
- Migrations written in Go (goose) are skipped, so later ones may fail to build. Start from a schema dump instead.
- Drift and rollback checks do not compare grants, comments or owners.
- Migrations written in code (Alembic, Rails) must be rendered to SQL first, for example `alembic upgrade --sql`.

## Development

`python test_migproof.py` runs everything. Set `MIGPROOF_TEST_IMAGE` to test another PostgreSQL version. `python docs/build_demo.py`
reruns the examples of the demo page.
