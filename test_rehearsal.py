import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import rehearsal


class Guard(unittest.TestCase):
    def test_reject_before_launch(self):
        for flags in ([], ["--disp"], ["--disposable-only", "--dsn", "forbidden"]):
            with self.subTest(flags=flags), patch.object(sys, "argv", ["cli", *flags]), \
                    patch("sys.stderr"), patch.object(rehearsal, "rehearse") as run:
                with self.assertRaises(SystemExit) as error:
                    rehearsal.main()
                self.assertEqual(error.exception.code, 2)
                run.assert_not_called()


class Smoke(unittest.TestCase):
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
        self.assertEqual(control["result"], "pending")
        self.assertEqual(migration["result"], "pending")
        self.assertIs(control["blocked_by_migration"], False)
        self.assertIs(migration["blocked_by_migration"], True)
        self.assertEqual(migration["held"], "AccessExclusiveLock")
        self.assertEqual(migration["requested"], "AccessShareLock")
        self.assertGreater(migration["reader_pid"], 0)
        self.assertGreater(migration["blocker_pid"], 0)
        self.assertNotEqual(migration["reader_pid"], migration["blocker_pid"])
        self.assertGreaterEqual(migration["elapsed_ms"], 250)
        self.assertIn(report["query"], migration["explanation"])
        self.assertIn(str(report["lock_timeout_ms"]), migration["explanation"])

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
