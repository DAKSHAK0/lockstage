"""Compare failed unique-index builds on a fresh, disposable PostgreSQL 16 cluster."""
import argparse
import json
import subprocess as sp

from rehearsal import cluster


def run_trial(args, env, *, concurrent):
    def sql(statement, *, check=True):
        return sp.run(
            [*args, "-v", "VERBOSITY=verbose", "-c", statement],
            env=env, text=True, capture_output=True, timeout=8, check=check,
        )

    sql("CREATE TABLE duplicate_demo (id integer PRIMARY KEY, email text NOT NULL)")
    sql("INSERT INTO duplicate_demo VALUES (1, 'same'), (2, 'same')")
    variant = "CONCURRENTLY " if concurrent else ""
    ddl = f"CREATE UNIQUE INDEX {variant}duplicate_demo_email ON duplicate_demo(email)"
    failed = sql(ddl, check=False)
    if failed.returncode == 0 or "ERROR:  23505:" not in failed.stderr:
        raise RuntimeError(f"Expected duplicate-key failure: {failed.stderr}")

    def validity():
        value = sql(
            "SELECT indisvalid FROM pg_index "
            "WHERE indexrelid = to_regclass('duplicate_demo_email')"
        ).stdout.strip()
        return {"": "absent", "f": "invalid", "t": "valid"}[value]

    after_failure = validity()
    expected = "invalid" if concurrent else "absent"
    if after_failure != expected:
        raise RuntimeError(f"Expected {expected} index after failure, got {after_failure}")
    # Cleanup is safe here: the entire relation is synthetic and disposable.
    if concurrent:
        sql("DROP INDEX CONCURRENTLY duplicate_demo_email")
    sql("UPDATE duplicate_demo SET email = 'distinct' WHERE id = 2")
    sql(ddl)
    after_retry = validity()
    if after_retry != "valid":
        raise RuntimeError("Retry did not create a valid index")
    sql("DROP TABLE duplicate_demo")
    return {"sqlstate": "23505", "after_failure": after_failure, "after_retry": after_retry}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--disposable-only", action="store_true", required=True)
    parser.parse_args()
    with cluster() as (args, env):
        report = {
            "ordinary": run_trial(args, env, concurrent=False),
            "concurrent": run_trial(args, env, concurrent=True),
        }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
