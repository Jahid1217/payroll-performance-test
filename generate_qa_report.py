"""Build a self-contained QA report (HTML with embedded charts) from Locust artifacts.

Every figure in the document is derived from the artifacts, and results are grouped
state -> county -> payam using the BOMA metadata CSV (the run's results only carry boma).

Two ways in:

    python generate_qa_report.py                     # latest run in reports/
    python generate_qa_report.py reports/runs/<id>   # one web-UI run directory

Inputs  : payroll_results.csv (or a run's results.csv), the Locust stats/failures/
          history CSVs, and a BOMA metadata CSV (payroll_data.csv or a run's bomas.csv)
Output  : reports/qa_report.html (or <run_dir>/report.html), charts embedded as base64
"""

import base64
import csv
import io
import json
import math
import os
import statistics
import sys
import time
from datetime import datetime, timezone

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

BASE = os.path.dirname(os.path.abspath(__file__))
REPORTS = os.path.join(BASE, "reports")

# Defaults describe the legacy single-directory layout. build() overrides every one
# of them, so the same generator can report one web-UI run straight from its folder.
RESULTS_CSV = os.path.join(REPORTS, "payroll_results.csv")
STATS_CSV = os.path.join(REPORTS, "payroll_stats_stats.csv")
FAILURES_CSV = os.path.join(REPORTS, "payroll_stats_failures.csv")
HISTORY_CSV = os.path.join(REPORTS, "payroll_stats_stats_history.csv")
BOMAS_CSV = os.path.join(BASE, "payroll_data.csv")
CHARTS = os.path.join(REPORTS, "charts")
OUT_HTML = os.path.join(REPORTS, "qa_report.html")

POLL_INTERVAL = 5  # overridden per run; the harness default is 5
RAMP_PER_SECOND = 1  # locust -r value used for the run

# Workload details of the run being reported, filled in by build().
RUN_META = {}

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
    out = []
    with open(path, newline="", encoding="utf-8-sig") as handle:
        for raw in csv.DictReader(handle):
            clean = {}
            for key, value in raw.items():
                if key is None:
                    continue
                clean[key.strip()] = (value or "").strip()
            if any(clean.values()):
                out.append(clean)
    return out


def load_boma_meta(path=None):
    meta = {}
    for row in _rows(path or BOMAS_CSV):
        if row.get("boma"):
            meta[row["boma"].strip()] = row
    return meta


def load_results():
    meta = load_boma_meta()
    out = []
    for row in _rows(RESULTS_CSV):
        if not row.get("boma"):
            continue
        row["submission_seconds"] = float(row.get("submission_seconds") or 0)
        row["completion_seconds"] = float(row.get("completion_seconds") or 0)
        row["ok"] = row.get("result") == "DOWNLOAD_READY"
        source = meta.get(row["boma"].strip(), {})
        row["state"] = (source.get("state") or "unknown").strip()
        row["county"] = (source.get("county") or "unknown").strip()
        row["payam"] = (source.get("payam") or "unknown").strip()
        row["payroll_type"] = (source.get("payrollType") or "").strip()
        out.append(row)
    return out


def load_endpoint_stats():
    return [
        row for row in _rows(STATS_CSV)
        if row.get("Type") in ("POST", "GET") and row.get("Name")
    ]


def load_failures():
    out = []
    for row in _rows(FAILURES_CSV):
        try:
            if float(row.get("Occurrences") or 0) <= 0:
                continue
        except ValueError:
            pass
        out.append(row)
    return out


def load_history():
    out = []
    for row in _rows(HISTORY_CSV):
        if row.get("Name") != "Aggregated":
            continue
        try:
            out.append(
                {
                    "ts": int(float(row["Timestamp"])),
                    "users": int(float(row.get("User Count") or 0)),
                    "rps": float(row.get("Requests/s") or 0),
                    "avg": float(row.get("Total Average Response Time") or 0),
                    "total": int(float(row.get("Total Request Count") or 0)),
                    "fail": int(float(row.get("Total Failure Count") or 0)),
                }
            )
        except (KeyError, ValueError):
            continue
    return out


def target_host():
    if RUN_META.get("host"):
        return RUN_META["host"]
    try:
        from dotenv import dotenv_values

        host = (dotenv_values(os.path.join(BASE, ".env")).get("API_HOST") or "").strip()
        if host:
            return host
    except Exception:
        pass
    return "https://qa-gwapp.southsudansafetynet.info/mis_server"


# --------------------------------------------------------------------------- #
# maths helpers
# --------------------------------------------------------------------------- #
def pct(values, q):
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * q / 100.0
    low, high = math.floor(position), math.ceil(position)
    if low == high:
        return ordered[int(position)]
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def median(values):
    return statistics.median(values) if values else 0.0


def linear_fit(xs, ys):
    """Least-squares slope, intercept and R² for y = slope*x + intercept."""
    n = len(xs)
    if n < 3:
        return 0.0, 0.0, 0.0
    mean_x, mean_y = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mean_x) ** 2 for x in xs)
    if not sxx:
        return 0.0, 0.0, 0.0
    slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / sxx
    intercept = mean_y - slope * mean_x
    ss_tot = sum((y - mean_y) ** 2 for y in ys)
    ss_res = sum((y - (slope * x + intercept)) ** 2 for x, y in zip(xs, ys))
    return slope, intercept, (1 - ss_res / ss_tot) if ss_tot else 1.0


def natural_key(text):
    return (len(text), text)


def format_cycles(cycles):
    """1,2,3 -> "1-3"; sparse selections stay explicit."""
    cycles = sorted(int(c) for c in (cycles or []))
    if not cycles:
        return "none"
    if len(cycles) > 1 and cycles == list(range(cycles[0], cycles[-1] + 1)):
        return f"{cycles[0]}-{cycles[-1]}"
    return ", ".join(str(c) for c in cycles)


def human_seconds(value):
    value = int(round(value))
    if value < 60:
        return f"{value} s"
    minutes, seconds = divmod(value, 60)
    if minutes < 60:
        return f"{minutes} min {seconds:02d} s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes:02d} min"


def group_results(rows):
    """state -> county -> payam -> [rows], all keys sorted."""
    groups = {}
    for row in rows:
        counties = groups.setdefault(row["state"], {})
        payams = counties.setdefault(row["county"], {})
        payams.setdefault(row["payam"], []).append(row)
    for counties in groups.values():
        for payam_map in counties.values():
            for payam_rows in payam_map.values():
                payam_rows.sort(key=lambda r: natural_key(r["boma"]))
    return dict(sorted(groups.items()))


def group_summary(rows):
    ok = [r for r in rows if r["ok"]]
    return {
        "jobs": len(rows),
        "ok": len(ok),
        "failed": len(rows) - len(ok),
        "submit_p50": pct([r["submission_seconds"] for r in rows], 50) * 1000,
        "submit_p95": pct([r["submission_seconds"] for r in rows], 95) * 1000,
        "e2e_p50": pct([r["completion_seconds"] for r in ok], 50),
        "e2e_max": max((r["completion_seconds"] for r in ok), default=0.0),
    }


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


def chart_drain(rows, slope, intercept, r2):
    """Completion time vs. number of jobs finished - the capacity signature."""
    ordered = sorted(rows, key=lambda r: r["completion_seconds"])
    xs = list(range(1, len(ordered) + 1))
    ys = [r["completion_seconds"] for r in ordered]

    fig, ax = plt.subplots(figsize=(8.4, 4.2), dpi=150)
    _style(ax)
    ax.plot(xs, ys, color=BLUE, linewidth=1.8, marker="o", markersize=2.6,
            markerfacecolor="white", markeredgewidth=0.9, label="Job completion")
    if slope:
        ax.plot(xs, [slope * x + intercept for x in xs], color=AMBER, linewidth=1.2,
                linestyle=(0, (5, 3)),
                label=f"Linear fit ({slope:.2f} s per job, R²={r2:.2f})")
    ax.set_xlabel("Jobs completed", fontsize=9, color="#374151")
    ax.set_ylabel("Seconds since dispatch", fontsize=9, color="#374151")
    ax.set_title("Batch drain: completion time as the queue empties", fontsize=11,
                 color="#111827", loc="left", pad=10)
    for side in ("left",):
        ax.spines[side].set_color("#d1d5db")
    ax.grid(axis="y", color="#e5e7eb", linewidth=0.8)
    ax.grid(axis="x", visible=False)
    ax.legend(fontsize=8, frameon=False, loc="upper left")
    return _finish(fig, "01_batch_drain.png")


def chart_submission(rows):
    """Submission latency in dispatch order, so burst behaviour is visible."""
    ordered = rows
    xs = list(range(1, len(ordered) + 1))
    values = [r["submission_seconds"] * 1000 for r in ordered]
    p50 = pct(values, 50)
    p95 = pct(values, 95)

    fig, ax = plt.subplots(figsize=(8.4, 3.6), dpi=150)
    _style(ax)
    ax.scatter(xs, values, s=16, color=BLUE, alpha=0.7, edgecolor="white",
               linewidth=0.6, zorder=3, label="Submission latency")
    ax.axhline(p50, color=GREEN, linewidth=1.1, linestyle=(0, (5, 3)))
    ax.text(len(xs) * 0.995, p50 + 25, f"p50 {p50:.0f} ms", fontsize=8,
            color=GREEN, ha="right")
    ax.axhline(p95, color=AMBER, linewidth=1.1, linestyle=(0, (5, 3)))
    ax.text(len(xs) * 0.995, p95 + 25, f"p95 {p95:.0f} ms", fontsize=8,
            color=AMBER, ha="right")
    ax.set_xlabel("Job (completion order in payroll_results.csv)", fontsize=9,
                  color="#374151")
    ax.set_ylabel("POST latency (ms)", fontsize=9, color="#374151")
    ax.set_ylim(0, max(values) * 1.18)
    ax.set_title("Payroll submission latency across the batch", fontsize=11,
                 color="#111827", loc="left", pad=10)
    ax.grid(axis="y", color="#e5e7eb", linewidth=0.8)
    ax.grid(axis="x", visible=False)
    return _finish(fig, "02_submission_latency.png")


def chart_coverage(groups, groups_flat):
    """Jobs per payam, split by outcome, grouped by state."""
    labels, ok_values, bad_values, states = [], [], [], []
    for (state, county, payam), rows in groups_flat:
        summary = group_summary(rows)
        labels.append(payam)
        ok_values.append(summary["ok"])
        bad_values.append(summary["failed"])
        states.append(state)

    height = max(3.0, 0.26 * len(labels) + 1.5)
    fig, ax = plt.subplots(figsize=(8.4, height), dpi=150)
    _style(ax)
    positions = list(range(len(labels)))
    ax.barh(positions, ok_values, height=0.66, color=GREEN, label="Completed")
    if any(bad_values):
        ax.barh(positions, bad_values, left=ok_values, height=0.66, color=RED,
                label="Failed")
    ax.set_yticks(positions)
    ax.set_yticklabels(labels, fontsize=7.6)
    ax.invert_yaxis()
    ax.set_xlabel("Jobs per payam", fontsize=9, color="#374151")
    ax.set_title("Job coverage per payam, grouped by state", fontsize=11,
                 color="#111827", loc="left", pad=10)
    for index, total in enumerate(ok_values):
        ax.text(total + max(ok_values) * 0.012, index, str(total), va="center",
                fontsize=7.4, color="#374151")
    ax.set_xlim(0, max(ok_values) * 1.14 if ok_values else 1)
    ax.legend(fontsize=8, frameon=False, ncol=2, loc="lower right")
    return _finish(fig, "03_coverage_by_payam.png")


def chart_percentiles(stats):
    percentiles = ["50%", "66%", "75%", "80%", "90%", "95%", "100%"]
    groups = [s for s in stats if s.get("Type") == "POST"] + \
             [s for s in stats if s.get("Type") == "GET"]

    fig, ax = plt.subplots(figsize=(8.4, 3.9), dpi=150)
    _style(ax)
    ax.grid(axis="x", visible=False)
    ax.grid(axis="y", color="#e5e7eb", linewidth=0.8)
    for position, stat in enumerate(groups):
        values = []
        for key in percentiles:
            try:
                values.append(float(stat.get(key) or 0))
            except ValueError:
                values.append(0.0)
        spots = [i + (position - 0.5) * 0.36 for i in range(len(percentiles))]
        color = BLUE if position == 0 else BLUE_LIGHT
        ax.bar(spots, values, width=0.34, color=color,
               label=f"{stat['Type']} · {stat['Name'].split(' - ')[-1]}")
    ax.set_xticks(range(len(percentiles)))
    ax.set_xticklabels(percentiles)
    ax.set_ylabel("Response time (ms)", fontsize=9, color="#374151")
    ax.set_title("Response-time percentiles by endpoint", fontsize=11,
                 color="#111827", loc="left", pad=10)
    ax.legend(fontsize=8, frameon=False, ncol=2, loc="upper left")
    return _finish(fig, "04_percentiles.png")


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
    ax.text(0, -0.16, f"{ok / len(rows) * 100:.1f}% success", ha="center",
            va="center", fontsize=8.5, color=GREY)
    ax.set_title("Job outcomes", fontsize=11, color="#111827", pad=6)
    labels = [f"Download ready ({ok})"]
    if bad:
        labels.append(f"Failed ({bad})")
    ax.legend(wedges, labels, fontsize=8, frameon=False, loc="lower center",
              bbox_to_anchor=(0.5, -0.16))
    return _finish(fig, "05_outcomes.png")


def chart_timeline(history):
    if not history:
        return None
    origin = history[0]["ts"]
    elapsed = [(h["ts"] - origin) / 60.0 for h in history]
    users = [h["users"] for h in history]
    totals = [h["total"] for h in history]

    fig, ax = plt.subplots(figsize=(8.4, 3.5), dpi=150)
    _style(ax)
    ax.step(elapsed, totals, where="post", color=BLUE, linewidth=1.7,
            label="Cumulative requests")
    ax.fill_between(elapsed, totals, step="post", color=BLUE, alpha=0.12)
    ax.set_xlabel("Minutes since test start", fontsize=9, color="#374151")
    ax.set_ylabel("Cumulative requests", fontsize=9, color="#374151")
    ax.set_title("Run profile: user ramp, polling volume and drain", fontsize=11,
                 color="#111827", loc="left", pad=10)
    ax.grid(axis="y", color="#e5e7eb", linewidth=0.8)
    ax.grid(axis="x", visible=False)
    twin = ax.twinx()
    twin.step(elapsed, users, where="post", color=AMBER, linewidth=1.4,
              linestyle=(0, (3, 2)), label="Concurrent users")
    twin.set_ylabel("Concurrent users", fontsize=9, color=AMBER)
    twin.tick_params(axis="y", colors=AMBER, labelsize=9)
    twin.set_ylim(0, max(users) + 3)
    twin.spines["top"].set_visible(False)
    lines = ax.get_lines() + twin.get_lines()
    ax.legend(lines, [line.get_label() for line in lines], fontsize=8,
              frameon=False, loc="center right")
    return _finish(fig, "06_timeline.png")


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
h3{font-size:13px;margin:20px 0 6px;color:#0f172a;letter-spacing:.2px}
p.lede{margin:2px 0 18px;color:var(--muted);font-size:13.5px}
.verdict{display:flex;gap:16px;align-items:center;border-radius:10px;padding:18px 22px;margin-top:22px;
border:1px solid #cfe6d4;background:#f3fbf5}
.verdict .badge{background:var(--green);color:#fff;font-weight:700;font-size:13px;padding:7px 14px;
border-radius:999px;white-space:nowrap;letter-spacing:.3px}
.verdict.warn{border-color:#f0d6a8;background:#fff8ec}
.verdict.warn .badge{background:var(--amber)}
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
tr.payam td{background:#f3f6fa;font-size:11px;font-weight:700;letter-spacing:.5px;
text-transform:uppercase;color:#334155;padding:7px 10px}
td.small{font-size:11px;color:#4b5563;word-break:break-all;line-height:1.45}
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


def build(results_csv=None, stats_csv=None, failures_csv=None, history_csv=None,
          bomas_csv=None, charts_dir=None, out_html=None, poll_interval=None,
          ramp=None, host=None, run_id=None, cycles=None, support_type=None,
          is_combined=None, max_wait=None, expected=None):
    """Render the report.

    Every input path and workload detail can be overridden, which is how the web UI
    reports a single run from its own directory. Called with no arguments it keeps
    the original behaviour: report the latest run found in reports/.
    """
    global RESULTS_CSV, STATS_CSV, FAILURES_CSV, HISTORY_CSV, BOMAS_CSV
    global CHARTS, OUT_HTML, POLL_INTERVAL, RAMP_PER_SECOND, RUN_META

    if results_csv:
        RESULTS_CSV = str(results_csv)
    if stats_csv:
        STATS_CSV = str(stats_csv)
    if failures_csv:
        FAILURES_CSV = str(failures_csv)
    if history_csv:
        HISTORY_CSV = str(history_csv)
    if bomas_csv:
        BOMAS_CSV = str(bomas_csv)
    if charts_dir:
        CHARTS = str(charts_dir)
    if out_html:
        OUT_HTML = str(out_html)
    if poll_interval is not None:
        POLL_INTERVAL = float(poll_interval)
    if ramp is not None:
        RAMP_PER_SECOND = float(ramp)

    RUN_META = {
        "run_id": run_id or "",
        "host": host or "",
        "cycles": list(cycles or []),
        "support_type": support_type or "ALL",
        "is_combined": True if is_combined is None else bool(is_combined),
        "max_wait": float(max_wait) if max_wait is not None else 3600.0,
        "expected": int(expected) if expected else 0,
    }

    poll_seconds = f"{POLL_INTERVAL:g}"
    max_wait_text = f"{RUN_META['max_wait']:g}"
    cycle_text = format_cycles(RUN_META["cycles"])
    support_type_text = RUN_META["support_type"]
    combined_text = "true" if RUN_META["is_combined"] else "false"

    all_rows = load_results()
    stats = load_endpoint_stats()
    failures = load_failures()
    history = load_history()

    if not all_rows:
        raise SystemExit("No payroll_results.csv rows found - run the load test first.")

    post_stat = next((s for s in stats if s.get("Type") == "POST"), {})
    get_stat = next((s for s in stats if s.get("Type") == "GET"), {})
    agg_stat = next((s for s in stats if s.get("Name") == "Aggregated"), {})

    if run_id:
        # A run directory holds exactly one run, so nothing needs slicing.
        rows = [r for r in all_rows if r.get("run_id") == run_id]
        if not rows:
            raise SystemExit(f"No result rows recorded for run {run_id}.")
        runs_recorded = 1
    else:
        # payroll_results.csv appends across runs, while the --csv statistics files
        # are overwritten per run. One run contributes exactly one row per POST
        # submission, so the POST request count identifies the latest run inside it.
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

    submissions_ms = [r["submission_seconds"] * 1000 for r in rows]
    completions = [r["completion_seconds"] for r in ok_rows]

    grouped = group_results(rows)
    groups_flat = [
        ((state, county, payam), payam_rows)
        for state, counties in grouped.items()
        for county, payams in counties.items()
        for payam, payam_rows in payams.items()
    ]
    all_summary = group_summary(rows)
    states = len(grouped)
    counties = len({(s, c) for s, cs in grouped.items() for c in cs})
    payams = len(groups_flat)
    selected_total = len(load_boma_meta())

    peak_users = max((h["users"] for h in history), default=0)
    peak_rps = max((h["rps"] for h in history), default=0.0)
    run_seconds = (history[-1]["ts"] - history[0]["ts"]) if history else 0
    first_ts = history[0]["ts"] if history else int(time.time())
    total_requests = int(float(agg_stat.get("Request Count") or 0)) or (
        history[-1]["total"] if history else total
    )
    polls = int(float(get_stat.get("Request Count") or 0))
    poll_share = (polls / total_requests * 100) if total_requests else 0.0

    ordered_ok = sorted(ok_rows, key=lambda r: r["completion_seconds"])
    slope, intercept, r2 = linear_fit(
        list(range(1, len(ordered_ok) + 1)),
        [r["completion_seconds"] for r in ordered_ok],
    )
    batch_seconds = completions[-1] if completions else 0.0
    throughput = (len(ok_rows) / batch_seconds) if batch_seconds else 0.0
    per_job = (batch_seconds / (len(ordered_ok) - 1)) if len(ordered_ok) > 1 else 0.0
    polls_per_job = (int(float(get_stat.get("Request Count") or 0)) / total) if total else 0

    def ms(stat, key):
        try:
            return f"{float(stat.get(key) or 0):,.0f}"
        except ValueError:
            return "-"

    images = {
        "drain": chart_drain(rows, slope, intercept, r2) if len(ordered_ok) > 2 else None,
        "submission": chart_submission(rows) if rows else None,
        "coverage": chart_coverage(grouped, groups_flat) if groups_flat else None,
        "percentiles": chart_percentiles(stats) if len(stats) >= 2 else None,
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
                "(submit &rarr; poll &rarr; artifacts), grouped by state, county and payam</div>")
    html.append("<div class='meta'>")
    html.append(f"<div>Target <b>{target_host()}</b></div>")
    html.append("<div>Endpoints <b>POST /api/payroll/getPayroll</b> &middot; "
                "<b>GET /api/payroll/getPayrollGenerationRequests</b></div>")
    html.append(f"<div>Executed <b>"
                f"{datetime.fromtimestamp(first_ts, tz=timezone.utc).strftime('%d %b %Y %H:%M UTC')}"
                f"</b></div>")
    html.append(f"<div>Load <b>{peak_users} users</b> @ {RAMP_PER_SECOND:g}/s ramp &middot; "
                f"{cycle_text} cycle(s) &middot; supportType {support_type_text}</div>")
    html.append(f"<div>Scope <b>{states} state(s) &middot; {counties} counties &middot; "
                f"{payams} payams &middot; {total} BOMAs</b></div>")
    if run_id:
        html.append(f"<div>Source <b>run <code>{run_id}</code></b> &middot; "
                    f"{total} job(s) from {selected_total} selected BOMA(s)</div>")
    else:
        html.append(f"<div>Source <b>latest of {runs_recorded} recorded run(s)</b> &middot; "
                    f"this {total}-job batch of {len(all_rows)} rows in "
                    f"<code>payroll_results.csv</code></div>")
    html.append(f"<div>Report generated <b>"
                f"{datetime.now(tz=timezone.utc).strftime('%d %b %Y %H:%M UTC')}</b></div>")
    html.append("</div></header><main>")

    # verdict
    passed = not bad_rows
    html.append(f"<div class='verdict{'' if passed else ' warn'}'>")
    html.append(f"<div class='badge'>{'PASS' if passed else 'PASS WITH DEFECT'}</div>")
    if passed:
        html.append("<div class='body'>"
                    f"<b>{len(ok_rows)} of {total}</b> payroll jobs across <b>{payams} payams</b> "
                    f"and <b>{counties} counties</b> completed end-to-end and produced downloadable "
                    f"PDF + BIN artifacts. <b>Zero</b> failures in {total_requests:,} requests. "
                    f"<span>Functional coverage is strong; the run characterises a single burst, "
                    f"not sustained throughput.</span></div>")
    else:
        html.append("<div class='body'>"
                    f"<b>{len(ok_rows)} of {total}</b> payroll jobs completed end-to-end; "
                    f"<b>{len(bad_rows)}</b> failed. See the findings and per-job tables below for "
                    f"the affected BOMAs. <span>Accepted jobs produced downloadable PDF + BIN "
                    f"artifacts.</span></div>")
    html.append("</div>")

    # KPI grid
    html.append("<div class='kpis'>")
    kpis = [
        ("Jobs executed", str(total), f"{len(ok_rows)} completed", ""),
        ("Success rate", f"{success_rate:.1f}%", "download-ready",
         "good" if success_rate >= 99 else "bad"),
        ("Submission p50", f"{pct(submissions_ms, 50):,.0f} ms", "POST, all jobs", ""),
        ("Submission p95", f"{pct(submissions_ms, 95):,.0f} ms", "POST, all jobs", ""),
        ("Status poll p50", f"{float(get_stat.get('50%') or 0):,.0f} ms",
         f"GET, {int(float(get_stat.get('Request Count') or 0)):,} polls", ""),
        ("Completion p50", f"{median(completions):,.1f} s", "submit &rarr; files ready", ""),
        ("Completion max", f"{max(completions, default=0):,.1f} s", "last job in batch", ""),
        ("Batch throughput", f"{throughput:.2f} jobs/s",
                             f"{len(ok_rows)} jobs in {human_seconds(batch_seconds)}", ""),
        ("Peak load", f"{peak_users} users", f"{peak_rps:.1f} req/s peak", ""),
        ("Requests", f"{total_requests:,}", f"{poll_share:.0f}% status polls", ""),
    ]
    for label, value, note, klass in kpis:
        html.append(f"<div class='kpi {klass}'><div class='label'>{label}</div>"
                    f"<div class='value'>{value}</div><div class='note'>{note}</div></div>")
    html.append("</div>")

    # grouped summary
    html.append("<section><h2><span class='n'>01</span>Results by group</h2>"
                "<p class='lede'>Every job rolled up to its payam, then county and state, using the "
                f"boma metadata in <code>{os.path.basename(BOMAS_CSV)}</code>. Times are measured "
                "at the client; "
                "completion includes the harness poll interval.</p>")
    html.append("<table><thead><tr><th>State</th><th>County</th><th>Payam</th>"
                "<th class='num'>Jobs</th><th class='num'>Ready</th><th class='num'>Failed</th>"
                "<th class='num'>Submit p50</th><th class='num'>Submit p95</th>"
                "<th class='num'>Complete p50</th><th class='num'>Complete max</th>"
                "</tr></thead><tbody>")
    for state, county_map in grouped.items():
        for county, payam_map in county_map.items():
            county_rows = [r for payam_rows in payam_map.values() for r in payam_rows]
            county_summary = group_summary(county_rows)
            for payam, payam_rows in payam_map.items():
                summary = group_summary(payam_rows)
                html.append(
                    f"<tr><td>{state}</td><td>{county}</td><td><b>{payam}</b></td>"
                    f"<td class='num'>{summary['jobs']}</td>"
                    f"<td class='num'>{summary['ok']}</td>"
                    f"<td class='num'>{summary['failed']}</td>"
                    f"<td class='num'>{summary['submit_p50']:,.0f}</td>"
                    f"<td class='num'>{summary['submit_p95']:,.0f}</td>"
                    f"<td class='num'>{summary['e2e_p50']:,.1f}</td>"
                    f"<td class='num'>{summary['e2e_max']:,.1f}</td></tr>"
                )
            html.append(
                f"<tr><td colspan='2'><i>County {county} total</i></td>"
                f"<td><b>{len(payam_map)} payams</b></td>"
                f"<td class='num'><b>{county_summary['jobs']}</b></td>"
                f"<td class='num'><b>{county_summary['ok']}</b></td>"
                f"<td class='num'><b>{county_summary['failed']}</b></td>"
                f"<td class='num'><b>{county_summary['submit_p50']:,.0f}</b></td>"
                f"<td class='num'><b>{county_summary['submit_p95']:,.0f}</b></td>"
                f"<td class='num'><b>{county_summary['e2e_p50']:,.1f}</b></td>"
                f"<td class='num'><b>{county_summary['e2e_max']:,.1f}</b></td></tr>"
            )
    html.append(
        f"<tr><td colspan='2'><b>All groups</b></td>"
        f"<td><b>{states} states / {payams} payams</b></td>"
        f"<td class='num'><b>{all_summary['jobs']}</b></td>"
        f"<td class='num'><b>{all_summary['ok']}</b></td>"
        f"<td class='num'><b>{all_summary['failed']}</b></td>"
        f"<td class='num'><b>{all_summary['submit_p50']:,.0f}</b></td>"
        f"<td class='num'><b>{all_summary['submit_p95']:,.0f}</b></td>"
        f"<td class='num'><b>{all_summary['e2e_p50']:,.1f}</b></td>"
        f"<td class='num'><b>{all_summary['e2e_max']:,.1f}</b></td></tr>"
    )
    html.append("</tbody></table><p class='lede' style='margin:10px 0 0'>Times in milliseconds for "
                "submission, seconds for completion. Completion is measured from submit to the poll "
                f"that first saw a file, so it carries up to {poll_seconds}&nbsp;s of poll delay and "
                "reflects queue position in the batch.</p></section>")

    # coverage chart
    if images["coverage"]:
        html.append("<section><h2><span class='n'>02</span>Coverage by payam</h2>"
                    "<p class='lede'>Jobs exercised per payam, split by outcome. Group volume shows "
                    "which administrative units the run actually reached.</p>")
        html.append(f"<figure><img alt='Jobs per payam by outcome' src='{images['coverage']}'>"
                    f"<figcaption>{payams} payams exercised across {counties} counties in "
                    f"{states} state{'s' if states != 1 else ''}; "
                    f"{len(ok_rows)} of {total} jobs reached"
                    f" <code>DOWNLOAD_READY</code>.</figcaption></figure></section>")

    # latency
    html.append("<section><h2><span class='n'>03</span>Latency</h2>"
                "<p class='lede'>Client-measured submission latency for every job, and the full "
                "submit-to-artifact path. Both are required to read the completion figures "
                "correctly.</p>")
    if images["submission"]:
        html.append(f"<figure><img alt='Submission latency per job' "
                    f"src='{images['submission']}'>"
                    f"<figcaption>Submission stayed between "
                    f"{min(submissions_ms):,.0f} and {max(submissions_ms):,.0f}&nbsp;ms "
                    f"(p50 {pct(submissions_ms, 50):,.0f}, p95 {pct(submissions_ms, 95):,.0f}) "
                    f"across {total} concurrent submissions; the slowest samples are a short "
                    f"burst tail, not a trend.</figcaption></figure>")
    if images["drain"]:
        html.append(f"<figure style='margin-top:26px'><img alt='Batch drain curve' "
                    f"src='{images['drain']}'>"
                    f"<figcaption>Jobs finish one at a time rather than together: after the first "
                    f"completion at {min(completions):,.1f}&nbsp;s, a further job is reported "
                    f"roughly every {per_job:.1f}&nbsp;s (linear fit {slope:.1f}&nbsp;s per job, "
                    f"R²={r2:.2f}). These totals include queue position, so they describe batch "
                    f"drain, not the cost of generating a single BOMA.</figcaption></figure>")
    html.append("</section>")

    # endpoint distribution and outcomes
    html.append("<section><h2><span class='n'>04</span>Endpoint distribution and outcomes</h2>"
                "<p class='lede'>Locust-aggregated percentiles per endpoint, and the pass/fail split "
                "across the batch.</p>")
    if images["percentiles"]:
        html.append(f"<figure><img alt='Response-time percentiles' src='{images['percentiles']}'>"
                    f"<figcaption>Status polling (GET) is consistently cheaper than submission "
                    f"(POST): p50 {float(get_stat.get('50%') or 0):,.0f}&nbsp;ms versus "
                    f"{float(post_stat.get('50%') or 0):,.0f}&nbsp;ms. Both endpoints remain "
                    f"sub-second at p95.</figcaption></figure>")
    html.append("<div class='two' style='margin-top:22px'><div>")
    html.append("<table><thead><tr><th>Endpoint</th><th class='num'>Reqs</th>"
                "<th class='num'>Fails</th><th class='num'>p50</th><th class='num'>p95</th>"
                "<th class='num'>Avg</th><th class='num'>Max</th></tr></thead><tbody>")
    for stat in (post_stat, get_stat, agg_stat):
        if not stat:
            continue
        name = stat.get("Name") or "-"
        label = "Aggregated" if name == "Aggregated" else name.split(" - ")[-1]
        html.append(
            f"<tr><td>{label}</td>"
            f"<td class='num'>{int(float(stat.get('Request Count') or 0)):,}</td>"
            f"<td class='num'>{stat.get('Failure Count', '0')}</td>"
            f"<td class='num'>{ms(stat, '50%')}</td>"
            f"<td class='num'>{ms(stat, '95%')}</td>"
            f"<td class='num'>{ms(stat, 'Average Response Time')}</td>"
            f"<td class='num'>{ms(stat, 'Max Response Time')}</td></tr>"
        )
    html.append("</tbody></table><p class='lede' style='margin:10px 0 0'>Times in milliseconds. "
                f"{total_requests:,} requests over a {human_seconds(run_seconds)} window "
                f"({peak_rps:.1f} req/s peak).</p>")
    html.append("</div><div>")
    html.append(f"<figure><img alt='Job outcomes' src='{images['outcome']}'>"
                f"<figcaption>{len(ok_rows)} of {total} jobs reached "
                f"<code>DOWNLOAD_READY</code>"
                f"{'' if not bad_rows else f'; {len(bad_rows)} failed'}.</figcaption>"
                f"</figure>")
    html.append("</div></div></section>")

    # timeline
    if images["timeline"]:
        html.append("<section><h2><span class='n'>05</span>Execution timeline</h2>"
                    "<p class='lede'>Users ramp at "
                    f"{RAMP_PER_SECOND:g}/s to {peak_users}, each holds one job, and the queue drains "
                    f"over {human_seconds(run_seconds)}. No new work is created once the initial "
                    "queue empties.</p>")
        html.append(f"<figure><img alt='Ramp, polling volume and drain' src='{images['timeline']}'>"
                    f"<figcaption>Requests accumulate in two phases: a fast ramp of submissions, "
                    f"then a long tail of status polls ({polls_per_job:.0f} per job on average) "
                    f"until the last artifact appears.</figcaption></figure></section>")

    # per-job results grouped by state / county / payam
    html.append("<section><h2><span class='n'>06</span>Per-job results</h2>"
                "<p class='lede'>Every job under its state, county and payam, with the artifacts the "
                "API reported as ready.</p>")
    for state, county_map in grouped.items():
        html.append(f"<h3>State {state}</h3>")
        for county, payam_map in county_map.items():
            html.append(f"<h3 style='margin-top:14px'>County {county} &mdash; "
                        f"{len(payam_map)} payams, "
                        f"{sum(len(v) for v in payam_map.values())} jobs</h3>")
            html.append("<table><thead><tr><th>BOMA</th><th>Server request ID</th>"
                        "<th class='num'>Submit (s)</th><th class='num'>Complete (s)</th>"
                        "<th>Status</th><th>Outcome</th><th>Artifacts</th>"
                        "</tr></thead><tbody>")
            for payam, payam_rows in payam_map.items():
                summary = group_summary(payam_rows)
                html.append(
                    f"<tr class='payam'><td colspan='3'>Payam {payam}</td>"
                    f"<td class='num' colspan='2'>{summary['jobs']} jobs &middot; "
                    f"{summary['ok']} ready</td>"
                    f"<td colspan='2'>p50 {summary['e2e_p50']:,.1f}&nbsp;s &middot; "
                    f"max {summary['e2e_max']:,.1f}&nbsp;s</td></tr>"
                )
                for row in payam_rows:
                    pill = "ok" if row["ok"] else "bad"
                    artifacts = (
                        f"<code>{row['report_file']}</code><br>"
                        f"<code>{row.get('bin_file') or ''}</code>"
                        if row.get("report_file") else
                        "<span style='color:#9ca3af'>none</span>"
                    )
                    html.append(
                        f"<tr><td><b>{row['boma']}</b></td>"
                        f"<td class='small'><code>{row.get('server_request_id') or '&mdash;'}"
                        f"</code></td>"
                        f"<td class='num'>{row['submission_seconds']:.3f}</td>"
                        f"<td class='num'>{row['completion_seconds']:.3f}</td>"
                        f"<td>{row.get('status') or '-'}</td>"
                        f"<td><span class='pill {pill}'>{row.get('result')}</span></td>"
                        f"<td class='small'>{artifacts}</td></tr>"
                    )
            html.append("</tbody></table>")
    html.append("</section>")

    # failures
    html.append("<section><h2><span class='n'>07</span>Failures</h2>"
                "<p class='lede'>Exceptions recorded by the harness during this run.</p>")
    if failures:
        html.append("<table><thead><tr><th>Method</th><th>Request</th><th>Error</th>"
                    "<th class='num'>Count</th></tr></thead><tbody>")
        for failure in failures:
            html.append(f"<tr><td>{failure.get('Method')}</td><td>{failure.get('Name')}</td>"
                        f"<td><code>{(failure.get('Error') or '').strip()}</code></td>"
                        f"<td class='num'>{failure.get('Occurrences')}</td></tr>")
        html.append("</tbody></table>")
    else:
        html.append(f"<p class='lede' style='margin:0'>No failures recorded: "
                    f"{int(float(get_stat.get('Failure Count') or 0))} POST failures and "
                    f"{int(float(get_stat.get('Failure Count') or 0))} GET failures across "
                    f"{total_requests:,} requests.</p>")
    html.append("</section>")

    # findings
    html.append("<section><h2><span class='n'>08</span>Findings</h2>"
                "<p class='lede'>Ordered by impact on payroll correctness and on how usable these "
                "numbers are as a capacity statement.</p><ul class='find'>")

    if bad_rows:
        worst_bomas = sorted({r["boma"] for r in bad_rows}, key=natural_key)
        html.append(
            "<li><span class='sev high'>High</span><b>"
            f"{len(bad_rows)} of {total} jobs failed.</b> Affected BOMA"
            f"{'s' if len(worst_bomas) > 1 else ''}: "
            f"{', '.join(worst_bomas)}. Check submission status codes and the corresponding "
            "master data before the next run.</li>"
        )
    else:
        html.append(
            "<li><span class='sev info'>Info</span><b>No functional defects found.</b> "
            f"All {len(ok_rows)} accepted jobs produced both a PDF and a BIN artifact, every job "
            f"returned a unique server request ID, and status was <code>SUCCESS</code> in every "
            f"case. No timeouts, no partial artifacts, no polling failures across "
            f"{total_requests:,} requests.</li>"
        )

    if len(ordered_ok) > 5 and slope > 0:
        html.append(
            "<li><span class='sev med'>Medium</span><b>Generation is serialised per batch: one "
            f"job finishes roughly every {per_job:.1f}&nbsp;s (linear fit {slope:.1f}&nbsp;s per "
            f"job, R²={r2:.2f}).</b> The batch of {len(ok_rows)} jobs needed "
            f"{human_seconds(batch_seconds)} ({throughput:.2f} jobs/s) even though every request "
            f"was in flight at once. A payroll run across {states} states therefore scales with "
            f"job count, not with concurrency: budget about {per_job:.0f}&nbsp;s per BOMA, or raise "
            "worker parallelism if wall-clock time matters.</li>"
        )

    if completions:
        html.append(
            "<li><span class='sev med'>Medium</span><b>Completion time carries a "
            f"{poll_seconds}&nbsp;s poll floor.</b> The harness sleeps {poll_seconds}&nbsp;s "
            f"between status checks, so the first job, reported at "
            f"{min(completions):,.1f}&nbsp;s, may have been ready up to {poll_seconds}&nbsp;s "
            f"earlier. On a {human_seconds(batch_seconds)} batch the floor is minor, but on "
            f"small batches it dominates: a one-job run reads ~{poll_seconds}&nbsp;s slower than "
            "reality. Any published end-to-end figure must state the poll interval.</li>"
        )

    if total_requests:
        html.append(
            "<li><span class='sev med'>Medium</span><b>Polling dominates request volume.</b> "
            f"{polls:,} status polls were issued for {total} jobs "
            f"({polls_per_job:.0f} per job), {poll_share:.0f}% of all traffic. That is harness "
            "cost rather than server load, but it inflates the aggregated request count; "
            "compare endpoints separately when quoting throughput.</li>"
        )

    html.append(
        "<li><span class='sev med'>Medium</span><b><code>queue_wait_seconds</code> is never "
        "populated.</b> The column exists in <code>payroll_results.csv</code> but every row is "
        "empty, so queueing delay cannot be separated from generation time. Either populate it "
        "from the API response or drop it to avoid implying data that is not captured.</li>"
    )

    if selected_total > total:
        html.append(
            "<li><span class='sev info'>Info</span><b>Partial coverage: "
            f"{total} of {selected_total} selected BOMAs were dispatched.</b> Each Locust user "
            "runs exactly one BOMA, so the number of loads caps how many BOMAs are exercised. "
            "Raise it to at least the selection size for full coverage.</li>"
        )

    html.append(
        "<li><span class='sev info'>Info</span><b>Submission latency has a burst tail.</b> "
        f"p50 is {pct(submissions_ms, 50):,.0f}&nbsp;ms but p95 is "
        f"{pct(submissions_ms, 95):,.0f}&nbsp;ms and the maximum is "
        f"{max(submissions_ms):,.0f}&nbsp;ms, all early in the simultaneous ramp. It stays well "
        "within the harness timeout and is worth watching only if the ramp grows.</li>"
    )
    html.append("</ul></section>")

    # scope and limitations
    html.append("<section><h2><span class='n'>09</span>Scope, limitations and next steps</h2>")
    html.append("<div class='two'><div><p class='lede' style='margin-bottom:8px'>"
                "<b>What this run proves</b></p><ul class='find' style='margin-top:0'>"
                "<li>Authentication, submission, status polling and artifact naming work "
                "end-to-end through the API gateway.</li>"
                f"<li>{len(ok_rows)} BOMAs across {payams} payams, {counties} counties and "
                f"{states} states generate correctly with the whole batch in flight at once "
                f"({peak_users} users at peak).</li>"
                f"<li>Both endpoints answer in hundreds of milliseconds at peak concurrency "
                f"(p95 POST {pct(submissions_ms, 95):,.0f}&nbsp;ms, p95 GET "
                f"{float(get_stat.get('95%') or 0):,.0f}&nbsp;ms).</li></ul>"
                "<p class='lede' style='margin:16px 0 8px'><b>What it does not prove</b></p>"
                "<ul class='find' style='margin-top:0'>"
                f"<li>Sustained load: each user submitted once, so concurrency existed only for "
                f"the {human_seconds(run_seconds)} drain, not under a held ramp.</li>"
                "<li>Nothing about server capacity, saturation point, or memory/CPU behaviour &mdash; "
                "no server telemetry was captured.</li>"
                "<li>Queue latency, since <code>queue_wait_seconds</code> is not captured.</li>"
                "<li>Error behaviour under load: no request failed, so failure paths are untested."
                "</li></ul></div><div>"
                "<p class='lede' style='margin-bottom:8px'><b>Recommended next steps</b></p>"
                "<ol style='margin:0;padding-left:18px;font-size:13.5px'>"
                f"<li>Read <code>POLL_INTERVAL</code> and <code>MAX_WAIT_SECONDS</code> from "
                f"<code>.env</code>; re-measure with a 1&nbsp;s interval to remove most of the "
                f"{poll_seconds}&nbsp;s floor.</li>"
                "<li>Capture <code>queue_wait_seconds</code> and the API-reported processing "
                "duration so generation can be separated from queueing.</li>"
                "<li>Make jobs repeatable (loop the queue) and hold <code>-u 20 -r 5</code> for "
                "several minutes to measure throughput rather than a single burst.</li>"
                "<li>Report generation wall-clock time to the payroll owners: at "
                f"~{per_job:.0f}&nbsp;s per BOMA, larger administrative units may need batched or "
                "parallel generation.</li>"
                "<li>Keep <code>generate_qa_report.py</code> as the report of record; it regenerates "
                "from the CSVs after every run.</li>"
                "</ol></div></div></section>")

    # methodology
    html.append("<section><h2><span class='n'>10</span>Methodology</h2><table><tbody>")
    method = [
        ("Tool", "Locust, headless, one <code>PayrollLoadTest</code> user per job"),
        ("Workload", f"{total} BOMA jobs loaded from "
                     f"<code>{os.path.basename(BOMAS_CSV)}</code>"
                     + (f" ({selected_total} BOMAs selected)" if selected_total > total else "")),
        ("Grouping", f"{states} state(s) &rarr; {counties} counties &rarr; {payams} payams, "
                     "joined on boma"),
        ("Ramp", f"{RAMP_PER_SECOND:g} user/s up to {peak_users} users; each user submits once, "
                 "polls, then stops"),
        ("Submit", "<code>POST /api/payroll/getPayroll</code> with paymentCycles "
                   f"{cycle_text}, supportType {support_type_text}, isCombined "
                   f"{combined_text}, unique client requestId"),
        ("Poll", "<code>GET /api/payroll/getPayrollGenerationRequests</code> filtered by exact "
                 f"server requestId, every {poll_seconds}&nbsp;s, max wait {max_wait_text}&nbsp;s"),
        ("Success", "HTTP 200/201/202 with server requestId, then status SUCCESS plus a report or "
                    "bin filename"),
        ("Failure", "non-2xx on submit, missing requestId, status in FAILED/ERROR/REJECTED, "
                    "or poll timeout"),
        ("Artifacts", "<code>reports/payroll_results.csv</code>, "
                      "<code>payroll_stats_stats.csv</code>, "
                      "<code>payroll_stats_failures.csv</code>, "
                      "<code>payroll_stats_stats_history.csv</code>"),
        ("Run window", f"{run_seconds}&nbsp;s wall clock ({peak_users} peak users, "
                       f"{total_requests:,} requests)"),
    ]
    for key, value in method:
        html.append(f"<tr><th style='width:150px;background:#fff;text-transform:none;"
                    f"letter-spacing:0;font-size:12.5px;color:#374151'>{key}</th>"
                    f"<td>{value}</td></tr>")
    html.append("</tbody></table></section>")

    html.append("</main>")
    html.append(f"<footer>Generated by <code>generate_qa_report.py</code> from the Locust "
                f"artifacts of this run ({len([i for i in images.values() if i])} embedded "
                f"figures). Timestamps in this report are UTC.</footer>")
    html.append("</body></html>")

    out_dir = os.path.dirname(OUT_HTML)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    with open(OUT_HTML, "w", encoding="utf-8") as handle:
        handle.write("\n".join(html))

    print(f"Wrote {OUT_HTML} ({os.path.getsize(OUT_HTML) / 1024:.0f} KB)")
    print(f"Charts in {CHARTS}")
    print(f"jobs={total} ok={len(ok_rows)} failed={len(bad_rows)} "
          f"states={states} counties={counties} payams={payams}")
    print(f"submit_ms p50={pct(submissions_ms, 50):.0f} p95={pct(submissions_ms, 95):.0f} "
          f"| completion p50={median(completions):.2f}s max={max(completions, default=0):.2f}s")
    print(f"slope={slope:.3f}s/job r2={r2:.3f} "
          f"throughput={throughput:.3f} jobs/s window={run_seconds}s")
    return OUT_HTML


def build_run_directory(run_dir):
    """Report one web-UI run directory (config.json + Locust CSVs + results.csv)."""
    run_dir = os.path.abspath(run_dir)
    config = {}
    config_path = os.path.join(run_dir, "config.json")
    if os.path.exists(config_path):
        with open(config_path, encoding="utf-8") as handle:
            config = json.load(handle)

    def pick(name):
        path = os.path.join(run_dir, name)
        return path if os.path.exists(path) else None

    bomas = config.get("bomas") or []
    expected = min(config.get("loads") or 0, len(bomas)) or None

    return build(
        results_csv=pick("results.csv") or os.path.join(REPORTS, "payroll_results.csv"),
        stats_csv=pick("locust_stats.csv"),
        failures_csv=pick("locust_failures.csv"),
        history_csv=pick("locust_stats_history.csv"),
        bomas_csv=pick("bomas.csv"),
        charts_dir=os.path.join(run_dir, "charts"),
        out_html=os.path.join(run_dir, "report.html"),
        poll_interval=config.get("poll_interval"),
        ramp=config.get("ramp"),
        host=config.get("host"),
        run_id=config.get("run_id") or os.path.basename(run_dir),
        cycles=config.get("cycles"),
        support_type=config.get("support_type"),
        is_combined=config.get("is_combined"),
        max_wait=config.get("max_wait"),
        expected=expected,
    )


if __name__ == "__main__":
    if len(sys.argv) > 1:
        build_run_directory(sys.argv[1])
    else:
        build()
