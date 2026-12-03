"""Local web UI for the payroll generation load test.

Start it with:

    python webapp.py

Then open http://127.0.0.1:5000 and pick the BOMA list, payment cycles and the
number of loads. The page starts `locust -f locustfile.py` in headless mode for
exactly the selected BOMAs and shows progress from reports/payroll_results.csv.
"""

import csv
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request, send_file

BASE = Path(__file__).resolve().parent
load_dotenv(BASE / ".env")

DATA_CSV = BASE / "payroll_data.csv"
UPLOAD_DIR = BASE / "uploads"
RUNS_DIR = BASE / "reports" / "runs"
RESULTS_CSV = BASE / "reports" / "payroll_results.csv"
LOG_NAME = "run.log"
REPORT_NAME = "report.html"

REQUIRED_COLUMNS = ("state", "county", "payam", "boma", "payrollType")
CYCLE_CHOICES = list(range(1, 16))
DEFAULTS = {
    "loads": 5,
    "ramp": 1,
    "poll_interval": 5,
    "max_wait": 3600,
    "support_type": "ALL",
    "is_combined": True,
}
MAX_LOADS = 500
IDLE_STOP_SECONDS = 20

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024

_lock = threading.Lock()
_active = {"path": DATA_CSV, "label": DATA_CSV.name, "rows": []}
_runs = {}
_current_run_id = None


# --------------------------------------------------------------------------- #
# boma list handling
# --------------------------------------------------------------------------- #
def read_boma_csv(path):
    """Return (rows, problems) for a BOMA csv, keeping only complete records."""
    rows, skipped = [], 0

    try:
        with open(path, newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle)
            missing = [c for c in REQUIRED_COLUMNS if c not in (reader.fieldnames or [])]
            if missing:
                return [], [f"Missing column(s): {', '.join(missing)}"]

            for raw in reader:
                record = {
                    (key or "").strip(): (value or "").strip()
                    for key, value in raw.items()
                    if key
                }
                if not all(record.get(column) for column in REQUIRED_COLUMNS):
                    skipped += 1
                    continue
                rows.append(record)
    except FileNotFoundError:
        return [], [f"{path.name} was not found."]

    problems = [f"Skipped {skipped} incomplete row(s)."] if skipped else []
    return rows, problems


def load_default_list():
    global _active
    rows, problems = read_boma_csv(DATA_CSV)
    with _lock:
        _active = {"path": DATA_CSV, "label": DATA_CSV.name, "rows": rows}
    return problems


STARTUP_PROBLEMS = load_default_list()


def list_summary(rows):
    return {
        "rows": len(rows),
        "states": len({r["state"] for r in rows}),
        "counties": len({(r["state"], r["county"]) for r in rows}),
        "payams": len({(r["state"], r["county"], r["payam"]) for r in rows}),
    }


# --------------------------------------------------------------------------- #
# run lifecycle
# --------------------------------------------------------------------------- #
def run_rows(run_id):
    """Result rows written by one run (other runs and CLI runs are ignored)."""
    if not RESULTS_CSV.exists():
        return []

    rows = []
    with open(RESULTS_CSV, newline="", encoding="utf-8-sig") as handle:
        for raw in csv.DictReader(handle):
            record = {
                (key or "").strip(): (value or "").strip()
                for key, value in raw.items()
                if key
            }
            if record.get("run_id") == run_id:
                rows.append(record)
    return rows


def snapshot(run_id):
    run = _runs.get(run_id)
    if not run:
        return None

    rows = run_rows(run_id)
    done = len(rows)
    ready = sum(1 for row in rows if row.get("result") == "DOWNLOAD_READY")
    expected = run["expected"]

    now = time.time()
    if done != run["done"]:
        run["done"], run["last_change"] = done, now

    process = run["process"]
    exit_code = process.poll()

    if run["state"] == "running":
        if exit_code is not None:
            if run["stopped"]:
                run["state"] = "stopped"
            elif done >= expected:
                run["state"] = "completed"
            else:
                run["state"] = "failed"
            run["exit_code"] = exit_code
        elif done >= expected and expected and now - run["last_change"] > IDLE_STOP_SECONDS:
            # Every job reported: Locust would otherwise idle until --run-time ends.
            stop_run(run_id, auto=True)
        elif now - run["started"] > run["run_time"] + 60:
            stop_run(run_id)

    log_path = run["dir"] / LOG_NAME
    log_tail = []
    if log_path.exists():
        try:
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            log_tail = lines[-40:]
        except OSError:
            log_tail = []

    return {
        "id": run_id,
        "state": run["state"],
        "expected": expected,
        "done": done,
        "ready": ready,
        "failed": done - ready,
        "elapsed_seconds": round(now - run["started"], 1),
        "config": run["config"],
        "exit_code": run.get("exit_code"),
        "rows": rows,
        "log": log_tail,
        "files": {
            "bomas": str(run["dir"] / "bomas.csv"),
            "results": str(run["dir"] / "results.csv"),
        },
        "report": {
            "state": run.get("report_state", "idle"),
            "error": run.get("report_error"),
            "url": f"/api/run/report?id={run_id}" if run.get("report_path") else None,
            "download_url": (
                f"/api/run/report?id={run_id}&download=1"
                if run.get("report_path") else None
            ),
        },
    }


def stop_run(run_id, auto=False):
    run = _runs.get(run_id)
    if not run or run["state"] != "running":
        return False

    run["stopped"] = True
    process = run["process"]
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
    complete = auto and run["expected"] and run["done"] >= run["expected"]
    run["state"] = "completed" if complete else "stopped"
    run["exit_code"] = process.poll()
    return True


def write_run_results(run):
    """Materialise this run's rows as a standalone results CSV."""
    rows = run_rows(run["id"])
    path = run["dir"] / "results.csv"
    fieldnames = [
        "run_id", "boma", "client_request_id", "server_request_id",
        "submission_seconds", "completion_seconds", "queue_wait_seconds",
        "status", "report_file", "bin_file", "result",
    ]
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow({field: row.get(field, "") for field in fieldnames})
    return path


def generate_report(run_id):
    """Build the per-run QA report once Locust has written its CSVs."""
    run = _runs.get(run_id)
    if not run or run.get("report_state") in ("building", "ready"):
        return

    run["report_state"] = "building"
    try:
        import generate_qa_report as qa

        write_run_results(run)
        path = qa.build_run_directory(run["dir"])
        run["report_path"] = Path(path)
        run["report_state"] = "ready"
    except (Exception, SystemExit) as error:
        detail = str(error).strip()
        run["report_error"] = (
            f"{error.__class__.__name__}: {detail}" if detail else error.__class__.__name__
        )
        run["report_state"] = "failed"


def watch_run(run_id):
    """Settle the run's final state, then generate its report."""
    run = _runs.get(run_id)
    if not run:
        return

    run["process"].wait()
    snapshot(run_id)
    generate_report(run_id)


def clean_name(text):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text or "").strip("._") or "list"


# --------------------------------------------------------------------------- #
# validation
# --------------------------------------------------------------------------- #
def parse_run_request(payload):
    """Validate the posted form and return (config, selected_rows, error)."""
    active_rows = _active["rows"]
    if not active_rows:
        return None, None, "The active BOMA list is empty. Upload a CSV first."

    by_boma = {row["boma"]: row for row in active_rows}

    boma_mode = payload.get("boma_mode", "multiple")
    raw_bomas = payload.get("bomas") or []
    if isinstance(raw_bomas, str):
        raw_bomas = [raw_bomas]

    bomas = []
    for value in raw_bomas:
        value = str(value).strip()
        if not value or value in bomas:
            continue
        if value not in by_boma:
            return None, None, f"BOMA {value} is not in the active list."
        bomas.append(value)

    if not bomas:
        return None, None, "Select at least one BOMA."
    if boma_mode == "single" and len(bomas) != 1:
        return None, None, "Single BOMA mode accepts exactly one BOMA."

    cycle_mode = payload.get("cycle_mode", "multiple")
    raw_cycles = payload.get("cycles") or []
    if isinstance(raw_cycles, (int, str)):
        raw_cycles = [raw_cycles]

    cycles = []
    for value in raw_cycles:
        try:
            cycle = int(value)
        except (TypeError, ValueError):
            return None, None, f"Payment cycle {value!r} is not a number."
        if cycle not in CYCLE_CHOICES:
            return None, None, f"Payment cycle {cycle} is outside 1-{CYCLE_CHOICES[-1]}."
        if cycle not in cycles:
            cycles.append(cycle)

    if not cycles:
        return None, None, "Select at least one payment cycle."
    if cycle_mode == "single" and len(cycles) != 1:
        return None, None, "Single payment cycle mode accepts exactly one cycle."

    try:
        loads = int(payload.get("loads", DEFAULTS["loads"]))
    except (TypeError, ValueError):
        return None, None, "Number of loads must be a whole number."
    if not 1 <= loads <= MAX_LOADS:
        return None, None, f"Number of loads must be between 1 and {MAX_LOADS}."

    try:
        ramp = float(payload.get("ramp", DEFAULTS["ramp"]))
    except (TypeError, ValueError):
        return None, None, "Ramp rate must be a number."
    if not 0 < ramp <= MAX_LOADS:
        return None, None, f"Ramp rate must be between 0 and {MAX_LOADS} users/s."

    try:
        poll_interval = float(payload.get("poll_interval", DEFAULTS["poll_interval"]))
        max_wait = float(payload.get("max_wait", DEFAULTS["max_wait"]))
    except (TypeError, ValueError):
        return None, None, "Poll interval and max wait must be numbers."
    if not 0.2 <= poll_interval <= 300:
        return None, None, "Poll interval must be between 0.2 and 300 seconds."
    if not 10 <= max_wait <= 21600:
        return None, None, "Max wait must be between 10 and 21600 seconds."

    support_type = str(payload.get("support_type") or DEFAULTS["support_type"]).strip()
    if not support_type:
        return None, None, "Support type must not be empty."

    is_combined = payload.get("is_combined", DEFAULTS["is_combined"])
    if isinstance(is_combined, str):
        is_combined = is_combined.strip().lower() in ("1", "true", "yes", "on")

    selected = [by_boma[boma] for boma in bomas]
    config = {
        "boma_mode": boma_mode,
        "cycle_mode": cycle_mode,
        "bomas": bomas,
        "cycles": sorted(cycles),
        "loads": loads,
        "ramp": ramp,
        "poll_interval": poll_interval,
        "max_wait": max_wait,
        "support_type": support_type,
        "is_combined": bool(is_combined),
    }
    return config, selected, None


# --------------------------------------------------------------------------- #
# routes
# --------------------------------------------------------------------------- #
@app.route("/")
def index():
    return render_template("index.html")


def config_payload():
    rows = _active["rows"]
    with _lock:
        active = {
            "file": _active["label"],
            "is_default": _active["path"] == DATA_CSV,
            **list_summary(rows),
        }

    return {
        "active_list": active,
        "bomas": rows,
        "cycles": CYCLE_CHOICES,
        "defaults": DEFAULTS,
        "limits": {"max_loads": MAX_LOADS},
        "api": {
            "host": (os.getenv("API_HOST") or "").strip(),
            "token_set": bool((os.getenv("API_TOKEN") or "").strip()),
        },
        "run": snapshot(_current_run_id) if _current_run_id else None,
    }


@app.get("/api/config")
def api_config():
    return jsonify(config_payload())


@app.post("/api/bomas/upload")
def api_upload():
    global _active, _current_run_id

    upload = request.files.get("file")
    if not upload or not upload.filename:
        return jsonify({"error": "Choose a CSV file to upload."}), 400

    if not upload.filename.lower().endswith(".csv"):
        return jsonify({"error": "The BOMA list must be a .csv file."}), 400

    raw = upload.read()
    for encoding in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        return jsonify({"error": "Could not decode the CSV file."}), 400

    reader = csv.DictReader(io.StringIO(text))
    fieldnames = [(name or "").strip() for name in (reader.fieldnames or [])]
    missing = [column for column in REQUIRED_COLUMNS if column not in fieldnames]
    if missing:
        return jsonify({
            "error": "CSV is missing column(s): " + ", ".join(missing),
        }), 400

    rows, skipped = [], 0
    for raw_row in reader:
        record = {
            (key or "").strip(): (value or "").strip()
            for key, value in raw_row.items()
            if key
        }
        if not all(record.get(column) for column in REQUIRED_COLUMNS):
            skipped += 1
            continue
        rows.append({column: record[column] for column in REQUIRED_COLUMNS})

    if not rows:
        return jsonify({"error": "No complete BOMA rows found in that CSV."}), 400

    run = _runs.get(_current_run_id) if _current_run_id else None
    if run and run["state"] == "running":
        return jsonify({"error": "A run is in progress; stop it before replacing the list."}), 409

    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(tz=timezone.utc).strftime("%Y%m%d-%H%M%S")
    path = UPLOAD_DIR / f"{stamp}_{clean_name(upload.filename)}"

    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(REQUIRED_COLUMNS))
        writer.writeheader()
        writer.writerows(rows)

    with _lock:
        _active = {"path": path, "label": path.name, "rows": rows}

    payload = config_payload()
    payload["notice"] = (
        f"Loaded {len(rows)} BOMA rows from {path.name}"
        + (f" (skipped {skipped} incomplete rows)." if skipped else ".")
    )
    return jsonify(payload)


@app.post("/api/bomas/reset")
def api_reset():
    problems = load_default_list()
    payload = config_payload()
    payload["notice"] = (
        f"Using {DATA_CSV.name} again ({len(_active['rows'])} BOMA rows)."
    )
    if problems:
        payload["notice"] += " " + " ".join(problems)
    return jsonify(payload)


@app.get("/api/bomas/export")
def api_export():
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=list(REQUIRED_COLUMNS))
    writer.writeheader()
    writer.writerows(_active["rows"])

    return send_file(
        io.BytesIO(buffer.getvalue().encode("utf-8")),
        mimetype="text/csv",
        as_attachment=True,
        download_name=f"boma_list_{datetime.now():%Y%m%d-%H%M%S}.csv",
    )


@app.post("/api/run")
def api_start_run():
    global _current_run_id

    run = _runs.get(_current_run_id) if _current_run_id else None
    if run and run["state"] == "running":
        return jsonify({"error": "A run is already in progress."}), 409

    host = (os.getenv("API_HOST") or "").strip()
    if not host:
        return jsonify({"error": "API_HOST is not set in .env."}), 400
    if not (os.getenv("API_TOKEN") or "").strip():
        return jsonify({"error": "API_TOKEN is not set in .env."}), 400

    payload = request.get_json(silent=True) or {}
    config, selected, error = parse_run_request(payload)
    if error:
        return jsonify({"error": error}), 400

    run_id = datetime.now(tz=timezone.utc).strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    run_dir = RUNS_DIR / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    with open(run_dir / "bomas.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(REQUIRED_COLUMNS))
        writer.writeheader()
        writer.writerows(selected)

    config = dict(config, host=host, run_id=run_id)
    (run_dir / "config.json").write_text(json.dumps(config, indent=2), encoding="utf-8")

    expected = min(config["loads"], len(selected))
    run_time = int(config["max_wait"]) + 300

    command = [
        sys.executable, "-m", "locust",
        "-f", str(BASE / "locustfile.py"),
        "--headless",
        "-u", str(expected),
        "-r", str(config["ramp"]),
        "--run-time", f"{run_time}s",
        "--host", host,
        "--csv", str(run_dir / "locust"),
        "--only-summary",
    ]

    environment = os.environ.copy()
    environment.update({
        "BOMA_CSV": str(run_dir / "bomas.csv"),
        "BOMAS": "",
        "PAYMENT_CYCLES": ",".join(str(cycle) for cycle in config["cycles"]),
        "SUPPORT_TYPE": config["support_type"],
        "IS_COMBINED": "true" if config["is_combined"] else "false",
        "POLL_INTERVAL": str(config["poll_interval"]),
        "MAX_WAIT_SECONDS": str(config["max_wait"]),
        "RUN_ID": run_id,
        "JOB_LIMIT": str(expected),
        "RESULT_FILE": str(RESULTS_CSV),
    })

    log_handle = open(run_dir / LOG_NAME, "w", encoding="utf-8", buffering=1)
    try:
        process = subprocess.Popen(
            command,
            cwd=str(BASE),
            env=environment,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )
    except OSError as error:
        log_handle.close()
        return jsonify({"error": f"Could not start Locust: {error}"}), 500
    finally:
        log_handle.close()

    _runs[run_id] = {
        "id": run_id,
        "process": process,
        "dir": run_dir,
        "config": config,
        "expected": expected,
        "started": time.time(),
        "run_time": run_time,
        "state": "running",
        "stopped": False,
        "done": 0,
        "last_change": time.time(),
        "exit_code": None,
        "report_state": "idle",
        "report_path": None,
        "report_error": None,
    }
    _current_run_id = run_id

    # Build report.html for this run as soon as Locust exits.
    threading.Thread(target=watch_run, args=(run_id,), daemon=True).start()

    return jsonify({"id": run_id, "expected": expected, "run": snapshot(run_id)})


@app.get("/api/run")
def api_run_state():
    run_id = request.args.get("id") or _current_run_id
    data = snapshot(run_id) if run_id else None
    if not data:
        return jsonify({"run": None})
    return jsonify({"run": data})


@app.post("/api/run/stop")
def api_stop_run():
    run_id = (request.get_json(silent=True) or {}).get("id") or _current_run_id
    if not run_id:
        return jsonify({"error": "No run to stop."}), 400

    stopped = stop_run(run_id)
    if not stopped:
        return jsonify({"error": "That run is not running."}), 409

    return jsonify({"run": snapshot(run_id)})


@app.get("/api/run/results.csv")
def api_run_results():
    run_id = request.args.get("id") or _current_run_id
    run = _runs.get(run_id) if run_id else None
    if not run:
        return jsonify({"error": "Run not found."}), 404

    path = write_run_results(run)
    return send_file(
        path,
        mimetype="text/csv",
        as_attachment=True,
        download_name=f"payroll_results_{run_id}.csv",
    )


@app.get("/api/run/report")
def api_run_report():
    run_id = request.args.get("id") or _current_run_id
    run = _runs.get(run_id) if run_id else None
    if not run:
        return jsonify({"error": "Run not found."}), 404

    path = run.get("report_path")
    if not path or not Path(path).exists():
        return jsonify({"error": "The report for this run is not ready yet."}), 409

    return send_file(
        path,
        mimetype="text/html",
        as_attachment=request.args.get("download") in ("1", "true", "yes"),
        download_name=f"payroll_report_{run_id}.html",
    )


if __name__ == "__main__":
    if STARTUP_PROBLEMS:
        print(" ".join(STARTUP_PROBLEMS))
    print(f"BOMA list: {_active['label']} ({len(_active['rows'])} rows)")
    print(f"API host: {(os.getenv('API_HOST') or '(unset)').strip()}")
    print("Open http://127.0.0.1:5000")
    app.run(host="127.0.0.1", port=5000, debug=False)
