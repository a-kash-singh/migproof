"""Run: python test_migproof.py   (uses docker, or MIGPROOF_TEST_SERVER=<throwaway superuser URL>)"""
import json
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import migproof as mp

BASE = """
CREATE TYPE mood AS ENUM ('ok', 'bad');
CREATE TABLE customers (id bigserial PRIMARY KEY, email varchar(120) NOT NULL UNIQUE, name text, city text,
  score bigint NOT NULL DEFAULT 0, mood mood NOT NULL DEFAULT 'ok', parent_id bigint REFERENCES customers (id));
CREATE TABLE invoices (id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, customer_id bigint NOT NULL REFERENCES customers (id),
  tax_rate numeric(8,6), status text NOT NULL CHECK (status IN ('open', 'paid')), amount int NOT NULL CHECK (amount BETWEEN 5 AND 900),
  doubled int GENERATED ALWAYS AS (amount * 2) STORED, created_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE lines (invoice_id bigint REFERENCES invoices (id), pos int, note text, PRIMARY KEY (invoice_id, pos));
CREATE TABLE plans (project bigint NOT NULL REFERENCES customers (id), id int, PRIMARY KEY (project, id));
CREATE TABLE tasks (id int, project bigint NOT NULL REFERENCES customers (id), plan_id int NOT NULL, PRIMARY KEY (project, id),
  FOREIGN KEY (project, plan_id) REFERENCES plans (project, id));
CREATE TABLE visits (id int PRIMARY KEY, customer bigint NOT NULL, project bigint NOT NULL, plan_id int NOT NULL);
CREATE TABLE regions (id bigint PRIMARY KEY, doc jsonb NOT NULL DEFAULT '{}');
CREATE TABLE settings (region bigint PRIMARY KEY, theme text);
CREATE INDEX customers_city ON customers (city);
CREATE UNIQUE INDEX customers_name ON customers (lower(name));
CREATE VIEW owners AS SELECT count(*) FROM regions;
CREATE FUNCTION add(a int, b int) RETURNS int LANGUAGE sql BEGIN ATOMIC SELECT CASE WHEN a > 0 THEN a + b ELSE b END; END;
"""
QUERIES = "SELECT city, score FROM customers WHERE id = $1; SELECT id FROM customers WHERE city = $1;"
STATS = {"public.invoices": {"rows": 14_300_000, "columns": {}}, "public.customers": {"rows": 50_000, "columns": {}},
         "public.regions": {"rows": 100, "columns": {}}}
SAFE = "SET lock_timeout = '5s';\n"

# name, migration, expected finding codes, words that must appear
CASES = [
    ("adds a nullable column", SAFE + "ALTER TABLE invoices ADD COLUMN memo text;", set(), []),
    ("creates a table", "CREATE TABLE fresh (id int);\nALTER TABLE fresh ADD COLUMN x int;", set(), []),
    ("index concurrently", "CREATE INDEX CONCURRENTLY ON invoices (created_at);", set(), []),
    ("no lock timeout", "ALTER TABLE invoices ADD COLUMN memo text;", {"no-lock-timeout"}, ["public.invoices"]),
    ("own transaction", "BEGIN;\nALTER TABLE invoices ADD COLUMN memo text;\nCOMMIT;\nVACUUM lines;", {"no-lock-timeout"}, ["public.invoices"]),
    ("deferred foreign key", "CREATE TABLE a (id int PRIMARY KEY);\nCREATE TABLE b (a int REFERENCES a DEFERRABLE INITIALLY DEFERRED);\n"
     "INSERT INTO b VALUES (1);", {"fails"}, ["violates foreign key"]),
    ("not null on a nullable column", SAFE + "ALTER TABLE customers ALTER city SET NOT NULL;", {"fails-on-data"}, ["null values"]),
    ("unique on duplicates", SAFE + "CREATE UNIQUE INDEX u ON customers (city);", {"fails-on-data"}, ["could not create unique"]),
    ("bigint to int", SAFE + "ALTER TABLE customers ALTER score TYPE int;", {"fails-on-data"}, ["out of range"]),
    ("shorter varchar", SAFE + "ALTER TABLE customers ALTER city TYPE varchar(20);", {"fails-on-data"}, ["too long"]),
    ("deferred until commit", SAFE + "ALTER TABLE customers ADD CONSTRAINT d UNIQUE (city) DEFERRABLE INITIALLY DEFERRED;",
     {"fails-on-data"}, ["could not create unique"]),
    ("type change rewrites and rounds", SAFE + "ALTER TABLE invoices ALTER tax_rate TYPE numeric(7,4);", {"blocks", "data-loss"},
     ["reads and writes blocked", "14,300,000 rows", "rewrites", "numeric(8,6) becomes numeric(7,4)"]),
    ("rounding overflows", SAFE + "ALTER TABLE invoices ALTER tax_rate TYPE numeric(6,4);", {"fails-on-data"}, ["numeric field overflow"]),
    ("widening keeps data", SAFE + "ALTER TABLE customers ALTER email TYPE varchar(200);", set(), []),
    ("lock is held to the end", SAFE + "ALTER TABLE invoices ADD COLUMN memo text;\nUPDATE invoices SET memo = status;", {"blocks"},
     ["Slowest: UPDATE invoices"]),
    ("plain index blocks writes", SAFE + "CREATE INDEX ON invoices (created_at);", {"blocks"}, [": writes blocked"]),
    ("drops a column in use", SAFE + "ALTER TABLE customers DROP COLUMN score;", {"data-loss", "breaks-query"}, ["customers.score is gone"]),
    ("acknowledged drop", "-- migproof: allow data-loss\n" + SAFE + "ALTER TABLE customers DROP COLUMN mood;", set(), []),
    ("renames", SAFE + "ALTER TABLE lines RENAME TO rows;\nALTER TABLE rows RENAME note TO text;", {"rename"}, ["public.lines is now public.rows", "note is now text"]),
    ("re-adds valid keys", SAFE + "ALTER TABLE tasks ADD FOREIGN KEY (project, plan_id) REFERENCES plans (project, id), ADD FOREIGN KEY (project) REFERENCES customers (id);\n"
     "ALTER TABLE lines ADD FOREIGN KEY (invoice_id) REFERENCES invoices (id);", {"blocks"}, [": writes blocked"]),
    ("key on a column that had none", SAFE + "ALTER TABLE visits RENAME customer TO owner;\nALTER TABLE visits ADD CONSTRAINT o FOREIGN KEY (owner) REFERENCES customers (id);",
     {"orphan-rows", "rename"}, ['FROM public.visits c WHERE c."customer" IS NOT NULL', "must return 0"]),
    ("two keys, one validated later", SAFE + "ALTER TABLE visits ADD FOREIGN KEY (customer) REFERENCES customers (id);\n"
     "ALTER TABLE visits ADD CONSTRAINT p FOREIGN KEY (project, plan_id) REFERENCES plans (project, id) NOT VALID;\nALTER TABLE visits VALIDATE CONSTRAINT p;",
     {"orphan-rows"}, ["to public.customers", "to public.plans"]),
    ("key on a unique column", SAFE + "ALTER TABLE settings ADD FOREIGN KEY (region) REFERENCES regions (id);", {"orphan-rows"}, ["to public.regions"]),
    ("later problems are still found", SAFE + "ALTER TABLE visits ADD FOREIGN KEY (customer) REFERENCES customers (id);\n"
     "ALTER TABLE customers DROP COLUMN mood;\nALTER TABLE invoices ALTER tax_rate TYPE numeric(7,4);", {"orphan-rows", "data-loss", "blocks"}, ["customers.mood is gone"]),
    ("orphans do not hide a failure", SAFE + "ALTER TABLE visits ADD FOREIGN KEY (customer) REFERENCES customers (id);\n"
     "ALTER TABLE customers ALTER city SET NOT NULL;", {"orphan-rows", "fails-on-data"}, ["null values"]),
    ("orphans cleaned up first", SAFE + "UPDATE visits SET customer = (SELECT min(id) FROM customers);\n"
     "ALTER TABLE visits ADD FOREIGN KEY (customer) REFERENCES customers (id);", set(), []),
    ("key to a new empty table", SAFE + "CREATE TABLE sites (id bigint PRIMARY KEY);\nALTER TABLE visits ADD FOREIGN KEY (customer) REFERENCES sites (id);",
     {"fails-on-data"}, ["violates foreign key"]),
    ("default without a parent", SAFE + "ALTER TABLE visits ADD COLUMN c2 bigint NOT NULL DEFAULT -5 REFERENCES customers (id);", {"fails-on-data"}, ["violates foreign key"]),
    ("breaks rows that were valid", SAFE + "ALTER TABLE lines DROP CONSTRAINT lines_invoice_id_fkey;\nUPDATE lines SET invoice_id = -invoice_id - 9;\n"
     "ALTER TABLE lines ADD FOREIGN KEY (invoice_id) REFERENCES invoices (id);", {"fails-on-data"}, ["violates foreign key"]),
    ("accepted orphans", "-- migproof: allow orphan-rows\n" + SAFE + "ALTER TABLE visits ADD FOREIGN KEY (customer) REFERENCES customers (id);", set(), []),
    ("drops a view", "DROP VIEW owners;", {"dropped-view"}, ["public.owners"]),
    ("replaces a view", "DROP VIEW owners;\nCREATE VIEW owners AS SELECT count(*) + 1 FROM regions;", set(), []),
    ("JSON null in a required column", SAFE + "ALTER TABLE regions ADD keys int;\nUPDATE regions SET keys = (SELECT count(*) FROM jsonb_object_keys(doc));",
     {"json-null"}, ["cannot call jsonb_object_keys on a scalar"]),
    ("deletes rows", "DELETE FROM lines WHERE pos IS NOT NULL;", {"data-loss"}, ["public.lines lost"]),
    ("lost index", SAFE + "DROP INDEX customers_city;", {"slower-query"}, ["public.customers"]),
    ("collation change disables an index", SAFE + "DROP INDEX customers_city;\nCREATE INDEX ON customers (city COLLATE \"C\");",
     {"slower-query"}, ["public.customers"]),
    ("concurrently inside a transaction", SAFE + "CREATE INDEX CONCURRENTLY ON lines (note);", {"fails"}, ["cannot run inside a transaction"]),
    ("syntax error", "ALTER TABEL x;", {"fails"}, ["syntax error"]),
    ("good down", "-- migrate:up\n" + SAFE + "ALTER TABLE invoices ADD COLUMN memo text;\n-- migrate:down\nALTER TABLE invoices DROP COLUMN memo;", set(), []),
    ("incomplete down", "-- +goose Up\nCREATE TYPE t AS ENUM ('a');\nCREATE TABLE z (t t);\n-- +goose Down\nDROP TABLE z;", {"rollback"}, ["extra enum"]),
    ("enum value stays after down", "-- +goose Up\nALTER TYPE mood ADD VALUE IF NOT EXISTS 'odd';\n-- +goose Down\nSELECT 1;", set(), []),
    ("enum value blocks a second up", "-- +goose Up\nALTER TYPE mood ADD VALUE 'odd';\n-- +goose Down\nSELECT 1;", {"rollback"}, ["up again fails"]),
    ("drops several things", SAFE + "ALTER TABLE customers DROP city, DROP mood;\nDROP TABLE lines, tasks;", {"data-loss", "breaks-query"},
     ["2 tables are gone", "2 columns are gone", "public.tasks"]),
    ("broken down", "-- +goose Up\nCREATE TABLE z (id int);\n-- +goose Down\nDROP TABLE zz;", {"rollback"}, ["does not exist"]),
]


def test_split():
    sql = """\\restrict abc
    -- a; comment
    SELECT 'a;b', "c;d", E'it\\'s; ok', 'x''; y'; /* x; /* y; */ z; */
    DO $$ BEGIN PERFORM 1; END $$; SELECT $1; CREATE FUNCTION f() RETURNS int LANGUAGE plpgsql AS $body$ BEGIN RETURN 1; END; $body$;
    CREATE FUNCTION g() RETURNS int BEGIN ATOMIC SELECT CASE WHEN true THEN 1 END; SELECT 2; END; BEGIN; COMMIT;
    SELECT a$b FROM t;
    -- only a comment;
    """
    parts = mp.split_sql(sql)
    assert len(parts) == 8, parts
    assert parts[3].endswith("$body$") and parts[4].endswith("END") and parts[7] == "SELECT a$b FROM t"


def test_layouts(tmp):
    d = Path(tmp) / "layouts"
    for name, text in {"2_b.up.sql": "SELECT 2; SELECT 3;", "2_b.down.sql": "SELECT -2;", "10_c.sql": "SELECT 10;"}.items():
        (d / name).parent.mkdir(parents=True, exist_ok=True)
        (d / name).write_text(text)
    found = [mp.parse_migration(f) for f in mp.migration_files(d)]
    assert [m.name for m in found] == ["2_b.up.sql", "10_c.sql"]
    prisma = Path(tmp) / "prisma"
    for name in ("20250409154352_a", "20250625_b", "20250701000000_c"):
        (prisma / name).mkdir(parents=True)
        (prisma / name / "migration.sql").write_text("SELECT 1;")
    (prisma / "notes.sql").write_text("SELECT 1;")
    assert [f.parent.name[-1] for f in mp.migration_files(prisma)] == ["a", "b", "c"]
    (prisma / "20250625_b/migration.sql").write_text("SET lock_timeout = 0; CREATE INDEX CONCURRENTLY i ON t (a);")
    (prisma / "20250701000000_c/migration.sql").write_text("SELECT 1; SELECT 2;")
    assert [mp.parse_migration(f).in_tx for f in mp.migration_files(prisma)] == [False, False, True]
    assert found[0].down == ["SELECT -2"] and found[0].in_tx and not found[1].in_tx
    diesel = Path(tmp) / "diesel"
    for name in ("2024-02-01-000000_a", "2024-02-02-000000_b"):
        (diesel / name).mkdir(parents=True)
        (diesel / name / "up.sql").write_text("SELECT 1;")
        (diesel / name / "down.sql").write_text("SELECT -1;")
    found = [mp.parse_migration(f) for f in mp.migration_files(diesel)]
    assert [(m.name, m.down) for m in found] == [("2024-02-01-000000_a/up.sql", ["SELECT -1"]), ("2024-02-02-000000_b/up.sql", ["SELECT -1"])]


def test_slow_empty_run_does_not_hide_a_lock():
    step = {"sql": "CREATE INDEX", "ms": 6, "in_tx": False, "locks": {("public.t", "ShareLock")}, "rewritten": set(),
            "scanned": {"public.t"}, "lock_timeout": "5s"}
    found = mp.lock_findings(mp.Migration("m", [], [], False, set()), [step], [{"ms": 9}], {"public.t": 20_000},
                             {"public.t": {"rows": 14_300_000}}, 300)
    assert [f.code for f in found] == ["blocks"]


def test_order(tmp):
    git = lambda *a: subprocess.run(["git", "-C", tmp, "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True)
    d = Path(tmp) / "db"
    d.mkdir()
    git("init", "-q", "-b", "main")
    for n in ("2_b.sql", "10_c.sql"):
        (d / n).write_text("SELECT 1;")
    git("add", "."), git("commit", "-qm", "x")
    for n in ("3_late.sql", "10_same.sql", "11_fine.sql"):
        (d / n).write_text("SELECT 1;")
    assert {f.file for f in mp.order_problems(d, "main")} == {"3_late.sql", "10_same.sql"}
    (d / "3_late.sql").write_text("-- migproof: allow order\nSELECT 1;")
    assert {f.file for f in mp.order_problems(d, "main")} == {"10_same.sql"}
    e = Path(tmp) / "dated"
    for n in ("2024-02-01-000000_a", "2024-02-03-000000_c"):
        (e / n).mkdir(parents=True)
        (e / n / "up.sql").write_text("SELECT 1;")
    git("add", "."), git("commit", "-qm", "y")
    for n in ("2024-02-02-000000_b", "2024-02-03-000000_same", "2024-02-04-000000_d"):
        (e / n).mkdir()
        (e / n / "up.sql").write_text("SELECT 1;")
    assert {f.file: "already used" in f.message for f in mp.order_problems(e, "main")} == {
        "2024-02-02-000000_b/up.sql": False, "2024-02-03-000000_same/up.sql": True}


def test_action(dsn, tmp):
    """action.sh in a repository with a pull request, with a stand-in for the gh command that keeps one comment in a file."""
    root = Path(tmp) / "action"
    origin, repo, bin_ = root / "origin", root / "repo", root / "bin"
    for d in (origin / "db", bin_):
        d.mkdir(parents=True)
    git = lambda cwd, *a: subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True)
    git(origin, "init", "-q", "-b", "main")
    (origin / "db/2_base.sql").write_text("CREATE TABLE t (id int PRIMARY KEY, a int);")
    git(origin, "add", "."), git(origin, "commit", "-qm", "x")
    subprocess.run(["git", "clone", "-q", "--depth=1", f"file://{origin}", str(repo)], check=True)
    git(repo, "checkout", "-qb", "feature")
    git(repo, "update-ref", "-d", "refs/remotes/origin/main")  # actions/checkout does not fetch the base branch
    (bin_ / "migproof").write_text(f'#!/bin/sh\nexec "{sys.executable}" "{Path(mp.__file__).resolve()}" "$@"\n')
    (bin_ / "gh").write_text(f"""#!/bin/sh
echo "$@" >> {root}/calls
[ -e {root}/readonly ] && {{ echo "HTTP 403" >&2; exit 1; }}
case "$*" in
  *--paginate*) [ -e {root}/comment ] && echo 77; exit 0 ;;
esac
for a; do case "$a" in body=@*) cp "${{a#body=@}}" {root}/comment ;; esac; done
""")
    for f in bin_.iterdir():
        f.chmod(0o755)

    def run(**extra):
        (root / "calls").write_text("")
        env = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}", "RUNNER_TEMP": str(root), "GITHUB_STEP_SUMMARY": str(root / "summary"),
               "GITHUB_BASE_REF": "main", "GITHUB_REPOSITORY": "o/r", "PR": "5", "MIGRATIONS": "db", "BASE": "", "STATS": "", "QUERIES": "",
               "IMAGE": "", "SERVER": dsn, "MAX_BLOCK_MS": "1000", "COMMENT": "true", **extra}
        p = subprocess.run(["bash", str(Path(mp.__file__).resolve().parent / "action.sh")], cwd=repo, env=env, capture_output=True, text=True)
        comment = (root / "comment").read_text() if (root / "comment").exists() else None
        return p.returncode, comment, (root / "calls").read_text(), p.stdout + p.stderr

    code, comment, calls, log = run()
    assert (code, comment) == (0, None), log  # nothing new, so no comment

    (repo / "db/10_b.sql").write_text("ALTER TABLE t ALTER b SET NOT NULL;")  # needs 3_a.sql to run first
    (repo / "db/3_a.sql").write_text("ALTER TABLE t ADD b int; UPDATE t SET b = a;")
    code, comment, calls, log = run()
    assert code == 1 and "fails-on-data" in comment and "10_b.sql" in comment and "issues/5/comments" in calls, log
    assert "fails-on-data" in (root / "summary").read_text()

    (repo / "db/10_b.sql").unlink()
    code, comment, calls, log = run()
    assert code == 0 and "0 errors" in comment and "issues/comments/77" in calls, log  # the same comment is updated

    code, comment, calls, log = run(COMMENT="false")
    assert code == 0 and calls == "", log

    (root / "readonly").touch()  # a pull request from a fork
    code, comment, calls, log = run()
    assert code == 0 and "::warning::" in log, log
    (root / "readonly").unlink()

    code, comment, calls, log = run(STATS="$(touch pwned); missing.json")
    assert code != 0 and "could not run" in comment and not (repo / "pwned").exists(), log


def test_check(dsn, tmp):
    base = Path(tmp) / "1_base.sql"
    base.write_text(BASE)

    def run(numbered):
        i, (name, migration, codes, words) = numbered
        f = Path(tmp) / f"{i}.sql"
        f.write_text(migration)
        # 300 ms: well above the cases on small tables on a busy machine, well below the ones on 14 million rows.
        findings, notes = mp.check(dsn, [base], [f], STATS, 20_000, 300, mp.split_sql(QUERIES))
        got, text = {x.code for x in findings}, " ".join(x.message for x in findings)
        ok = got == codes and all(w in text for w in words) and not notes
        print("ok  " if ok else "FAIL", name, "" if ok else f"\n     got {got}, want {codes} {words}\n     {text}\n     {notes}")
        return ok

    with ThreadPoolExecutor(2) as pool:
        failed = list(pool.map(run, enumerate(CASES))).count(False)
    assert not failed, f"{failed} cases failed"


def test_stats_make_data_realistic(dsn, tmp):
    base, new = Path(tmp) / "b.sql", Path(tmp) / "n.sql"
    base.write_text(BASE)
    new.write_text(SAFE + "ALTER TABLE customers ALTER city SET NOT NULL;")
    stats = {"public.customers": {"rows": 500, "columns": {"city": {"null_frac": 0, "n_distinct": 5}}}}
    assert mp.check(dsn, [base], [new], stats)[0] == []


def test_generator_fills_strict_tables(dsn, tmp):
    """Patterns from real projects that once left tables empty."""
    base = Path(tmp) / "strict.sql"
    base.write_text("""
    CREATE TYPE kind AS ENUM ('cron', 'hook');
    CREATE TABLE a (id uuid PRIMARY KEY, doc jsonb NOT NULL CHECK (jsonb_typeof(doc) = 'object'), list jsonb NOT NULL CHECK (jsonb_typeof(list) = 'array'),
      kinds kind[] NOT NULL, codes varchar(5)[] NOT NULL, scope text NOT NULL CHECK (scope <> ''));
    CREATE TABLE b (id int PRIMARY KEY, a_id uuid REFERENCES a (id), system text CHECK (length(system) > 0),
      CHECK ((a_id IS NULL) <> (system IS NULL)));
    CREATE TABLE c (id int PRIMARY KEY, b_id int NOT NULL REFERENCES b (id), kind kind NOT NULL, cron text, zone text, open boolean NOT NULL, client text NOT NULL,
      CHECK ((kind = 'cron') = (cron IS NOT NULL AND zone IS NOT NULL)), CHECK ((kind = 'hook' AND client = '*') OR (kind = 'cron' AND client <> '*')),
      CHECK (open = (client = '*')));
    CREATE TABLE d (kind text NOT NULL CHECK (kind IN ('x', 'y')), id int NOT NULL, PRIMARY KEY (kind, id), size int CHECK (size > 5 OR size IS NULL),
      flags bit(9) NOT NULL);
    CREATE TABLE f (name varchar(50) PRIMARY KEY CHECK (name ~ '^[a-z][a-z0-9-]*$'), email text NOT NULL CHECK (email ~* '^[^@ ]+@[^@ ]+[.][a-z]+$'),
      path text NOT NULL CHECK (path ~ '^[ufg](/[a-z0-9-]+){2,}$'));
    CREATE TABLE e (kind text NOT NULL, id int NOT NULL, FOREIGN KEY (kind, id) REFERENCES d (kind, id));""")
    with mp.Databases(dsn) as dbs:
        name = dbs.create("strict")
        mp.build_baseline(dsn, name, [base])
        with mp.connect(dsn, name) as c:
            seeded, notes = mp.seed(c, 1000, {})
    assert not notes and min(seeded.values()) > 100, (seeded, notes)


def test_generator_finds_parents_that_exist(dsn, tmp):
    """Rules that drop different rows from each parent must not leave the child empty, and a table that stays empty is reported."""
    base, new = Path(tmp) / "parents.sql", Path(tmp) / "touch.sql"
    base.write_text("""
    CREATE TABLE a (id uuid PRIMARY KEY, n int NOT NULL CHECK (n % 2 = 0));
    CREATE TABLE b (id uuid PRIMARY KEY, n int NOT NULL CHECK (n % 2 = 1));
    CREATE TABLE c (id uuid PRIMARY KEY, a uuid NOT NULL REFERENCES a, b uuid NOT NULL REFERENCES b);
    CREATE TABLE d (c uuid NOT NULL UNIQUE REFERENCES c, a uuid NOT NULL REFERENCES a, b uuid NOT NULL REFERENCES b);
    CREATE TABLE odd (id int NOT NULL CHECK (id = 5 AND id = 6));""")
    new.write_text(SAFE + "ALTER TABLE odd ADD x int;\nUPDATE d SET a = a;")
    with mp.Databases(dsn) as dbs:
        name = dbs.create("parents")
        mp.build_baseline(dsn, name, [base])
        with mp.connect(dsn, name) as c:
            seeded, _ = mp.seed(c, 1000, {})
    assert min(n for t, n in seeded.items() if t != "public.odd") > 300, seeded
    findings, _ = mp.check(dsn, [base], [new])
    assert [f.code for f in findings] == ["untested"] and "public.odd," in findings[0].message and "public.d" not in findings[0].message, findings


def test_live(dsn, tmp):
    """stats and drift read a live database without changing it."""
    base = Path(tmp) / "base.sql"
    base.write_text(BASE)
    with mp.Databases(dsn) as dbs:
        name = dbs.create("live")
        mp.build_baseline(dsn, name, [base])
        with mp.connect(dsn, name) as c:
            mp.seed(c, 1000, {})
        url = mp.psycopg.conninfo.make_conninfo(dsn, dbname=name)
        stats = mp.collect_stats(url)
        assert stats["public.customers"]["rows"] == 1000 and stats["public.customers"]["columns"]["email"]["n_distinct"] == -1
        args = ["drift", url, "--base", str(base), "--server", dsn]
        assert mp.main(args) == 0
        with mp.connect(dsn, name) as c:
            c.execute("ALTER TABLE customers ALTER city SET DEFAULT 'x'; DROP INDEX customers_name")
        assert mp.main(args) == 1


def test_leaves_nothing_behind(dsn):
    with mp.connect(dsn) as c:
        assert c.execute("SELECT count(*) FROM pg_database WHERE datname LIKE 'migproof%'").fetchone()[0] == 0


if __name__ == "__main__":
    test_split()
    with tempfile.TemporaryDirectory() as t:
        test_order(t)
        test_slow_empty_run_does_not_hide_a_lock()
        test_layouts(t)
    with mp.server(os.environ.get("MIGPROOF_TEST_IMAGE", "postgres:17"), os.environ.get("MIGPROOF_TEST_SERVER")) as dsn, tempfile.TemporaryDirectory() as t:
        test_check(dsn, t)
        test_stats_make_data_realistic(dsn, t)
        test_live(dsn, t)
        test_generator_fills_strict_tables(dsn, t)
        test_generator_finds_parents_that_exist(dsn, t)
        test_action(dsn, t)
        test_leaves_nothing_behind(dsn)
        json.loads(mp.report([mp.Finding("error", "x", "f", "a|b\nc")], ["n"], "json"))
        assert "a\\|b<br>c" in mp.report([mp.Finding("error", "x", "f", "a|b\nc")], [], "markdown")
    print("all tests passed")
