# Provider reconciliation leases

The scheduled Wan recovery worker and the owner-authenticated manual recovery
endpoint both call `reconcile_provider_operation()`. That service now takes a
database-backed lease before polling an existing provider operation.

## Behavior

- A single atomic upsert claims a job for one reconciler.
- A second cron process or manual request receives a `leased` result and does
  not call the provider while the lease is active.
- The lease defaults to five minutes, longer than the 180-second provider status
  subprocess timeout.
- The owner token is required to release a lease; an old worker cannot release
  a lease reclaimed by another worker.
- If a process crashes, another worker may reclaim the lease after expiry.
- Terminal provider operations are never leased.
- The lease table is created idempotently by `init_provider_operations()`; no
  destructive migration or new secret is required.

## Deployment

Deploy the web service and Cron Job from the same commit and point both at the
same PostgreSQL `DATABASE_URL`. Keep `AI_GATEWAY_API_KEY` in Render's secret
environment configuration. The cron command remains:

```bash
python scripts/reconcile_pending_video_jobs.py --limit 10
```

SQLite is supported for local development and regression tests. Production
multi-process coordination requires shared PostgreSQL; separate local SQLite
files cannot coordinate leases across Render instances.

## Safety boundary

Leases prevent concurrent polling through the shared reconciliation service;
they do not make upstream generation exactly-once and do not submit or retry
generation. The five-minute lease is released in a `finally` block. A hard
process kill leaves it until expiry. If reconciliation ever legitimately takes
longer than five minutes, increase the bounded lease duration or add lease
renewal before increasing provider polling concurrency.
