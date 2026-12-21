# Operations

## Deploying

1. Create a Postgres 15+ database (CI tests 15 and 16). cam keeps everything in the `agent_manager` schema
   and its own Alembic version table, so it can share a database with your application.
2. Run `cam db upgrade` from your deploy pipeline (or set `CAM_AUTO_MIGRATE=true`). A minor release
   may add migrations; a major release may change the schema incompatibly.
3. Configure keys (see below) and a Copilot token.
4. Run your application. For queued pipeline runs, run one or more workers:

```bash
cam worker --app qa-pipeline --concurrency 8 --import my_project.cam_setup
```

`--import` loads a module that registers your custom tools (`@cam.tool`) and transforms
(`@cam.transform`). A worker only claims runs whose transforms it has registered, and leaves the
others for a worker that has them. Executing such a run directly (`am.pipelines.execute`) raises
`TransformsMissingError` without counting it as a crash.

## Scaling

- **Sessions per process.** `CAM_MAX_SESSIONS` (default 32) caps concurrent SDK sessions. The load
  test runs 96 sessions, 32 at a time, in one process across 4 tenants. Each one decrypts its
  tenant's token with the secret cache off, while every credential is re-wrapped under a new key.
  All 96 succeed, in about 3.5 s for three waves of 0.3 s model time. A pipeline step also fans out
  to 32 parallel sessions. See `tests/test_load.py` and the Phase 6 demo.
- **Workers.** Any number of workers share one queue (`FOR UPDATE SKIP LOCKED`). A worker's
  `--concurrency` counts pipeline runs; their sessions count against `CAM_MAX_SESSIONS`.
- **Database connections.** Each manager has its own pool (`CAM_POOL_SIZE`). A session holds a
  connection only briefly (resolve, record, finish), never while the model thinks.

## Crash recovery and shutdown

Every execution of a pipeline run holds a lease (`CAM_LEASE_S`, default 30 s, renewed every 10 s).

- **A worker dies.** Its runs are taken over once their lease expires. Finished steps and parallel
  items are not repeated. An interrupted step continues in the same attempt, so it doesn't use up
  a retry, and a transform keeps its `step_run_id` idempotency key. An interrupted SDK session is
  reopened with `resume_session` if its state is reachable (same `CAM_SDK_HOME`); otherwise the step
  starts a new session.
- **SIGTERM.** A worker stops claiming, gives runs `--grace-s` to finish, then releases them so
  another worker continues at once.
- **Crash loops.** A run that has been taken over more than 10 times is failed rather than retried
  forever.

## Approvals and cancellation

```bash
cam pipelines run-show <run-id> --app qa-pipeline           # shows what an approval step asks
cam pipelines approve <run-id> review --actor lead@example.com --note "ship it"
cam pipelines reject <run-id> review --actor lead@example.com --note "wrong file"
cam pipelines cancel <run-id> --app qa-pipeline --actor ops@example.com
```

A run waiting for approval holds no lease and no worker. Once decided, it is queued again.

## Retention

Run this daily, from cron, a scheduled CI job or a Kubernetes CronJob:

```bash
cam db maintain --retention-days 30
```

It does two things:

- It creates `run_events` partitions for this month and the next two. The current month is skipped
  if the default partition already holds rows for it; that resolves itself next month.
- It deletes finished pipeline runs and agent runs that ended more than 30 days ago, with their
  events, in batches.

Months that end before the cutoff are dropped as whole partitions. Running and waiting runs are
never touched, nor are audit tables (credential events, label and grant history). Use `--dry-run`
to count first, `--app` to prune one application, and `cam db partitions` to see partition sizes.

## Key rotation

**Local keyring.** Generate a key, put it first, and keep the old one:

```bash
cam secrets new-key                                   # prints v2:<base64>
export CAM_MASTER_KEYS="v2:<new>,v1:<old>"            # roll out to every process first
cam secrets rekey --actor admin@example.com           # re-wraps every data key under v2
```

Rekeying is safe under traffic. Readers keep working throughout, because both keys unwrap. Once
the report lists no failures, remove `v1` from `CAM_MASTER_KEYS`.

**AWS KMS.** Automatic yearly rotation keeps the key id, so nothing needs rekeying. To move to a
new key: `CAM_KMS_KEY_ID="arn:new,arn:old"`, then `cam secrets rekey`.

**Vault Transit.**

```bash
vault write -f transit/keys/cam/rotate
cam secrets rekey --actor admin@example.com
```

Then raise the key's `min_decryption_version` in Vault.

**Azure Key Vault.** Create a new key version and put its URL first in `CAM_KMS_KEY_ID`, then
`cam secrets rekey`.

The rotation drill (store, rotate, rekey, read back) runs in CI:

- AWS: against moto.
- Vault: against a real Vault 1.17 dev server.
- Azure: with a fake client only, since no emulator exists.

## Telemetry

See [the guide](guide.md#telemetry) for the span tree and metric names. A sensible dashboard:

- `cam_agent_runs_total` by status
- p95 of `cam_agent_run_duration_seconds`
- `cam_tokens_total` by model
- `cam_sessions_active` against `CAM_MAX_SESSIONS`
- `cam_pipeline_runs_total{status="failed"}`
- `cam_credential_refresh_total{outcome="error"}`
