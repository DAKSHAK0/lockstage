import io
from html import unescape
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import index_report
import rehearsal


class Guard(unittest.TestCase):
    def test_migration_timeout_requires_lock_diagnostic(self):
        for error in ("ERROR:  57014: canceling statement due to statement timeout",
                      "ERROR:  55P03: could not obtain lock on relation", "connection lost"):
            self.assertFalse(rehearsal.is_lock_timeout(error))


    def test_reject_before_launch(self):
        for flags in (["--compare-timeouts"], ["--check-tools", "--compare-timeouts"],
                      ["--disposable-only", "--compare-timeouts", "--compare-indexes"],
                      ["--disposable-only", "--compare-timeouts", "--timeline", "add-column"],
                      ["--disposable-only", "--compare-timeouts", "--with-writer"],
                      ["--disposable-only", "--compare-timeouts", "--html", "--json-errors"],
                      ["--disposable-only", "--html"],
                      ["--disposable-only", "--compare-indexes", "--html", "--json-errors"],
                      ["--timeline", "add-column"], ["--check-tools", "--timeline", "create-index"],
                      ["--disposable-only", "--timeline", "DROP TABLE orders"],
                      ["--disposable-only", "--timeline", "add-column", "--hold-ms", "-1"],
                      ["--disposable-only", "--timeline", "add-column", "--hold-ms", "1001"],
                      ["--disposable-only", "--hold-ms", "50"],
                      ["--disposable-only", "--timeline", "create-index", "--compare-indexes"],
                      ["--compare-indexes"], ["--check-tools", "--compare-indexes"],
                      ["--disposable-only", "--compare-indexes", "--with-writer"],
                      [], ["--disp"], ["--with-follow-up"],
                      ["--check-tools", "--with-follow-up"],
                      ["--with-writer"], ["--check-tools", "--with-writer"],
                      ["--check-tools", "--disposable-only"],
                      ["--disposable-only", "--dsn", "forbidden"]):
            with self.subTest(flags=flags), patch.object(sys, "argv", ["cli", *flags]), \
                    patch("sys.stderr"), patch.object(rehearsal, "rehearse") as run:
                with self.assertRaises(SystemExit) as error:
                    rehearsal.main()
                self.assertEqual(error.exception.code, 2)
                run.assert_not_called()

    def test_missing_tools_before_cluster_creation(self):
        with tempfile.TemporaryDirectory() as folder:
            # A client-only PATH should point out the missing server tools.
            (Path(folder) / "psql").symlink_to(sys.executable)
            for env, missing in (({}, "initdb, postgres, psql"),
                                 ({"PATH": ""}, "initdb, postgres, psql"),
                                 ({"PATH": folder}, "initdb, postgres")):
                with self.subTest(env=env):
                    result = subprocess.run(
                        [sys.executable, rehearsal.__file__, "--disposable-only"],
                        env=env, text=True, capture_output=True, timeout=5)
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(result.stdout, "")
                    self.assertIn(f"Missing PostgreSQL tools on PATH: {missing}.", result.stderr)
                    self.assertIn("bin directory", result.stderr)
                    self.assertNotIn("Traceback", result.stderr)

    def test_version_checks_never_initialize_a_cluster(self):
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "calls"
            for name in ("initdb", "postgres", "psql"):
                tool = Path(folder) / name
                tool.write_text(
                    "#!/bin/sh\n"
                    f'echo "{name} $*" >> "{log}"\n'
                    f'echo "{name} (PostgreSQL) 16.2 (Ubuntu 16.2-1)"\n'
                )
                tool.chmod(0o700)

            def run(flag):
                log.write_text("")
                result = subprocess.run(
                    [sys.executable, rehearsal.__file__, flag], env={"PATH": folder},
                    text=True, capture_output=True, timeout=6)
                self.assertEqual(log.read_text().splitlines(),
                                 ["initdb --version", "postgres --version", "psql --version"])
                return result

            result = run("--check-tools")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout),
                             {"initdb": "16.2", "postgres": "16.2", "psql": "16.2"})
            for command, expected in (
                ("echo 'psql (PostgreSQL) 15.4'", "psql reports PostgreSQL 15.4"),
                ("echo 'Python 3.12'", "Unexpected psql --version"),
                ("exit 17", "Cannot run psql --version"),
            ):
                with self.subTest(command=command):
                    (Path(folder) / "psql").write_text(
                        f'#!/bin/sh\necho "psql $*" >> "{log}"\n{command}\n')
                    for flag in ("--check-tools", "--disposable-only"):
                        result = run(flag)
                        self.assertEqual(result.returncode, 1)
                        self.assertEqual(result.stdout, "")
                        self.assertIn(expected, result.stderr)


class SavedComparison(unittest.TestCase):
    script = Path(__file__).with_name("index_report.py")
    sample = script.with_name("sample-comparison.json")

    def render(self, data):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "saved.json"
            source.write_bytes(data)
            run = subprocess.run(
                [sys.executable, str(self.script.resolve()), str(source)],
                cwd=directory, env={"PATH": "/nonexistent"}, capture_output=True,
                text=True, timeout=5)
            self.assertEqual(source.read_bytes(), data)
            self.assertEqual(list(Path(directory).iterdir()), [source])
            return run

    def test_standalone_round_trip(self):
        report = json.loads(self.sample.read_bytes())
        report["fixture"]["postgres"] = '16 <img src="bad">'
        report["ordinary"]["migration_sql"] += " -- </pre><script>bad()</script> &"
        run = self.render(json.dumps(report).encode())
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn("<img", run.stdout)
        self.assertNotIn("<script", run.stdout)
        visible, embedded = run.stdout.split('<pre id="report">')
        self.assertIn("16 &lt;img", visible)
        self.assertIn("&lt;/pre&gt;&lt;script&gt;bad()&lt;/script&gt; &amp;", visible)
        self.assertEqual(json.loads(unescape(embedded.split("</pre>")[0])), report)

    def test_saved_timeouts(self):
        report = json.loads(self.script.with_name("sample-timeouts.json").read_bytes())
        report["migration_sql"] += " -- </pre><script>bad()</script>"
        run = self.render(json.dumps(report).encode())
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn("<script", run.stdout)
        self.assertIn("&lt;/pre&gt;&lt;script&gt;", run.stdout)
        self.assertIn("--compare-timeouts --html", run.stdout)
        self.assertEqual(run.stdout.rstrip(), index_report.render_html(report))
        for change in (
            lambda r: r.pop("fail_fast"),
            lambda r: r["wait_for_release"].pop("cleanup_verified"),
            lambda r: r["fail_fast"].update(cleanup_verified=False),
            lambda r: r["fail_fast"]["migration"].update(sqlstate="57014"),
            lambda r: r["wait_for_release"]["migration"].update(outcome="lock_timeout"),
            lambda r: r["fail_fast"]["reader"].update(elapsed_ms=-1),
            lambda r: r["wait_for_release"]["writer"].update(blocked_by_migration=False),
            lambda r: r["fail_fast"].update(probes_finished_before_release=False),
        ):
            with self.subTest(line=change.__code__.co_firstlineno):
                damaged = json.loads(json.dumps(report))
                change(damaged)
                run = self.render(json.dumps(damaged).encode())
                self.assertEqual(run.returncode, 1)
                self.assertEqual(run.stdout, "")
                self.assertIn("Cannot render comparison", run.stderr)

    def test_invalid_files_emit_no_page(self):
        for data in (b'{"schema_version":', b'{"x":1,"x":2}', b'[]', b'\xff',
                     self.script.with_name("sample.json").read_bytes(),
                     self.sample.read_bytes().replace(b'"schema_version": 1', b'"schema_version": 2')):
            with self.subTest(prefix=data[:40]):
                run = self.render(data)
                self.assertEqual(run.returncode, 1)
                self.assertEqual(run.stdout, "")
                self.assertTrue(run.stderr.startswith("Cannot render comparison:"))

    def test_incomplete_or_contradictory_evidence(self):
        for change in (
            lambda r: r.update(schema_version=True),
            lambda r: r.update(scenario="other"),
            lambda r: r["control"].update(elapsed_ms=float("nan")),
            lambda r: r["ordinary"]["writer"].update(blocked_by_migration=False),
            lambda r: r["ordinary"].update(cleanup_verified=1),
            lambda r: r["concurrent"]["phases"].pop(),
            lambda r: r["concurrent"]["phases"].reverse(),
            lambda r: r["concurrent"]["writer"].update(writer_pid=1),
            lambda r: r["concurrent"]["phases"][1].pop("probe_start_ms"),
            lambda r: r["concurrent"]["phases"][2].update(probe_start_ms=0),
            lambda r: r["concurrent"]["phases"][2]["writer"].update(rollback_verified=False),
        ):
            with self.subTest(line=change.__code__.co_firstlineno):
                report = json.loads(self.sample.read_bytes())
                change(report)
                with self.assertRaises(ValueError):
                    index_report.validate_comparison(report)


class Smoke(unittest.TestCase):
    def test_duplicate_unique_index_failure_and_retry(self):
        demo = Path(rehearsal.__file__).with_name("duplicate_index_demo.py")
        command = [sys.executable, str(demo)]
        guarded = subprocess.run(command, timeout=8, capture_output=True, text=True)
        self.assertEqual(guarded.returncode, 2)
        self.assertEqual(guarded.stdout, "")
        self.assertIn("--disposable-only", guarded.stderr)
        live = subprocess.run(command + ["--disposable-only"], timeout=75,
                              capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(live.stdout), {
            "ordinary": {"sqlstate": "23505", "after_failure": "absent",
                         "after_retry": "valid"},
            "concurrent": {"sqlstate": "23505", "after_failure": "invalid",
                           "after_retry": "valid"},
        })

    def test_timeout_html_matches_live_observations(self):
        page = subprocess.run(
            [sys.executable, rehearsal.__file__, "--disposable-only", "--compare-timeouts", "--html"],
            timeout=60, capture_output=True, text=True, check=True).stdout
        self.assertNotRegex(page.lower(), r"<script|(?:src|href)=|@import|url\(")
        payload = page.split('<pre id="report">')[1].split("</pre>")[0]
        report = json.loads(unescape(payload))
        self.assertEqual(report["scenario"], "compare_timeouts")
        table = page.split("<tbody>")[1].split("</tbody>")[0]
        self.assertIn("Completed, then rolled back", table)
        self.assertIn("55P03", table)
        self.assertEqual(table.count("Verified"), 2)
        for key, label in (("wait_for_release", "Wait for release"), ("fail_fast", "Fail fast")):
            trial = report[key]
            self.assertTrue(trial["cleanup_verified"])
            for role in ("reader", "writer"):
                row = table.split(f"{role.title()} elapsed</th>")[1].split("</tr>")[0]
                cell = row.split(f'data-label="{label}">')[1].split("</td>")[0]
                self.assertIn(f"{trial[role]['elapsed_ms']:,.2f} ms", cell)
                self.assertIn(trial[role]["result"], cell)

    def test_compare_timeouts(self):
        run = subprocess.run(
            [sys.executable, rehearsal.__file__, "--disposable-only", "--compare-timeouts"],
            timeout=60, capture_output=True, text=True, check=True)
        report = json.loads(run.stdout)
        self.assertEqual(report["scenario"], "compare_timeouts")
        self.assertEqual(report["application_lock_timeout_ms"], 4000)
        for name, timeout, outcome, code in (
                ("wait_for_release", 4000, "completed_then_rolled_back", None),
                ("fail_fast", 800, "lock_timeout", "55P03")):
            trial = report[name]
            ddl = trial["migration"]
            self.assertEqual(ddl["outcome"], outcome)
            self.assertEqual(ddl["sqlstate"], code)
            self.assertEqual(ddl["lock_timeout_ms"], timeout)
            self.assertEqual(ddl["held"], "AccessShareLock")
            self.assertEqual(ddl["requested"], "AccessExclusiveLock")
            self.assertIs(trial["probes_finished_before_release"], name == "fail_fast")
            self.assertTrue(trial["cleanup_verified"])
            self.assertEqual(len({ddl["pid"], ddl["blocker_pid"], trial["reader"]["pid"],
                                  trial["writer"]["pid"]}), 4)
            for role, result in (("reader", "pending"), ("writer", "sent")):
                self.assertTrue(trial[role]["blocked_by_migration"])
                self.assertEqual(trial[role]["result"], result)
                self.assertGreater(trial[role]["elapsed_ms"], 0)


    def test_live_cli(self):
        env = dict(os.environ, PGSERVICE="invalid-service", PGHOST="/invalid",
                   PGDATABASE="missing", PGOPTIONS="-c invalid=1")
        result = subprocess.run(
            [sys.executable, str(Path(rehearsal.__file__)), "--disposable-only"],
            env=env, text=True, stdout=subprocess.PIPE, timeout=75, check=True)
        report = json.loads(result.stdout)
        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(report["query"], rehearsal.LOOKUP)
        control, migration = report["control"], report["migration"]
        index = report["index_control"]
        self.assertNotIn("writer", index)
        self.assertEqual(index["migration_sql"], "CREATE INDEX orders_status_idx ON orders(status)")
        self.assertEqual(index["held"], "ShareLock")
        self.assertEqual(index["relation"], "orders")
        self.assertEqual(index["result"], "pending")
        self.assertIs(index["blocked_by_migration"], False)
        self.assertIs(index["completed_before_rollback"], True)
        self.assertIs(index["rollback_verified"], True)
        self.assertEqual(control["result"], "pending")
        self.assertEqual(migration["result"], "pending")
        self.assertIs(control["blocked_by_migration"], False)
        self.assertIs(migration["blocked_by_migration"], True)
        self.assertNotIn("blocking_sql", control)
        self.assertEqual(migration["blocked_sql"], rehearsal.LOOKUP)
        self.assertEqual(migration["blocking_sql"], rehearsal.DDL)
        self.assertEqual(migration["relation"], "orders")
        self.assertEqual(migration["blocker_state"], "idle in transaction")
        self.assertEqual(migration["held"], "AccessExclusiveLock")
        self.assertEqual(migration["requested"], "AccessShareLock")
        self.assertGreater(migration["reader_pid"], 0)
        self.assertGreater(migration["blocker_pid"], 0)
        self.assertNotEqual(migration["reader_pid"], migration["blocker_pid"])
        self.assertGreaterEqual(migration["elapsed_ms"], 250)
        self.assertIn("deliberately waited 250 ms", migration["explanation"])
        self.assertIn(report["query"], migration["explanation"])
        self.assertIn(str(report["lock_timeout_ms"]), migration["explanation"])

    def test_timeline_records_waits_and_ordered_observations(self):
        for scenario, delay in (("add-column", 0), ("create-index", 1000)):
            with self.subTest(scenario=scenario):
                run = subprocess.run(
                    [sys.executable, rehearsal.__file__, "--disposable-only", "--timeline",
                     scenario, "--hold-ms", str(delay)], capture_output=True, text=True,
                    timeout=60, check=True)
                report = json.loads(run.stdout)
                events = [row["event"] for row in report["timeline"]]
                times = [row["at_ms"] for row in report["timeline"]]
                self.assertEqual(times, sorted(times))
                self.assertEqual(events[-1], "cleanup_verified")
                self.assertEqual(report["hold_ms"], delay)
                self.assertTrue(report["cleanup_verified"])
                reader, writer = report["reader"], report["writer"]
                self.assertEqual(reader["result"], "pending")
                self.assertEqual(writer["result"], "sent")
                self.assertTrue(writer["rolled_back"])
                self.assertEqual(writer["blocker_pid"], report["migration_pid"])
                self.assertEqual(writer["requested"], "RowExclusiveLock")
                self.assertGreaterEqual(writer["observed_wait_ms"], delay)
                rollback = events.index("ddl_rollback_confirmed")
                self.assertLess(events.index("waits_reconfirmed"), rollback)
                self.assertLess(rollback, events.index("writer_result_checked"))
                if scenario == "add-column":
                    self.assertEqual(reader["blocker_pid"], report["migration_pid"])
                    self.assertTrue(reader["blocked_by_migration"])
                    self.assertGreaterEqual(reader["observed_wait_ms"], 0)
                    self.assertLess(rollback, events.index("reader_result_checked"))
                else:
                    self.assertFalse(reader["blocked_by_migration"])
                    self.assertIsNone(reader["observed_wait_ms"])
                    self.assertLess(events.index("reader_result_checked"), rollback)

    def test_timeline_requires_matching_lock_evidence(self):
        with patch.object(rehearsal, "DDL", rehearsal.INDEX_DDL):
            with self.assertRaisesRegex(RuntimeError, "could not confirm RowExclusiveLock"):
                rehearsal.rehearse(timeline="add-column", hold_ms=1000)

    def test_offline_comparison_matches_embedded_data(self):
        run = subprocess.run(
            [sys.executable, rehearsal.__file__, "--disposable-only", "--compare-indexes", "--html"],
            timeout=60, text=True, capture_output=True, check=True)
        page = run.stdout
        self.assertTrue(page.startswith("<!doctype html>"))
        self.assertNotRegex(page.lower(), r"<script|(?:src|href)=|@import|url\(")
        payload = page.split('<pre id="report">', 1)[1].split("</pre>", 1)[0]
        report = json.loads(unescape(payload))
        self.assertEqual(report["fixture"]["rows"], 1000)
        self.assertTrue(report["fixture"]["postgres"].startswith("16."))
        phases = [report["ordinary"], *report["concurrent"]["phases"]]
        rows = page.split("<tbody>")[1].split("</tbody>")[0].split("<tr>")[1:]
        self.assertEqual(len(rows), 4)
        starts = [phase["probe_start_ms"] for phase in phases]
        self.assertEqual(starts, sorted(starts))
        for row, phase in zip(rows, phases, strict=True):
            self.assertIn(phase["phase"], row)
            self.assertIn(f"+{phase['probe_start_ms']:.2f} ms", row)
            for name in ("reader", "writer"):
                label = "Read" if name == "reader" else "Write"
                cell = row.split(f'data-label="{label}"')[1].split("</td>")[0]
                probe = phase[name]
                self.assertIn("Blocked" if probe["blocked_by_migration"] else "Unblocked", cell)
                self.assertIn(f"{probe['elapsed_ms']:.2f} ms", cell)

        report["query"] = "</pre><script>alert('x')</script> &"
        escaped = rehearsal.render_html(report)
        self.assertNotIn("<script>", escaped)
        self.assertIn("&lt;/pre&gt;&lt;script&gt;", escaped)

    def test_compare_indexes(self):
        run = subprocess.run(
            [sys.executable, rehearsal.__file__, "--disposable-only", "--compare-indexes"],
            timeout=60, text=True, capture_output=True, check=True)
        report = json.loads(run.stdout)
        index_report.validate_comparison(report)
        self.assertEqual(report["scenario"], "compare_indexes")
        ordinary, concurrent = report["ordinary"], report["concurrent"]
        self.assertEqual(ordinary["held"], "ShareLock")
        self.assertTrue(ordinary["writer"]["blocked_by_migration"])
        self.assertEqual(ordinary["writer"]["requested"], "RowExclusiveLock")
        self.assertEqual(concurrent["held"], "ShareUpdateExclusiveLock")
        self.assertEqual(concurrent["phase"], "waiting for writers before build")
        self.assertNotEqual(concurrent["builder_pid"], concurrent["waiting_for_pid"])
        self.assertFalse(concurrent["writer"]["blocked_by_migration"])
        phases = concurrent["phases"]
        self.assertEqual([p["phase"] for p in phases], [
            "waiting for writers before build",
            "waiting for writers before validation",
            "waiting for old snapshots",
        ])
        self.assertEqual([p["index_ready"] for p in phases], [False, True, True])
        self.assertEqual(len({p["index_oid"] for p in phases}), 1)
        self.assertNotEqual(phases[0]["waiting_for_pid"], phases[1]["waiting_for_pid"])
        self.assertNotEqual(phases[1]["waiting_for_pid"], phases[2]["waiting_for_pid"])
        for phase in phases:
            self.assertEqual(phase["builder_pid"], concurrent["builder_pid"])
            self.assertEqual(phase["held"], "ShareUpdateExclusiveLock")
            self.assertFalse(phase["index_valid"])
            self.assertEqual(phase["reader"]["result"], "pending")
            self.assertFalse(phase["reader"]["blocked_by_migration"])
            self.assertEqual(phase["writer"]["result"], "sent")
            self.assertFalse(phase["writer"]["blocked_by_migration"])
            self.assertTrue(phase["writer"]["rollback_verified"])
        self.assertTrue(concurrent["index_valid_before_drop"])
        for case in (ordinary, concurrent):
            self.assertTrue(case["cleanup_verified"])
            self.assertFalse(case["reader"]["blocked_by_migration"])
            self.assertEqual(case["reader"]["result"], "pending")
            self.assertEqual(case["writer"]["result"], "sent")
            self.assertTrue(case["writer"]["rollback_verified"])
            for client in ("reader", "writer"):
                self.assertGreaterEqual(case[client]["elapsed_ms"], 0)

    def test_missing_validation_wait_rejects_partial_comparison(self):
        # Only the first transaction blocks the builder. A plain reader in
        # the second session cannot hold it at the pre-validation writer wait.
        exchange = rehearsal.exchange
        first_holder = None

        def omit_second_writer(proc, sql, **kwargs):
            nonlocal first_holder
            if "LOCK orders IN ROW EXCLUSIVE MODE" in sql:
                if first_holder is None:
                    first_holder = proc
                elif proc is not first_holder:
                    sql = sql.replace("ROW EXCLUSIVE MODE", "ACCESS SHARE MODE")
            return exchange(proc, sql, **kwargs)

        with patch.object(rehearsal, "exchange", omit_second_writer):
            with self.assertRaisesRegex(RuntimeError, "waiting for writers before validation"):
                rehearsal.rehearse(compare_indexes=True)

    def test_ordinary_lock_wait_cannot_pass_as_concurrent_build(self):
        with patch.object(rehearsal, "CONCURRENT_DDL", rehearsal.INDEX_DDL):
            with self.assertRaisesRegex(RuntimeError, "could not verify concurrent build"):
                rehearsal.rehearse(compare_indexes=True)

    def test_read_completes_during_index_writer_wait(self):
        result = subprocess.run(
            [sys.executable, rehearsal.__file__, "--disposable-only", "--with-writer"],
            text=True, capture_output=True, timeout=60, check=True)
        index = json.loads(result.stdout)["index_control"]
        writer = index["writer"]
        self.assertEqual(index["held"], "ShareLock")
        self.assertEqual(index["result"], "pending")
        self.assertFalse(index["blocked_by_migration"])
        self.assertTrue(index["completed_before_rollback"])
        self.assertTrue(index["rollback_verified"])
        self.assertTrue(writer["blocked_by_migration"])
        self.assertEqual(writer["blocked_sql"], rehearsal.WRITE)
        self.assertEqual(writer["requested"], "RowExclusiveLock")
        self.assertNotEqual(writer["writer_pid"], writer["blocker_pid"])
        self.assertEqual(writer["result"], "sent")
        self.assertTrue(writer["rollback_verified"])

    def run_writer_timeout(self, *, retain_lock=False, json_errors=False):
        argv = ["cli", "--disposable-only", "--with-writer"]
        if json_errors:
            argv.append("--json-errors")
        rollback = rehearsal.release_index

        def release_index(holder):
            rollback(holder)
            if retain_lock:
                # A real compatible lock leaves the fresh read possible but cleanup incomplete.
                rehearsal.exchange(holder, "BEGIN; LOCK orders IN ACCESS SHARE MODE; SELECT 1")

        # Keep the index lock until the real writer exits, without a sleep race.
        launch, measure = subprocess.Popen, rehearsal.measure
        writers = []

        def capture_writer(cmd, *args, **kwargs):
            proc = launch(cmd, *args, **kwargs)
            if rehearsal.WRITE in cmd:
                writers.append(proc)
            return proc

        def read_then_wait(*args, **kwargs):
            result = measure(*args, **kwargs)
            if writers:
                self.assertNotEqual(writers[0].wait(timeout=3), 0)
            return result

        with (patch.object(rehearsal, "LOCK_TIMEOUT_MS", 1000),
              patch.object(subprocess, "Popen", capture_writer),
              patch.object(rehearsal, "measure", read_then_wait),
              patch.object(rehearsal, "release_index", wraps=release_index) as release,
              patch.object(rehearsal, "verify_cleanup", wraps=rehearsal.verify_cleanup) as check,
              patch.object(sys, "argv", argv),
              patch.object(sys, "stdout", io.StringIO()) as out,
              patch.object(sys, "stderr", io.StringIO()) as err):
            self.assertEqual(rehearsal.main(), 1)
            release.assert_called_once()
            check.assert_called_once()
        self.assertEqual(len(writers), 1)
        self.assertIn(rehearsal.WRITE, err.getvalue())
        self.assertIn("1000 ms lock timeout", err.getvalue())
        return out.getvalue(), err.getvalue()

    def test_writer_timeout_recovers_before_cluster_teardown(self):
        output, error = self.run_writer_timeout()
        self.assertEqual(output, "")
        self.assertIn("Fresh lookup returned pending", error)

    def test_writer_timeout_json_distinguishes_cleanup_failure(self):
        for retained, expected in ((False, "verified"), (True, "failed")):
            with self.subTest(retained=retained):
                output, error = self.run_writer_timeout(retain_lock=retained, json_errors=True)
                self.assertEqual(json.loads(output), {
                    "schema_version": 1, "error": "writer_lock_timeout",
                    "writer_cleanup": expected,
                })
                if retained:
                    self.assertIn("AccessShareLock", error)

    def test_compatible_read_cannot_pass_as_blocked_writer(self):
        with patch.object(rehearsal, "WRITE", "SELECT pg_backend_pid(), 'sent'"):
            with self.assertRaisesRegex(RuntimeError, "could not confirm the index blocked"):
                rehearsal.rehearse(with_writer=True)

    def test_unlocked_lookup_cannot_pass_as_index_control(self):
        with patch.object(rehearsal, "INDEX_DDL", rehearsal.FOLLOW_UP):
            with self.assertRaisesRegex(RuntimeError, "did not hold ShareLock"):
                rehearsal.rehearse()

    def test_follow_up_keeps_blocker_but_refuses_statement_attribution(self):
        result = subprocess.run(
            [sys.executable, str(Path(rehearsal.__file__)), "--disposable-only",
             "--with-follow-up"], text=True, capture_output=True, timeout=60, check=True)
        report = json.loads(result.stdout)
        wait = report["migration"]
        self.assertFalse(report["control"]["blocked_by_migration"])
        self.assertEqual(report["migration_sql"], rehearsal.DDL + "; " + rehearsal.FOLLOW_UP)
        self.assertTrue(wait["blocked_by_migration"])
        self.assertEqual(wait["blocked_sql"], rehearsal.LOOKUP)
        self.assertGreater(wait["blocker_pid"], 0)
        self.assertNotEqual(wait["blocker_pid"], wait["reader_pid"])
        self.assertEqual(wait["held"], "AccessExclusiveLock")
        self.assertEqual(wait["last_sql"], rehearsal.FOLLOW_UP)
        self.assertIsNone(wait["blocking_sql"])
        self.assertEqual(wait["attribution"], "uncertain")
        self.assertIn("cannot establish", wait["explanation"])

    def test_dont_attribute_a_later_statement_to_the_lock(self):
        # The same PID still blocks the reader after a second, unrelated statement.
        with patch.object(rehearsal, "DDL", rehearsal.DDL + "; SET LOCAL work_mem = '4MB'"):
            with self.assertRaisesRegex(RuntimeError, "observed SQL did not match"):
                rehearsal.rehearse()

    def test_reject_mismatched_reader_sql(self):
        # Inject an incorrect query into the evidence for a real lock wait.
        wrong_reader = rehearsal.OBSERVE.replace("reader.query", "'SELECT 1'")
        with patch.object(rehearsal, "OBSERVE", wrong_reader):
            with self.assertRaisesRegex(RuntimeError, "observed SQL did not match"):
                rehearsal.rehearse()

    def test_lock_timeout(self):
        # Override only in this child. Keep the public CLI fixed and disposable.
        result = subprocess.run(
            [sys.executable, "-c",
             "import rehearsal as r; r.LOCK_TIMEOUT_MS = 100; raise SystemExit(r.main())",
             "--disposable-only"],
            cwd=Path(rehearsal.__file__).parent, text=True, capture_output=True,
            timeout=60)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn(rehearsal.LOOKUP, result.stderr)
        self.assertIn("within 100 ms", result.stderr)
        self.assertIn("No client locks remain. Fresh lookup returned pending.", result.stderr)

    def test_cleanup_rejects_a_lock_compatible_with_reads(self):
        with rehearsal.cluster() as (args, env):
            subprocess.run(args + ["-c", rehearsal.SEED], env=env, check=True, timeout=10)
            with subprocess.Popen(args, env=env, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, text=True) as holder:
                try:
                    pid = int(rehearsal.exchange(holder,
                        "BEGIN; LOCK orders IN ACCESS SHARE MODE; SELECT pg_backend_pid()"))
                    with self.assertRaisesRegex(RuntimeError, rf"retained lock .* {pid}\|relation\|AccessShareLock"):
                        rehearsal.verify_cleanup(args, env)
                    rehearsal.exchange(holder, "ROLLBACK; SELECT 1")
                    rehearsal.verify_cleanup(args, env)
                finally:
                    holder.kill()
