"""One-shot cron entry point for polling saved Wan operations.

This command only reconciles existing provider operation records. It never
submits or retries a video-generation request.
"""
import argparse
import logging
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")

from job_store import init_job_store
from provider_operations import init_provider_operations, list_due_provider_operations
from provider_reconciliation import reconcile_provider_operation


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=10, help="Maximum operations to poll (1-50).")
    parser.add_argument("--older-than-seconds", type=int, default=45, help="Minimum delay since last poll.")
    parser.add_argument("--max-age-seconds", type=int, default=82800, help="Ignore tasks older than 23 hours.")
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= 50 or args.older_than_seconds < 0 or args.max_age_seconds <= 0:
        parser.error("limit must be 1-50; age values must be positive (older-than may be zero)")
    if not os.getenv("AI_GATEWAY_API_KEY", "").strip():
        parser.error("AI_GATEWAY_API_KEY is required to poll saved provider operations.")
    init_job_store()
    init_provider_operations()
    due = list_due_provider_operations(
        older_than_seconds=args.older_than_seconds, limit=args.limit,
        max_age_seconds=args.max_age_seconds,
    )
    logging.info("Found %d due provider operations.", len(due))
    failures = 0
    for item in due:
        job_id = item["job_id"]
        try:
            result = reconcile_provider_operation(
                job_id, generated_dir=ROOT / "generated",
                script_path=ROOT / "scripts" / "wan-async.mjs",
            )
            logging.info("Reconciled %s: %s", job_id, result.get("status"))
        except Exception:
            failures += 1
            logging.exception("Could not reconcile provider operation for job %s", job_id)
    logging.info("Reconciliation pass finished: %d checked, %d errors.", len(due), failures)
    return 1 if failures else 0


if __name__ == "__main__":
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    raise SystemExit(main())
