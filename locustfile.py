import csv
import os
import time
import uuid

import gevent

from gevent.lock import Semaphore
from gevent.queue import Queue, Empty

from locust import HttpUser, task, between
from locust.exception import StopUser
from dotenv import load_dotenv

load_dotenv()


def env(name, default):
    """Environment value, falling back to `default` when unset or blank."""
    value = (os.getenv(name) or "").strip()
    return value or default


def env_bool(name, default):
    value = (os.getenv(name) or "").strip().lower()
    if not value:
        return default
    return value in ("1", "true", "yes", "on")


def env_cycle_list(name, default):
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return list(default)

    cycles = []
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            cycles.append(int(part))
        except ValueError:
            continue
    return cycles or list(default)


# Configuration
TOKEN = os.getenv("API_TOKEN")

SUBMIT_API = "/api/payroll/getPayroll"
STATUS_API = "/api/payroll/getPayrollGenerationRequests"

POLL_INTERVAL = float(env("POLL_INTERVAL", "5"))
MAX_WAIT_SECONDS = float(env("MAX_WAIT_SECONDS", "3600"))

PAYMENT_CYCLES = env_cycle_list("PAYMENT_CYCLES", range(1, 25))
SUPPORT_TYPE = env("SUPPORT_TYPE", "ALL")
IS_COMBINED = env_bool("IS_COMBINED", True)

BOMA_CSV = env("BOMA_CSV", "payroll_data.csv")
RESULT_FILE = env("RESULT_FILE", "reports/payroll_results.csv")
RUN_ID = env("RUN_ID", "")
JOB_LIMIT = int(env("JOB_LIMIT", "0"))

FAILED_STATUSES = {"FAILED", "ERROR", "REJECTED"}

RESULT_FIELDS = (
    "run_id",
    "boma",
    "client_request_id",
    "server_request_id",
    "submission_seconds",
    "completion_seconds",
    "queue_wait_seconds",
    "status",
    "report_file",
    "bin_file",
    "result",
)

jobs = Queue()
result_lock = Semaphore()

# Load CSV once
REQUIRED_COLUMNS = ("state", "county", "payam", "boma", "payrollType")
skip_count = 0
records = []

with open(BOMA_CSV, newline="", encoding="utf-8-sig") as f:
    for row in csv.DictReader(f):
        record = {
            (key or "").strip(): (value or "").strip()
            for key, value in row.items()
            if key
        }
        if not all(record.get(column) for column in REQUIRED_COLUMNS):
            skip_count += 1
            continue

        records.append(record)

# Keep the first JOB_LIMIT records, i.e. the order the rows were selected.
if JOB_LIMIT > 0:
    records = records[:JOB_LIMIT]

for record in records:
    jobs.put(record)

print(f"Loaded {jobs.qsize()} BOMA records from {BOMA_CSV} (skipped {skip_count} incomplete rows)")
print(
    f"paymentCycles={PAYMENT_CYCLES} supportType={SUPPORT_TYPE} "
    f"isCombined={IS_COMBINED} poll={POLL_INTERVAL}s maxWait={MAX_WAIT_SECONDS}s "
    f"run_id={RUN_ID or '-'}"
)


def save_result(data):
    """Append one result row, keeping the CSV header stable across layout changes."""

    directory = os.path.dirname(RESULT_FILE)
    if directory:
        os.makedirs(directory, exist_ok=True)

    row = {field: data.get(field, "") for field in RESULT_FIELDS}

    with result_lock:
        existing = []

        if os.path.exists(RESULT_FILE):
            with open(RESULT_FILE, newline="", encoding="utf-8-sig") as f:
                for old in csv.DictReader(f):
                    existing.append({
                        (key or "").strip(): (value or "")
                        for key, value in old.items()
                        if key
                    })

        existing.append(row)

        with open(RESULT_FILE, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(RESULT_FIELDS))
            writer.writeheader()
            for old in existing:
                writer.writerow({field: old.get(field, "") for field in RESULT_FIELDS})


class PayrollLoadTest(HttpUser):

    wait_time = between(1, 2)

    def on_start(self):

        if not TOKEN:
            raise StopUser()

        self.headers = {
            "Authorization": f"Bearer {TOKEN}",
            "Content-Type": "application/json",
            "Accept": "application/json"
        }

        try:
            self.job = jobs.get_nowait()
        except Empty:
            raise StopUser()

    @task
    def generate_payroll(self):

        job = self.job

        start_time = time.monotonic()

        client_request_id = (
            f"PAYROLL_GEN_{uuid.uuid4().hex}"
        )

        payload = {
            "state": job["state"],
            "county": job["county"],
            "payam": job["payam"],
            "boma": job["boma"],
            "supportType": SUPPORT_TYPE,
            "paymentCycles": PAYMENT_CYCLES,
            "isCombined": IS_COMBINED,
            "payrollType": job["payrollType"],
            "requestId": client_request_id
        }

        result = {
            "run_id": RUN_ID,
            "boma": job["boma"],
            "client_request_id": client_request_id,
            "server_request_id": "",
            "submission_seconds": 0,
            "completion_seconds": 0,
            "queue_wait_seconds": "",
            "status": "NOT_SUBMITTED",
            "report_file": "",
            "bin_file": "",
            "result": "UNKNOWN"
        }

        try:

            # STEP 1: Submit payroll
            submit_started = time.monotonic()

            with self.client.post(
                SUBMIT_API,
                json=payload,
                headers=self.headers,
                name="01 - Payroll Submission",
                catch_response=True
            ) as response:

                result["submission_seconds"] = round(
                    time.monotonic() - submit_started, 3
                )

                if response.status_code not in (200, 201, 202):
                    response.failure(
                        f"Submission HTTP {response.status_code}"
                    )
                    result["result"] = "SUBMISSION_FAILED"
                    return

                try:
                    data = response.json()
                    server_id = data.get("requestId")
                except Exception:
                    server_id = None

                if not server_id:
                    response.failure("Missing server requestId")
                    result["result"] = "MISSING_REQUEST_ID"
                    return

                result["server_request_id"] = server_id
                response.success()

            # STEP 2: Poll exact job
            params = {
                "state": job["state"],
                "county": job["county"],
                "payam": job["payam"],
                "boma": job["boma"],
                "payrollType": job["payrollType"],
                "page": 0,
                "size": 100
            }

            while time.monotonic() - start_time < MAX_WAIT_SECONDS:

                gevent.sleep(POLL_INTERVAL)

                with self.client.get(
                    STATUS_API,
                    params=params,
                    headers=self.headers,
                    name="02 - Payroll Status Polling",
                    catch_response=True
                ) as status_response:

                    if status_response.status_code != 200:
                        status_response.failure(
                            f"Status HTTP {status_response.status_code}"
                        )
                        continue

                    try:
                        body = status_response.json()

                        record = next(
                            (
                                item for item in body.get("content", [])
                                if item.get("requestId") == server_id
                            ),
                            None
                        )

                        if not record:
                            status_response.failure(
                                "Exact Request ID not found"
                            )
                            continue

                        status = str(
                            record.get("status", "UNKNOWN")
                        ).upper()

                        report = record.get("reportFileName")
                        binary = record.get("binFileName")

                        result["status"] = status
                        result["report_file"] = report or ""
                        result["bin_file"] = binary or ""

                        if status in FAILED_STATUSES:
                            result["result"] = "FAILED"
                            status_response.failure(
                                f"Payroll status: {status}"
                            )
                            return

                        if report or binary:
                            result["result"] = "DOWNLOAD_READY"
                            status_response.success()
                            return

                        status_response.success()

                    except Exception as error:
                        status_response.failure(str(error))

            result["result"] = "TIMEOUT"

        except Exception as error:
            result["result"] = f"ERROR: {error}"

        finally:

            result["completion_seconds"] = round(
                time.monotonic() - start_time, 3
            )

            save_result(result)

            print(
                f"BOMA: {job['boma']} | "
                f"Status: {result['status']} | "
                f"Result: {result['result']}"
            )

            raise StopUser()
