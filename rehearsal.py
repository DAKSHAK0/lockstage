"""Rehearse one DDL lock against a synthetic order lookup."""
import argparse
import json
import os
from pathlib import Path
import select
import subprocess as sp
import sys
import tempfile
import time
from contextlib import contextmanager

LOCK_TIMEOUT_MS = 4000
LOOKUP = "SELECT status FROM orders WHERE id = 42"
DDL = "ALTER TABLE orders ADD COLUMN shipped_at timestamptz"
SEED = """
CREATE TABLE orders (id integer PRIMARY KEY, status text NOT NULL);
INSERT INTO orders SELECT i, 'pending' FROM generate_series(1, 1000) AS i;
"""
# Run this in the DDL transaction. Require both sides of the same relation lock.
OBSERVE = """
SELECT w.pid FROM pg_locks w JOIN pg_locks h
  ON h.relation = w.relation AND h.database = w.database
WHERE w.locktype = 'relation' AND w.relation = 'orders'::regclass
  AND NOT w.granted AND w.mode = 'AccessShareLock'
  AND h.granted AND h.mode = 'AccessExclusiveLock'
  AND h.pid = pg_backend_pid() AND h.pid = ANY(pg_blocking_pids(w.pid))
UNION ALL SELECT 0 ORDER BY 1 DESC LIMIT 1
"""


@contextmanager
def cluster():
    # No inherited libpq routing, startup scripts or existing data directories.
    with tempfile.TemporaryDirectory(prefix="plr-", dir="/tmp") as root:
        data = str(Path(root) / "data")
        env = dict(PATH=os.environ["PATH"], HOME=root, LC_ALL="C")
        sp.run(["initdb", "-D", data, "-U", "lab", "-A", "trust",
                "--no-locale", "-E", "UTF8"], env=env, check=True,
               stdout=sp.DEVNULL, timeout=30)
        server = sp.Popen(["postgres", "-D", data, "-k", root, "-h", "",
                           "-c", "log_min_messages=fatal",
                           "-c", f"lock_timeout={LOCK_TIMEOUT_MS}ms", "-c", "statement_timeout=6s",
                           "-c", "idle_in_transaction_session_timeout=8s"],
                          env=env, stdout=sp.DEVNULL)
        try:
            deadline = time.monotonic() + 10
            while not (Path(data) / "postmaster.pid").exists() or \
                    "ready" not in (Path(data) / "postmaster.pid").read_text():
                if server.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError("temporary postgres failed to start")
                time.sleep(.03)
            args = ["psql", "-XqAtw", "-v", "ON_ERROR_STOP=1",
                    "-h", root, "-p", "5432", "-U", "lab", "-d", "postgres"]
            yield args, dict(env, PGCONNECT_TIMEOUT="3")
        finally:
            server.terminate()
            try:
                server.wait(timeout=10)
            except sp.TimeoutExpired:
                server.kill()
                server.wait(timeout=3)


def exchange(proc, sql):
    """One line of output per request to the migration session."""
    proc.stdin.write(sql + ";\n")
    proc.stdin.flush()
    if not select.select([proc.stdout], [], [], 7)[0]:
        raise TimeoutError("migration session stalled")
    line = proc.stdout.readline()
    if not line:
        raise RuntimeError("migration session closed")
    return line.strip()


def measure(args, env, holder=None):
    start = time.monotonic()
    waiter = 0
    with sp.Popen(args + ["-c", LOOKUP], env=env,
                  stdout=sp.PIPE, stderr=sp.PIPE, text=True) as reader:
        try:
            if holder:
                while time.monotonic() - start < 2 and reader.poll() is None:
                    waiter = int(exchange(holder, OBSERVE))
                    if waiter:
                        time.sleep(.25)  # make the confirmed wait easy to see
                        break
                    time.sleep(.02)
                exchange(holder, "ROLLBACK; SELECT 1")
            output, error = reader.communicate(timeout=7)
            if reader.returncode and "due to lock timeout" in error:
                raise TimeoutError(
                    f"{LOOKUP} was canceled because it could not acquire "
                    f"its table lock within {LOCK_TIMEOUT_MS} ms."
                )
            value = output.strip()
            if reader.returncode or value != "pending":
                raise RuntimeError("order lookup failed")
        finally:
            if reader.poll() is None:
                reader.kill()
    return dict(elapsed_ms=round((time.monotonic() - start) * 1000, 2),
                result=value, blocked_by_migration=bool(waiter), reader_pid=waiter or None)


def rehearse():
    with cluster() as (args, env):
        sp.run(args + ["-c", SEED], env=env, check=True, timeout=10)
        control = measure(args, env)
        with sp.Popen(args, env=env, stdin=sp.PIPE, stdout=sp.PIPE, text=True) as holder:
            try:
                pid = int(exchange(holder, f"BEGIN; {DDL}; SELECT pg_backend_pid()"))
                migration = measure(args, env, holder)
            finally:
                holder.terminate()
        if not migration["blocked_by_migration"]:
            raise RuntimeError("could not confirm the expected lock wait")
        migration.update(explanation=(
            f"The order lookup ({LOOKUP}) waited because ALTER TABLE held "
            "an exclusive lock on orders. Rollback released the lock "
            f"before the {LOCK_TIMEOUT_MS} ms lock timeout."
        ), blocker_pid=pid, held="AccessExclusiveLock",
                         requested="AccessShareLock")
        return dict(schema_version=1, lock_timeout_ms=LOCK_TIMEOUT_MS, query=LOOKUP, migration_sql=DDL,
                    control=control, migration=migration)


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--disposable-only", action="store_true", required=True,
                        help="create and remove a private synthetic cluster")
    parser.parse_args()
    try:
        print(json.dumps(rehearse(), indent=2))
    except (OSError, RuntimeError, sp.SubprocessError, ValueError) as exc:
        print(f"Rehearsal failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
