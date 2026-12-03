# Payroll Generation — Load Test & Web UI

Load and functional testing for the payroll generation API: every job submits a
payroll request for one BOMA, polls the generation status until a PDF/BIN
artifact is ready, and records the timings in CSV.

There are two ways to drive the test:

| Mode | Entry point | Best for |
| --- | --- | --- |
| **Web UI** (recommended) | `python webapp.py` → <http://127.0.0.1:5000> | Picking BOMAs and payment cycles by hand, watching a run live |
| **Locust CLI** | `python -m locust -f locustfile.py ...` | Scripted/CI runs, custom Locust options |

Both run the **same** `locustfile.py`; the web UI just builds the environment
(CSV of selected BOMAs, payment cycles, poll settings) and launches Locust in
headless mode as a subprocess.

---

## 1. Requirements

- Python 3.10+ (verified on Python 3.14)
- A reachable payroll API and a bearer token
- Packages:

  ```bash
  pip install flask python-dotenv locust matplotlib
  ```

  `matplotlib` is only needed for the QA report (`generate_qa_report.py`).

On Windows use `python` (or `py`). `python3` often resolves to the Microsoft
Store alias stub and fails with *"Python was not found"*.

## 2. Configure `.env`

Create a `.env` file next to `webapp.py`:

```ini
# Required: API base URL and bearer token
API_HOST=https://qa-gwapp.southsudansafetynet.info/mis_server
API_TOKEN=your-token-here

# Optional: defaults for CLI runs (the web UI sends its own values)
# BOMA_CSV=payroll_data.csv
# PAYMENT_CYCLES=1,2,3,4,5
# SUPPORT_TYPE=ALL
# IS_COMBINED=true
# POLL_INTERVAL=5
# MAX_WAIT_SECONDS=3600
```

The web UI **refuses to start a run** when `API_HOST` or `API_TOKEN` is empty —
the header shows the host and whether a token is set, but never the token itself.

## 3. Start the web UI

```bash
python webapp.py
```

```
BOMA list: payroll_data.csv (101 rows)
API host: https://qa-gwapp.southsudansafetynet.info/mis_server
Open http://127.0.0.1:5000
```

Open <http://127.0.0.1:5000>. Flask caches templates, so after editing
`templates/index.html` stop the server (`Ctrl+C`) and start it again.

### Using the UI

1. **BOMA list** — shows the active list (file name, rows, distinct states /
   counties / payams). **Upload CSV** replaces it, **Reset** goes back to
   `payroll_data.csv`, **Export** downloads whatever is currently active.
2. **BOMA selection** — *Single* (one BOMA from a dropdown) or *Multiple*
   (filterable checklist). Bomas already in the list can be filtered by BOMA,
   payam or county.
3. **Payment cycle** — *Single* (1–15) or *Multiple* (tick any cycles).
4. **Load** — number of loads (concurrent Locust users, 1–500), ramp-up
   users/second, status poll interval, max wait per job, support type and the
   combined-payroll flag.
5. **Start run** — the right-hand panel shows live state (`RUNNING`,
   `COMPLETED`, `FAILED`, `STOPPED`), a progress bar, per-BOMA result rows
   (`DOWNLOAD_READY` / `FAILED` / `waiting`), an All / Ready / Failed filter and
   the tail of `run.log`. **Stop** terminates the Locust process; **Download
   results** saves that run's rows as a standalone CSV. When Locust exits, the
   QA report is built automatically from that run's artifacts: **Open QA
   report** shows it in a new tab and **Download report** saves it as HTML.

**How "number of loads" maps to jobs:** the test runs
`min(number of loads, number of selected BOMAs)` users — each user takes one
BOMA off a queue, runs exactly one payroll job, then stops. Selecting 1 BOMA
with 5 loads runs 1 job; selecting 10 BOMAs with 3 loads runs 3 jobs. BOMAs that
were selected but never dispatched stay visible as `waiting` rows so it is clear
what did not run.

When every job has reported, the UI stops Locust automatically (after
`IDLE_STOP_SECONDS = 20` in `webapp.py`) instead of waiting out `--run-time`.

### BOMA CSV format

The uploaded file must be a `.csv` with this header (order does not matter,
extra columns are ignored):

```csv
state,county,payam,boma,payrollType
71,7104,710402,96,CASH
71,7104,710402,97,CASH
```

- All five columns are required and every row must have a non-empty value;
  incomplete rows are skipped and counted in the notice.
- The BOMA value must be unique — it is the key the UI uses to select and
  report jobs.
- UTF-8 (with or without BOM) and cp1252/latin-1 files are accepted; max upload
  size is 8 MB.

## 4. Run from the CLI

```bash
# default: payroll_data.csv, cycles 1-24, 5 users
python -m locust -f locustfile.py --headless -u 5 -r 1 --run-time 3600s \
  --host "$API_HOST"
```

`locustfile.py` is driven entirely by environment variables (blank values fall
back to the defaults, so a plain CLI run behaves as before):

| Variable | Default | Meaning |
| --- | --- | --- |
| `BOMA_CSV` | `payroll_data.csv` | BOMA list to read (same columns as above) |
| `PAYMENT_CYCLES` | `1..24` | Comma-separated cycles sent as `paymentCycles` |
| `SUPPORT_TYPE` | `ALL` | `supportType` in the payload |
| `IS_COMBINED` | `true` | `isCombined` in the payload |
| `POLL_INTERVAL` | `5` | Seconds between status polls |
| `MAX_WAIT_SECONDS` | `3600` | Give up on a job after this long (`TIMEOUT`) |
| `RUN_ID` | *(empty)* | Tag written to the `run_id` column (the UI sets it) |
| `JOB_LIMIT` | `0` | Run only the first N rows of the CSV (`0` = all) |
| `RESULT_FILE` | `reports/payroll_results.csv` | Where result rows are appended |
| `API_TOKEN` | — | Bearer token, read from `.env` (required) |

Example — three specific BOMAs, cycles 5–6 only:

```bash
BOMA_CSV=uploads/my_bomas.csv PAYMENT_CYCLES=5,6 JOB_LIMIT=3 \
python -m locust -f locustfile.py --headless -u 3 -r 1 --run-time 600s \
  --host "$API_HOST" --csv reports/myrun
```

Each job outcome is one of:

| `result` | Meaning |
| --- | --- |
| `DOWNLOAD_READY` | Status returned a report/bin file name — success |
| `FAILED` | Status was `FAILED` / `ERROR` / `REJECTED` |
| `SUBMISSION_FAILED` | Submit returned a non-2xx HTTP status |
| `MISSING_REQUEST_ID` | Submit response had no `requestId` |
| `TIMEOUT` | No artifact within `MAX_WAIT_SECONDS` |
| `ERROR: ...` | Unexpected exception in the client |

## 5. Outputs

The web UI writes one directory per run:

```
reports/runs/<run_id>/
  config.json              # exact settings used for the run
  bomas.csv                # the BOMAs dispatched in this run
  run.log                  # Locust stdout/stderr (shown in the UI)
  locust_stats.csv         # Locust per-endpoint statistics
  locust_failures.csv      # Locust failure breakdown
  locust_stats_history.csv # time series (users, throughput, latency)
  locust_exceptions.csv
  results.csv              # this run's rows (written when the run ends)
  report.html              # QA report, generated automatically
  charts/                  # PNG copies of the report figures
```

Every job also appends a row (tagged with `run_id`) to the shared
`reports/payroll_results.csv`:

```
run_id,boma,client_request_id,server_request_id,submission_seconds,
completion_seconds,queue_wait_seconds,status,report_file,bin_file,result
```

CLI runs leave `run_id` empty. Uploaded BOMA lists are kept in `uploads/`.

## 6. QA report

Every web-UI run produces its own report automatically. As soon as the Locust
process exits, `webapp.py` materialises the run's `results.csv` and renders
`reports/runs/<run_id>/report.html` in a background thread — the run panel shows
**Building QA report…**, then enables **Open QA report** and **Download report**.
The report is self-contained (charts embedded as base64 PNGs, also written to the
run's `charts/` folder) and describes only that run: its config, its BOMAs, its
results.

To rebuild a report by hand:

```bash
python generate_qa_report.py reports/runs/<run_id>   # one run, from its directory
python generate_qa_report.py                         # latest run in reports/
```

The report contains a pass/fail verdict, KPIs (throughput, peak load, request
mix, latency percentiles), results rolled up by state → county → payam, per-job
outcome and artifact table, Locust failures, findings and methodology. Workload
details (poll interval, ramp, payment cycles, support type, run ID) come from the
run's `config.json`; BOMA grouping comes from the run's `bomas.csv`.

## 7. HTTP API

The UI is a thin client over these endpoints, so they can be scripted directly:

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/` | The web UI |
| `GET` | `/api/config` | Active list + BOMAs, cycle choices, defaults, API host/token status, current run snapshot |
| `POST` | `/api/bomas/upload` | Replace the active list — multipart field `file` |
| `POST` | `/api/bomas/reset` | Reload `payroll_data.csv` |
| `GET` | `/api/bomas/export` | Download the active list as CSV |
| `POST` | `/api/run` | Start a run (JSON below) |
| `GET` | `/api/run?id=<run_id>` | Poll run state, rows, log tail |
| `POST` | `/api/run/stop` | `{"id": "<run_id>"}` (optional — defaults to the current run) |
| `GET` | `/api/run/results.csv?id=<run_id>` | Download that run's results |
| `GET` | `/api/run/report?id=<run_id>` | Open that run's QA report (`&download=1` to save it) |

Example start request:

```bash
curl -X POST http://127.0.0.1:5000/api/run \
  -H 'Content-Type: application/json' \
  -d '{"boma_mode":"multiple","bomas":["96","97"],
       "cycle_mode":"multiple","cycles":[1,2],
       "loads":2,"ramp":1,"poll_interval":5,"max_wait":3600,
       "support_type":"ALL","is_combined":true}'
```

Validation is strict: unknown BOMAs, cycles outside the allowed range, a
non-integer load count, `loads` outside 1–500, or a second run while one is
active (HTTP 409) are all rejected with a readable `error` message.

## 8. Project layout

```
webapp.py               Flask UI + run orchestrator
templates/index.html    Single-page UI (vanilla JS, no CDN)
locustfile.py           Locust user: submit → poll → save_result
payroll_data.csv        Default BOMA list (101 rows)
generate_qa_report.py   Builds reports/qa_report.html from run artifacts
reports/                Locust CSVs, run directories, generated reports
uploads/                BOMA CSVs uploaded through the UI (created on demand)
```

## 9. Troubleshooting

| Symptom | Fix |
| --- | --- |
| `python3` → *"Python was not found"* (Windows) | Use `python` or `py` |
| UI changes do not appear | Restart the server — Flask caches templates |
| `Address already in use` on 5000 | An old server is running; stop it, or change the port in `webapp.py` |
| `API_HOST is not set in .env` / `API_TOKEN is not set in .env` | Fill in `.env` next to `webapp.py` |
| `A run is already in progress` | Stop the run, or restart the server if a Locust process was killed externally |
| Upload rejected | Header must contain `state,county,payam,boma,payrollType` and rows must not be empty |
| Rows stuck at `waiting` | More BOMAs were selected than `loads`; raise the load count to cover them |
| Locust exits immediately | Token missing/expired — check `run.log` in the run directory |
