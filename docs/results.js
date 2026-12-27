// Written by build_demo.py
const DEMO = {
 "image": "postgres:17",
 "schema": "CREATE TABLE customers (\n  id bigserial PRIMARY KEY, email varchar(120) NOT NULL UNIQUE,\n  city text, score bigint NOT NULL DEFAULT 0);\nCREATE TABLE invoices (\n  id bigserial PRIMARY KEY, customer_id bigint NOT NULL REFERENCES customers (id),\n  tax_rate numeric(8,6), created_at timestamptz NOT NULL DEFAULT now());\nCREATE TABLE visits (id bigserial PRIMARY KEY, customer_id bigint, page text);\n",
 "queries": "SELECT email, score FROM customers WHERE id = $1;",
 "rows": {
  "public.invoices": 14300000,
  "public.customers": 50000,
  "public.visits": 200000
 },
 "examples": [
  {
   "title": "Change a column type",
   "why": "A smaller numeric type rewrites the table and rounds what is in it.",
   "risky": {
    "sql": "SET lock_timeout = '5s';\nALTER TABLE invoices\n  ALTER tax_rate TYPE numeric(7,4);",
    "empty": {
     "ok": true,
     "ms": 2
    },
    "findings": [
     {
      "level": "error",
      "code": "blocks",
      "message": "public.invoices (14,300,000 rows): reads and writes blocked for about 6.1 s at production size (measured 11 ms on test rows). It rewrites the whole table. Slowest: ALTER TABLE invoices ALTER tax_rate TYPE numeric(7,4)"
     },
     {
      "level": "error",
      "code": "data-loss",
      "message": "public.invoices.tax_rate: values change when numeric(8,6) becomes numeric(7,4) (rounded or cut)"
     }
    ],
    "notes": []
   },
   "how": "Keep the scale and only allow more digits. PostgreSQL then changes the catalog, not the rows.",
   "fixed": {
    "sql": "SET lock_timeout = '5s';\nALTER TABLE invoices\n  ALTER tax_rate TYPE numeric(12,6);",
    "empty": {
     "ok": true,
     "ms": 1
    },
    "findings": [],
    "notes": []
   }
  },
  {
   "title": "Add an index",
   "why": "A plain CREATE INDEX stops every write to the table until it is done.",
   "risky": {
    "sql": "SET lock_timeout = '5s';\nCREATE INDEX invoices_created\n  ON invoices (created_at);",
    "empty": {
     "ok": true,
     "ms": 1
    },
    "findings": [
     {
      "level": "error",
      "code": "blocks",
      "message": "public.invoices (14,300,000 rows): writes blocked for about 2.2 s at production size (measured 4 ms on test rows). Slowest: CREATE INDEX invoices_created ON invoices (created_at)"
     }
    ],
    "notes": []
   },
   "how": "Build it concurrently, in a migration of its own.",
   "fixed": {
    "sql": "CREATE INDEX CONCURRENTLY invoices_created\n  ON invoices (created_at);",
    "empty": {
     "ok": true,
     "ms": 1
    },
    "findings": [],
    "notes": []
   }
  },
  {
   "title": "Require a value",
   "why": "The column allows NULL today, so some rows may have one.",
   "risky": {
    "sql": "SET lock_timeout = '5s';\nALTER TABLE customers\n  ALTER city SET NOT NULL;",
    "empty": {
     "ok": true,
     "ms": 1
    },
    "findings": [
     {
      "level": "error",
      "code": "fails-on-data",
      "message": "passes on an empty database, fails on rows the schema allows: column \"city\" of relation \"customers\" contains null values\n  in: ALTER TABLE customers ALTER city SET NOT NULL"
     }
    ],
    "notes": []
   },
   "how": "Fill the missing values first.",
   "fixed": {
    "sql": "SET lock_timeout = '5s';\nUPDATE customers SET city = ''\n  WHERE city IS NULL;\nALTER TABLE customers\n  ALTER city SET NOT NULL;",
    "empty": {
     "ok": true,
     "ms": 1
    },
    "findings": [],
    "notes": []
   }
  },
  {
   "title": "Drop a column",
   "why": "The version of the app that is still running reads this column.",
   "risky": {
    "sql": "SET lock_timeout = '5s';\nALTER TABLE customers\n  DROP COLUMN score;",
    "empty": {
     "ok": true,
     "ms": 1
    },
    "findings": [
     {
      "level": "error",
      "code": "data-loss",
      "message": "column public.customers.score is gone, and it can hold data"
     },
     {
      "level": "error",
      "code": "breaks-query",
      "message": "a query of the running app stops working: column \"score\" does not exist\n  in: SELECT email, score FROM customers WHERE id = $1"
     }
    ],
    "notes": []
   },
   "how": "Make it optional now. Drop it after the new version of the app is live.",
   "fixed": {
    "sql": "SET lock_timeout = '5s';\nALTER TABLE customers\n  ALTER score DROP NOT NULL;",
    "empty": {
     "ok": true,
     "ms": 1
    },
    "findings": [],
    "notes": []
   }
  },
  {
   "title": "Add a foreign key",
   "why": "Nothing stopped old visits from pointing at deleted customers.",
   "risky": {
    "sql": "SET lock_timeout = '5s';\nALTER TABLE visits ADD CONSTRAINT visits_customer\n  FOREIGN KEY (customer_id) REFERENCES customers (id);",
    "empty": {
     "ok": true,
     "ms": 1
    },
    "findings": [
     {
      "level": "warning",
      "code": "orphan-rows",
      "message": "public.visits had no foreign key to public.customers, so it may hold rows without a parent. One such row makes this fail: ALTER TABLE visits ADD CONSTRAINT visits_customer FOREIGN KEY (customer_id) REFERENCES ...\n  this must return 0 in production: SELECT count(*) FROM public.visits c WHERE c.\"customer_id\" IS NOT NULL AND NOT EXISTS (SELECT 1 FROM public.customers p WHERE p.\"id\" = c.\"customer_id\")"
     }
    ],
    "notes": []
   },
   "how": "Clear the links that lead nowhere, then add the key.",
   "fixed": {
    "sql": "SET lock_timeout = '5s';\nUPDATE visits v SET customer_id = NULL\n  WHERE NOT EXISTS (SELECT 1 FROM customers c\n                    WHERE c.id = v.customer_id);\nALTER TABLE visits ADD CONSTRAINT visits_customer\n  FOREIGN KEY (customer_id) REFERENCES customers (id);",
    "empty": {
     "ok": true,
     "ms": 2
    },
    "findings": [],
    "notes": []
   }
  },
  {
   "title": "Roll back",
   "why": "The down migration forgets the type, so running up again fails.",
   "risky": {
    "sql": "-- migrate:up\nCREATE TYPE plan AS ENUM ('free', 'paid');\nCREATE TABLE teams (id int, plan plan);\n\n-- migrate:down\nDROP TABLE teams;",
    "empty": {
     "ok": true,
     "ms": 1
    },
    "findings": [
     {
      "level": "error",
      "code": "rollback",
      "message": "up then down does not restore the schema:\n  extra enum public.plan"
     }
    ],
    "notes": []
   },
   "how": "Drop both.",
   "fixed": {
    "sql": "-- migrate:up\nCREATE TYPE plan AS ENUM ('free', 'paid');\nCREATE TABLE teams (id int, plan plan);\n\n-- migrate:down\nDROP TABLE teams;\nDROP TYPE plan;",
    "empty": {
     "ok": true,
     "ms": 1
    },
    "findings": [],
    "notes": []
   }
  }
 ]
};
