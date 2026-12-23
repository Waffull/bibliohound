# Replay tools

## Read-only replay

`replay_imports.py` shows what a build would do with an install's existing requests,
downloads and imports, before that build is deployed. It changes nothing:

- it runs as a one-off container from the **candidate** image, never inside the live one;
- it connects as a role that can only read. The transaction is read-only (set by the script,
  by `PGOPTIONS` and on the role); the script stops if it is not, and rolls back at the end;
- the live container's download, library and staging folders are mounted **read-only** at the
  same paths, so the candidate inspects the files itself;
- no job is queued. The only outside calls are lookups of a book's place in its series.

`decision_path.py` is the import decision it runs, shared with the tests in `tests/corpus`.

The published image does not contain these tools. `replay.Dockerfile` adds them to an image
as a last layer, at `/app/fork/tools/`:

```sh
docker build --build-arg BASE=<image> -f fork/tools/replay.Dockerfile -t <replay image> fork/tools
```

### Read-only role (once)

Run this as the role that owns the application's tables (its `DB_USER`), so that the last line
also covers tables a later version adds. Replace the values in `<...>`.

```sql
CREATE ROLE <replay role> LOGIN PASSWORD '<new password>';
ALTER ROLE <replay role> SET default_transaction_read_only = on;
GRANT CONNECT ON DATABASE <database> TO <replay role>;
GRANT USAGE ON SCHEMA public, book_queue TO <replay role>;
GRANT SELECT ON ALL TABLES IN SCHEMA public, book_queue TO <replay role>;
ALTER DEFAULT PRIVILEGES IN SCHEMA public, book_queue GRANT SELECT ON TABLES TO <replay role>;
```

### Run

Set `REPLAY_DB_PASSWORD` in the shell first (for example with `read -rs`), and pass only its
name: a value on the command line shows in the process list.

```sh
docker run --rm \
  --network <network PostgreSQL is on> \
  --user <PUID>:<PGID> \
  -v <downloads folder>:<same path as in the live container>:ro \
  -v <library folder>:<same path as in the live container>:ro \
  -e REPLAY_DB_HOST=<PostgreSQL host> \
  -e REPLAY_DB_NAME=<database> \
  -e REPLAY_DB_USER=<replay role> \
  -e REPLAY_DB_PASSWORD \
  -e PGOPTIONS='-c default_transaction_read_only=on' \
  --entrypoint python <replay image> \
  /app/fork/tools/replay_imports.py
```

Mount only the folders it needs. Do not mount `/config`: it holds the secret key file. The
import journals folder may be mounted read-only; the replay warns when the key is visible.

Options:

- `--all`: also imports that completed, so one that this build would hold shows up.
- `--days N`: only imports this recent (365 by default).
- `--stored-inspection`: decide from the stored inspection instead of reading the files again,
  as **Recheck** does in the app.

Optional environment variables:

| Name | Purpose |
| --- | --- |
| `REPLAY_DB_PORT` | PostgreSQL port, 5432 by default |
| `REPLAY_HARDCOVER_TOKEN` | Hardcover API token (`read:catalog`) for the series lookups; without it Hardcover is skipped |
| `REPLAY_SERIES_LIMIT` | Most books looked up live, 300 by default |
| `REPLAY_LIVE_MOUNTS` | The live container's mounts as JSON (`docker inspect -f '{{json .Mounts}}'`), to judge its staging folders |
| `REPLAY_LIVE_IDS` | The live container's `PUID=... PGID=...`, for the same purpose |
| `REPLAY_TRACE_ENTRIES` | Import entry ids, or their first 8 characters, separated by commas; prints each entry's history |

### Reading the output

```
<attempt id>  "Title" by Author
    now: held:no-catalog-edition  ->  this build: import  (re-inspected)
```

`now` is the import's state today, `this build` is what the candidate would do. Every `hold:`
and `lookup` line is followed by its evidence: what was requested, what the file says, and each
comparison. `outside` marks cases this decision does not cover, with the reason. An `error` line
means that the replay could not decide.

**Deploy only when `Would newly hold` is 0 and `Replay errors` is 0.** The other sections are for
reading: stored release names judged again and compared with an earlier build's matcher, decided
rules, waiting requests and what the next search would do, duplicate requests and records,
staging and library checks, each menu number against its list, status names, and stored messages.
A section that reports `error`, `FAILED` or `DIFFERS` needs an explanation before a deploy.

## Measures

`measure.py` runs the matching step over a broad sample of real books and the ways releases are
named, with and without series data. `measure_live.py` does the same for books taken live from
Hardcover's most-read lists. `fix_cases.py` and `evaluate_bundle.py` run the matcher over labelled
names. `book_match_t35.py` is an earlier matcher, kept as the replay's baseline.
Its totals on an install can be saved as `baseline_totals.json` next to it, by category name; without
that file the replay prints "not reported" for them.
