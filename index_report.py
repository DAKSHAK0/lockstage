"""Standalone, script-free HTML for one verified index comparison."""
from html import escape
import json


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


def render_html(report):
    ordinary, concurrent = report["ordinary"], report["concurrent"]
    fixture = report["fixture"]
    # The concurrent summary mirrors the first phase. Count only the phase list.
    rows = [phase_row("Ordinary", ordinary)]
    rows.extend(phase_row("Concurrent", phase) for phase in concurrent["phases"])
    sql = [ordinary["migration_sql"], concurrent["migration_sql"], report["query"], report["update"]]
    statements = "\n\n".join(escape(statement) for statement in sql)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<title>Lockstage | Index lock comparison</title><style>{STYLE}</style></head>
<body><main>
<header><b>LOCKSTAGE</b><span>DISPOSABLE POSTGRESQL {escape(fixture['postgres'])}</span></header>
<h1>Index creation and lock waits</h1>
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
They cannot establish production safety or predict latency.</p>
<details><summary>Index and probe SQL</summary><pre>{statements}</pre></details>
<details><summary>Full observation data (JSON)</summary>
<pre id="report">{escape(json.dumps(report, indent=2))}</pre></details>
<footer><span>Reproduce locally</span><code>python3 rehearsal.py --disposable-only --compare-indexes --html</code></footer>
</main></body></html>"""
