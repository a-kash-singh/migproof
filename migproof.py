"""Run a PostgreSQL migration against hostile, production-sized data before you merge it.

Everything runs in databases this tool creates on a throwaway server and drops again.
A database passed to `stats` or `drift` is only read, in a read-only transaction.
"""
import argparse
import contextlib
import json
import re
import secrets
import subprocess
import sys
import threading
import time
from collections import namedtuple
from pathlib import Path

import psycopg
from psycopg import sql

BLOCKS = {
    "AccessExclusiveLock": "reads and writes",
    "ExclusiveLock": "writes",
    "ShareRowExclusiveLock": "writes",
    "ShareLock": "writes",
}
STRENGTH = ["ShareLock", "ShareRowExclusiveLock", "ExclusiveLock", "AccessExclusiveLock"]
USER_SCHEMAS = "n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'"

Finding = namedtuple("Finding", "level code file message")
Migration = namedtuple("Migration", "name up down in_tx allow")


# ---------------------------------------------------------------- reading SQL


def split_sql(text):
    """Split a script into statements, respecting quotes, dollar quotes and comments."""
    out, start, i, n, depth = [], 0, 0, len(text), 0
    has_code = False

    def push(end):
        nonlocal has_code
        if has_code:
            out.append(text[start:end].strip())
        has_code = False

    while i < n:
        c = text[i]
        if text.startswith("--", i):
            i = (text.find("\n", i) + 1) or n
            continue
        if text.startswith("/*", i):
            level, i = 1, i + 2
            while i < n and level:
                if text.startswith("/*", i):
                    level, i = level + 1, i + 2
                elif text.startswith("*/", i):
                    level, i = level - 1, i + 2
                else:
                    i += 1
            continue
        if c == "\\" and not has_code:  # psql command, such as \restrict from pg_dump
            i = (text.find("\n", i) + 1) or n
            start = i
            continue
        if c in "'\"":
            escapes = c == "'" and re.search(r"(?<![\w$])[eE]$", text[max(0, i - 2):i])
            i += 1
            while i < n:
                if escapes and text[i] == "\\":
                    i += 2
                elif text[i] == c:
                    if text.startswith(c * 2, i):
                        i += 2
                    else:
                        break
                else:
                    i += 1
            i, has_code = i + 1, True
            continue
        if c == "$" and not (i and re.match(r"[\w$]", text[i - 1])):
            tag = re.match(r"\$([A-Za-z_]\w*)?\$", text[i:])
            if tag:
                end = text.find(tag[0], i + len(tag[0]))
                i, has_code = (n if end < 0 else end + len(tag[0])), True
                continue
        if c.isalpha() or c == "_":
            # The body of a SQL-standard function holds semicolons: BEGIN ATOMIC ... END.
            word = re.match(r"[\w$]+", text[i:])[0]
            upper = word.upper()
            if upper == "BEGIN" and re.match(r"BEGIN\s+ATOMIC\b", text[i:], re.I):
                depth += 1
            elif depth and upper == "CASE":
                depth += 1
            elif depth and upper == "END":
                depth -= 1
            i, has_code = i + len(word), True
            continue
        if c == ";" and not depth:
            push(i)
            i += 1
            start = i
            continue
        has_code = has_code or not c.isspace()
        i += 1
    push(n)
    return out


def parse_migration(path):
    """Read one file, understanding goose, dbmate, *.up.sql / *.down.sql and */up.sql / */down.sql layouts."""
    path = Path(path)
    text = path.read_text()
    up, down = text, None
    marker = re.search(r"^--\s*(\+goose\s+Down|migrate:down)\b.*$", text, re.M | re.I)
    if marker:
        up, down = text[: marker.start()], text[marker.end():]
    elif path.name.endswith(".up.sql") or path.name == "up.sql":
        pair = path.with_name(path.name[: -len("up.sql")] + "down.sql")
        down = pair.read_text() if pair.exists() else None
    no_tx = re.search(r"^--\s*(\+goose\s+NO\s+TRANSACTION|migrate:up\s.*transaction:false)", text, re.M | re.I)
    statements = split_sql(up)
    own_tx = any(re.match(r"\s*(BEGIN|START\s+TRANSACTION)\b", strip_comments(s), re.I) for s in statements)
    name = path.parent.name + "/" + path.name if path.name in ("migration.sql", "up.sql") else path.name
    allow = set(re.findall(r"^--\s*migproof:\s*allow\s+([\w-]+)", text, re.M))
    # Recent Prisma sends each statement on its own, which files that build an index concurrently rely on.
    if path.name == "migration.sql" and any(re.match(r"CREATE\s+(UNIQUE\s+)?INDEX\s+CONCURRENTLY\b", strip_comments(s), re.I) for s in statements):
        no_tx = True
    # A file with a single statement is not wrapped in a transaction by any common runner
    # in a way that matters, and CREATE INDEX CONCURRENTLY relies on that.
    return Migration(name, statements, down and split_sql(down), not (no_tx or own_tx or len(statements) == 1), allow)


def strip_comments(statement):
    return re.sub(r"--[^\n]*\n?|/\*.*?\*/", " ", statement, flags=re.S).strip()


def migration_files(path):
    path = Path(path)
    if path.is_file():
        return [path]
    files = [p for p in path.rglob("*.sql") if not p.name.endswith(".down.sql") and p.name != "down.sql"]
    if not files:
        raise SystemExit(f"no .sql files in {path}")

    # Numbers compare as numbers: 2_x.sql comes before 10_x.sql.
    def key(p):
        return [(0, int(t), "") if t.isdigit() else (1, 0, t) for t in re.split(r"(\d+)", str(p.relative_to(path)))]

    prisma = [p for p in files if p.name == "migration.sql"]
    if prisma:  # Prisma sorts its directories by name and ignores other files
        return sorted(prisma)
    return sorted(files, key=key)


def short(statement, limit=90):
    one_line = " ".join(strip_comments(statement).split())
    return one_line if len(one_line) <= limit else one_line[: limit - 3] + "..."


# ------------------------------------------------------------ throwaway server


@contextlib.contextmanager
def server(image, url=None):
    """Yield a connection string for a server where databases can be created."""
    if url:
        yield url
        return
    password = secrets.token_hex(16)
    try:
        cid = subprocess.run(
            ["docker", "run", "-d", "--rm", "-e", f"POSTGRES_PASSWORD={password}", "-p", "127.0.0.1::5432", image],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
    except FileNotFoundError:
        raise SystemExit("docker not found: install it, or pass --server with a throwaway PostgreSQL")
    except subprocess.CalledProcessError as e:
        raise SystemExit(f"docker could not start {image}: {e.stderr.strip()}")
    try:
        port = subprocess.run(["docker", "port", cid, "5432/tcp"], check=True, capture_output=True, text=True)
        port = port.stdout.split()[0].rsplit(":", 1)[1]
        dsn = f"host=127.0.0.1 port={port} user=postgres password={password} dbname=postgres"
        for attempt in range(120):
            try:
                psycopg.connect(dsn, connect_timeout=2).close()
                break
            except psycopg.OperationalError:
                if attempt == 119:
                    raise SystemExit(f"{image} did not become ready")
                time.sleep(0.25)
        yield dsn
    finally:
        subprocess.run(["docker", "rm", "-f", cid], capture_output=True)


def connect(dsn, dbname=None, **kw):
    kw.setdefault("autocommit", True)
    return psycopg.connect(dsn, **({"dbname": dbname} if dbname else {}), **kw)


class Databases:
    """Creates databases with random names and drops exactly those."""

    def __init__(self, dsn):
        self.dsn, self.prefix, self.names = dsn, "migproof_" + secrets.token_hex(4), []

    def create(self, label, template=None):
        name = f"{self.prefix}_{label}"
        with connect(self.dsn) as c:
            c.execute(sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                sql.Identifier(name), sql.Identifier(template or "template0")))
        self.names.append(name)
        return name

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        with connect(self.dsn) as c:
            for name in self.names:
                c.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


def run_script(conn, statements, where):
    for statement in statements:
        try:
            conn.execute(statement)
        except psycopg.Error as e:
            raise SystemExit(f"{where}: {str(e).strip()}\n  in: {short(statement)}")


def build_baseline(dsn, dbname, files):
    for f in files:
        with connect(dsn, dbname) as c:  # a new session per file: pg_dump output changes search_path
            m = parse_migration(f)
            with c.transaction() if m.in_tx else contextlib.nullcontext():
                run_script(c, m.up, f"baseline {f}")


# --------------------------------------------------------------- hostile data


def catalog(conn):
    """Tables with the facts the generator needs."""
    tables = {}
    for oid, name, col, num, typ, base, mod, notnull, gen, labels in conn.execute(f"""
        SELECT c.oid, format('%I.%I', n.nspname, c.relname), a.attname, a.attnum::int,
               format_type(t.oid, NULL), COALESCE(NULLIF(t.typbasetype, 0), t.oid)::regtype::text,
               CASE WHEN t.typtype = 'd' THEN t.typtypmod ELSE a.atttypmod END,
               a.attnotnull OR t.typnotnull, a.attgenerated <> '',
               (SELECT array_agg(enumlabel ORDER BY enumsortorder) FROM pg_enum
                WHERE enumtypid = CASE WHEN t.typcategory = 'A' THEN t.typelem ELSE COALESCE(NULLIF(t.typbasetype, 0), t.oid) END)
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
        JOIN pg_type t ON t.oid = a.atttypid
        WHERE c.relkind IN ('r', 'p') AND NOT c.relispartition AND {USER_SCHEMAS}
          AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = c.oid AND d.deptype = 'e')
        ORDER BY c.oid, a.attnum"""):
        t = tables.setdefault(oid, {"name": name, "cols": {}, "fks": [], "checks": [], "unique": set()})
        t["cols"][num] = {"name": col, "type": typ, "base": base, "mod": mod, "notnull": notnull,
                          "gen": gen, "labels": labels}
    for rel, kind, key, ref, refkey, expr in conn.execute("""
        SELECT conrelid, contype, conkey::int[], confrelid, confkey::int[], pg_get_expr(conbin, conrelid)
        FROM pg_constraint WHERE conrelid <> 0 AND conparentid = 0"""):
        if rel not in tables:
            continue
        if kind == "f":
            tables[rel]["fks"].append((key, ref, refkey))
        elif kind == "c":
            tables[rel]["checks"].append((set(key or []), expr))
        elif kind in "pux":
            tables[rel]["unique"].update(key)
    # Unique indexes, including the columns inside expressions such as lower(email).
    for rel, cols in conn.execute("""
        SELECT i.indrelid, array_agg(DISTINCT d.refobjsubid::int)
        FROM pg_index i JOIN pg_depend d ON d.objid = i.indexrelid AND d.refobjid = i.indrelid AND d.refobjsubid > 0
        WHERE i.indisunique GROUP BY 1"""):
        if rel in tables:
            tables[rel]["unique"].update(cols)
    return tables


def generator(tables, rows, stats):
    """Return value(table oid, attnum, row expression) giving SQL for that cell.

    A cell is a function of its row number alone, so a foreign key is written by asking for
    the parent's cell.
    """
    for t in tables.values():
        # The key with most columns decides: (project, plan_id) also fixes project.
        t["fks"].sort(key=lambda fk: -len(fk[0]))
        # Keys that share a column must pick the same row number, so they are grouped.
        t["one_to_one"] = set()
        for key, *_ in t["fks"]:
            group = set(key)
            for _ in t["fks"]:
                group |= {k for other, *_ in t["fks"] if group & set(other) for k in other}
            if group & t["unique"]:
                t["one_to_one"] |= group
    referenced = {(ref, k) for t in tables.values() for _, ref, refkey in t["fks"] for k in refkey}

    # Another random number for every row, attempt and column.
    dice = lambda seed: f"(hashint8extended(g::bigint * 64 + k, {seed}) & 1048575)"

    def value(oid, num, g, seen=(), attempt=None):
        t, col = tables[oid], tables[oid]["cols"][num]
        known = stats.get(t["name"], {}).get("columns", {}).get(col["name"], {})
        unique = num in t["unique"] or known.get("n_distinct") == -1
        nullable = not col["notnull"] and (oid, num) not in referenced and known.get("null_frac") != 0
        expr = None
        for key, ref, refkey in t["fks"]:
            if num in key and ref in tables:
                parent = max(rows.get(ref, 0), 1)
                if (oid, num) in seen:  # keys that reference each other
                    return f"NULL::{col['base']}"
                if num in t["one_to_one"]:
                    row = f"((({g}) - 1) % {parent} + 1)"
                else:
                    row = f"((({g})::bigint * 7919) % {parent} + 1)"
                expr = value(ref, refkey[key.index(num)], row, (*seen, (oid, num)))
                break
        if expr is None:
            options = literals(t, num, unique)
            if attempt and (oid, num) not in referenced:
                plain = scalar(col, g, True) if unique else scalar(col, dice(num + 5000), False)
                options = [*options, *shapes(t, num, g), *([plain] if plain else [])]
                expr = choose(options, dice(num)) if options else None
            else:
                expr = choose(options, f"({g})") if options else scalar(col, g, unique)
        if expr is None:
            return None if col["notnull"] else f"NULL::{col['base']}"
        # Unquoted, bit means bit(1).
        expr = f"({expr})::" + ('"bit"' if col["base"] == "bit" else col["base"])
        if nullable and attempt and any(num in key for key, _ in t["checks"]):
            return f"CASE WHEN {dice(-num)} % 2 = 0 THEN NULL ELSE {expr} END"
        return f"CASE WHEN ({g}) % 10 = 0 THEN NULL ELSE {expr} END" if nullable else expr

    return value


def shapes(table, num, g):
    """Common formats, for a text column with a pattern check: a name, an email address, a path and a URL."""
    if table["cols"][num]["base"] not in ("text", "character varying", "citext") or not any(num in k and "~" in e for k, e in table["checks"]):
        return []
    return [f"'a' || ({g})", f"'a' || ({g}) || '@b.co'", f"'u/a' || ({g}) || '/b'", f"'https://b.co/' || ({g})"]


def literals(table, num, unique=False):
    """The values that the CHECK constraints of a column mention, as SQL, when they fit its type.

    For a unique column only a list of allowed values counts."""
    base, out = table["cols"][num]["base"], []
    for key, expr in table["checks"]:
        if num not in key or unique and "= ANY (" not in expr:
            continue
        if base in ("text", "character varying", "character", "citext"):
            out += [f"'{x}'" for x in re.findall(r"'((?:[^']|'')*)'::(?:text|character varying|bpchar)", expr)]
        elif base in ("json", "jsonb"):
            out += ["'[]'"] if "'array'" in expr else []
        elif base in ("smallint", "integer", "bigint", "numeric", "real", "double precision"):
            numbers = re.findall(r"(?<![\w.'])\d+(?:\.\d+)?", re.sub(r"'(\d+(?:\.\d+)?)'::", r" \1 ", expr))
            around = {float(n) + d for n in numbers for d in (-1, 0, 1)}
            out += [str(int(x) if x == int(x) else x) for x in sorted(around)]
    return list(dict.fromkeys(out))


def choose(options, n):
    return f"CASE {n} % {len(options)} " + " ".join(f"WHEN {i} THEN {x}" for i, x in enumerate(options)) + " END"


def scalar(col, g, unique):
    base, mod, g = col["base"], col["mod"], f"({g})"
    if base.endswith("[]"):
        inner = scalar({**col, "base": base[:-2]}, g, unique)
        return inner and f"ARRAY[{inner}]::{base}"
    if col["labels"]:
        labels = ", ".join("'" + x.replace("'", "''") + "'" for x in col["labels"])
        return f"(ARRAY[{labels}])[1 + {g} % {len(col['labels'])}]"
    limits = {"smallint": 2**15 - 1, "integer": 2**31 - 1, "bigint": 2**63 - 1}
    if base in limits:
        return g if unique else (
            f"CASE {g} % 97 WHEN 1 THEN {limits[base]} WHEN 2 THEN -1 WHEN 3 THEN 0 ELSE ({g}::bigint * 7919) % 1000 END")
    if base == "numeric":
        if mod < 4:
            return f"{g} + 0.123456789"
        precision, scale = ((mod - 4) >> 16) & 0xFFFF, (mod - 4) & 0x7FF
        scale = scale - 0x800 if scale >= 0x400 else scale
        if scale < 0 or scale > precision:
            return "0"
        # Every digit of the scale is used, so a narrower scale rounds.
        whole = f"{g} % {10 ** min(precision - scale, 18)}"
        value = f"{whole} + (({g}::bigint * 7919) % {10 ** min(scale, 9)})::numeric / {10 ** min(scale, 9)}" if scale else whole
        # The largest value rounds up out of range when the scale shrinks.
        largest = "9" * (precision - scale) + "." + "9" * scale
        return value if unique else f"CASE {g} % 97 WHEN 1 THEN {largest} WHEN 2 THEN -{largest} ELSE {value} END"
    if base in ("real", "double precision"):
        return f"{g} / 7.0"
    if base in ("text", "character varying", "character", "citext", "name", "bpchar"):
        width = mod - 4 if mod >= 4 else (63 if base == "name" else 300)
        if unique:
            return f"left({g}::text || '-' || md5({g}::text), {width})"
        # Empty, repeated, non-ASCII and full-width values.
        return (f"CASE {g} % 11 WHEN 1 THEN '' WHEN 2 THEN left('Value', {width}) WHEN 3 THEN left('value', {width}) "
                f"WHEN 4 THEN left(U&'\\00E9\\4E2D\\00DF', {width}) WHEN 5 THEN rpad('x', {width}, 'y') "
                f"ELSE left(md5(({g} % 1000)::text), {width}) END")
    simple = {
        "boolean": f"{g} % 2 = 0",
        "uuid": f"md5({g}::text)::uuid",
        "date": f"date '2020-01-01' + ({g} % 2000)::int",
        "timestamp without time zone": f"timestamp '2020-01-01 00:00:00.123456' + {g} * interval '1 minute'",
        "timestamp with time zone": f"timestamptz '2020-01-01 00:00:00.123456+00' + {g} * interval '1 minute'",
        "time without time zone": f"time '00:00' + ({g} % 1440) * interval '1 minute'",
        "interval": f"{g} * interval '1 second'",
        # A NOT NULL column still takes a JSON null and an empty object.
        **{t: f"CASE {g} % 11 WHEN 1 THEN 'null' WHEN 2 THEN '{{}}' ELSE {t}_build_object('id', {g}) END" for t in ("json", "jsonb")},
        "bytea": f"decode(md5({g}::text), 'hex')",
        "inet": f"inet '10.0.0.0' + ({g} % 16777216)",
        "cidr": f"(inet '10.0.0.0' + ({g} % 16777216))::cidr",
        "tsvector": f"to_tsvector('simple', {g}::text)",
        "bigserial": g,
        "oid": g,
        "bit": f"({g} % 2147483647)::int::bit({max(mod, 1)})",
        "bit varying": f"({g} % 2147483647)::int::bit(32)::bit varying({mod if mod > 0 else 32})",
    }
    return simple.get(base)


def adopt(conn, child, parent, pairs):
    """Point rows whose parent was not created at a parent that exists. Rows that can not move stay as they are."""
    match = " AND ".join(f"p.{y} = c.{x}" for x, y in pairs)
    filled = " AND ".join(f"c.{x} IS NOT NULL" for x, _ in pairs)
    free = f"AND NOT EXISTS (SELECT 1 FROM {child} c WHERE {match})"
    # Several rows may share a parent, unless a unique key forbids it.
    for unused, turn in (("", "(r.n - 1) % (SELECT count(*) FROM p) + 1"), (free, "r.n")):
        try:
            with conn.transaction():
                conn.execute(f"""
                    WITH p AS MATERIALIZED (SELECT {', '.join(f'{y} AS k{i}' for i, (_, y) in enumerate(pairs))}, row_number() OVER () AS n
                               FROM {parent} p WHERE {' AND '.join(f'{y} IS NOT NULL' for _, y in pairs)} {unused}),
                         r AS MATERIALIZED (SELECT c.tableoid AS t, c.ctid AS id, row_number() OVER () AS n FROM {child} c
                               WHERE {filled} AND NOT EXISTS (SELECT 1 FROM {parent} p WHERE {match}))
                    UPDATE {child} c SET {', '.join(f'{x} = p.k{i}' for i, (x, _) in enumerate(pairs))}
                    FROM r JOIN p ON p.n = {turn} WHERE c.tableoid = r.t AND c.ctid = r.id""")
            return
        except psycopg.errors.UniqueViolation:
            continue
        except psycopg.Error:
            return


def seed(conn, wanted, stats):
    """Fill every table. Returns ({table: rows}, [notes about tables left empty])."""
    tables = catalog(conn)
    rows = {}
    for oid, t in tables.items():
        production = stats.get(t["name"], {}).get("rows")
        rows[oid] = min(wanted, production) if production is not None else wanted
        # A unique smallint cannot take more rows than it has values.
        if any(t["cols"][k]["base"] == "smallint" for k in t["unique"]):
            rows[oid] = min(rows[oid], 2**15 - 1)
    value = generator(tables, rows, stats)
    empty = {}  # {table: reason}
    conn.execute("SET session_replication_role = replica")  # no triggers or FK checks while loading
    for oid, t in tables.items():
        if not rows[oid]:
            continue
        cols = {k: c for k, c in t["cols"].items() if not c["gen"]}
        exprs = {k: value(oid, k, "g") for k in cols}
        missing = [cols[k]["name"] for k, e in exprs.items() if e is None]
        reason = f"no generator for column {', '.join(missing)}" if missing else None
        if not reason and cols:
            names = ", ".join(quote(c["name"]) for c in cols.values())
            picked = lambda exprs: ", ".join(f"{exprs[k]} AS {quote(c['name'])}" for k, c in cols.items())
            generated = {k for k, c in t["cols"].items() if c["gen"]}
            checks = [f"({e}) IS NOT FALSE" for key, e in t["checks"] if not key & generated]
            where = " WHERE " + " AND ".join(checks) if checks else ""
            insert = f"INSERT INTO {t['name']} ({names}) OVERRIDING SYSTEM VALUE SELECT {names} FROM "
            series, count = f"generate_series(1, {rows[oid]}) g", 0
            try:
                count = conn.execute(f"{insert} (SELECT {picked(exprs)} FROM {series}) s{where} ON CONFLICT DO NOTHING").rowcount
            except psycopg.Error as e:
                reason = str(e).splitlines()[0]
            if checks and count < rows[oid] / 2:  # rules that tie columns together: try random combinations for every row
                tries = picked({k: value(oid, k, "g", attempt="k") for k in cols})
                try:
                    with conn.transaction():
                        conn.execute(f"DELETE FROM {t['name']}")
                        again = conn.execute(f"{insert} {series} CROSS JOIN LATERAL (SELECT * FROM (SELECT {tries} FROM generate_series(1, 60) k) x"
                                             f"{where} LIMIT 1) s ON CONFLICT DO NOTHING").rowcount
                        if again <= count:
                            raise psycopg.Rollback
                except psycopg.Error as e:
                    reason = reason or str(e).splitlines()[0]
        if not conn.execute(f"SELECT count(*) FROM {t['name']}").fetchone()[0]:
            empty[t["name"]] = reason or "no generated row passes the CHECK constraints"
    for _ in range(3):  # a new parent can change a value that other rows refer to
        for t in tables.values():
            for key, ref, refkey in t["fks"]:
                if ref in tables:
                    a, b = t["cols"], tables[ref]["cols"]
                    adopt(conn, t["name"], tables[ref]["name"], [(quote(a[x]["name"]), quote(b[y]["name"])) for x, y in zip(key, refkey)])
    deleted = 1
    while deleted:  # a row whose parent was not created would be data the schema forbids
        deleted = 0
        for oid, t in tables.items():
            for key, ref, refkey in t["fks"]:
                if ref in tables:
                    a, b = t["cols"], tables[ref]["cols"]
                    pairs = [(quote(a[x]["name"]), quote(b[y]["name"])) for x, y in zip(key, refkey)]
                    deleted += conn.execute(
                        f"DELETE FROM {t['name']} c WHERE {' AND '.join(f'c.{x} IS NOT NULL' for x, _ in pairs)} AND NOT EXISTS "
                        f"(SELECT 1 FROM {tables[ref]['name']} p WHERE {' AND '.join(f'p.{y} = c.{x}' for x, y in pairs)})").rowcount
    for table, col, seq in conn.execute("""
        SELECT d.refobjid::regclass::text, a.attname, d.objid::regclass::text
        FROM pg_depend d JOIN pg_class s ON s.oid = d.objid AND s.relkind = 'S'
        JOIN pg_attribute a ON a.attrelid = d.refobjid AND a.attnum = d.refobjsubid
        WHERE d.deptype IN ('a', 'i')""").fetchall():
        conn.execute(f"SELECT setval('{seq.replace(chr(39), chr(39) * 2)}', max({quote(col)})) FROM {table} HAVING max({quote(col)}) > 0")
    conn.execute("RESET session_replication_role")
    conn.execute("ANALYZE")
    seeded = {t["name"]: conn.execute(f"SELECT count(*) FROM {t['name']}").fetchone()[0] for t in tables.values()}
    for name, count in seeded.items():
        if not count and name not in empty and stats.get(name, {}).get("rows") != 0:
            empty[name] = "no generated row has all its parents"
    notes = []
    for reason in dict.fromkeys(empty.values()):
        names = [n for n, r in empty.items() if r == reason]
        notes.append(f"tested empty, {reason}: {listing(names)}")
    return seeded, notes


def listing(names, limit=8):
    return ", ".join(names[:limit]) + (f" and {len(names) - limit} more" if len(names) > limit else "")


def quote(name):
    return '"' + name.replace('"', '""') + '"'


# ------------------------------------------------------------- schema snapshot


def schema_of(conn):
    """{(kind, name): definition} for everything a migration usually changes."""
    conn.execute("SET search_path = ''")
    parts = {
        "table": f"""SELECT format('%I.%I', n.nspname, c.relname),
                concat_ws(' ', c.relkind, c.relpersistence, c.relrowsecurity, c.relforcerowsecurity, c.reloptions::text,
                          pg_get_partkeydef(c.oid), pg_get_expr(c.relpartbound, c.oid))
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind IN ('r', 'p') AND {{ext:c}}""",
        "column": f"""SELECT format('%I.%I.%I', n.nspname, c.relname, a.attname),
                concat_ws(' ', format_type(a.atttypid, a.atttypmod), CASE WHEN a.attnotnull THEN 'NOT NULL' END,
                          'DEFAULT ' || pg_get_expr(d.adbin, d.adrelid), NULLIF(a.attidentity, ''), NULLIF(a.attgenerated, ''),
                          (SELECT 'COLLATE ' || collname FROM pg_collation WHERE oid = a.attcollation AND collname <> 'default'))
            FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace
            LEFT JOIN pg_attrdef d ON d.adrelid = c.oid AND d.adnum = a.attnum
            WHERE c.relkind IN ('r', 'p') AND a.attnum > 0 AND NOT a.attisdropped AND {{ext:c}}""",
        "constraint": f"""SELECT format('%s: %I', COALESCE(NULLIF(k.conrelid, 0)::regclass::text, k.contypid::regtype::text), k.conname),
                pg_get_constraintdef(k.oid)
            FROM pg_constraint k JOIN pg_namespace n ON n.oid = k.connamespace WHERE k.contype <> 'n' AND {{ext:k}}""",
        "index": f"""SELECT format('%I.%I', n.nspname, c.relname),
                pg_get_indexdef(c.oid) || CASE WHEN i.indisvalid THEN '' ELSE ' INVALID' END
            FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid JOIN pg_namespace n ON n.oid = c.relnamespace WHERE {{ext:c}}""",
        "view": f"""SELECT format('%I.%I', n.nspname, c.relname), pg_get_viewdef(c.oid)
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind IN ('v', 'm') AND {{ext:c}}""",
        "sequence": f"""SELECT format('%I.%I', n.nspname, c.relname),
                concat_ws(' ', s.seqtypid::regtype, s.seqstart, s.seqincrement, s.seqmin, s.seqmax, s.seqcache, s.seqcycle)
            FROM pg_sequence s JOIN pg_class c ON c.oid = s.seqrelid JOIN pg_namespace n ON n.oid = c.relnamespace WHERE {{ext:c}}""",
        "function": f"""SELECT p.oid::regprocedure::text, pg_get_functiondef(p.oid)
            FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE p.prokind <> 'a' AND {{ext:p}}""",
        "trigger": f"""SELECT format('%I.%I: %I', n.nspname, c.relname, t.tgname), pg_get_triggerdef(t.oid) || ' ' || t.tgenabled::text
            FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE NOT t.tgisinternal AND {{ext:c}}""",
        "enum": f"""SELECT format('%I.%I', n.nspname, t.typname),
                (SELECT string_agg(quote_literal(enumlabel), ', ' ORDER BY enumsortorder) FROM pg_enum WHERE enumtypid = t.oid)
            FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace WHERE t.typtype = 'e' AND {{ext:t}}""",
        "policy": f"""SELECT format('%I.%I: %I', n.nspname, c.relname, p.polname),
                concat_ws(' ', p.polcmd, p.polpermissive, p.polroles::regrole[]::text, pg_get_expr(p.polqual, c.oid), pg_get_expr(p.polwithcheck, c.oid))
            FROM pg_policy p JOIN pg_class c ON c.oid = p.polrelid JOIN pg_namespace n ON n.oid = c.relnamespace WHERE {{ext:c}}""",
        "extension": "SELECT extname, '' FROM pg_extension WHERE extname <> 'plpgsql'",
    }
    out = {}
    for kind, query in parts.items():
        query = re.sub(r"\{ext:(\w+)\}", lambda m: f"{USER_SCHEMAS} AND NOT EXISTS (SELECT 1 FROM pg_depend x "
                       f"WHERE x.objid = {m[1]}.oid AND x.deptype = 'e')", query)
        out.update({(kind, name): definition for name, definition in conn.execute(query)})
    conn.execute("RESET search_path")
    return out


def schema_diff(want, got):
    lines = []
    for key in sorted(want.keys() | got.keys()):
        kind, name = key
        if key not in got:
            lines.append(f"missing {kind} {name}")
        elif key not in want:
            lines.append(f"extra {kind} {name}")
        elif want[key] != got[key]:
            a, b = " ".join((want[key] or "").split()), " ".join((got[key] or "").split())
            lines.append(f"{kind} {name} differs" + (f": {a} -> {b}" if len(a + b) < 160 else ""))
    return lines


# --------------------------------------------------------------------- running


def views(conn):
    return {name for name, in conn.execute(f"""SELECT format('%I.%I', n.nspname, c.relname) FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind IN ('v', 'm') AND {USER_SCHEMAS}
        AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = c.oid AND d.deptype = 'e')""")}


def relations(conn):
    return {oid: (name, node) for oid, name, node in conn.execute(f"""
        SELECT c.oid::bigint, format('%I.%I', n.nspname, c.relname), pg_relation_filenode(c.oid)::bigint
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relkind IN ('r', 'p', 'm') AND {USER_SCHEMAS}""")}


LOCKS = "SELECT relation::bigint, mode FROM pg_locks WHERE pid = %s AND granted AND locktype = 'relation'"
SCANS = "SELECT relid::bigint, seq_tup_read FROM pg_stat_xact_all_tables"


class LockSampler(threading.Thread):
    """Watches the locks of another session, for statements that commit on their own."""

    def __init__(self, conn, pid):
        super().__init__(daemon=True)
        self.conn, self.pid, self.seen, self.done = conn, pid, set(), threading.Event()

    def run(self):
        while not self.done.is_set():
            self.seen.update(self.conn.execute(LOCKS, (self.pid,)).fetchall())
            self.done.wait(0.002)


def run_migration(dsn, dbname, migration):
    """Run one migration. Returns ([step], (statement, message, exception) or None)."""
    steps = []
    with connect(dsn, dbname) as conn, connect(dsn, dbname) as watcher:
        pid = conn.info.backend_pid
        open_tx = lambda: conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE
        before = relations(conn)
        if migration.in_tx:
            conn.execute("BEGIN")
        for statement in migration.up:
            # Locks can only be read while the transaction that took them is open, so a
            # statement that would commit on its own gets a transaction here.
            wrapped = not open_tx() and not re.match(r"(BEGIN|START|COMMIT|END|ROLLBACK)\b", strip_comments(statement), re.I)
            if wrapped:
                conn.execute("BEGIN")
            nodes = relations(conn)
            scans = dict(conn.execute(SCANS).fetchall()) if open_tx() else {}
            held = set(conn.execute(LOCKS, (pid,)).fetchall()) if open_tx() else set()
            sampler, start = None, time.perf_counter()
            try:
                try:
                    conn.execute(statement)
                except (psycopg.errors.ActiveSqlTransaction, psycopg.errors.InvalidTransactionTermination):
                    if not wrapped:
                        raise
                    conn.execute("ROLLBACK")  # CREATE INDEX CONCURRENTLY, VACUUM, a procedure that commits
                    wrapped, sampler = False, LockSampler(watcher, pid)
                    sampler.start()
                    start = time.perf_counter()
                    conn.execute(statement)
                ms = (time.perf_counter() - start) * 1000
                if open_tx():
                    locks = set(conn.execute(LOCKS, (pid,)).fetchall()) - held
                    scanned = {o for o, n in conn.execute(SCANS) if n > scans.get(o, 0)}
                if wrapped:
                    start = time.perf_counter()
                    conn.execute("COMMIT")
                    ms += (time.perf_counter() - start) * 1000
            except psycopg.Error as e:
                return steps, (statement, str(e).strip().splitlines()[0], e)
            finally:
                if sampler:
                    sampler.done.set()
                    sampler.join()
            if sampler:
                locks, scanned = sampler.seen, {o for o, _ in sampler.seen}
            elif not open_tx() and not wrapped:  # COMMIT or ROLLBACK
                locks, scanned = set(), set()
            now = relations(conn)
            rewritten = {o for o in nodes if o in now and now[o][1] != nodes[o][1]}
            steps.append({
                "sql": statement, "ms": ms, "in_tx": open_tx(),
                "locks": {(before[o][0], m) for o, m in locks if o in before and m in BLOCKS},
                "rewritten": {before[o][0] for o in rewritten if o in before},
                "scanned": {before[o][0] for o in scanned | rewritten if o in before},
                "lock_timeout": conn.execute("SHOW lock_timeout").fetchone()[0],
            })
        if open_tx():
            try:
                conn.execute("COMMIT")
            except psycopg.Error as e:  # deferred constraints are checked here
                return steps, ("COMMIT", str(e).strip().splitlines()[0], e)
    return steps, None


def added_foreign_key(conn, before, error):
    """(child, columns, parent, columns) of the violated key, with the table names from before the migration, or None.

    conn is the empty database, where the migration worked, so the key exists there."""
    if not isinstance(error, psycopg.errors.ForeignKeyViolation):
        return None
    d = error.diag
    row = conn.execute("""
        SELECT k.conrelid::bigint, k.conkey::int[], k.confrelid::bigint, k.confkey::int[]
        FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE k.contype = 'f' AND n.nspname = %s AND c.relname = %s AND k.conname = %s""",
                       (d.schema_name, d.table_name, d.constraint_name)).fetchone()
    if not row or row[0] not in before or row[2] not in before:
        return None
    return before[row[0]][0], row[1], before[row[2]][0], row[3]


def give_parents(conn, key):
    """Point rows that had no foreign key at real parents. Returns a query that finds such rows, or None if they must stay."""
    child, columns, parent, refs = key
    tables = {t["name"]: (oid, t["cols"]) for oid, t in catalog(conn).items()}
    if child not in tables or parent not in tables:
        return None
    (oid, a), (ref, b) = tables[child], tables[parent]
    if not (set(columns) <= a.keys() and set(refs) <= b.keys()):
        return None  # the migration adds the column, so it also chose the values
    if conn.execute("SELECT 1 FROM pg_constraint WHERE contype = 'f' AND convalidated AND conrelid = %s AND confrelid = %s "
                    "AND conkey::int[] = %s::int[] AND confkey::int[] = %s::int[]", (oid, ref, columns, refs)).fetchone():
        return None  # the rows were valid, so the migration broke them
    pairs = [(quote(a[x]["name"]), quote(b[y]["name"])) for x, y in zip(columns, refs)]
    filled = " AND ".join(f"c.{x} IS NOT NULL" for x, _ in pairs)
    orphans = (f"FROM {child} c WHERE {filled} AND NOT EXISTS "
               f"(SELECT 1 FROM {parent} p WHERE {' AND '.join(f'p.{y} = c.{x}' for x, y in pairs)})")
    try:
        try:
            changed = conn.execute(f"""
                WITH p AS (SELECT {', '.join(f'{y} AS k{i}' for i, (_, y) in enumerate(pairs))}, row_number() OVER () AS n FROM {parent}
                           WHERE {' AND '.join(f'{y} IS NOT NULL' for _, y in pairs)}),
                     r AS (SELECT c.tableoid AS t, c.ctid AS id, row_number() OVER () AS n FROM {child} c WHERE {filled})
                UPDATE {child} c SET {', '.join(f'{x} = p.k{i}' for i, (x, _) in enumerate(pairs))}
                FROM r JOIN p ON p.n = (r.n - 1) % (SELECT count(*) FROM p) + 1 WHERE c.tableoid = r.t AND c.ctid = r.id""").rowcount
        except psycopg.errors.UniqueViolation:  # one row per parent: keep the rows that have one
            conn.execute(f"DELETE {orphans}")
            changed = conn.execute(f"SELECT count(*) FROM {child} c WHERE {filled}").fetchone()[0]
        conn.execute("ANALYZE")
    except psycopg.Error:
        return None
    return f"SELECT count(*) {orphans}" if changed else None


def no_json_nulls(conn):
    """Replace every JSON null by an empty object."""
    for t in catalog(conn).values():
        for col in t["cols"].values():
            if col["base"] in ("json", "jsonb") and not col["gen"]:
                try:
                    conn.execute(f"UPDATE {t['name']} SET {quote(col['name'])} = '{{}}' WHERE {quote(col['name'])}::text = 'null'")
                except psycopg.Error:
                    pass  # a CHECK constraint or trigger wants something else


def data_summary(conn):
    """{table oid: (name, rows, {attnum: (column, type, non-null count, order-independent hash)})}."""
    out = {}
    for oid, t in catalog(conn).items():
        types = dict(conn.execute("SELECT attnum::int, format_type(atttypid, atttypmod) FROM pg_attribute WHERE attrelid = %s", (oid,)))
        cols = {}
        for num, c in t["cols"].items():
            col = quote(c["name"])
            cols[num] = (c["name"], types[num], *conn.execute(
                f"SELECT count({col}), COALESCE(sum(hashtextextended({col}::text, 0)::numeric), 0) FROM {t['name']}").fetchone())
        out[oid] = (t["name"], conn.execute(f"SELECT count(*) FROM {t['name']}").fetchone()[0], cols)
    return out


def data_problems(conn, before):
    """[(code, message)] from comparing the data with what was there before the migration."""
    out, tables_gone, columns_gone, rows_gone = [], [], [], []
    tables = dict(conn.execute("""SELECT c.oid, format('%I.%I', n.nspname, c.relname) FROM pg_class c
                                  JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind IN ('r', 'p')"""))
    renamed = "Code that is still running with the old name fails until it is deployed again"
    for oid, (old_name, count, cols) in before.items():
        name = tables.get(oid)
        if not name:
            if count:
                tables_gone.append(old_name)
            continue
        if name != old_name:
            out.append(("rename", f"table {old_name} is now {name}. {renamed}"))
        now = conn.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
        if now < count:
            rows_gone.append(f"{name} lost {count - now} of {count} test rows")
        columns = {n: (c, t) for n, c, t in conn.execute(
            "SELECT attnum::int, attname, format_type(atttypid, atttypmod) FROM pg_attribute WHERE attrelid = %s AND NOT attisdropped", (oid,))}
        for num, (old_col, old_type, filled, digest) in cols.items():
            if num not in columns:
                if filled:
                    columns_gone.append(f"{name}.{old_col}")
                continue
            col, new_type = columns[num]
            if col != old_col:
                out.append(("rename", f"column {name}.{old_col} is now {col}. {renamed}"))
            if new_type != old_type and now == count:
                ident = quote(col)
                try:  # cast back: a lossless change gives the old values again
                    same = conn.execute(
                        f"SELECT count({ident}) = %s AND COALESCE(sum(hashtextextended(({ident}::{old_type})::text, 0)::numeric), 0) = %s FROM {name}",
                        (filled, digest)).fetchone()[0]
                except psycopg.DataError:  # a new value does not even fit the old type
                    same = False
                except psycopg.Error:  # there is no cast back
                    continue
                if not same:
                    out.append(("data-loss", f"{name}.{col}: values change when {old_type} becomes {new_type} (rounded or cut)"))
    for kind, gone in (("table", tables_gone), ("column", columns_gone)):
        if gone:
            out.append(("data-loss", f"{kind} {gone[0]} is gone, and it can hold data" if len(gone) == 1 else
                        f"{len(gone)} {kind}s are gone, and they can hold data: {listing(gone, 20)}"))
    if rows_gone:
        out.append(("data-loss", listing(rows_gone, 20)))
    return out


def check_queries(conn, queries):
    """{query: (error or None, tables read with a sequential scan)}."""
    out = {}
    conn.execute("SET plan_cache_mode = force_generic_plan")  # plan without knowing the parameters

    def walk(node):
        if node["Node Type"] == "Seq Scan":
            yield f"{node['Schema']}.{node['Relation Name']}"
        for child in node.get("Plans", []):
            yield from walk(child)

    for q in queries:
        try:
            conn.execute(f"PREPARE migproof_q AS {q}")
            count = conn.execute("SELECT cardinality(parameter_types) FROM pg_prepared_statements WHERE name = 'migproof_q'").fetchone()[0]
            args = f"({', '.join(['NULL'] * count)})" if count else ""
            plan = conn.execute(f"EXPLAIN (VERBOSE, FORMAT JSON) EXECUTE migproof_q{args}").fetchone()[0]
            conn.execute("DEALLOCATE migproof_q")
            out[q] = (None, set(walk(plan[0]["Plan"])))
        except psycopg.Error as e:
            out[q] = (str(e).splitlines()[0], set())
    return out


def human_ms(ms):
    return f"{ms:.0f} ms" if ms < 1000 else f"{ms / 1000:.1f} s" if ms < 120_000 else f"{ms / 60_000:.0f} min"


def lock_findings(migration, steps, empty_steps, seeded, stats, max_block_ms):
    """How long each existing table is blocked, scaled to the production row counts."""
    findings, estimates = [], []
    for i, step in enumerate(steps):
        factor = 1.0
        for table in step["scanned"]:
            production = stats.get(table, {}).get("rows")
            if production and seeded.get(table):
                factor = max(factor, production / seeded[table])
        # The time without data does not grow with the table. On a busy machine it can look as long as the whole
        # statement, which would hide a real lock, so at least half of the measured time is scaled up.
        base = min(empty_steps[i]["ms"], step["ms"] / 2) if i < len(empty_steps) else 0
        estimates.append(base + (step["ms"] - base) * factor)
    worst = {}
    for i, step in enumerate(steps):
        for table, mode in step["locks"]:
            # A lock is kept until the transaction ends.
            end = next((j for j in range(i, len(steps)) if not steps[j]["in_tx"]), len(steps) - 1) if step["in_tx"] else i
            blocked = sum(estimates[i: end + 1])
            old = worst.get(table)
            if not old or (STRENGTH.index(mode), blocked) > (STRENGTH.index(old[0]), old[1]):
                slowest = max(range(i, end + 1), key=lambda j: estimates[j])
                worst[table] = (mode, blocked, steps[slowest], sum(s["ms"] for s in steps[i: end + 1]))
    for table, (mode, blocked, slowest, measured) in sorted(worst.items()):
        rows = stats.get(table, {}).get("rows")
        label = f"{table} ({rows:,} rows)" if rows else table
        size = f"about {human_ms(blocked)} at production size (measured {human_ms(measured)} on test rows)" if blocked > measured * 1.01 \
            else f"{human_ms(measured)} on test rows"
        if blocked >= max_block_ms:
            rewrite = " It rewrites the whole table." if table in slowest["rewritten"] else ""
            findings.append(Finding("error", "blocks", migration.name,
                                    f"{label}: {BLOCKS[mode]} blocked for {size}.{rewrite} Slowest: {short(slowest['sql'])}"))
        elif any(table in s["rewritten"] for s in steps):
            findings.append(Finding("warning", "rewrite", migration.name, f"{label} is rewritten; {BLOCKS[mode]} blocked for {size}"))
    untested = sorted({t for s in steps for t in s["scanned"] | {t for t, _ in s["locks"]}
                       if seeded.get(t) == 0 and stats.get(t, {}).get("rows") != 0})
    if untested:
        findings.append(Finding("warning", "untested", migration.name,
                                f"no test rows could be made for {', '.join(untested)}, so problems with its rows and long locks do not show here"))
    exposed = sorted({t for s in steps for t, _ in s["locks"] if s["lock_timeout"] == "0"})
    if exposed:
        findings.append(Finding("warning", "no-lock-timeout", migration.name,
                                f"locks {', '.join(exposed)} without a lock_timeout. If a long query is running, this waits for it and every "
                                "later query waits behind this. Start with: SET lock_timeout = '5s';"))
    return findings


def check(dsn, base_files, new_files, stats=None, rows=20_000, max_block_ms=1000, queries=()):
    """Returns (findings, notes)."""
    stats = stats or {}
    migrations = [parse_migration(f) for f in new_files]
    findings, notes = [], []
    with Databases(dsn) as dbs:
        empty = dbs.create("empty")
        build_baseline(dsn, empty, base_files)
        full = dbs.create("full", template=empty)
        with connect(dsn, full) as c:
            seeded, notes = seed(c, rows, stats)
        for m in migrations:
            with connect(dsn, empty) as c:
                schema_before, tables_before, views_before = schema_of(c), relations(c), views(c)
            down_db = dbs.create(f"down{len(dbs.names)}", template=empty) if m.down else None
            empty_steps, error = run_migration(dsn, empty, m)
            if error:
                findings.append(Finding("error", "fails", m.name, f"fails even without data: {error[1]}\n  in: {short(error[0])}"))
                break
            with connect(dsn, empty) as c:
                gone = sorted(views_before - views(c))
            if gone:
                findings.append(Finding("warning", "dropped-view", m.name, f"dropped: {listing(gone, 20)}. "
                                        "Code that is still running and reads this fails until it is deployed again"))
            if m.down:
                run_migration(dsn, down_db, m)
                _, error = run_migration(dsn, down_db, m._replace(up=m.down))
                if error:
                    findings.append(Finding("error", "rollback", m.name, f"the down migration fails: {error[1]}\n  in: {short(error[0])}"))
                else:
                    with connect(dsn, down_db) as c:
                        after = schema_of(c)
                    # PostgreSQL cannot remove an enum value, so one that stays is fine if the migration can run again.
                    label = lambda text: set(re.findall(r"'(?:[^']|'')*'", text or ""))
                    grown = {k for k, v in schema_before.items() if k[0] == "enum" and label(v) < label(after.get(k))}
                    diff = schema_diff(schema_before, {**after, **{k: schema_before[k] for k in grown}})
                    if grown and not diff:
                        _, error = run_migration(dsn, down_db, m)
                        if error:
                            findings.append(Finding("error", "rollback", m.name,
                                                    f"up, down and up again fails: {error[1]}\n  in: {short(error[0])}"))
                    if diff:
                        findings.append(Finding("error", "rollback", m.name, "up then down does not restore the schema:\n  " + "\n  ".join(diff[:10])))
            # A copy to start again from, in case a new foreign key meets rows without a parent.
            copy = dbs.create(f"copy{len(dbs.names)}", template=full) if re.search(r"REFERENCES|VALIDATE|JSON", " ".join(m.up), re.I) else None
            repaired = set()
            while True:
                with connect(dsn, full) as c:
                    data = data_summary(c)
                    counts = {name: count for name, count, _ in data.values()}
                    plans = check_queries(c, queries)
                steps, error = run_migration(dsn, full, m)
                if not error or not copy:
                    break
                if re.search(r"json.* scalar|(path in|from|on a|of a) scalar", error[1]) and "json" not in repaired:
                    with connect(dsn, copy) as c:
                        no_json_nulls(c)
                    repaired.add("json")
                    findings.append(Finding("warning", "json-null", m.name,
                                            f"fails if a row holds a JSON null, which NOT NULL does not prevent: {error[1]}\n  in: {short(error[0])}"))
                    full = dbs.create(f"full{len(dbs.names)}", template=copy)
                    continue
                with connect(dsn, empty) as c:
                    key = added_foreign_key(c, tables_before, error[2])
                if not key or str(key) in repaired:
                    break
                with connect(dsn, copy) as c:
                    query = give_parents(c, key)
                if not query:
                    break
                repaired.add(str(key))
                findings.append(Finding("warning", "orphan-rows", m.name,
                                        f"{key[0]} had no foreign key to {key[2]}, so it may hold rows without a parent. One such row makes this "
                                        f"fail: {short(error[0])}\n  this must return 0 in production: {query}"))
                full = dbs.create(f"full{len(dbs.names)}", template=copy)
            if error:
                findings.append(Finding("error", "fails-on-data", m.name,
                                        f"passes on an empty database, fails on rows the schema allows: {error[1]}\n  in: {short(error[0])}"))
                break
            findings += lock_findings(m, steps, empty_steps, {**seeded, **counts}, stats, max_block_ms)
            with connect(dsn, full) as c:
                findings += [Finding("error" if code == "data-loss" else "warning", code, m.name, text) for code, text in data_problems(c, data)]
                c.execute("ANALYZE")
                for q, (failure, scans) in check_queries(c, queries).items():
                    old_failure, old_scans = plans[q]
                    if failure and not old_failure:
                        findings.append(Finding("error", "breaks-query", m.name,
                                                f"a query of the running app stops working: {failure}\n  in: {short(q)}"))
                    elif not failure and not old_failure:
                        for table in sorted(scans - old_scans):
                            findings.append(Finding("warning", "slower-query", m.name,
                                                    f"a query no longer uses an index on {table}\n  in: {short(q)}"))
        allowed = {m.name: m.allow for m in migrations}
        findings = [f for f in findings if f.code not in allowed[f.file]]
    return findings, notes


# -------------------------------------------------------------------- commands


def read_only(url):
    conn = psycopg.connect(url)
    conn.read_only = True
    return conn


def collect_stats(url):
    """Row counts and two per-column figures. No values are read."""
    out = {}
    with read_only(url) as c:
        for name, count in c.execute(f"""
            SELECT format('%I.%I', n.nspname, c.relname),
                   CASE WHEN c.relkind = 'p' THEN (SELECT sum(GREATEST(l.reltuples, 0)) FROM pg_partition_tree(c.oid) p
                        JOIN pg_class l ON l.oid = p.relid WHERE p.isleaf) ELSE c.reltuples END::bigint
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('r', 'p') AND NOT c.relispartition AND {USER_SCHEMAS}"""):
            if count is not None and count >= 0:  # -1: never analyzed
                out[name] = {"rows": count, "columns": {}}
        for name, col, nulls, distinct in c.execute("""
            SELECT format('%I.%I', schemaname, tablename), attname, null_frac, n_distinct FROM pg_stats
            WHERE schemaname !~ '^pg_' AND schemaname <> 'information_schema'"""):
            if name in out:
                out[name]["columns"][col] = {"null_frac": round(nulls, 4), "n_distinct": round(distinct, 4)}
    return out


def merged_files(directory, base_ref):
    """The .sql files of the directory that are already on the base branch, relative to the directory."""
    git = subprocess.run(["git", "-C", str(directory), "ls-tree", "-rz", "--name-only", base_ref, "--", "."], capture_output=True, text=True)
    if git.returncode:
        raise SystemExit(git.stderr.strip())
    return {p for p in git.stdout.split("\0") if p.endswith(".sql")}


def order_problems(directory, base_ref):
    """New files that sort before, or share a version with, a file already on the base branch."""
    merged = merged_files(directory, base_ref)
    names = [p.relative_to(directory).as_posix() for p in migration_files(directory)]
    problems, last = [], max((i for i, n in enumerate(names) if n in merged), default=-1)
    version = lambda n: re.match(r"[A-Za-z]?(\d{4}-\d\d-\d\d(?:-\d+)*|\d+)", n)  # 0042_x, V7__x, 2024-02-01-000000_x
    number = lambda v: int(v[1].replace("-", ""))
    taken = {number(v): n for n in merged if (v := version(n)) and not n.endswith("down.sql")}
    for i, n in enumerate(names):
        if n in merged or "order" in parse_migration(Path(directory) / n).allow:
            continue
        v = version(n)
        if v and number(v) in taken:
            problems.append(Finding("error", "order", n, f"version {v[1]} is already used on {base_ref} by {taken[number(v)]}"))
        elif i < last:
            problems.append(Finding("error", "order", n, f"sorts before {names[last]}, which is already on {base_ref}: "
                                    "databases that ran that one may skip or reject this one"))
    return problems


def report(findings, notes, fmt):
    errors = sum(f.level == "error" for f in findings)
    if fmt == "json":
        return json.dumps({"ok": not errors, "findings": [f._asdict() for f in findings], "notes": notes}, indent=2)
    summary = f"{errors} error{'s' * (errors != 1)}, {len(findings) - errors} warning{'s' * (len(findings) - errors != 1)}"
    if fmt == "markdown":
        cell = lambda s: s.replace("&", "&amp;").replace("<", "&lt;").replace("|", "\\|").replace("\n", "<br>")
        lines = [f"### migproof: {summary}", ""]
        if findings:
            lines += ["| | File | Problem |", "|---|---|---|"]
            lines += [f"| {f.level} `{f.code}` | {cell(f.file)} | {cell(f.message)} |" for f in findings]
        return "\n".join(lines + ([""] + [f"- {n}" for n in notes] if notes else []))
    lines = [f"{f.level.upper()} [{f.code}] {f.file}\n  {f.message}\n" for f in findings]
    return "\n".join(lines + [f"note: {n}" for n in notes] + [summary])


def main(argv=None):
    parser = argparse.ArgumentParser(prog="migproof", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name, text, throwaway=True):
        p = sub.add_parser(name, help=text, description=text)
        p.add_argument("--format", choices=["text", "json", "markdown"], default="text")
        if throwaway:
            p.add_argument("--image", default="postgres:17", help="use your production major version (default: %(default)s)")
            p.add_argument("--server", metavar="URL", help="throwaway PostgreSQL superuser URL to use instead of docker")
        return p

    p = add("check", "run new migrations against hostile, production-sized data")
    p.add_argument("new", nargs="*", type=Path, help="the new migration files, in order; with --against, their directory (default: --base)")
    p.add_argument("--against", metavar="REF", help="check every migration that is not on this git ref yet, and their order")
    p.add_argument("--base", required=True, type=Path, help="existing migrations directory, or a pg_dump --schema-only file")
    p.add_argument("--stats", type=Path, help="output of `migproof stats`")
    p.add_argument("--rows", type=int, default=20_000, help="most rows per table (default: %(default)s)")
    p.add_argument("--max-block-ms", type=float, default=1000, help="longest acceptable block (default: %(default)s)")
    p.add_argument("--queries", type=Path, help="SQL file with queries the running app sends; $1 parameters are fine")

    p = sub.add_parser("stats", help="write row counts of a database as JSON; reads no values")
    p.add_argument("url")

    p = add("drift", "compare a live database with what the migrations build")
    p.add_argument("url")
    p.add_argument("--base", required=True, type=Path)

    p = add("order", "find new migrations that clash with the base branch", throwaway=False)
    p.add_argument("dir", type=Path)
    p.add_argument("--against", default="origin/main")

    args = parser.parse_args(argv)
    notes, clashes = [], []
    try:
        if args.command == "stats":
            print(json.dumps(collect_stats(args.url), indent=2))
            return 0
        if args.command == "order":
            findings = order_problems(args.dir, args.against)
        elif args.command == "check":
            for f in [*args.new, args.base]:
                if not f.exists():
                    raise SystemExit(f"{f} does not exist")
            if args.against:
                directory = args.new[0] if args.new else args.base
                if len(args.new) > 1 or not directory.is_dir():
                    raise SystemExit("--against needs one migrations directory")
                merged = merged_files(directory, args.against)
                args.new = [f for f in migration_files(directory) if f.relative_to(directory).as_posix() not in merged]
                if not args.new:
                    print(report([], ["no new migrations"], args.format))
                    return 0
                clashes = order_problems(directory, args.against)
            elif not args.new:
                raise SystemExit("give the new migration files, or --against a git ref")
            new = {f.resolve() for f in args.new}
            base = [f for f in migration_files(args.base) if f.resolve() not in new]
            queries = split_sql(args.queries.read_text()) if args.queries else ()
            stats = json.loads(args.stats.read_text()) if args.stats else {}
            with server(args.image, args.server) as dsn:
                findings, notes = check(dsn, base, args.new, stats, args.rows, args.max_block_ms, queries)
            findings = clashes + findings
            if not stats:
                notes.append("no --stats given, so times are for the test rows, not for production")
        else:
            with read_only(args.url) as live:
                got = schema_of(live)
            with server(args.image, args.server) as dsn, Databases(dsn) as dbs:
                name = dbs.create("drift")
                build_baseline(dsn, name, migration_files(args.base))
                with connect(dsn, name) as c:
                    want = schema_of(c)
            findings = [Finding("error", "drift", str(args.base), line) for line in schema_diff(want, got)]
    except psycopg.OperationalError as e:
        raise SystemExit(f"cannot use the database: {str(e).strip()}")
    print(report(findings, notes, args.format))
    return int(any(f.level == "error" for f in findings))


if __name__ == "__main__":
    sys.exit(main())
