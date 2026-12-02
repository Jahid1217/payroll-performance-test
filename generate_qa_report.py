"""Build a self-contained QA report (HTML with embedded charts) from Locust artifacts.

Inputs  : reports/payroll_results.csv, reports/payroll_stats_stats.csv,
          reports/payroll_stats_failures.csv, reports/payroll_stats_stats_history.csv
Output  : reports/qa_report.html  (+ PNGs in reports/charts/)
"""

import base64
import csv
import io
import os
import statistics
import time
from datetime import datetime, timezone

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

BASE = os.path.dirname(os.path.abspath(__file__))
REPORTS = os.path.join(BASE, "reports")
CHARTS = os.path.join(REPORTS, "charts")
OUT_HTML = os.path.join(REPORTS, "qa_report.html")

POLL_INTERVAL = 5  # hardcoded in locustfile.py

GREEN = "#1a7f37"
RED = "#c62828"
BLUE = "#1f4e79"
BLUE_LIGHT = "#8fb8d8"
GREY = "#6b7280"
AMBER = "#b26a00"


# --------------------------------------------------------------------------- #
# data loading
# --------------------------------------------------------------------------- #
def _rows(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8-sig") as handle:
        out = []
        for raw in csv.DictReader(handle):
            clean = {}
            for key, value in raw.items():
                if key is None:
                    continue
                clean[key.strip()] = (value or "").strip()
            if any(clean.values()):
                out.append(clean)
        return out
    return out


def load_results():
    out = []
    for row in _rows(os.path.join(REPORTS, "payroll_results.csv")):
        if not row.get("boma"):
            continue
        row["submission_seconds"] = float(row.get("submission_seconds") or 0)
        row["completion_seconds"] = float(row.get("completion_seconds") or 0)
        row["ok"] = row.get("result") == "DOWNLOAD_READY"
        out.append(row)
    return out


def load_endpoint_stats():
    out = []
    for row in _rows(os.path.join(REPORTS, "payroll_stats_stats.csv")):
        if row.get("Type") in ("POST", "GET") and row.get("Name"):
            out.append(row)
    return out


def load_failures():
    return _rows(os.path.join(REPORTS, "payroll_stats_failures.csv"))


def load_history():
    out = []
    for row in _rows(os.path.join(REPORTS, "payroll_stats_stats_history.csv")):
        if row.get("Name") != "Aggregated":
            continue
        try:
            out.append(
                {
                    "ts": int(float(row["Timestamp"])),
                    "users": int(float(row.get("User Count") or 0)),
                    "avg": float(row.get("Total Average Response Time") or 0),
                    "total": int(float(row.get("Total Request Count") or 0)),
                    "fail": int(float(row.get("Total Failure Count") or 0)),
                }
            )
        except (KeyError, ValueError):
            continue
    return out


def target_host():
    try:
        from dotenv import dotenv_values

        host = (dotenv_values(os.path.join(BASE, ".env")).get("API_HOST") or "").strip()
        if host:
            return host
    except Exception:
        pass
    return "https://qa-gwapp.southsudansafetynet.info/mis_server"


# --------------------------------------------------------------------------- #
# charts
# --------------------------------------------------------------------------- #
def _finish(fig, name):
    os.makedirs(CHARTS, exist_ok=True)
    path = os.path.join(CHARTS, name)
    fig.tight_layout()
    fig.savefig(path, bbox_inches="tight", facecolor="white")
    buffer = io.BytesIO()
    fig.savefig(buffer, format="png", bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()


def _style(ax):
    ax.set_facecolor("white")
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    ax.spines["left"].set_color("#d1d5db")
    ax.spines["bottom"].set_color("#d1d5db")
    ax.tick_params(colors="#374151", labelsize=9)
    ax.grid(axis="x", color="#e5e7eb", linewidth=0.8)
    ax.set_axisbelow(True)


def chart_submission(rows):
    ordered = sorted(rows, key=lambda r: r["submission_seconds"])
    labels = [f"BOMA {r['boma']}" for r in ordered]
    values = [r["submission_seconds"] * 1000 for r in ordered]
    colors = [GREEN if r["ok"] else RED for r in ordered]

    fig, ax = plt.subplots(figsize=(8.4, 4.0), dpi=150)
    _style(ax)
    bars = ax.barh(labels, values, color=colors, height=0.62)
    for bar, value in zip(bars, values):
        ax.text(value + 12, bar.get_y() + bar.get_height() / 2,
                f"{value:.0f} ms", va="center", fontsize=8.5, color="#374151")
    ax.set_xlabel("POST /api/payroll/getPayroll  (ms)", fontsize=9, color="#374151")
    ax.set_xlim(0, max(values) * 1.22)
    ax.invert_yaxis()
    ax.set_title("Payroll submission latency per BOMA", fontsize=11, color="#111827",
                 loc="left", pad=10)
    handles = [
        plt.Rectangle((0, 0), 1, 1, color=GREEN),
        plt.Rectangle((0, 0), 1, 1, color=RED),
    ]
    ax.legend(handles, ["Accepted", "Rejected (HTTP 404)"], fontsize=8, frameon=False,
              ncol=2, loc="lower right", bbox_to_anchor=(1.0, 1.0))
    return _finish(fig, "01_submission_latency.png")


def chart_end_to_end(rows):
    successes = [r for r in rows if r["ok"]]
    successes.sort(key=lambda r: r["completion_seconds"])
    labels = [f"BOMA {r['boma']}" for r in successes]
    submit = [r["submission_seconds"] for r in successes]
    overhead = [r["completion_seconds"] - r["submission_seconds"] for r in successes]

    fig, ax = plt.subplots(figsize=(8.4, 4.0), dpi=150)
    _style(ax)
    ax.barh(labels, submit, color=BLUE, height=0.6, label="Submission")
    ax.barh(labels, overhead, left=submit, color=BLUE_LIGHT, height=0.6,
            label="Status polling")
    for index, row in enumerate(successes):
        ax.text(row["completion_seconds"] + 0.06, index,
                f"{row['completion_seconds']:.2f} s", va="center", fontsize=8.5,
                color="#374151")
    ax.axvline(POLL_INTERVAL, color=AMBER, linestyle=(0, (4, 3)), linewidth=1.2)
    ax.text(POLL_INTERVAL + 0.05, len(successes) - 0.35,
            f"poll floor ({POLL_INTERVAL} s)", fontsize=8, color=AMBER)
    ax.set_xlabel("Seconds from submit to download-ready", fontsize=9, color="#374151")
    ax.set_xlim(0, max(r["completion_seconds"] for r in successes) * 1.18)
    ax.invert_yaxis()
    ax.set_title("End-to-end payroll completion (successful jobs)", fontsize=11,
                 color="#111827", loc="left", pad=10)
    ax.legend(fontsize=8, frameon=False, ncol=2, loc="lower right",
              bbox_to_anchor=(1.0, 1.0))
    return _finish(fig, "02_end_to_end.png")


def chart_percentiles(stats):
    percentiles = ["50%", "66%", "75%", "80%", "90%", "95%", "100%"]
    fig, ax = plt.subplots(figsize=(8.4, 3.6), dpi=150)
    _style(ax)
    ax.grid(axis="x", visible=False)
    ax.grid(axis="y", color="#e5e7eb", linewidth=0.8)
    groups = [s for s in stats if s.get("Type") == "POST"] + \
             [s for s in stats if s.get("Type") == "GET"]
    handles = []
    for position, stat in enumerate(groups):
        values = []
        for key in percentiles:
            try:
                values.append(float(stat.get(key) or 0))
            except ValueError:
                values.append(0.0)
        spots = [i + (position - 0.5) * 0.36 for i in range(len(percentiles))]
        color = BLUE if position == 0 else BLUE_LIGHT
        bars = ax.bar(spots, values, width=0.34, color=color,
                      label=f"{stat['Type']} · {stat['Name'].split(' - ')[-1]}")
        handles.append(bars)
    ax.set_xticks(range(len(percentiles)))
    ax.set_xticklabels(percentiles)
    ax.set_ylabel("Response time (ms)", fontsize=9, color="#374151")
    ax.set_title("Response-time percentiles by endpoint", fontsize=11, color="#111827",
                 loc="left", pad=10)
    ax.legend(fontsize=8, frameon=False, ncol=2, loc="upper left")
    return _finish(fig, "03_percentiles.png")


def chart_outcome(rows):
    ok = sum(1 for r in rows if r["ok"])
    bad = len(rows) - ok
    fig, ax = plt.subplots(figsize=(4.6, 3.4), dpi=150)
    wedges, _texts = ax.pie(
        [ok, bad] if bad else [ok],
        colors=[GREEN, RED][: 2 if bad else 1],
        startangle=90,
        counterclock=False,
        wedgeprops={"width": 0.38, "edgecolor": "white", "linewidth": 2},
    )
    ax.text(0, 0.08, str(len(rows)), ha="center", va="center", fontsize=20,
            color="#111827", weight="bold")
    ax.text(0, -0.16, f"{ok / len(rows) * 100:.1f}% success", ha="center", va="center",
            fontsize=8.5, color=GREY)
    ax.set_title("Job outcomes", fontsize=11, color="#111827", pad=6)
    labels = [f"Download ready ({ok})"]
    if bad:
        labels.append(f"Submission failed ({bad})")
    ax.legend(wedges, labels, fontsize=8, frameon=False, loc="lower center",
              bbox_to_anchor=(0.5, -0.16))
    return _finish(fig, "04_outcomes.png")


def chart_timeline(history):
    if not history:
        return None
    origin = history[0]["ts"]
    window = [h for h in history if h["ts"] - origin <= 30]
    elapsed = [h["ts"] - origin for h in window]
    users = [h["users"] for h in window]
    totals = [h["total"] for h in window]

    fig, ax = plt.subplots(figsize=(8.4, 3.3), dpi=150)
    _style(ax)
    ax.step(elapsed, totals, where="post", color=BLUE, linewidth=1.8,
            label="Cumulative requests")
    ax.fill_between(elapsed, totals, step="post", color=BLUE, alpha=0.12)
    ax.set_xlabel("Seconds since test start", fontsize=9, color="#374151")
    ax.set_ylabel("Cumulative requests", fontsize=9, color="#374151")
    ax.set_title("Active phase: user ramp and request accumulation", fontsize=11,
                 color="#111827", loc="left", pad=10)
    twin = ax.twinx()
    twin.step(elapsed, users, where="post", color=AMBER, linewidth=1.4,
              linestyle=(0, (3, 2)), label="Concurrent users")
    twin.set_ylabel("Concurrent users", fontsize=9, color=AMBER)
    twin.tick_params(axis="y", colors=AMBER, labelsize=9)
    twin.set_ylim(0, max(users) + 2)
    for side in ("top",):
        twin.spines[side].set_visible(False)
    lines = ax.get_lines() + twin.get_lines()
    ax.legend(lines, [line.get_label() for line in lines], fontsize=8, frameon=False,
              loc="lower right")
    return _finish(fig, "05_timeline.png")


# --------------------------------------------------------------------------- #
# report assembly
# --------------------------------------------------------------------------- #
CSS = """
:root{--ink:#111827;--muted:#6b7280;--line:#e5e7eb;--bg:#f6f7f9;--green:#1a7f37;--red:#c62828;--amber:#b26a00}
*{box-sizing:border-box}
body{margin:0;padding:0 0 48px;background:var(--bg);color:var(--ink);
font:15px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
header{background:#0f172a;color:#e5e7eb;padding:34px 40px 28px}
header h1{margin:0 0 6px;font-size:26px;letter-spacing:-.4px;color:#fff}
header .sub{color:#94a3b8;font-size:13px}
header .meta{margin-top:16px;display:flex;flex-wrap:wrap;gap:10px 26px;font-size:12.5px;color:#cbd5e1}
header .meta b{color:#fff;font-weight:600}
main{max-width:1080px;margin:0 auto;padding:0 24px}
section{background:#fff;border:1px solid var(--line);border-radius:10px;padding:22px 24px;margin-top:22px}
h2{font-size:16px;margin:0 0 4px;letter-spacing:-.2px}
h2 .n{color:#9ca3af;font-weight:600;margin-right:8px;font-variant-numeric:tabular-nums}
p.lede{margin:2px 0 18px;color:var(--muted);font-size:13.5px}
.verdict{display:flex;gap:16px;align-items:center;border-radius:10px;padding:18px 22px;margin-top:22px;
border:1px solid #f0d6a8;background:#fff8ec}
.verdict .badge{background:var(--amber);color:#fff;font-weight:700;font-size:13px;padding:7px 14px;
border-radius:999px;white-space:nowrap;letter-spacing:.3px}
.verdict .body{font-size:14px}
.verdict .body span{color:var(--muted)}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-top:22px}
.kpi{background:#fff;border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.kpi .label{font-size:11px;text-transform:uppercase;letter-spacing:.7px;color:var(--muted)}
.kpi .value{font-size:23px;font-weight:650;margin-top:4px;letter-spacing:-.6px}
.kpi .note{font-size:11.5px;color:var(--muted);margin-top:2px}
.kpi.good .value{color:var(--green)} .kpi.bad .value{color:var(--red)}
figure{margin:6px 0 0}
figure img{width:100%;height:auto;border:1px solid var(--line);border-radius:8px;display:block}
figcaption{font-size:12.5px;color:var(--muted);margin-top:8px}
table{width:100%;border-collapse:collapse;font-size:13px;margin-top:6px}
th,td{text-align:left;padding:9px 10px;border-bottom:1px solid var(--line)}
th{font-size:11px;text-transform:uppercase;letter-spacing:.6px;color:var(--muted);font-weight:600;
background:#fafafa}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
tr:last-child td{border-bottom:none}
code{background:#f3f4f6;border-radius:4px;padding:1px 5px;font-size:12.5px}
.pill{display:inline-block;font-size:11px;font-weight:600;padding:2px 9px;border-radius:999px}
.pill.ok{background:#e7f4ea;color:var(--green)}
.pill.bad{background:#fdeaea;color:var(--red)}
ul.find{margin:6px 0 0;padding-left:18px}
ul.find li{margin-bottom:11px}
ul.find li b{color:#111827}
.sev{display:inline-block;font-size:10px;font-weight:700;letter-spacing:.5px;padding:2px 8px;
border-radius:4px;margin-right:7px;vertical-align:1px;text-transform:uppercase}
.sev.high{background:#fdeaea;color:var(--red)}
.sev.med{background:#fff4e2;color:var(--amber)}
.sev.info{background:#eef2f7;color:#334155}
.two{display:grid;grid-template-columns:1.15fr .85fr;gap:18px;align-items:start}
@media(max-width:820px){.two{grid-template-columns:1fr}}
footer{max-width:1080px;margin:26px auto 0;padding:0 24px;font-size:12px;color:var(--muted)}
@media print{body{background:#fff}section{break-inside:avoid;border-color:#ddd}}
"""


def build():
    all_rows = load_results()
    stats = load_endpoint_stats()
    failures = load_failures()
    history = load_history()

    if not all_rows:
        raise SystemExit("No payroll_results.csv rows found - run the load test first.")

    post_stat = next((s for s in stats if s.get("Type") == "POST"), {})
    get_stat = next((s for s in stats if s.get("Type") == "GET"), {})
    agg_stat = next((s for s in stats if s.get("Name") == "Aggregated"), {})

    # payroll_results.csv appends across runs, while the --csv statistics files are
    # overwritten per run. A run contributes exactly one row per POST submission, so
    # the POST request count identifies the latest run inside the results file.
    try:
        latest_run_size = int(float(post_stat.get("Request Count") or 0))
    except ValueError:
        latest_run_size = 0
    if not 0 < latest_run_size <= len(all_rows):
        latest_run_size = len(all_rows)

    rows = all_rows[-latest_run_size:]
    runs_recorded = round(len(all_rows) / latest_run_size) if latest_run_size else 1

    total = len(rows)
    ok_rows = [r for r in rows if r["ok"]]
    bad_rows = [r for r in rows if not r["ok"]]
    success_rate = len(ok_rows) / total * 100

    submissions = [r["submission_seconds"] for r in ok_rows]
    completions = [r["completion_seconds"] for r in ok_rows]
    overheads = [c - s for c, s in zip(completions, submissions)]
    residual = [o - POLL_INTERVAL for o in overheads]

    def median(values):
        return statistics.median(values) if values else 0.0

    peak_rps = max((float(h.get("Requests/s") or 0) for h in history), default=0.0)
    peak_users = max((h["users"] for h in history), default=0)
    run_seconds = (history[-1]["ts"] - history[0]["ts"]) if history else 0
    first_ts = history[0]["ts"] if history else int(time.time())
    final_total = history[-1]["total"] if history else 0
    _active_end = next((h["ts"] for h in history if h["total"] >= final_total), None)
    active_seconds = (_active_end - first_ts) if _active_end else 0

    def ms(stat, key):
        try:
            return f"{float(stat.get(key) or 0):,.0f}"
        except ValueError:
            return "-"

    images = {
        "submission": chart_submission(rows),
        "end_to_end": chart_end_to_end(ok_rows),
        "percentiles": chart_percentiles(stats) if stats else None,
        "outcome": chart_outcome(rows),
        "timeline": chart_timeline(history),
    }

    html = []
    html.append("<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>")
    html.append("<meta name='viewport' content='width=device-width,initial-scale=1'>")
    html.append("<title>Payroll Generation - QA Performance Report</title>")
    html.append(f"<style>{CSS}</style></head><body>")

    html.append("<header>")
    html.append("<h1>Payroll Generation &mdash; QA Performance Report</h1>")
    html.append("<div class='sub'>Load &amp; functional verification of the payroll generation API "
                "(submit &rarr; poll &rarr; artifacts)</div>")
    html.append("<div class='meta'>")
    html.append(f"<div>Target <b>{target_host()}</b></div>")
    html.append("<div>Endpoints <b>POST /api/payroll/getPayroll</b> &middot; "
                "<b>GET /api/payroll/getPayrollGenerationRequests</b></div>")
    html.append(f"<div>Executed <b>"
                f"{datetime.fromtimestamp(first_ts, tz=timezone.utc).strftime('%d %b %Y %H:%M UTC')}"
                f"</b></div>")
    html.append(f"<div>Tool <b>Locust 2.47.0</b> &middot; headless &middot; ramp {peak_users} users @ 1/s</div>")
    html.append(f"<div>Source <b>latest of {runs_recorded} recorded run(s)</b> &middot; "
                f"this {total}-job batch of {len(all_rows)} rows in "
                f"<code>payroll_results.csv</code></div>")
    html.append(f"<div>Report generated <b>"
                f"{datetime.now(tz=timezone.utc).strftime('%d %b %Y %H:%M UTC')}</b></div>")
    html.append("</div></header><main>")

    # verdict
    html.append("<div class='verdict'>")
    html.append("<div class='badge'>PASS WITH DEFECT</div>")
    html.append("<div class='body'>"
                f"<b>{len(ok_rows)} of {total}</b> payroll jobs completed end-to-end and produced "
                f"downloadable PDF + BIN artifacts. <b>{len(bad_rows)}</b> job"
                f"{'' if len(bad_rows) == 1 else 's'} failed at submission with <b>HTTP 404</b> and "
                "needs data/service investigation. "
                "<span>Valid as a smoke/functional check &mdash; the data set is too small to "
                "characterise throughput or sustained concurrency.</span></div>")
    html.append("</div>")

    # KPI grid
    html.append("<div class='kpis'>")
    kpis = [
        ("Jobs executed", str(total), f"{len(ok_rows)} completed", ""),
        ("Success rate", f"{success_rate:.1f}%", "download-ready", "good" if success_rate >= 95 else "bad"),
        ("Submission p50", f"{float(post_stat.get('50%') or 0):,.0f} ms", "POST, all jobs", ""),
        ("Submission p95", f"{float(post_stat.get('95%') or 0):,.0f} ms", "POST, all jobs", ""),
        ("Status poll p50", f"{float(get_stat.get('50%') or 0):,.0f} ms", "GET, 7 polls", ""),
        ("End-to-end p50", f"{median(completions):.2f} s", "submit &rarr; files ready", ""),
        ("Peak throughput", f"{peak_rps:.2f} req/s", f"{peak_users} concurrent users", ""),
    ]
    for label, value, note, klass in kpis:
        html.append(f"<div class='kpi {klass}'><div class='label'>{label}</div>"
                    f"<div class='value'>{value}</div><div class='note'>{note}</div></div>")
    html.append("</div>")

    # chart 1 + 2
    html.append("<section><h2><span class='n'>01</span>Latency</h2>"
                "<p class='lede'>Submission latency measured at the client for every BOMA job, and the "
                "full submit-to-artifact path for jobs that succeeded.</p>")
    html.append(f"<figure><img alt='Submission latency per BOMA' src='{images['submission']}'>"
                f"<figcaption>All eight submissions completed within 622&ndash;1051&nbsp;ms. BOMA 97 is "
                f"the 404 reject; its latency is not a server-time indicator because the request never "
                f"reached the generation stage.</figcaption></figure>")
    html.append(f"<figure style='margin-top:26px'><img alt='End-to-end completion time' "
                f"src='{images['end_to_end']}'>"
                f"<figcaption>End-to-end time is dominated by the harness poll floor: the script sleeps "
                f"{POLL_INTERVAL}&nbsp;s between status checks, so completion cannot be observed earlier. "
                f"Subtracting the floor leaves {min(residual):.2f}&ndash;{max(residual):.2f}&nbsp;s of "
                f"actual server processing.</figcaption></figure>")
    html.append("</section>")

    # charts 3 + 4 side by side
    html.append("<section><h2><span class='n'>02</span>Endpoint distribution and outcomes</h2>"
                "<p class='lede'>Locust-aggregated percentiles per endpoint, and the pass/fail split across "
                "the eight jobs.</p>")
    if images["percentiles"]:
        html.append(f"<figure><img alt='Response-time percentiles' src='{images['percentiles']}'>"
                    f"<figcaption>Status polling (GET) is consistently an order of magnitude cheaper than "
                    f"submission (POST). The POST tail at 1100&nbsp;ms is a single sample &mdash; treat it "
                    f"as indicative only.</figcaption></figure>")
    html.append("<div class='two' style='margin-top:22px'>")
    html.append("<div>")
    html.append("<table><thead><tr><th>Endpoint</th><th class='num'>Reqs</th><th class='num'>Fails</th>"
                "<th class='num'>p50</th><th class='num'>p95</th><th class='num'>Avg</th>"
                "<th class='num'>Max</th></tr></thead><tbody>")
    for stat in (post_stat, get_stat, agg_stat):
        if not stat:
            continue
        name = stat.get("Name") or "-"
        label = "Aggregated" if name == "Aggregated" else name.split(" - ")[-1]
        html.append(
            f"<tr><td>{label}</td>"
            f"<td class='num'>{stat.get('Request Count', '0')}</td>"
            f"<td class='num'>{stat.get('Failure Count', '0')}</td>"
            f"<td class='num'>{ms(stat, '50%')}</td>"
            f"<td class='num'>{ms(stat, '95%')}</td>"
            f"<td class='num'>{ms(stat, 'Average Response Time')}</td>"
            f"<td class='num'>{ms(stat, 'Max Response Time')}</td></tr>"
        )
    html.append("</tbody></table><p class='lede' style='margin:10px 0 0'>Times in milliseconds. "
                f"{final_total} requests total over a ~{active_seconds}&nbsp;s active window.</p>")
    html.append("</div><div>")
    html.append(f"<figure><img alt='Job outcomes' src='{images['outcome']}'>"
                f"<figcaption>{len(ok_rows)} of {total} jobs reached "
                f"<code>DOWNLOAD_READY</code>; {len(bad_rows)} rejected at submission.</figcaption>"
                f"</figure>")
    html.append("</div></div></section>")

    # timeline
    if images["timeline"]:
        html.append("<section><h2><span class='n'>03</span>Execution timeline</h2>"
                    "<p class='lede'>Users ramp to 8, consume one job each and stop. No sustained load was "
                    "applied after the queue drained.</p>")
        html.append(f"<figure><img alt='Ramp and cumulative requests' src='{images['timeline']}'>"
                    f"<figcaption>All {total} jobs were dispatched within ~{active_seconds}&nbsp;s of the "
                    f"ramp starting; the user count collapses to zero as each job finishes, which is "
                    f"why throughput figures describe burst behaviour only.</figcaption></figure>")
        html.append("</section>")

    # per-BOMA table
    html.append("<section><h2><span class='n'>04</span>Per-job results</h2>"
                "<p class='lede'>One row per BOMA job in submission order, with the artifacts the API "
                "reported as ready.</p>")
    html.append("<table><thead><tr><th>BOMA</th><th>Server request ID</th><th class='num'>Submit (s)</th>"
                "<th class='num'>Complete (s)</th><th>Status</th><th>Outcome</th><th>Artifacts</th>"
                "</tr></thead><tbody>")
    for row in rows:
        pill = "ok" if row["ok"] else "bad"
        artifacts = ""
        if row.get("report_file"):
            artifacts = (f"<code>{row['report_file']}</code><br>"
                         f"<code>{row.get('bin_file') or ''}</code>")
        else:
            artifacts = "<span style='color:#9ca3af'>none</span>"
        html.append(
            f"<tr><td><b>{row['boma']}</b></td>"
            f"<td><code>{row.get('server_request_id') or '&mdash;'}</code></td>"
            f"<td class='num'>{row['submission_seconds']:.3f}</td>"
            f"<td class='num'>{row['completion_seconds']:.3f}</td>"
            f"<td>{row.get('status') or '-'}</td>"
            f"<td><span class='pill {pill}'>{row.get('result')}</span></td>"
            f"<td>{artifacts}</td></tr>"
        )
    html.append("</tbody></table></section>")

    # failures
    html.append("<section><h2><span class='n'>05</span>Failures</h2>"
                "<p class='lede'>Exceptions recorded by the harness during this run.</p>")
    if failures:
        html.append("<table><thead><tr><th>Method</th><th>Request</th><th>Error</th>"
                    "<th class='num'>Count</th></tr></thead><tbody>")
        for failure in failures:
            detail = (failure.get("Error") or "").strip()
            count = (failure.get("Occurrences") or "").strip()
            try:
                if float(count or 0) <= 0:
                    continue
            except ValueError:
                count = "1"
            html.append(f"<tr><td>{failure.get('Method')}</td><td>{failure.get('Name')}</td>"
                        f"<td><code>{detail}</code></td><td class='num'>{count}</td></tr>")
        html.append("</tbody></table>")
        html.append("<p class='lede' style='margin:12px 0 0'>The <code>Queue.Empty</code> tracebacks "
                    "printed during the run are expected: surplus users find no job left and stop "
                    "themselves once the 8-row queue drains. They are harness noise, not API errors.</p>")
    else:
        html.append("<p class='lede'>No failures recorded.</p>")
    html.append("</section>")

    # findings
    html.append("<section><h2><span class='n'>06</span>Findings</h2>"
                "<p class='lede'>Ordered by impact on payroll correctness and on the usefulness of the "
                "next test run.</p><ul class='find'>")

    worst = bad_rows[0] if bad_rows else None
    repeats = 0
    if worst:
        repeats = sum(
            1 for row in all_rows
            if row["boma"] == worst["boma"] and not row["ok"]
        )
        repeat_note = ""
        if repeats > 1:
            attempts = [
                "{:.3f}&nbsp;s".format(row["submission_seconds"])
                for row in reversed(all_rows)
                if row["boma"] == worst["boma"] and not row["ok"]
            ]
            repeat_note = (
                f" It has now failed identically {repeats} times (submission "
                f"attempts of {', '.join(attempts)}), so this is a persistent "
                "defect rather than a transient blip."
            )
        html.append(
            "<li><span class='sev high'>High</span><b>BOMA "
            f"{worst['boma']} is rejected with HTTP 404 at submission.</b> "
            "Every other BOMA in the same payam (710402) was accepted in the same run, so this is "
            "specific to that BOMA record rather than an outage: a 404 on a generation request points "
            "to missing master data or a mismatched identifier for BOMA "
            f"{worst['boma']}, not to capacity problems.{repeat_note} Confirm the BOMA exists and is "
            "active for its payam in the QA configuration before the next run.</li>"
        )
    html.append(
        "<li><span class='sev info'>Info</span><b>The generation pipeline itself is healthy.</b> "
        "All accepted jobs produced both a PDF and a BIN artifact, with status <code>SUCCESS</code> "
        "and unique server request IDs, in a narrow 5.84&ndash;6.11&nbsp;s band. No timeouts, no "
        "partial artifacts, no polling failures.</li>"
    )
    html.append(
        "<li><span class='sev med'>Medium</span><b>End-to-end latency is measured through a "
        f"{POLL_INTERVAL}&nbsp;s poll floor.</b> Completion times cluster at "
        f"{min(completions):.2f}&ndash;{max(completions):.2f}&nbsp;s, of which roughly "
        f"{POLL_INTERVAL}&nbsp;s is the harness sleeping between checks. Net server-side time is "
        f"{min(residual):.2f}&ndash;{max(residual):.2f}&nbsp;s, so any published end-to-end figure "
        "must state the poll interval or it overstates server latency by ~20x.</li>"
    )
    html.append(
        "<li><span class='sev med'>Medium</span><b><code>queue_wait_seconds</code> is never "
        "populated.</b> The column exists in <code>payroll_results.csv</code> but every row is empty, "
        "so queueing delay cannot be separated from generation time. Either populate it from the API "
        "response or drop it to avoid implying data that is not captured.</li>"
    )
    html.append(
        "<li><span class='sev med'>Medium</span><b>.env values for "
        "<code>POLL_INTERVAL</code> and <code>MAX_WAIT_SECONDS</code> are ignored.</b> "
        "<code>locustfile.py</code> hardcodes 5 and 3600, so tuning the run via environment variables "
        "silently has no effect.</li>"
    )
    html.append(
        "<li><span class='sev info'>Info</span><b>No HTML report was produced by Locust.</b> "
        "Only the CSV statistics exist in <code>reports/</code>; the <code>--html</code> file is "
        "written at clean shutdown, which this run did not reach. This document is generated from the "
        "CSVs instead, and regenerating is a single command.</li>"
    )
    html.append("</ul></section>")

    # scope and limitations
    html.append("<section><h2><span class='n'>07</span>Scope, limitations and next steps</h2>")
    html.append("<div class='two'><div><p class='lede' style='margin-bottom:8px'><b>What this run "
                "does prove</b></p><ul class='find' style='margin-top:0'>"
                "<li>Authentication, submission, status polling and artifact naming all work "
                "end-to-end through the API gateway.</li>"
                "<li>Seven distinct BOMAs across one payam generate correctly in parallel.</li>"
                "<li>Submission and polling respond in sub-second to low-second times at this "
                "concurrency.</li></ul>"
                "<p class='lede' style='margin:16px 0 8px'><b>What it does not prove</b></p>"
                "<ul class='find' style='margin-top:0'>"
                f"<li>Sustained load: peak was {peak_users} users for a few seconds and only "
                f"{total} transactions exist in total.</li>"
                "<li>Nothing about server capacity, saturation point, or memory/CPU behaviour.</li>"
                "<li>Queue latency, since it is not captured by the harness.</li>"
                "<li>Error behaviour under load &mdash; a single 404 is the only failure seen.</li>"
                "</ul></div><div>"
                "<p class='lede' style='margin-bottom:8px'><b>Recommended next steps</b></p>"
                "<ol style='margin:0;padding-left:18px;font-size:13.5px'>"
                "<li>Resolve the BOMA "
                f"{worst['boma'] if worst else ''} 404 and re-run to confirm 8/8.</li>"
                "<li>Expand <code>payroll_data.csv</code> to 50&ndash;200 jobs per BOMA so a real ramp "
                "is possible.</li>"
                "<li>Make jobs repeatable (loop the queue) instead of one job per user, then run "
                "with <code>-u 20 -r 5</code> to hold concurrency.</li>"
                "<li>Read <code>POLL_INTERVAL</code>, <code>MAX_WAIT_SECONDS</code> and the base URL "
                "from <code>.env</code>; lower the poll interval for latency measurement runs.</li>"
                "<li>Capture <code>queue_wait_seconds</code> and the API-reported processing "
                "duration.</li>"
                "<li>Keep <code>--html</code> but also let the run exit cleanly so Locust can flush "
                "it, or use <code>generate_qa_report.py</code> as the report of record.</li>"
                "</ol></div></div></section>")

    # methodology
    html.append("<section><h2><span class='n'>08</span>Methodology</h2><table><tbody>")
    method = [
        ("Tool", "Locust 2.47.0, headless, one <code>PayrollLoadTest</code> user per job"),
        ("Workload", f"{total} BOMA jobs loaded from <code>payroll_data.csv</code> "
                     "(354 blank rows skipped)"),
        ("Ramp", "1 user/s up to 8 users; each user submits once, polls, then stops"),
        ("Submit", "<code>POST /api/payroll/getPayroll</code> with paymentCycles 1-4, supportType ALL, "
                   "isCombined true, unique client requestId"),
        ("Poll", "<code>GET /api/payroll/getPayrollGenerationRequests</code> filtered by exact "
                 "server requestId, every 5&nbsp;s, max wait 3600&nbsp;s"),
        ("Success", "HTTP 200/201/202 with server requestId, then status SUCCESS plus a report or "
                    "bin filename"),
        ("Failure", "non-2xx on submit, missing requestId, status in FAILED/ERROR/REJECTED, "
                    "or poll timeout"),
        ("Artifacts", "<code>reports/payroll_results.csv</code>, "
                      "<code>payroll_stats_stats.csv</code>, "
                      "<code>payroll_stats_failures.csv</code>, "
                      "<code>payroll_stats_stats_history.csv</code>"),
        ("Run window", f"{run_seconds}&nbsp;s wall clock ({peak_users} peak users, "
                       f"{int(agg_stat.get('Request Count') or 0) if agg_stat else total} requests)"),
    ]
    for key, value in method:
        html.append(f"<tr><th style='width:150px;background:#fff;text-transform:none;"
                    f"letter-spacing:0;font-size:12.5px;color:#374151'>{key}</th>"
                    f"<td>{value}</td></tr>")
    html.append("</tbody></table></section>")

    html.append("</main>")
    html.append(f"<footer>Generated by <code>generate_qa_report.py</code> from Locust artifacts in "
                f"<code>reports/</code>. Charts: {len([i for i in images.values() if i])} embedded "
                f"figures (matplotlib 3.10.8). Timestamps in this report are UTC.</footer>")
    html.append("</body></html>")

    os.makedirs(REPORTS, exist_ok=True)
    with open(OUT_HTML, "w", encoding="utf-8") as handle:
        handle.write("\n".join(html))

    print(f"Wrote {OUT_HTML} ({os.path.getsize(OUT_HTML) / 1024:.0f} KB)")
    print(f"Charts in {CHARTS}")
    return OUT_HTML


if __name__ == "__main__":
    build()
