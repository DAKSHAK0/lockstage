"""Rehearse fixed PostgreSQL migrations against synthetic readers and writers."""
import argparse
import json
import os
from pathlib import Path
import re
import select
import shutil
import subprocess as sp
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager

from index_report import render_html

LOCK_TIMEOUT_MS = 4000
HOLD_MS = 250
PORT = "5432"
LOOKUP = "SELECT status FROM orders WHERE id = 42"
WRITE = "UPDATE orders SET status = 'sent' WHERE id = 42 RETURNING pg_backend_pid(), status"
INDEX_DDL = "CREATE INDEX orders_status_idx ON orders(status)"
CONCURRENT_DDL = "CREATE INDEX CONCURRENTLY orders_status_idx ON orders(status)"
DDL = "ALTER TABLE orders ADD COLUMN shipped_at timestamptz"
FOLLOW_UP = "SET LOCAL work_mem = '4MB'"
SEED = """
CREATE TABLE orders (id integer PRIMARY KEY, status text NOT NULL);
INSERT INTO orders SELECT i, 'pending' FROM generate_series(1, 1000) AS i;
"""
# Observe from a separate session so the last statement of the idle holder is DDL.
OBSERVE = """
SELECT COALESCE((
SELECT json_build_object(
    'reader_pid', w.pid, 'blocked_sql', reader.query, 'requested', w.mode,
    'blocker_pid', h.pid, 'last_sql', rtrim(holder.query, ';'), 'held', h.mode,
    'relation', w.relation::regclass::text, 'blocker_state', holder.state
)
FROM pg_locks w JOIN pg_locks h
  ON h.relation = w.relation AND h.database = w.database
JOIN pg_stat_activity reader ON reader.pid = w.pid
JOIN pg_stat_activity holder ON holder.pid = h.pid
WHERE w.locktype = 'relation' AND w.relation = 'orders'::regclass
  AND NOT w.granted AND w.mode = 'AccessShareLock'
  AND h.granted AND h.mode = 'AccessExclusiveLock'
  AND holder.state = 'idle in transaction' AND reader.wait_event_type = 'Lock'
  AND h.pid = {pid} AND h.pid = ANY(pg_blocking_pids(w.pid))
), 'null'::json)
"""


def check_tools():
    """Probe trusted binaries without creating a cluster or connecting to PostgreSQL."""
    path = os.environ.get("PATH")
    tools = ("initdb", "postgres", "psql")
    missing = [tool for tool in tools if not path or not shutil.which(tool, path=path)]
    if missing:
        raise RuntimeError(
            f"Missing PostgreSQL tools on PATH: {', '.join(missing)}. "
            "Install PostgreSQL 16 server and client tools and add their bin directory to PATH."
        )
    versions = {}
    for tool in tools:
        try:
            probe = sp.run([tool, "--version"], env=dict(PATH=path, LC_ALL="C"),
                           capture_output=True, timeout=3, check=True)
        except (OSError, sp.SubprocessError) as exc:
            raise RuntimeError(f"Cannot run {tool} --version. Check PATH. Details: {exc}") from exc
        banner = probe.stdout.decode("utf-8", errors="replace").strip()
        match = re.fullmatch(rf"{tool} \(PostgreSQL\) (\d+\.\d+)(?: [^\n]+)?", banner)
        if not match:
            raise RuntimeError(f"Unexpected {tool} --version output. Check PATH.")
        version = match.group(1)
        if version.split(".")[0] != "16":
            raise RuntimeError(
                f"{tool} reports PostgreSQL {version}. Put PostgreSQL 16 first on PATH."
            )
        versions[tool] = version
    return versions


@contextmanager
def cluster():
    check_tools()
    path = os.environ["PATH"]
    # No inherited libpq routing, startup scripts or existing data directories.
    with tempfile.TemporaryDirectory(prefix="plr-", dir="/tmp") as root:
        data = str(Path(root) / "data")
        env = dict(PATH=path, HOME=root, LC_ALL="C")
        sp.run(["initdb", "-D", data, "-U", "lab", "-A", "trust",
                "--no-locale", "-E", "UTF8"], env=env, check=True,
               stdout=sp.DEVNULL, timeout=30)
        server = sp.Popen(["postgres", "-D", data, "-k", root, "-h", "", "-p", PORT,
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
                    "-h", root, "-p", PORT, "-U", "lab", "-d", "postgres"]
            yield args, dict(env, PGCONNECT_TIMEOUT="3")
        finally:
            server.terminate()
            try:
                server.wait(timeout=10)
            except sp.TimeoutExpired:
                server.kill()
                server.wait(timeout=3)


def exchange(proc, sql, *, terminator=";", timeout=7):
    """One line of output per request to the psql session."""
    proc.stdin.write(sql + terminator + "\n")
    proc.stdin.flush()
    if not select.select([proc.stdout], [], [], timeout)[0]:
        raise TimeoutError("psql session stalled")
    line = proc.stdout.readline()
    if not line:
        raise RuntimeError("psql session closed")
    return line.strip()


def verify_cleanup(args, env):
    """Check before closing the holder, so disconnect cannot mask a missed rollback."""
    locks = """
        SELECT 'lock', l.pid, l.locktype, l.mode
        FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid
        WHERE a.backend_type = 'client backend' AND a.datname = current_database()
          AND l.pid <> pg_backend_pid() AND l.granted
        ORDER BY (l.locktype = 'relation') DESC, l.pid LIMIT 1
    """
    try:
        probe = sp.run(args + ["-c", locks, "-c", LOOKUP], env=env,
                       capture_output=True, text=True, timeout=3)
    except sp.TimeoutExpired as exc:
        raise RuntimeError("cleanup probe exceeded 3 s, check migration rollback") from exc
    # Each -c runs in its own transaction. Only the lookup should return a row.
    rows = probe.stdout.splitlines()
    if rows and rows[0].startswith("lock|"):
        raise RuntimeError(f"check rollback for retained lock (PID|type|mode) {rows[0][5:]}")
    if probe.returncode or rows != ["pending"]:
        raise RuntimeError("fresh lookup failed after rollback, check the orders table")


def measure(args, env, migration_session=None):
    start = time.monotonic()
    evidence = None
    with sp.Popen(args + ["-c", LOOKUP], env=env,
                  stdout=sp.PIPE, stderr=sp.PIPE, text=True) as reader:
        try:
            if migration_session is not None:
                holder, holder_pid = migration_session
                with sp.Popen(args, env=env, stdin=sp.PIPE, stdout=sp.PIPE,
                              text=True) as observer:
                    try:
                        sql = OBSERVE.format(pid=holder_pid)
                        while time.monotonic() - start < 2 and reader.poll() is None:
                            evidence = json.loads(exchange(observer, sql))
                            if evidence:
                                time.sleep(HOLD_MS / 1000)
                                break
                            time.sleep(.02)
                    finally:
                        observer.kill()
                exchange(holder, "ROLLBACK; SELECT 1")
            output, error = reader.communicate(timeout=7)
            if reader.returncode and "due to lock timeout" in error:
                message = (
                    f"{LOOKUP} was canceled because it could not acquire "
                    f"its table lock within {LOCK_TIMEOUT_MS} ms."
                )
                if migration_session is not None:
                    try:
                        verify_cleanup(args, env)
                    except (RuntimeError, OSError) as exc:
                        raise RuntimeError(f"{message} Cleanup failed: {exc}") from exc
                    message += (
                        " Rollback verified. No client locks remain. Fresh lookup returned pending."
                    )
                raise TimeoutError(message)
            value = output.strip()
            if reader.returncode or value != "pending":
                raise RuntimeError("order lookup failed")
        finally:
            if reader.poll() is None:
                reader.kill()
    return dict(elapsed_ms=round((time.monotonic() - start) * 1000, 2),
                result=value, blocked_by_migration=bool(evidence),
                **(evidence or {"reader_pid": None}))


def release_index(holder):
    clean = """
        ROLLBACK;
        SELECT to_regclass('orders_status_idx') IS NULL AND NOT EXISTS (
            SELECT FROM pg_locks WHERE pid = pg_backend_pid()
            AND relation = 'orders'::regclass AND granted
        )
    """
    if exchange(holder, clean) != "t":
        raise RuntimeError("index control left an index or table lock after rollback")


class WriterTimeout(TimeoutError):
    """Preserve the timeout cause independently of the recovery check."""

    def __init__(self, message, code, cleanup):
        super().__init__(message)
        self.code = code
        self.cleanup = cleanup


class WriterCleanupError(RuntimeError):
    """The writer scenario could not verify index rollback or cleanup."""


def read_during_write_wait(args, env, holder):
    # Read live lock state from the holder. SQL text alone cannot establish a wait.
    wait_sql = """
        SELECT COALESCE((
            SELECT json_build_object('writer_pid', pid, 'blocker_pid', pg_backend_pid(),
                                     'requested', mode, 'wait_start', waitstart)
            FROM pg_locks WHERE relation = 'orders'::regclass AND locktype = 'relation'
              AND mode = 'RowExclusiveLock' AND NOT granted AND waitstart IS NOT NULL
              AND pg_backend_pid() = ANY(pg_blocking_pids(pid))
              AND EXISTS (
                  SELECT FROM pg_locks h WHERE h.pid = pg_backend_pid()
                  AND h.relation = 'orders'::regclass AND h.granted AND h.mode = 'ShareLock'
              )
        ), 'null'::json)
    """
    cmd = args + ["-c", "BEGIN", "-c", WRITE, "-c", "ROLLBACK"]
    wait = None
    client_timeout = False
    started = time.monotonic()
    with sp.Popen(cmd, env=env, stdout=sp.PIPE, stderr=sp.PIPE, text=True) as writer:
        try:
            deadline = time.monotonic() + 2
            while writer.poll() is None and (remaining := deadline - time.monotonic()) > 0:
                wait = json.loads(exchange(holder, wait_sql, timeout=remaining))
                if wait:
                    break
                time.sleep(.02)
            if wait:
                result = measure(args, env)
                same_wait = json.loads(exchange(holder, wait_sql, timeout=2)) == wait
            # A disappearing wait may mean PostgreSQL canceled the UPDATE.
            # Collect the writer diagnostic before deciding why the wait ended.
            try:
                release_index(holder)
            except (OSError, RuntimeError) as exc:
                raise WriterCleanupError(str(exc)) from exc
            try:
                output, error = writer.communicate(timeout=3)
            except sp.TimeoutExpired:
                client_timeout = True
                writer.kill()
                output, error = writer.communicate(timeout=2)
        finally:
            if writer.poll() is None:
                writer.kill()

    elapsed = round((time.monotonic() - started) * 1000, 2)
    failure = None
    if client_timeout:
        code = "writer_client_timeout"
        failure = "Writer client did not finish within 3 s after index rollback."
    elif writer.returncode and "due to lock timeout" in error:
        code = "writer_lock_timeout"
        failure = f"PostgreSQL canceled {WRITE} after a {LOCK_TIMEOUT_MS} ms lock timeout."
    try:
        verify_cleanup(args, env)
    except (OSError, RuntimeError) as exc:
        if failure:
            raise WriterTimeout(f"{failure} Cleanup failed: {exc}", code, "failed") from exc
        raise WriterCleanupError(str(exc)) from exc
    if failure:
        raise WriterTimeout(
            f"{failure} Index rollback verified. No client locks remain. "
            "Fresh lookup returned pending.", code, "verified"
        )
    if not wait:
        raise RuntimeError("could not confirm the index blocked the writer")
    if not same_wait:
        raise RuntimeError("writer wait changed before the read completed")
    if writer.returncode or output.strip() != f"{wait['writer_pid']}|sent":
        raise RuntimeError("waiting writer did not update order 42 after index rollback")
    wait.pop("wait_start")
    result["writer"] = dict(wait, blocked_sql=WRITE, blocked_by_migration=True,
                            result="sent", elapsed_ms=elapsed, rollback_verified=True)
    return result


def index_control(args, env, holder, *, with_writer, origin=None):
    """Bracket the read with lock checks in the same uncommitted transaction."""
    held = """
        SELECT EXISTS (
            SELECT FROM pg_locks WHERE pid = pg_backend_pid()
            AND relation = 'orders'::regclass AND granted AND mode = 'ShareLock'
        )
    """
    if exchange(holder, f"BEGIN; {INDEX_DDL}; {held}") != "t":
        raise RuntimeError("CREATE INDEX did not hold ShareLock on orders")
    if with_writer:
        started = time.monotonic()
        result = read_during_write_wait(args, env, holder)
        if origin is not None:
            result["probe_start_ms"] = round((started - origin) * 1000, 2)
    else:
        result = measure(args, env)
        if exchange(holder, held) != "t":
            raise RuntimeError("index lock disappeared before lookup completion")
        release_index(holder)
    result.update(migration_sql=INDEX_DDL, held="ShareLock", relation="orders",
                  completed_before_rollback=True, rollback_verified=True)
    return result


def probe_index_phase(args, env, build, gate, phase, ready, origin):
    progress = f"""
        SELECT json_build_object('builder_pid', p.pid, 'phase', p.phase,
                                 'held', l.mode, 'waiting_for_pid', p.current_locker_pid,
                                 'index_oid', p.index_relid::int8, 'index_ready', i.indisready,
                                 'index_valid', i.indisvalid)
        FROM pg_stat_progress_create_index p JOIN pg_locks l
          ON p.pid = l.pid AND p.relid = l.relation AND p.datid = l.database
        JOIN pg_index i ON i.indexrelid = p.index_relid AND i.indrelid = p.relid
        WHERE p.relid = 'orders'::regclass AND p.command = 'CREATE INDEX CONCURRENTLY'
          AND p.phase = '{phase}'
          AND p.current_locker_pid = {gate} AND {gate} = ANY(pg_blocking_pids(p.pid))
          AND l.mode = 'ShareUpdateExclusiveLock' AND l.granted
    """

    def observe():
        # A new connection avoids stale progress snapshots in the blocking transaction.
        row = sp.check_output(args + ["-c", progress], env=env, text=True, timeout=2)
        return json.loads(row) if row.strip() else None

    deadline = time.monotonic() + 2
    while build.poll() is None and time.monotonic() < deadline:
        evidence = observe()
        if evidence:
            break
        time.sleep(.02)
    else:
        raise RuntimeError(f"could not verify concurrent build phase: {phase}")
    if evidence["index_ready"] != ready or evidence["index_valid"]:
        raise RuntimeError(f"unexpected index state during {phase}")

    probe_start_ms = round((time.monotonic() - origin) * 1000, 2)
    reader = measure(args, env)
    start = time.monotonic()
    output = sp.check_output(args + ["-c", "BEGIN", "-c", WRITE, "-c", "ROLLBACK",
                                     "-c", LOOKUP], env=env, text=True, timeout=2)
    elapsed = round((time.monotonic() - start) * 1000, 2)
    update, restored = output.splitlines()
    pid, status = update.split("|")
    if status != "sent" or restored != "pending" or observe() != evidence:
        raise RuntimeError(f"could not verify read, update and rollback during {phase}")
    return dict(evidence, reader=reader, probe_start_ms=probe_start_ms,
                writer=dict(writer_pid=int(pid), result=status, elapsed_ms=elapsed,
                            blocked_by_migration=False, rollback_verified=True))


def concurrent_index(args, env, holder, origin):
    writer_lock = "BEGIN; LOCK orders IN ROW EXCLUSIVE MODE; SELECT pg_backend_pid()"
    snapshot = ("BEGIN ISOLATION LEVEL REPEATABLE READ; "
                "SELECT pg_backend_pid() FROM orders WHERE id = 1")
    release = "ROLLBACK; SELECT 1"
    first = int(exchange(holder, writer_lock))
    holder_active = True
    # CONCURRENTLY runs outside BEGIN. Each new blocker starts only once
    # the preceding wait is confirmed, before the previous blocker releases.
    with (sp.Popen(args, env=env, stdin=sp.PIPE, stdout=sp.PIPE, text=True) as second,
          sp.Popen(args + ["-c", CONCURRENT_DDL], env=env, stdout=sp.DEVNULL) as build):
        try:
            before_build = probe_index_phase(
                args, env, build, first, "waiting for writers before build", False, origin)
            next_writer = int(exchange(second, writer_lock))
            exchange(holder, release)
            holder_active = False
            before_validation = probe_index_phase(
                args, env, build, next_writer, "waiting for writers before validation", True, origin)
            old_snapshot = int(exchange(holder, snapshot))
            holder_active = True
            exchange(second, release)
            after_validation = probe_index_phase(
                args, env, build, old_snapshot, "waiting for old snapshots", True, origin)
            phases = [before_build, before_validation, after_validation]
            if len({(p["builder_pid"], p["index_oid"]) for p in phases}) != 1:
                raise RuntimeError("concurrent index identity changed between phases")
        finally:
            # Closing the second client also releases its lock on early failure.
            second.kill()
            try:
                if holder_active:
                    exchange(holder, release)
                build.wait(timeout=7)
            finally:
                if build.poll() is None:
                    build.kill()
        if build.returncode:
            raise RuntimeError("concurrent index build failed after releasing the blockers")

    valid = exchange(holder, """
        SELECT EXISTS (SELECT FROM pg_index WHERE indexrelid = 'orders_status_idx'::regclass
                       AND indrelid = 'orders'::regclass AND indisready AND indisvalid)
    """)
    if valid != "t":
        raise RuntimeError("concurrent index is not valid and ready")
    if exchange(holder, "DROP INDEX orders_status_idx; SELECT to_regclass('orders_status_idx') IS NULL") != "t":
        raise RuntimeError("concurrent index cleanup failed")
    verify_cleanup(args, env)
    # Keep the original summary fields scoped to the pre-build observation.
    summary = {key: before_build[key] for key in
               ("builder_pid", "phase", "held", "waiting_for_pid", "reader", "writer")}
    return dict(summary, migration_sql=CONCURRENT_DDL, phases=phases,
                index_valid_before_drop=True, cleanup_verified=True)


@contextmanager
def timeline_client(args, env, commands, *, stderr=None):
    cmd = args + [item for sql in commands for item in ("-c", sql)]
    with sp.Popen(cmd, env=env, stdout=sp.PIPE, stderr=stderr, text=True) as client:
        try:
            yield client
        finally:
            if client.poll() is None:
                # The holder rolls back first so the writer can finish its own rollback.
                try:
                    client.communicate(timeout=2)
                except sp.TimeoutExpired:
                    client.kill()


def timeline_wait(holder, requested, held, client, deadline):
    # Both modes come from the built-in scenario, never user SQL.
    sql = f"""
        SELECT COALESCE((
            SELECT json_build_object('pid', w.pid, 'blocker_pid', h.pid,
                   'requested', w.mode, 'held', h.mode, 'since', w.waitstart)
            FROM pg_locks w JOIN pg_locks h
              ON w.database = h.database AND w.relation = h.relation
            WHERE w.relation = 'orders'::regclass AND w.locktype = 'relation'
              AND w.mode = '{requested}' AND NOT w.granted AND w.waitstart IS NOT NULL
              AND h.mode = '{held}' AND h.granted AND h.pid = pg_backend_pid()
              AND h.pid = ANY(pg_blocking_pids(w.pid))
        ), 'null'::json)
    """
    while client.poll() is None and (remaining := deadline - time.monotonic()) > 0:
        try:
            observed = json.loads(exchange(holder, sql, timeout=remaining))
        except TimeoutError as exc:
            # The final query can consume the rest of the observation window.
            raise RuntimeError(f"could not confirm {requested} waiting on {held}: {exc}") from exc
        if observed:
            return observed
        time.sleep(.01)
    raise RuntimeError(f"could not confirm {requested} waiting on {held}")


QUEUE_RELEASE_MS = 1500


def queued_probes(holder, migration, deadline):
    # A queued exclusive request can block later compatible requests.
    sql = f"""
        SELECT COALESCE((
            SELECT json_build_object('reader', r.pid, 'writer', w.pid)
            FROM pg_locks m JOIN pg_locks r USING (relation) JOIN pg_locks w USING (relation)
            WHERE m.relation = 'orders'::regclass AND m.pid = {migration}
              AND m.mode = 'AccessExclusiveLock' AND NOT m.granted
              AND pg_backend_pid() = ANY(pg_blocking_pids(m.pid))
              AND r.mode = 'AccessShareLock' AND NOT r.granted
              AND w.mode = 'RowExclusiveLock' AND NOT w.granted
              AND m.pid = ANY(pg_blocking_pids(r.pid))
              AND m.pid = ANY(pg_blocking_pids(w.pid))
        ), 'null'::json)
    """
    while (remaining := deadline - time.monotonic()) > 0:
        probes = json.loads(exchange(holder, sql, timeout=remaining))
        if probes:
            return probes
        time.sleep(.01)
    raise RuntimeError("could not confirm both probes behind the queued ALTER")


def is_lock_timeout(error):
    expected = "ERROR: 55P03: canceling statement due to lock timeout".split()
    return any(line.split() == expected for line in error.splitlines())


def queue_trial(args, env, holder, *, short):
    timeout = 800 if short else LOCK_TIMEOUT_MS
    # Server timestamps bracket each application statement independently of
    # when Python collects the two clients' results.
    stamp = "SELECT extract(epoch FROM clock_timestamp())"

    def connect(stack):
        client = stack.enter_context(sp.Popen(args, env=env, stdin=sp.PIPE, stdout=sp.PIPE,
                                              text=True))
        stack.callback(client.kill)
        return client, int(exchange(client, "SELECT pg_backend_pid()"))

    def dispatch(client, sql):
        client.stdin.write(f"BEGIN;\n{stamp};\n{sql};\n{stamp};\nROLLBACK;\n\\q\n")
        client.stdin.flush()

    def finish(client, pid, result):
        output, _ = client.communicate(timeout=3)
        lines = output.splitlines()
        if client.returncode or len(lines) != 3 or lines[1] != result:
            raise RuntimeError("queued application probe failed or returned unexpected data")
        elapsed = round((float(lines[2]) - float(lines[0])) * 1000, 2)
        return dict(pid=pid, blocked_by_migration=True, elapsed_ms=elapsed,
                    result=result.split("|")[-1])

    with ExitStack() as clients:
        reader, reader_pid = connect(clients)
        writer, writer_pid = connect(clients)
        released = False
        try:
            if exchange(holder, "BEGIN; " + LOOKUP) != "pending":
                raise RuntimeError("unexpected initial order status")
            ddl = clients.enter_context(timeline_client(
                args + ["-v", "VERBOSITY=verbose"], env,
                ["BEGIN", f"SET LOCAL lock_timeout = '{timeout}ms'", DDL,
                 "SELECT pg_backend_pid()", "ROLLBACK"], stderr=sp.PIPE))
            wait = timeline_wait(holder, "AccessExclusiveLock", "AccessShareLock",
                                 ddl, time.monotonic() + 2)
            release_at = time.monotonic() + QUEUE_RELEASE_MS / 1000
            dispatch(reader, LOOKUP)
            dispatch(writer, WRITE)
            pids = queued_probes(holder, wait["pid"], release_at)
            if pids != dict(reader=reader_pid, writer=writer_pid):
                raise RuntimeError("unexpected clients behind queued ALTER")
            if not short:
                time.sleep(max(0, release_at - time.monotonic()))
                if queued_probes(holder, wait["pid"], time.monotonic() + .5) != pids:
                    raise RuntimeError("queued clients changed before blocker release")
                exchange(holder, "ROLLBACK; SELECT 1")
                released = True

            output, error = ddl.communicate(timeout=3)
            if short:
                if not ddl.returncode or not is_lock_timeout(error):
                    raise RuntimeError("expected a PostgreSQL lock timeout on the queued ALTER")
            elif ddl.returncode or output.strip() != str(wait["pid"]):
                raise RuntimeError("queued ALTER did not complete after blocker release")
            read = finish(reader, pids["reader"], "pending")
            write = finish(writer, pids["writer"], f"{pids['writer']}|sent")
            if short:
                time.sleep(max(0, release_at - time.monotonic()))
                if exchange(holder, """SELECT EXISTS (SELECT FROM pg_locks
                        WHERE pid = pg_backend_pid() AND relation = 'orders'::regclass
                          AND mode = 'AccessShareLock' AND granted)""") != "t":
                    raise RuntimeError("original read lock disappeared during timeout trial")
        finally:
            if not released:
                exchange(holder, "ROLLBACK; SELECT 1")

    verify_cleanup(args, env)
    if exchange(holder, """SELECT count(*) FROM pg_attribute
            WHERE attrelid = 'orders'::regclass AND attname = 'shipped_at'""") != "0":
        raise RuntimeError("migration column survived rollback")
    wait.pop("since")
    return dict(migration=dict(wait, lock_timeout_ms=timeout,
                               outcome="lock_timeout" if short else "completed_then_rolled_back",
                               sqlstate="55P03" if short else None),
                reader=read, writer=write, probes_finished_before_release=short,
                cleanup_verified=True)


def run_timeline(args, env, holder, scenario, hold_ms):
    alter = scenario == "add-column"
    sql, held = (DDL, "AccessExclusiveLock") if alter else (INDEX_DDL, "ShareLock")
    events = []
    start = time.monotonic_ns()

    def record(event):
        events.append(dict(at_ms=(time.monotonic_ns() - start) // 1_000_000, event=event))

    def launch(clients, *commands):
        return clients.enter_context(timeline_client(args, env, commands))

    def finish(client, expected):
        output, _ = client.communicate(timeout=2)
        if client.returncode or output.strip() != expected:
            raise RuntimeError("timeline client failed or returned unexpected data")

    blocker = int(exchange(holder, f"BEGIN; {sql}; SELECT pg_backend_pid()"))
    record("ddl_completed")
    deadline = time.monotonic() + 2
    try:
        with ExitStack() as clients:
            try:
                writer = launch(clients, "BEGIN", WRITE, "ROLLBACK")
                write = timeline_wait(holder, "RowExclusiveLock", held, writer, deadline)
                observed = [(writer, write, time.monotonic_ns())]
                record("writer_wait_observed")
                reader = launch(clients, "SELECT pg_backend_pid()", LOOKUP)
                if alter:
                    read = timeline_wait(holder, "AccessShareLock", held, reader, deadline)
                    observed.append((reader, read, time.monotonic_ns()))
                    record("reader_wait_observed")
                else:
                    output, _ = reader.communicate(timeout=max(0, deadline - time.monotonic()))
                    if reader.returncode or output.splitlines()[1:] != ["pending"]:
                        raise RuntimeError("timeline read failed under the index lock")
                    read = dict(pid=int(output.splitlines()[0]), observed_wait_ms=None)
                    record("reader_result_checked")

                if time.monotonic() >= deadline:
                    raise TimeoutError("timeline probes exceeded the 2 s observation window")
                record("hold_started")
                time.sleep(hold_ms / 1000)
                # Round down the interval strictly inside two observations of
                # the same uninterrupted wait. Never include client startup.
                end = time.monotonic_ns()
                confirm_by = time.monotonic() + .5
                for client, evidence, since in observed:
                    current = timeline_wait(holder, evidence["requested"], held, client, confirm_by)
                    if current != evidence:
                        raise RuntimeError("lock wait changed during timeline")
                    evidence.pop("since")
                    evidence["observed_wait_ms"] = (end - since) // 1_000_000
                record("waits_reconfirmed")
            finally:
                exchange(holder, "ROLLBACK; SELECT 1")
            record("ddl_rollback_confirmed")
            if alter:
                finish(reader, f"{read['pid']}\npending")
                record("reader_result_checked")
            finish(writer, f"{write['pid']}|sent")
            record("writer_result_checked")

    finally:
        verify_cleanup(args, env)
    record("cleanup_verified")
    return dict(schema_version=1, scenario=scenario, migration_sql=sql, migration_pid=blocker,
                hold_ms=hold_ms, lock_timeout_ms=LOCK_TIMEOUT_MS, timeline=events,
                reader=dict(read, sql=LOOKUP, result="pending", blocked_by_migration=alter),
                writer=dict(write, sql=WRITE, result="sent", blocked_by_migration=True,
                            rolled_back=True),
                cleanup_verified=True)


def rehearse(*, with_follow_up=False, with_writer=False, compare_indexes=False,
             timeline=None, hold_ms=HOLD_MS, compare_timeouts=False):
    statements = (DDL, FOLLOW_UP) if with_follow_up else (DDL,)
    with cluster() as (args, env):
        sp.run(args + ["-c", SEED], env=env, check=True, timeout=10)
        if not timeline and not compare_timeouts:
            control = measure(args, env)
        with sp.Popen(args, env=env, stdin=sp.PIPE, stdout=sp.PIPE, text=True) as holder:
            try:
                if compare_timeouts:
                    return dict(schema_version=1, scenario="compare_timeouts", migration_sql=DDL,
                                query=LOOKUP, update=WRITE, application_lock_timeout_ms=LOCK_TIMEOUT_MS,
                                release_target_ms=QUEUE_RELEASE_MS,
                                wait_for_release=queue_trial(args, env, holder, short=False),
                                fail_fast=queue_trial(args, env, holder, short=True))
                if timeline:
                    return run_timeline(args, env, holder, timeline, hold_ms)
                origin = time.monotonic() if compare_indexes else None
                index = index_control(args, env, holder, with_writer=with_writer or compare_indexes,
                                      origin=origin)
                if compare_indexes:
                    ordinary = dict(migration_sql=INDEX_DDL, held=index["held"],
                                    phase="after build before rollback", probe_start_ms=index["probe_start_ms"],
                                    writer=index["writer"], cleanup_verified=True)
                    ordinary["reader"] = {
                        k: index[k] for k in ("result", "elapsed_ms", "blocked_by_migration")
                    }
                    concurrent = concurrent_index(args, env, holder, origin)
                    fixture = json.loads(exchange(holder, """
                        SELECT json_build_object('postgres', current_setting('server_version'),
                                                 'rows', count(*)) FROM orders
                    """))
                    return dict(schema_version=1, scenario="compare_indexes", query=LOOKUP,
                                fixture=fixture, lock_timeout_ms=LOCK_TIMEOUT_MS,
                                update=WRITE, control=control, ordinary=ordinary,
                                concurrent=concurrent)
                pid = int(exchange(holder, "BEGIN; SELECT pg_backend_pid()"))
                # A psql acknowledgement leaves the last server-side statement intact.
                for statement in statements:
                    if exchange(holder, f"{statement};\n\\echo ready", terminator="") != "ready":
                        raise RuntimeError("migration did not acknowledge statement")
                migration = measure(args, env, (holder, pid))
            finally:
                holder.kill()
        if not migration["blocked_by_migration"]:
            raise RuntimeError("could not confirm the expected lock wait")
        if migration["blocked_sql"] != LOOKUP or migration["last_sql"] != statements[-1]:
            raise RuntimeError("observed SQL did not match the rehearsal")
        if with_follow_up:
            # pg_stat_activity has no statement history for the open transaction.
            migration.update(blocking_sql=None, attribution="uncertain")
            reason = (
                f"The order lookup ({LOOKUP}) waited for the migration transaction. "
                "PostgreSQL identified the blocking session, but its last statement "
                "alone cannot establish which statement acquired the lock."
            )
        else:
            migration["blocking_sql"] = migration.pop("last_sql")
            reason = (
                f"The order lookup ({LOOKUP}) waited because the open transaction "
                "kept its exclusive lock on orders after ALTER TABLE finished."
            )
        migration["explanation"] = (
            f"{reason} The rehearsal deliberately waited {HOLD_MS} ms. "
            f"Rollback released the lock before the {LOCK_TIMEOUT_MS} ms lock timeout."
        )
        return dict(schema_version=1, lock_timeout_ms=LOCK_TIMEOUT_MS, query=LOOKUP,
                    migration_sql="; ".join(statements),
                    control=control, index_control=index, migration=migration)


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check-tools", action="store_true",
                      help="check PostgreSQL tool versions without starting a cluster")
    mode.add_argument("--disposable-only", action="store_true",
                      help="create and remove a private synthetic cluster")
    parser.add_argument("--with-follow-up", action="store_true",
                        help="run a fixed SET LOCAL after ALTER to show attribution limits")
    parser.add_argument("--with-writer", action="store_true",
                        help="read order 42 while an UPDATE waits on the index lock")
    parser.add_argument("--json-errors", action="store_true",
                        help="also emit a JSON error on stdout for exit 1")
    parser.add_argument("--compare-timeouts", action="store_true",
                        help="compare a queued ALTER waiting for release with a short lock timeout")
    parser.add_argument("--compare-indexes", action="store_true",
                        help="compare reads and writes with ordinary and concurrent index creation")
    parser.add_argument("--timeline", choices=["add-column", "create-index"],
                        help="trace a fixed migration against one reader and one writer")
    parser.add_argument("--hold-ms", type=int, help="extra timeline hold in ms (0-1000, default 250)")
    parser.add_argument("--html", action="store_true",
                        help="write a standalone comparison to stdout instead of JSON")
    options = parser.parse_args()
    if options.html and (not (options.compare_indexes or options.compare_timeouts) or options.json_errors):
        parser.error("--html requires --compare-indexes or --compare-timeouts and cannot use --json-errors")
    if options.compare_timeouts and (options.check_tools or options.timeline or options.compare_indexes
                                     or options.with_writer or options.with_follow_up):
        parser.error("--compare-timeouts requires --disposable-only and runs its own scenario")
    if options.timeline and (options.check_tools or options.with_writer or options.with_follow_up
                             or options.compare_indexes):
        parser.error("--timeline requires --disposable-only and runs its own scenario")
    if options.hold_ms is not None and (not options.timeline or not 0 <= options.hold_ms <= 1000):
        parser.error("--hold-ms requires --timeline and a value from 0 to 1000")
    if options.compare_indexes and (options.check_tools or options.with_writer or options.with_follow_up):
        parser.error("--compare-indexes requires --disposable-only and runs its own reader and writer")
    if options.check_tools and options.with_writer:
        parser.error("--with-writer requires --disposable-only")
    if options.check_tools and options.with_follow_up:
        parser.error("--with-follow-up requires --disposable-only")
    try:
        if options.check_tools:
            print(json.dumps(check_tools(), indent=2))
            return 0
        report = rehearse(with_follow_up=options.with_follow_up, with_writer=options.with_writer,
                          compare_timeouts=options.compare_timeouts,
                          compare_indexes=options.compare_indexes, timeline=options.timeline,
                          hold_ms=HOLD_MS if options.hold_ms is None else options.hold_ms)
        print(render_html(report) if options.html else json.dumps(report, indent=2))
    except (OSError, RuntimeError, sp.SubprocessError, ValueError) as exc:
        action = "Tool check" if options.check_tools else "Rehearsal"
        if options.json_errors:
            code = "tool_check_failed" if options.check_tools else "rehearsal_failed"
            cleanup = "unknown"
            if isinstance(exc, WriterTimeout):
                code, cleanup = exc.code, exc.cleanup
            elif isinstance(exc, WriterCleanupError):
                code, cleanup = "writer_cleanup_failed", "failed"
            print(json.dumps(dict(schema_version=1, error=code, writer_cleanup=cleanup)))
        print(f"{action} failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
