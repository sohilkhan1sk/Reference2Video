# Scheduled provider reconciliation worker

scripts/reconcile_pending_video_jobs.py is a one-shot cron command for polling
already-persisted Wan operations after a Render process restart. It never calls
the provider generation-start API and never creates a new generation job.

## Run locally

    python scripts/reconcile_pending_video_jobs.py --limit 10

Required environment:
- AI_GATEWAY_API_KEY: server-side key used only for status polling.
- DATABASE_URL: recommended on Render so web and cron services share PostgreSQL.
- Existing object-storage variables are used when configured. Keep the bucket private.

The worker checks RUNNING and UNKNOWN operations not polled in at least 45 seconds.
It processes at most 10 per pass and ignores operations older than 23 hours, leaving
a one-hour safety margin before the documented 24-hour task-ID validity window.

## Render Cron Job

Create one Render Cron Job from the same repository and commit, with the same
Python dependency install command and shared DATABASE_URL and secrets as the web
service. Use this command:

    python scripts/reconcile_pending_video_jobs.py --limit 10

Schedule it every minute. Run only one active cron instance for this database;
the worker uses bounded sequential polling and does not claim a distributed lease.
Do not run overlapping copies. If a pass regularly exceeds one minute, lower the
limit or increase the schedule interval. Never add a generation-start action.

The browser manual-reconciliation action remains available. Provider operation
references are never returned to the browser.

## Verification

    python -m unittest tests.test_provider_operations tests.test_due_provider_operations -v
    python -m py_compile scripts/reconcile_pending_video_jobs.py

Tests use SQLite and do not call the provider. Live Render execution and real
provider reconciliation require credentials and a previously approved generation.
