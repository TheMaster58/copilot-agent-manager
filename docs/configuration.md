# Configuration

cam reads `CAM_*` environment variables (or a `.env` file) through `CamSettings`. Everything can
also be passed in code: `AgentManager(CamSettings(dsn=..., lease_s=10), application="my-app")`.

## Database and application

| Variable | Default | What it does |
| --- | --- | --- |
| `CAM_DSN` | required | Postgres DSN (`postgresql://` or `postgresql+asyncpg://`) |
| `CAM_ADMIN_DSN` | `CAM_DSN` | DSN for a role that may read the `credentials` table; give the app role less |
| `CAM_APPLICATION` | unset | Application the manager is bound to (also `--app` on the CLI) |
| `CAM_AUTO_MIGRATE` | `false` | Run migrations in `AgentManager.start()` instead of `cam db upgrade` |
| `CAM_POOL_SIZE` | `5` | SQLAlchemy pool size per manager |
| `CAM_ECHO_SQL` | `false` | Log every SQL statement |
| `CAM_ALLOWED_MODELS` | `[]` | If set, publishing an agent with another model is refused |

## Copilot runtime

| Variable | Default | What it does |
| --- | --- | --- |
| `COPILOT_GITHUB_TOKEN` / `CAM_COPILOT_TOKEN` | unset | Process-wide Copilot token: a fine-grained PAT with **Copilot Requests: Read**. Tenants and applications can have their own (see the guide) |
| `CAM_SDK_HOME` | `~/.cache/cam/copilot` | Where the in-process runtime keeps session state. Workers that should resume each other's sessions need it on shared storage |
| `CAM_SDK_RUNTIME` | `inprocess` | `inprocess` or `tcp://host:port` for a separate runtime |
| `CAM_MAX_SESSIONS` | `32` | SDK sessions one process runs at once (tested at 32) |
| `CAM_RUN_TIMEOUT_S` | `300` | Default timeout of one agent turn |
| `CAM_CACHE_DIR` | `~/.cache/cam` | Where skill folders are written for the SDK |

`GH_TOKEN` and `GITHUB_TOKEN` are deliberately ignored: in CI they are not Copilot tokens.

## Pipelines and workers

| Variable | Default | What it does |
| --- | --- | --- |
| `CAM_LEASE_S` | `30` | Lease on a running pipeline run, renewed every third. A crashed executor's run is taken over this long after its last renewal |
| `CAM_APPROVAL_POLL_S` | `2` | How often a run that is still executing other steps checks for approval decisions |

`cam worker` options: `--concurrency` (runs at once, default 4), `--poll-s`, `--grace-s` (how long
in-flight runs may finish on SIGTERM before they are handed to another worker), `--import MODULE`
(a module that registers your tools and transforms).

## Keys and secrets

| Variable | Default | What it does |
| --- | --- | --- |
| `CAM_KEY_PROVIDER` | `local` | `local`, `awskms`, `azurekv` or `vault` |
| `CAM_MASTER_KEYS` | unset | Local keyring `v2:<base64>,v1:<base64>`, newest first (`cam secrets new-key`) |
| `CAM_KMS_KEY_ID` | unset | AWS key ARNs or Azure key URLs, newest first, comma-separated; for Vault, the transit key name |
| `CAM_KMS_REGION` | SDK default | AWS region |
| `CAM_FINGERPRINT_KEY` | unset | Required with a KMS: 32 random bytes, base64, used for secret fingerprints |
| `CAM_VAULT_ADDR`, `CAM_VAULT_TOKEN`, `CAM_VAULT_MOUNT` | unset, unset, `transit` | Vault connection |
| `CAM_SECRET_CACHE_TTL` | `300` | Seconds a decrypted secret may stay in memory (never longer than its expiry) |

Install the matching extra: `[aws]` (boto3), `[azure]` (azure-keyvault-keys, azure-identity),
`[vault]` (hvac). Azure uses `DefaultAzureCredential` (managed identity, environment or CLI login);
AWS uses the standard credential chain.

## Web backend

`cam-server` reads the variables above plus `CAM_SERVER_*` (host, port, CORS origins, docs,
request id header, readiness timeout). See [Web backend](server.md#run-it).

## Telemetry

Install `[telemetry]` (the OpenTelemetry API) and configure the OpenTelemetry SDK in your process.
cam has no telemetry settings of its own; standard `OTEL_*` variables apply to the SDK you configure.
