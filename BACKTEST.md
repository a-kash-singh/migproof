# Tried on migrations that had to be fixed

32 migrations from nine open source projects that were later changed, because they failed, lost data or blocked a table.
Each one was checked as it was before the fix, on top of all migrations before it, with PostgreSQL 16 and generated data.
For a `blocks` case the size of the table was given, as `migproof stats` would. What to expect was written down before the first run.

migproof 1.0.2 found 12 of them. The misses showed that some tables stayed empty, that JSON nulls were never tried, that
a dropped view was not reported, and that Diesel folders could not be read. With these four things fixed it finds **17 of 32**.
The fixes came from looking at these cases, so expect less than that on others.

| Project | Fix | What was wrong | migproof |
|---|---|---|---|
| cal | [2ab34004a2](https://github.com/calcom/cal.com/commit/2ab34004a2) | required column without a default | `fails-on-data` |
| cal | [77af36e2af](https://github.com/calcom/cal.com/commit/77af36e2af) | foreign key hits rows with credential 0 | `orphan-rows` |
| cal | [f7782b2080](https://github.com/calcom/cal.com/commit/f7782b2080) | NULL passwords copied into a required column | `fails-on-data` |
| cal | [e1f2dbab84](https://github.com/calcom/cal.com/commit/e1f2dbab84) | renames a column the running app reads | missed, but `fails-on-data` for another reason |
| documenso | [f6e6dac4](https://github.com/documenso/documenso/commit/f6e6dac4) | NOT NULL on a column that has NULLs | `fails-on-data` |
| documenso | [95a60000](https://github.com/documenso/documenso/commit/95a60000) | required column added to a table with rows | `fails-on-data` |
| documenso | [783e47d2](https://github.com/documenso/documenso/commit/783e47d2) | invalid UPDATE syntax | `fails` |
| trigger | [7e4d72f95](https://github.com/triggerdotdev/trigger.dev/commit/7e4d72f95) | drops and re-adds a column, values lost | `data-loss` |
| trigger | [a7e326c3f](https://github.com/triggerdotdev/trigger.dev/commit/a7e326c3f) | two CREATE INDEX CONCURRENTLY in one Prisma file | missed |
| windmill | [1a2e11051](https://github.com/windmill-labs/windmill/commit/1a2e11051) | several CONCURRENTLY statements in one file | `fails` |
| coder | [7fc9a6e44](https://github.com/coder/coder/commit/7fc9a6e44) | updates every chat message in one transaction | `blocks` |
| coder | [8850ce0d9](https://github.com/coder/coder/commit/8850ce0d9) | integer overflow when copying stats | missed |
| coder | [a930cf42b](https://github.com/coder/coder/commit/a930cf42b) | created_by required, old rows have none | `fails-on-data` |
| coder | [9edca92c7](https://github.com/coder/coder/commit/9edca92c7) | new CHECK that old rows break | missed |
| mattermost | [e496641946](https://github.com/mattermost/mattermost/commit/e496641946) | type change rebuilds an expression index under an exclusive lock | `blocks` |
| mattermost | [122aa7e85d](https://github.com/mattermost/mattermost/commit/122aa7e85d) | deletes data that plugins still use | missed |
| mattermost | [81eeff505e](https://github.com/mattermost/mattermost/commit/81eeff505e) | drops a view that old servers read during the deploy | `dropped-view` |
| concourse | [46127b3a6](https://github.com/concourse/concourse/commit/46127b3a6) | JSON null values, then NOT NULL | `fails-on-data` |
| concourse | [e2dad0b8b](https://github.com/concourse/concourse/commit/e2dad0b8b) | empty JSON objects, then NOT NULL | missed |
| lemmy | [31dd9719](https://github.com/LemmyNet/lemmy/commit/31dd9719) | unique constraint on duplicates | missed |
| lemmy | [9a84180b](https://github.com/LemmyNet/lemmy/commit/9a84180b) | new constraint that old rows break | `fails-on-data` |
| lemmy | [90fc5cca](https://github.com/LemmyNet/lemmy/commit/90fc5cca) | constraint fails on existing rows | `fails-on-data` |
| lemmy | [b901714d](https://github.com/LemmyNet/lemmy/commit/b901714d) | unique constraint on the wrong columns | missed |
| bytebase | [14bc19b6f4](https://github.com/bytebase/bytebase/commit/14bc19b6f4) | new primary key on rows with duplicates | missed |
| bytebase | [3097bd38c2](https://github.com/bytebase/bytebase/commit/3097bd38c2) | foreign key on a column with an old name | `fails` |
| bytebase | [fbe6a81c81](https://github.com/bytebase/bytebase/commit/fbe6a81c81) | old foreign key left in place | missed |
| bytebase | [da81441d65](https://github.com/bytebase/bytebase/commit/da81441d65) | deletes parents before children | `fails-on-data` |
| bytebase | [603325e6ac](https://github.com/bytebase/bytebase/commit/603325e6ac) | NULL results in an aggregate | missed |
| bytebase | [2cc0759d32](https://github.com/bytebase/bytebase/commit/2cc0759d32) | JSON that is not an array | missed |
| bytebase | [7097c1bebe](https://github.com/bytebase/bytebase/commit/7097c1bebe) | empty arrays in JSON | missed |
| bytebase | [bb2a36c5d5](https://github.com/bytebase/bytebase/commit/bb2a36c5d5) | scalar where JSON array expected | missed |
| bytebase | [5c5abc150f](https://github.com/bytebase/bytebase/commit/5c5abc150f) | rewrites a large audit log in one go | missed |

What it still misses:

- **Values that only the application writes**: a JSON document of a certain shape, a user ID inside a string, a sum that is
  too large, the same time twice. Generated rows do not have them. Use `migproof stats` and a test on a copy of real data.
- **What is not in the migrations**: an old foreign key that only some installations have.
- **The runner**: old Prisma versions send a file as one command, so two CREATE INDEX CONCURRENTLY in it fail.

False alarms: on the fixed versions, an error can be correct and still not matter to the project, for example dropping a
column whose values were copied first.
