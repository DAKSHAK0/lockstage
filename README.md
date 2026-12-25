# Lockstage — Postgres Lock Rehearsal

Which read stalls when a migration holds a table lock? Run the same lookup
before any migration and under two different table locks in a fresh local cluster.

```sql
SELECT status FROM orders WHERE id = 42;
CREATE INDEX orders_status_idx ON orders(status);
ALTER TABLE orders ADD COLUMN shipped_at timestamptz;
```

## Quickstart

Use a non-root Linux account with writable /tmp, Python 3.10+ and the
PostgreSQL 16 server and client binaries (initdb, postgres and psql).
No Python packages or running service are needed. If the tools are missing
on Ubuntu 24.04, install them once with

```sh
sudo apt-get update
sudo apt-get install -y python3 postgresql-16 postgresql-client-16
```

From the extracted project directory, run as your regular user

```sh
export PATH="/usr/lib/postgresql/16/bin:$PATH"
python3 rehearsal.py --check-tools
python3 rehearsal.py --disposable-only > report.json && cat report.json
```

Adjust the first line if your installation lives elsewhere. Use trusted,
matching binaries. `--check-tools` runs each tool with `--version` and prints
the three versions as JSON without starting a cluster or connecting to a
database. Each tool must report PostgreSQL 16 within three seconds. Minor
versions may differ. Passing this check does not guarantee cluster startup.
The rehearsal repeats the check before creating its temporary directory.

A successful run exits 0 and emits a single JSON object by default.
Invalid flags exit 2. A failed rehearsal exits 1 with a diagnostic on stderr.
Check the exit code before consuming the report.

## One-minute demo — when a waiting migration blocks traffic

A migration can stall later reads and writes **before it acquires its lock**.
With the quickstart tools on PATH, run both cases in one disposable cluster.

```sh
python3 rehearsal.py --disposable-only --compare-timeouts
```

One open read holds an `AccessShareLock` on orders. The same `ALTER TABLE`
queues for an `AccessExclusiveLock` in each trial. Lockstage checks
`pg_locks` and `pg_blocking_pids()` to confirm that the queued ALTER blocks
both a new lookup and an update. The original read would allow both on its own.

Example from PostgreSQL 16.2 with a 1,500 ms release target measured from
the first observed ALTER wait. Only the ALTER's lock timeout changes.

| Trial | ALTER lock timeout | Migration outcome | Lookup | Update | Cleanup |
| --- | ---: | --- | ---: | ---: | --- |
| `wait_for_release` | 4,000 ms | Completed after release, rolled back | 1,502.61 ms | 1,502.36 ms | Verified |
| `fail_fast` | 800 ms | Canceled with SQLSTATE `55P03` | 791.88 ms | 791.34 ms | Verified |

In the second trial both probes finished while the original lock was
still held. The shorter wait cost a failed migration. Both application
clients kept their own 4,000 ms lock timeout. Their `elapsed_ms` values
use server timestamps around each statement and include execution and
client round trips. Actual times vary.

Exit 0 requires both expected outcomes, including the intentional timeout.
Each trial checks the lookup returned `pending`, the update returned `sent`,
and cleanup left the original order, no added column and no client locks.
A missing queue observation fails the run. This fixture cannot predict
application latency or prescribe a production timeout.

### Compare the timeout trials side by side

Render the bundled PostgreSQL 16.2 run with Python alone, then open
`comparison.html` locally after exit 0.

```sh
python3 index_report.py sample-timeouts.json > comparison.html
```

For fresh measurements, run the disposable demo with HTML output.

```sh
python3 rehearsal.py --disposable-only --compare-timeouts --html > comparison.html
```

The two columns show migration outcomes, measured reader and writer
elapsed times, whether both queries finished before blocker release,
and cleanup verification. Expand the SQL and JSON to inspect the evidence.
To reuse an existing `--compare-timeouts` JSON file, substitute its path
for `sample-timeouts.json` in the first command.

## Rehearse a duplicate-key index failure

```sh
python3 duplicate_index_demo.py --disposable-only
```

On a fresh PostgreSQL 16 cluster, both unique-index builds fail with
SQLSTATE `23505` on duplicate data. The ordinary build leaves no index;
the concurrent build leaves an invalid index in the catalog. The demo
removes that index, corrects synthetic data and verifies a valid retry in
both cases. This demonstrates catalog state, not a production cleanup
procedure. The demo cannot accept a database URL or run on your data.

## Before and after a longer transaction

Lockstage shows which synthetic reads and writes wait on a PostgreSQL
migration and measures how long those waits can be confirmed.

Run the same built-in migration twice, changing only how long the lab
keeps the transaction open after observing the locks. Then try a different
lock mode with the same hold.

```sh
python3 rehearsal.py --disposable-only --timeline add-column --hold-ms 0
python3 rehearsal.py --disposable-only --timeline add-column --hold-ms 500
python3 rehearsal.py --disposable-only --timeline create-index --hold-ms 500
```

| Built-in scenario | Reader | Writer |
| --- | --- | --- |
| add-column | Waits for the ALTER transaction | Waits for the ALTER transaction |
| create-index | Returns pending before rollback | Waits for the index transaction |

The lab starts the writer first, verifies its wait, then starts the reader.
The timeline records when the controller **observed** each event. The
order of result checks does not tell you which backend finished first.
The writer's `sent` value comes from `UPDATE ... RETURNING`. Its transaction
rolls back and a fresh lookup must return `pending`.

Compare `reader.observed_wait_ms` and `writer.observed_wait_ms`. These are
lower bounds rounded down between matching lock observations, including
the intentional hold. A zero can mean a confirmed wait shorter than a
millisecond between probes. A null means the read finished under the index
lock. The lab checks the backend IDs, lock modes, relation, blocker and
wait start. Elapsed time alone cannot establish blocking.

`--hold-ms` accepts integers from 0 to 1000 and defaults to 250. The
timeline runs separately from the other scenarios. It accepts only the
two named migrations and no SQL files or connection strings.

### Where this fits

[Eugene's documentation](https://kaveland.no/eugene/) describes SQL syntax
tree checks with `eugene lint` and lock inspection while running migration
scripts with `eugene trace`. Lockstage uses fixed migrations to show what
a reader and writer actually experience under controlled contention.
Use these measurements to understand the example, never to certify a
production migration.

## Reading the result

[Sample JSON](sample.json) was captured on PostgreSQL 16.2.

| Phase | Order status | Blocked by migration | Elapsed |
| --- | --- | --- | ---: |
| Baseline | pending | false | 5.71 ms |
| CREATE INDEX | pending | false | 5.42 ms |
| ALTER TABLE | pending | true | 260.73 ms |

The script inserts 1,000 synthetic orders and runs a baseline lookup.
For `index_control`, it builds an index and leaves the transaction open.
It verifies a granted `ShareLock` on orders both before and after the same
lookup finishes in a separate session. Rollback must remove the index and
release the table lock. This checks one read after the build completes.
A normal index build can still block writes.

In a separate transaction, the ALTER
runs inside BEGIN. While that transaction stays open, a new reader repeats
the lookup. A separate observer checks both sides of the relation lock in
`pg_locks` and verifies the blocker with `pg_blocking_pids`.

Read `migration.blocked_sql` alongside `migration.blocking_sql` to see the
waiting read and the statement holding it up. The observer captures both
from `pg_stat_activity` with their PIDs, lock modes and table. The blocker
is `idle in transaction` because the ALTER finished but its lock lasts until
rollback. PostgreSQL shows only the last statement of an idle session.
The default ALTER transaction runs one DDL statement and fails if either observed query
differs from the expected SQL.

After observing the wait, the script deliberately holds the transaction for
another 250 ms, then rolls back so the read completes. Without lock evidence
the run fails. Elapsed time includes client startup, connection and coordination.
PIDs and durations vary. This demonstrates a lock conflict, not an estimate
of migration duration or production latency.

## Compare ordinary and concurrent index creation

```sh
python3 rehearsal.py --disposable-only --compare-indexes
```

This scenario uses the same 1,000 synthetic rows for both builds. It
includes its own writer and skips the ALTER scenario. Read `ordinary` for
the baseline and `concurrent.phases` for three observations of one build.
The original `concurrent.reader` and `concurrent.writer` fields still refer
to the first wait.

| Observed phase | Index state | Lookup | Probe update |
| --- | --- | --- | --- |
| Ordinary build finished, transaction open | Uncommitted | Returns pending | Waits for rollback |
| Concurrent, waiting for writers before build | Not ready | Returns pending | Returns sent |
| Concurrent, waiting for writers before validation | Ready, invalid | Returns pending | Returns sent |
| Concurrent, waiting for old snapshots after validation | Ready, invalid | Returns pending | Returns sent |

Two transactions take writer locks in sequence. While the second holds up
validation, a repeatable-read transaction takes a snapshot. That snapshot
keeps the builder waiting after validation. Each probe update rolls back.
The lab confirms the phase, builder, index, blocking PID and table lock
before and after each pair of probes. Missing evidence fails the run.

`index_ready` means writes maintain the index. PostgreSQL can still keep it
out of query plans until `index_valid` becomes true. After releasing the last
snapshot the lab checks both flags, drops the index, checks for leftover
client locks and reads the original order again.

The waits bracket validation. The probes do not sample the validation scan
itself. Compare `blocked_by_migration` and `elapsed_ms` for the reader and
writer in each phase. Client startup, coordination and rollback checks
affect timings. They cannot rank build speed or predict production latency.

### Save an offline comparison

```sh
python3 rehearsal.py --disposable-only --compare-indexes --html > comparison.html
```

After exit 0, open `comparison.html` in a browser. The single file contains
the four observations in order, PostgreSQL version, fixture size, SQL,
cleanup results, measurement limits and expandable JSON from the same run.
It uses no scripts, network resources or server. The concurrent summary in
the JSON repeats the first phase for compatibility and is counted only once.

Each `probe_start_ms` marks the start of a probe pair relative to the start
of the comparison after the baseline read. The ordinary writer starts
first. In each concurrent phase the reader starts first. These offsets
are observation times, not phase durations.

`--html` requires `--compare-indexes` or `--compare-timeouts` and cannot be combined with
`--json-errors`. A failed rehearsal leaves stdout empty. Check the exit
status before using a redirected file.

### Render saved JSON without PostgreSQL

Try the bundled synthetic comparison with Python alone. This command reads
one local file, starts no database and never executes the SQL in the report.

```sh
python3 index_report.py sample-comparison.json > comparison.html
```

To capture your own disposable run and render the same observations later,
keep the JSON and HTML in separate files. Only the first command needs PostgreSQL.

```sh
python3 rehearsal.py --disposable-only --compare-indexes > report.json &&
python3 index_report.py report.json > comparison.html
```

Open the HTML only after exit 0. The renderer accepts complete version 1
reports for two scenarios. Index comparisons require fixture details,
ordered probe starts, all three concurrent waits, a matching summary,
rollback and cleanup evidence. Timeout comparisons require both trials,
consistent migration outcomes, blocked reader and writer observations,
and verified cleanup. Incomplete reports and other scenarios (including
`sample.json`) are rejected.
Invalid input returns 1 with a diagnostic on stderr and no HTML on stdout.
Validation checks internal consistency and cannot authenticate the source.

## Read while an update waits

```sh
python3 rehearsal.py --disposable-only --with-writer
```

After the ordinary index build finishes, its transaction stays open. A
separate session tries to update order 42. The lookup returns `pending`
while the update waits for a `RowExclusiveLock`. Before and after the read,
the lab verifies the same waiting PID, wait start and blocking session
against the granted `ShareLock` on orders.

Compare `index_control.blocked_by_migration` (false for the read) with
`index_control.writer.blocked_by_migration` (true for the update). Rolling
back the index transaction lets the writer return `sent`. The writer then
rolls back too. The lab checks that the index is gone, no other client
holds a lock, and a fresh lookup returns `pending`. This contrast covers
one update after a regular build, not `CREATE INDEX CONCURRENTLY`.

If PostgreSQL cancels the update on lock timeout, the lab rolls back the
index transaction and checks for retained locks and a fresh `pending`
lookup. By default it exits 1 with a diagnostic on stderr and empty stdout, even
when recovery succeeds. The timeout test waits for the writer process to
exit under a one-second database lock timeout before releasing the index.

### Handling writer failures in CI

```sh
python3 rehearsal.py --disposable-only --with-writer --json-errors > result.json
```

Exit 0 keeps the usual success report. Exit 1 still fails the job, even if
rollback succeeds. With `--json-errors`, exit 1 also writes one object to
stdout. For example, a writer canceled by PostgreSQL after waiting for a
lock can return

```json
{"schema_version": 1, "error": "writer_lock_timeout", "writer_cleanup": "verified"}
```

`verified` means the index rollback, lock check and fresh lookup passed.
If the recovery check fails, the same timeout code carries `"failed"`.
A client deadline uses `writer_client_timeout`. A cleanup failure without
a confirmed timeout uses `writer_cleanup_failed`. Other runtime errors use
`rehearsal_failed` or `tool_check_failed` with `writer_cleanup` set to
`unknown`. Diagnostics stay on stderr. Invalid arguments exit 2 without JSON.

## When the last statement is misleading

```sh
python3 rehearsal.py --disposable-only --with-follow-up
```

This fixed negative control runs `SET LOCAL work_mem = '4MB'` after the ALTER
in the same transaction. The read still waits on the table lock. The report
keeps the verified `blocker_pid` and shows the SET command in `last_sql`.
That snapshot cannot prove which statement acquired the lock, so
`migration.attribution` is `"uncertain"` and `migration.blocking_sql` is
`null`. The run succeeds only if it observes the expected wait and SQL.
Use `blocked_by_migration` to detect blocking in either scenario.

## Isolation and limits

All rehearsals require `--disposable-only`. There is no connection
string, file import or custom SQL option. Each run initializes an empty
cluster in a private directory under /tmp, uses its default postgres database
and disables TCP listening. Clients use that directory's Unix socket, a
fresh environment and no psql startup files. Local trust authentication
assumes no untrusted process shares your OS account.

Default lock and statement timeouts are 4 and 6 seconds. Idle transactions expire
after 8 seconds. The observation loop has a 2-second polling window and
individual session responses have a 7-second deadline. Startup and shutdown
are bounded separately. Normal completion and Python exception handling
stop the server and remove its temporary directory. Forced termination
can leave temporary files or a server behind.

These examples use fixed DDL on one table. They do not model sustained
write traffic, rewrites, arbitrary lock queues or application retry behavior.

## Tests

```sh
python3 -m unittest -v test_rehearsal.Guard
python3 -m unittest -v test_rehearsal.Smoke
```

The guard tests check argument rejection, missing tools and synthetic version probes without a database. The smoke suite runs
the real CLI with invalid inherited libpq settings and verifies the JSON,
results, distinct blocker and reader, lock modes and deliberate hold.
The follow-up test checks uncertain attribution. Two regression tests reject
mismatched SQL for either side of the lock.
The timeout test sets a 100 ms lock timeout in a separate process and checks
for exit 1 and empty stdout. Before closing the migration session, a fresh
connection has three seconds to check for locks held by other clients and
repeat the lookup in the same database. The diagnostic on stderr confirms
recovery or reports a cleanup failure. A negative control holds an
`AccessShareLock` to verify that a successful read alone cannot pass the check.
Run all tests with `python3 -m unittest -v`. The included GitHub Actions workflow
uses Ubuntu 24.04.

## License

MIT. PostgreSQL is installed separately. No third-party binaries are bundled.
