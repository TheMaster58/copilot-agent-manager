# Security

## Secrets

| Concern | What cam does |
| --- | --- |
| At rest | Each credential is encrypted with AES-256-GCM under its own data key. The data key is wrapped by a key-encryption key that never touches Postgres: a local keyring, AWS KMS, Azure Key Vault or Vault Transit. The associated data binds the ciphertext to the row id, version and kind, so a ciphertext copied to another row does not decrypt. pgcrypto is not used, so keys never appear in SQL logs. |
| In use | Secrets are decrypted only to build a session or run discovery, and kept in memory for at most `CAM_SECRET_CACHE_TTL`. |
| In records | Run snapshots store only fingerprints (keyed hashes). Every stored event, and since Phase 6 every agent output and error, has the session's secret values replaced with `•••`. That covers MCP credentials and the Copilot token. |
| On the CLI | Secret values are read from a hidden prompt or stdin, never from arguments, so they do not land in shell history or process lists. |
| OAuth | Tokens are refreshed under a row lock. Concurrent sessions in one process share a single refresh, and other processes wait for it. |
| Rotation | `cam secrets rekey` re-wraps data keys without touching ciphertext. It is safe under traffic. |

To keep encrypted secrets away from most database access, give `CAM_DSN` a role without access
to `agent_manager.credentials`, and set `CAM_ADMIN_DSN` to a role that has it. cam then uses the
admin role only for the code that reads credentials (the vault, discovery and building sessions),
and the application role for everything else. Processes that never run sessions or discovery can
leave `CAM_ADMIN_DSN` unset. The test suite checks this split with a real restricted role.

```sql
GRANT USAGE ON SCHEMA agent_manager TO cam_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA agent_manager TO cam_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA agent_manager TO cam_app;
REVOKE ALL ON agent_manager.credentials FROM cam_app;
```

## Who may do what

There are two roles: `platform_admin`, and `app_owner` of an application.

- **Platform admins** register MCP servers, set server-wide credentials, make servers available to
  applications (with a ceiling on how much an application may enable), and grant roles.
- **Application owners** choose tools within that ceiling, approve new and changed tools, and bind
  their own application's credentials. Binding credentials also requires the platform admin to
  have allowed it for that server.
- **Copilot tokens** can be bound by a platform admin with any credential, or by an application
  owner with a credential their application owns.

## Tool access

Tools are limited in three layers:

1. The server's catalog: what it actually offers, discovered and versioned.
2. The application grant: explicit, read-only or all, within the ceiling a platform admin sets.
   Owners cannot allow tools above the ceiling. This is checked when they write the rule and again
   whenever tools are resolved, so lowering the ceiling takes effect at once. Platform admins may
   allow above it; that is recorded and shown as an admin override. A tool whose schema changes
   is held until it is approved again, however it was enabled, and an application can hold newly
   discovered tools for review as well (`new_tools: review`).
3. The agent's pins.

At runtime the session gets only the allowed tools. A pre-tool hook and the permission handler
then check every call again against the calling agent, so a sub-agent cannot use its parent's
tools.

## Pipelines

- An approval step can name its approvers. A decision by anyone else is refused, and every
  decision is recorded with who made it and when.
- Cancellation is recorded with who asked.
- A transform receives its `step_run_id` as an idempotency key, because a step can run again
  after a crash.

## Reporting

Please report vulnerabilities privately through GitHub's security advisories for this repository.
