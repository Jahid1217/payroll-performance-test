
import os
import csv
import time
import uuid
import gevent

from gevent.queue import Queue, Empty
from gevent.lock import Semaphore

from locust import HttpUser, task, between
from locust.exception import StopUser
from dotenv import load_dotenv

load_dotenv()

# Configuration
TOKEN = os.getenv("API_TOKEN")

SUBMIT_API = "/api/payroll/getPayroll"
STATUS_API = "/api/payroll/getPayrollGenerationRequests"

POLL_INTERVAL = 5
MAX_WAIT_SECONDS = 3600

PAYMENT_CYCLES = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15]
SUPPORT_TYPE = "ALL"
IS_COMBINED = True

RESULT_FILE = "reports/payroll_results.csv"

FAILED_STATUSES = {"FAILED", "ERROR", "REJECTED"}

jobs = Queue()
result_lock = Semaphore()

# Load CSV once
REQUIRED_COLUMNS = ("state", "county", "payam", "boma", "payrollType")
skip_count = 0

with open("payroll_data.csv", newline="", encoding="utf-8-sig") as f:
    for row in csv.DictReader(f):
        if not all((row.get(column) or "").strip() for column in REQUIRED_COLUMNS):
            skip_count += 1
            continue

        jobs.put(row)

print(f"Loaded {jobs.qsize()} BOMA records (skipped {skip_count} incomplete rows)")


def save_result(data):

    os.makedirs("reports", exist_ok=True)

    with result_lock:
        exists = os.path.exists(RESULT_FILE)

        with open(RESULT_FILE, "a", newline="") as f:
            writer = csv.DictWriter(
                f,
                fieldnames=list(data.keys())
            )

            if not exists:
                writer.writeheader()

            writer.writerow(data)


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
