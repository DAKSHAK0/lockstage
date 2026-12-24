"""Standalone, script-free HTML for a verified comparison."""
import argparse
from html import escape
import json
import math
from pathlib import Path
import sys


STYLE = """
*{box-sizing:border-box}
body{margin:0;background:#f5f6f2;color:#172e2b;font:16px/1.5 system-ui,sans-serif}
main{max-width:1100px;margin:auto;padding:42px 4%}
header,footer{display:flex;flex-wrap:wrap;justify-content:space-between;gap:8px}
header{padding-bottom:14px;border-bottom:2px solid #155d52;letter-spacing:.09em}
header,small,footer{font-size:13px;color:#39635d}
h1{font-size:clamp(30px,5vw,48px);line-height:1.1;letter-spacing:-.04em;margin:28px 0 10px}
h2{font-size:18px;margin:0 0 6px}
p{margin:0 0 14px}
table{width:100%;border-spacing:0;background:white;margin:24px 0 12px;
      border:1px solid #ccd8d2;border-radius:10px;overflow:hidden;text-align:left}
th,td{padding:15px 18px;font-variant-numeric:tabular-nums}
thead{background:#153e38;color:white;font-size:14px}
tbody th,td{border-top:1px solid #dbe3dc}
tbody th{width:40%}
small{display:block;font-weight:400}
strong{color:#086654}
.wait{background:#fff1dc}
.wait strong{color:#944403}
code,pre{font:13px/1.6 ui-monospace,monospace;overflow-wrap:anywhere;white-space:pre-wrap}
section{display:grid;grid-template-columns:1fr 1fr;gap:28px;margin-top:26px}
article{padding:15px 0;border-top:1px solid #a5bcb3}
details{background:#fff;border:1px solid #ccd8d2;border-radius:8px;margin-bottom:12px;padding:12px 18px}
summary{cursor:pointer;font-weight:600}
footer{margin-top:22px}
@media(max-width:760px){
 main{padding:24px 5%}
 section,table,tbody,tr,td,tbody th{display:block;width:auto}
 thead{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)}
 tr{border-top:2px solid #155d52}
 th,td{padding:10px 14px}
 td:before{content:attr(data-label);display:inline-block;min-width:26%;font-weight:600}
 td small{display:inline;margin-left:10px}
}
@media print{body{background:white;font-size:12px}main{padding:0}thead{color:inherit}tr,article{break-inside:avoid}}
"""


def probe_cell(label, probe):
    blocked = probe["blocked_by_migration"]
    verdict = "Blocked" if blocked else "Unblocked"
    style = "wait" if blocked else "pass"
    return (f'<td class="{style}" data-label="{label}"><strong>{verdict}</strong>'
            f'<small>{probe["elapsed_ms"]:.2f} ms</small></td>')


def phase_row(label, phase):
    return f"""<tr>
<th scope="row">{escape(label)}<small>{escape(phase['phase'])}</small></th>
<td data-label="Start">+{phase['probe_start_ms']:.2f} ms</td>
{probe_cell("Read", phase["reader"])}
{probe_cell("Write", phase["writer"])}
</tr>"""


def timeout_body(report):
    trials = (report["wait_for_release"], report["fail_fast"])
    labels = ("Wait for release", "Fail fast")

    def row(title, values):
        cells = "".join(f'<td data-label="{label}">{value}</td>'
                        for label, value in zip(labels, values, strict=True))
        return f'<tr><th scope="row">{title}</th>{cells}</tr>'

    def measured(probe):
        return (f'<strong>{probe["elapsed_ms"]:,.2f} ms</strong>'
                f'<small>Blocked &middot; returned {escape(probe["result"])}</small>')

    headers = "".join(f'<th scope="col">{label}</th>' for label in labels)
    rows = [
        row("Migration lock timeout", [f'{t["migration"]["lock_timeout_ms"]:,} ms' for t in trials]),
        row("Migration outcome", ["Completed, then rolled back",
                                  'Lock timeout <code>55P03</code>']),
        row("Reader elapsed", [measured(t["reader"]) for t in trials]),
        row("Writer elapsed", [measured(t["writer"]) for t in trials]),
        row("Both queries finished", ["After blocker release", "Before blocker release"]),
        row("Cleanup", ["<strong>Verified</strong>" for t in trials]),
    ]
    return f"""<h1>How long did a queued ALTER delay traffic?</h1>
<p>Application lock timeout {report['application_lock_timeout_ms']:,} ms &middot;
Blocker release target {report['release_target_ms']:,} ms after the first observed migration wait</p>
<table aria-label="Migration timeout comparison">
<thead><tr><th scope="col">Observation</th>{headers}</tr></thead>
<tbody>{''.join(rows)}</tbody></table>
<small>Both queries waited behind the queued ALTER. Elapsed times include execution and
client round trips, so they do not isolate time spent waiting for a lock.</small>
<section><article><h2>What changed?</h2>
<p>With the shorter timeout, PostgreSQL canceled the migration. The lookup and update
finished while the original read still held its lock.</p></article>
<article><h2>Cleanup evidence</h2>
<p>After each trial a fresh lookup returned <code>pending</code>. The added column
was absent and no client locks remained.</p></article></section>
<p>This synthetic example cannot predict production latency or prescribe a safe timeout.</p>"""


def index_body(report):
    ordinary, concurrent = report["ordinary"], report["concurrent"]
    fixture = report["fixture"]
    # The concurrent summary mirrors the first phase. Count only the phase list.
    rows = [phase_row("Ordinary", ordinary)]
    rows.extend(phase_row("Concurrent", phase) for phase in concurrent["phases"])
    return f"""<h1>Index creation and lock waits</h1>
<p>{fixture['rows']:,} synthetic orders &middot; Order 42 &middot; {report['lock_timeout_ms']:,} ms lock timeout
&middot; Baseline read {report['control']['elapsed_ms']:.2f} ms</p>
<table aria-label="Index lock observations">
<thead><tr><th scope="col">Build and phase</th><th scope="col">Probe start</th>
<th scope="col">Read</th><th scope="col">Write</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table>
<small>Each start marks the first probe in a pair, relative to the start of the comparison after the baseline.
Client times include startup and coordination. They cannot rank build speed or isolate lock duration.</small>
<section><article><h2>Ordinary index</h2>
<p>The open transaction held <code>{escape(ordinary['held'])}</code> after the build.
The read finished while the update waited for rollback.</p></article>
<article><h2>Concurrent index</h2>
<p>One builder held <code>{escape(concurrent['held'])}</code> during three controlled waits.
Both probes finished in each wait. The waits bracket the validation scan without sampling the scan itself.</p></article></section>
<p>All updates returned <code>sent</code> and rolled back. Cleanup checks confirmed
the original <code>pending</code> status, no leftover index and no retained client locks.</p>
<p>These observations cover one fixture and the listed phases only.
They cannot establish production safety or predict latency.</p>"""


def render_html(report):
    validate_comparison(report)
    if report["scenario"] == "compare_timeouts":
        title, flag = "Migration timeout comparison", "--compare-timeouts"
        version = ""
        sql = [report["migration_sql"]]
        body = timeout_body(report)
    else:
        title, flag = "Index lock comparison", "--compare-indexes"
        version = " " + escape(report["fixture"]["postgres"])
        sql = [report["ordinary"]["migration_sql"], report["concurrent"]["migration_sql"]]
        body = index_body(report)
    sql.extend([report["query"], report["update"]])
    statements = "\n\n".join(escape(statement) for statement in sql)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<title>Lockstage | {title}</title><style>{STYLE}</style></head>
<body><main>
<header><b>LOCKSTAGE</b><span>DISPOSABLE POSTGRESQL{version}</span></header>
{body}
<details><summary>Migration and probe SQL</summary><pre>{statements}</pre></details>
<details><summary>Full observation data (JSON)</summary>
<pre id="report">{escape(json.dumps(report, indent=2, allow_nan=False))}</pre></details>
<footer><span>Reproduce locally</span><code>python3 rehearsal.py --disposable-only {flag} --html</code></footer>
</main></body></html>"""


def unique_fields(pairs):
    obj = {}
    for name, value in pairs:
        if name in obj:
            raise ValueError("duplicate JSON field")
        obj[name] = value
    return obj


def validate_comparison(report):
    """Check the version 1 observations that support the HTML conclusions."""
    def field(obj, key, rule):
        if not isinstance(obj, dict) or key not in obj:
            raise ValueError(f"missing field: {key}")
        value = obj[key]
        if callable(rule):
            valid = rule(value)
        else:
            valid = type(value) is type(rule) and value == rule
        if not valid:
            raise ValueError(f"invalid or inconsistent field: {key}")
        return value

    def text(value):
        return isinstance(value, str) and bool(value.strip())

    def positive(value):
        return type(value) is int and value > 0

    def timing(value):
        return type(value) in (int, float) and math.isfinite(value) and value >= 0

    def probe(obj, *, writer=False, blocked=False):
        field(obj, "elapsed_ms", timing)
        field(obj, "result", "sent" if writer else "pending")
        field(obj, "blocked_by_migration", blocked)
        if writer:
            field(obj, "writer_pid", positive)
            field(obj, "rollback_verified", True)

    def mapping(value):
        return isinstance(value, dict)

    field(report, "schema_version", 1)
    scenario = field(report, "scenario", lambda v: v in ("compare_indexes", "compare_timeouts"))
    if "error" in report:
        raise ValueError("cannot render a failure as a comparison")
    field(report, "query", text)
    update = field(report, "update", text)
    if scenario == "compare_timeouts":
        field(report, "migration_sql", text)
        field(report, "application_lock_timeout_ms", positive)
        target = field(report, "release_target_ms", positive)
        for key, short in (("wait_for_release", False), ("fail_fast", True)):
            trial = field(report, key, mapping)
            field(trial, "cleanup_verified", True)
            field(trial, "probes_finished_before_release", short)
            ddl = field(trial, "migration", mapping)
            field(ddl, "outcome", "lock_timeout" if short else "completed_then_rolled_back")
            field(ddl, "sqlstate", "55P03" if short else None)
            field(ddl, "requested", "AccessExclusiveLock")
            field(ddl, "held", "AccessShareLock")
            timeout = field(ddl, "lock_timeout_ms", positive)
            if not (timeout < target if short else timeout > target):
                raise ValueError(f"inconsistent lock timeout for {key}")
            pids = {field(ddl, "pid", positive), field(ddl, "blocker_pid", positive)}
            for role, result in (("reader", "pending"), ("writer", "sent")):
                client = field(trial, role, mapping)
                field(client, "elapsed_ms", timing)
                field(client, "blocked_by_migration", True)
                field(client, "result", result)
                pids.add(field(client, "pid", positive))
            if len(pids) != 4:
                raise ValueError(f"conflicting backend IDs in {key}")
        return

    field(report, "lock_timeout_ms", positive)
    fixture = field(report, "fixture", mapping)
    field(fixture, "postgres", text)
    field(fixture, "rows", positive)
    control = field(report, "control", mapping)
    probe(control)
    field(control, "reader_pid", None)
    ordinary = field(report, "ordinary", mapping)
    concurrent = field(report, "concurrent", mapping)
    for case in (ordinary, concurrent):
        field(case, "migration_sql", text)
        field(case, "cleanup_verified", True)
    field(ordinary, "held", "ShareLock")
    field(ordinary, "phase", "after build before rollback")
    previous = field(ordinary, "probe_start_ms", timing)
    probe(field(ordinary, "reader", mapping))
    writer = field(ordinary, "writer", mapping)
    probe(writer, writer=True, blocked=True)
    field(writer, "requested", "RowExclusiveLock")
    field(writer, "blocked_sql", update)
    if field(writer, "blocker_pid", positive) == writer["writer_pid"]:
        raise ValueError("writer cannot block itself")

    field(concurrent, "index_valid_before_drop", True)
    names = ("waiting for writers before build", "waiting for writers before validation",
             "waiting for old snapshots")
    phases = field(concurrent, "phases", lambda v: isinstance(v, list) and len(v) == len(names))
    builder = field(concurrent, "builder_pid", positive)
    oid = field(phases[0], "index_oid", positive)
    for i, phase in enumerate(phases):
        field(phase, "phase", names[i])
        field(phase, "held", "ShareUpdateExclusiveLock")
        field(phase, "builder_pid", builder)
        field(phase, "index_oid", oid)
        field(phase, "index_ready", i != 0)
        field(phase, "index_valid", False)
        start = field(phase, "probe_start_ms", timing)
        if start < previous:
            raise ValueError("probe start times are out of order")
        previous = start
        reader = field(phase, "reader", mapping)
        probe(reader)
        field(reader, "reader_pid", None)
        writer = field(phase, "writer", mapping)
        probe(writer, writer=True)
        gate = field(phase, "waiting_for_pid", positive)
        if len({builder, gate, writer["writer_pid"]}) != 3:
            raise ValueError("conflicting concurrent backend IDs")

    # Python equality alone conflates JSON booleans and integers.
    for key in ("phase", "held", "waiting_for_pid", "reader", "writer"):
        expected = json.dumps(phases[0][key], sort_keys=True)
        field(concurrent, key, lambda v: json.dumps(v, sort_keys=True) == expected)


def main():
    parser = argparse.ArgumentParser(description="Render saved Lockstage comparison JSON to HTML.")
    parser.add_argument("report", type=Path, help="local --compare-indexes or --compare-timeouts JSON file")
    args = parser.parse_args()
    try:
        if not args.report.is_file():
            raise ValueError("expected a local JSON file")
        report = json.loads(args.report.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
        page = render_html(report).encode("utf-8")
    except (OSError, ValueError, OverflowError, RecursionError) as exc:
        print(f"Cannot render comparison: {exc}", file=sys.stderr)
        return 1
    sys.stdout.buffer.write(page)
    return 0


if __name__ == "__main__":
    sys.exit(main())
