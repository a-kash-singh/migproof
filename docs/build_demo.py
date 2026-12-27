"""Runs the examples of the demo page for real and writes results.js. Run: python docs/build_demo.py   (needs docker)"""
import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import migproof as mp

IMAGE = "postgres:17"
SCHEMA = """CREATE TABLE customers (
  id bigserial PRIMARY KEY, email varchar(120) NOT NULL UNIQUE,
  city text, score bigint NOT NULL DEFAULT 0);
CREATE TABLE invoices (
  id bigserial PRIMARY KEY, customer_id bigint NOT NULL REFERENCES customers (id),
  tax_rate numeric(8,6), created_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE visits (id bigserial PRIMARY KEY, customer_id bigint, page text);
"""
STATS = {"public.invoices": {"rows": 14_300_000, "columns": {}}, "public.customers": {"rows": 50_000, "columns": {}},
         "public.visits": {"rows": 200_000, "columns": {}}}
QUERIES = "SELECT email, score FROM customers WHERE id = $1;"
SAFE = "SET lock_timeout = '5s';\n"
EXAMPLES = [
    ("Change a column type", "A smaller numeric type rewrites the table and rounds what is in it.",
     SAFE + "ALTER TABLE invoices\n  ALTER tax_rate TYPE numeric(7,4);",
     "Keep the scale and only allow more digits. PostgreSQL then changes the catalog, not the rows.",
     SAFE + "ALTER TABLE invoices\n  ALTER tax_rate TYPE numeric(12,6);"),
    ("Add an index", "A plain CREATE INDEX stops every write to the table until it is done.",
     SAFE + "CREATE INDEX invoices_created\n  ON invoices (created_at);",
     "Build it concurrently, in a migration of its own.",
     "CREATE INDEX CONCURRENTLY invoices_created\n  ON invoices (created_at);"),
    ("Require a value", "The column allows NULL today, so some rows may have one.",
     SAFE + "ALTER TABLE customers\n  ALTER city SET NOT NULL;",
     "Fill the missing values first.",
     SAFE + "UPDATE customers SET city = ''\n  WHERE city IS NULL;\nALTER TABLE customers\n  ALTER city SET NOT NULL;"),
    ("Drop a column", "The version of the app that is still running reads this column.",
     SAFE + "ALTER TABLE customers\n  DROP COLUMN score;",
     "Make it optional now. Drop it after the new version of the app is live.",
     SAFE + "ALTER TABLE customers\n  ALTER score DROP NOT NULL;"),
    ("Add a foreign key", "Nothing stopped old visits from pointing at deleted customers.",
     SAFE + "ALTER TABLE visits ADD CONSTRAINT visits_customer\n  FOREIGN KEY (customer_id) REFERENCES customers (id);",
     "Clear the links that lead nowhere, then add the key.",
     SAFE + "UPDATE visits v SET customer_id = NULL\n  WHERE NOT EXISTS (SELECT 1 FROM customers c\n                    WHERE c.id = v.customer_id);\n"
     "ALTER TABLE visits ADD CONSTRAINT visits_customer\n  FOREIGN KEY (customer_id) REFERENCES customers (id);"),
    ("Roll back", "The down migration forgets the type, so running up again fails.",
     "-- migrate:up\nCREATE TYPE plan AS ENUM ('free', 'paid');\nCREATE TABLE teams (id int, plan plan);\n\n-- migrate:down\nDROP TABLE teams;",
     "Drop both.",
     "-- migrate:up\nCREATE TYPE plan AS ENUM ('free', 'paid');\nCREATE TABLE teams (id int, plan plan);\n\n-- migrate:down\nDROP TABLE teams;\nDROP TYPE plan;"),
]


def run(dsn, folder, text):
    base, new = folder / "1_schema.sql", folder / "2_change.sql"
    base.write_text(SCHEMA)
    new.write_text(text)
    with mp.Databases(dsn) as dbs:  # what a CI job on an empty database sees
        name = dbs.create("ci")
        mp.build_baseline(dsn, name, [base])
        steps, error = mp.run_migration(dsn, name, mp.parse_migration(new))
    findings, notes = mp.check(dsn, [base], [new], STATS, queries=mp.split_sql(QUERIES))
    return {"sql": text, "empty": {"ok": not error, "ms": max(1, round(sum(s["ms"] for s in steps)))},
            "findings": [{"level": f.level, "code": f.code, "message": f.message} for f in findings], "notes": notes}


if __name__ == "__main__":
    out = []
    with tempfile.TemporaryDirectory() as tmp, mp.server(IMAGE) as dsn:
        for title, why, risky, how, fixed in EXAMPLES:
            out.append({"title": title, "why": why, "risky": run(dsn, Path(tmp), risky), "how": how, "fixed": run(dsn, Path(tmp), fixed)})
    data = {"image": IMAGE, "schema": SCHEMA, "queries": QUERIES, "rows": {k: v["rows"] for k, v in STATS.items()}, "examples": out}
    (HERE / "results.js").write_text("// Written by build_demo.py\nconst DEMO = " + json.dumps(data, indent=1) + ";\n")
    for e in out:
        print(e["title"], "|", [(f["level"], f["code"], f["message"]) for f in e["risky"]["findings"]], e["risky"]["empty"], e["risky"]["notes"],
              "| fixed:", [(f["code"], f["message"][:200]) for f in e["fixed"]["findings"]], e["fixed"]["empty"], "\n")
