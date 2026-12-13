"""Phase 2: MCP servers, tool catalog, application grants, encrypted credentials, roles.

Revision ID: 0002_mcp_credentials
Revises: 0001_registry
Create Date: 2026-12-13
"""

from __future__ import annotations

from cam.db.sqlexec import run_script

revision = "0002_mcp_credentials"
down_revision = "0001_registry"
branch_labels = None
depends_on = None

UPGRADE_SQL = r"""
SET LOCAL search_path = agent_manager;

CREATE TYPE mcp_transport   AS ENUM ('local', 'http');
CREATE TYPE mcp_tool_status AS ENUM ('active', 'removed');
CREATE TYPE grant_mode      AS ENUM ('explicit', 'read_only', 'all');   -- ordered: explicit < read_only < all
CREATE TYPE credential_kind AS ENUM ('bearer', 'api_key', 'basic', 'env',
                                     'oauth2_client_credentials', 'oauth2_refresh_token');
CREATE TYPE cam_role        AS ENUM ('platform_admin', 'app_owner');

-- Roles ----------------------------------------------------------------------
CREATE TABLE role_bindings (
  principal      text NOT NULL CHECK (principal <> ''),
  role           cam_role NOT NULL,
  application_id uuid REFERENCES applications ON DELETE CASCADE,
  granted_by     text,
  granted_at     timestamptz NOT NULL DEFAULT now(),
  UNIQUE NULLS NOT DISTINCT (principal, role, application_id),
  CHECK ((role = 'platform_admin') = (application_id IS NULL))
);

-- MCP servers (shared) --------------------------------------------------------
CREATE TABLE mcp_servers (
  id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name                 text NOT NULL UNIQUE CHECK (name ~ '^[a-z][a-z0-9_]{0,31}$'),
  description          text,
  transport            mcp_transport NOT NULL,
  command              text,
  args                 jsonb NOT NULL DEFAULT '[]',
  cwd                  text,
  env                  jsonb NOT NULL DEFAULT '{}',
  url                  text,
  headers              jsonb NOT NULL DEFAULT '{}',
  requires_auth        boolean NOT NULL DEFAULT true,
  timeout_ms           int NOT NULL DEFAULT 30000 CHECK (timeout_ms BETWEEN 1000 AND 600000),
  enabled              boolean NOT NULL DEFAULT true,
  config_hash          char(64) NOT NULL,
  last_discovered_at   timestamptz,
  last_discovery_error jsonb,
  created_at           timestamptz NOT NULL DEFAULT now(),
  updated_at           timestamptz NOT NULL DEFAULT now(),
  CHECK ((transport = 'local' AND command IS NOT NULL) OR (transport = 'http' AND url IS NOT NULL))
);

CREATE TABLE mcp_server_tools (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  mcp_server_id uuid NOT NULL REFERENCES mcp_servers ON DELETE CASCADE,
  name          text NOT NULL,
  title         text,
  description   text,
  input_schema  jsonb NOT NULL,
  output_schema jsonb,
  annotations   jsonb NOT NULL DEFAULT '{}',
  schema_hash   char(64) NOT NULL,
  status        mcp_tool_status NOT NULL DEFAULT 'active',
  first_seen_at timestamptz NOT NULL DEFAULT now(),
  last_seen_at  timestamptz NOT NULL DEFAULT now(),
  removed_at    timestamptz,
  UNIQUE (mcp_server_id, name)
);

CREATE TABLE mcp_discovery_runs (
  id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  mcp_server_id uuid NOT NULL REFERENCES mcp_servers ON DELETE CASCADE,
  auth_id       uuid,
  status        text NOT NULL CHECK (status IN ('succeeded', 'failed')),
  added         text[] NOT NULL DEFAULT '{}',
  removed       text[] NOT NULL DEFAULT '{}',
  changed       text[] NOT NULL DEFAULT '{}',
  error         jsonb,
  actor         text,
  started_at    timestamptz NOT NULL,
  finished_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX mcp_discovery_runs_server ON mcp_discovery_runs (mcp_server_id, started_at DESC);

-- Application grants ------------------------------------------------------------
CREATE TABLE application_mcp_servers (
  application_id             uuid NOT NULL REFERENCES applications ON DELETE CASCADE,
  mcp_server_id              uuid NOT NULL REFERENCES mcp_servers ON DELETE CASCADE,
  mode                       grant_mode NOT NULL DEFAULT 'explicit',
  ceiling_mode               grant_mode NOT NULL DEFAULT 'explicit',
  owner_can_bind_credentials boolean NOT NULL DEFAULT false,
  enabled                    boolean NOT NULL DEFAULT true,
  made_available_by          text,
  granted_at                 timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (application_id, mcp_server_id),
  CONSTRAINT mode_within_ceiling CHECK (mode <= ceiling_mode)
);
CREATE TABLE application_mcp_tools (
  application_id       uuid NOT NULL,
  mcp_server_id        uuid NOT NULL,
  tool_name            text NOT NULL,
  allowed              boolean NOT NULL,
  approved_schema_hash char(64),
  note                 text,
  granted_by           text,
  granted_at           timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (application_id, mcp_server_id, tool_name),
  FOREIGN KEY (application_id, mcp_server_id)
    REFERENCES application_mcp_servers ON DELETE CASCADE
);
CREATE TABLE grant_history (
  id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  application_id uuid NOT NULL,
  mcp_server_id  uuid NOT NULL,
  tool_name      text,
  change         jsonb NOT NULL,
  changed_by     text,
  changed_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX grant_history_app ON grant_history (application_id, changed_at DESC);

CREATE VIEW v_app_mcp_tools AS
SELECT g.application_id,
       s.id   AS mcp_server_id,
       s.name AS server,
       t.name AS tool,
       t.description,
       t.annotations,
       t.schema_hash,
       t.status AS tool_status,
       g.mode,
       x.allowed AS explicit_allowed,
       x.approved_schema_hash,
       (s.enabled AND g.enabled AND t.status = 'active'
        AND COALESCE(x.allowed,
              CASE g.mode WHEN 'all' THEN true
                          WHEN 'read_only' THEN COALESCE((t.annotations ->> 'readOnlyHint')::boolean, false)
                          ELSE false END)
        AND (NOT a.pin_tool_schemas OR x.approved_schema_hash IS NULL
             OR x.approved_schema_hash = t.schema_hash)) AS allowed,
       COALESCE(x.allowed AND a.pin_tool_schemas AND x.approved_schema_hash IS NOT NULL
                AND x.approved_schema_hash <> t.schema_hash, false) AS needs_review
FROM application_mcp_servers g
JOIN applications a     ON a.id = g.application_id
JOIN mcp_servers s      ON s.id = g.mcp_server_id
JOIN mcp_server_tools t ON t.mcp_server_id = s.id
LEFT JOIN application_mcp_tools x
       ON x.application_id = g.application_id AND x.mcp_server_id = s.id AND x.tool_name = t.name;

-- Credentials (envelope-encrypted; see cam.crypto) ----------------------------------
CREATE TABLE credentials (
  id                   uuid PRIMARY KEY,
  name                 text NOT NULL UNIQUE CHECK (name ~ '^[a-z][a-z0-9_.-]{0,63}$'),
  kind                 credential_kind NOT NULL,
  ciphertext           bytea NOT NULL,
  nonce                bytea NOT NULL CHECK (octet_length(nonce) = 12),
  wrapped_dek          bytea NOT NULL,
  kek_id               text NOT NULL,
  enc_alg              text NOT NULL DEFAULT 'AES-256-GCM',
  public_meta          jsonb NOT NULL DEFAULT '{}',
  fingerprint          char(16) NOT NULL,
  expires_at           timestamptz,
  version              int NOT NULL DEFAULT 1,
  owner_application_id uuid REFERENCES applications ON DELETE CASCADE,
  created_by           text,
  created_at           timestamptz NOT NULL DEFAULT now(),
  rotated_at           timestamptz,
  revoked_at           timestamptz
);
CREATE TABLE mcp_server_auth (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  mcp_server_id  uuid NOT NULL REFERENCES mcp_servers ON DELETE CASCADE,
  application_id uuid REFERENCES applications ON DELETE CASCADE,
  tenant_id      text,
  credential_id  uuid NOT NULL REFERENCES credentials,
  injection      jsonb NOT NULL,
  created_by     text,
  created_at     timestamptz NOT NULL DEFAULT now(),
  UNIQUE NULLS NOT DISTINCT (mcp_server_id, application_id, tenant_id),
  CHECK (tenant_id IS NULL OR application_id IS NOT NULL)
);
CREATE TABLE credential_events (
  id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  credential_id uuid NOT NULL REFERENCES credentials ON DELETE CASCADE,
  event         text NOT NULL CHECK (event IN ('created', 'rotated', 'revoked', 'rekeyed', 'token_refreshed',
                                               'refresh_failed', 'bound', 'unbound')),
  actor         text,
  detail        jsonb NOT NULL DEFAULT '{}',
  at            timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX credential_events_cred ON credential_events (credential_id, at DESC);

-- Agent MCP bindings (layer 3) ------------------------------------------------------
CREATE TABLE agent_version_mcp_servers (
  agent_version_id uuid NOT NULL REFERENCES agent_versions ON DELETE CASCADE,
  mcp_server_id    uuid NOT NULL REFERENCES mcp_servers,
  PRIMARY KEY (agent_version_id, mcp_server_id)
);
CREATE TABLE agent_version_mcp_tools (
  agent_version_id uuid NOT NULL,
  mcp_server_id    uuid NOT NULL,
  tool_name        text NOT NULL,
  required         boolean NOT NULL DEFAULT false,
  PRIMARY KEY (agent_version_id, mcp_server_id, tool_name),
  FOREIGN KEY (agent_version_id, mcp_server_id)
    REFERENCES agent_version_mcp_servers ON DELETE CASCADE
);
CREATE TRIGGER agent_version_mcp_servers_guard BEFORE INSERT OR UPDATE OR DELETE ON agent_version_mcp_servers
  FOR EACH ROW EXECUTE FUNCTION agent_binding_guard('agent_version_id');
CREATE TRIGGER agent_version_mcp_tools_guard BEFORE INSERT OR UPDATE OR DELETE ON agent_version_mcp_tools
  FOR EACH ROW EXECUTE FUNCTION agent_binding_guard('agent_version_id');

-- Running processes drop cached tool scopes when grants change.
CREATE FUNCTION notify_grants_changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  PERFORM pg_notify('cam_grants_changed', TG_TABLE_NAME);
  RETURN NULL;
END $$;
CREATE TRIGGER application_mcp_servers_notify AFTER INSERT OR UPDATE OR DELETE ON application_mcp_servers
  FOR EACH STATEMENT EXECUTE FUNCTION notify_grants_changed();
CREATE TRIGGER application_mcp_tools_notify AFTER INSERT OR UPDATE OR DELETE ON application_mcp_tools
  FOR EACH STATEMENT EXECUTE FUNCTION notify_grants_changed();
CREATE TRIGGER mcp_server_tools_notify AFTER INSERT OR UPDATE OR DELETE ON mcp_server_tools
  FOR EACH STATEMENT EXECUTE FUNCTION notify_grants_changed();
"""

DOWNGRADE_SQL = r"""
SET LOCAL search_path = agent_manager;
DROP VIEW IF EXISTS v_app_mcp_tools;
DROP TABLE IF EXISTS agent_version_mcp_tools, agent_version_mcp_servers, credential_events, mcp_server_auth,
  credentials, grant_history, application_mcp_tools, application_mcp_servers, mcp_discovery_runs,
  mcp_server_tools, mcp_servers, role_bindings CASCADE;
DROP FUNCTION IF EXISTS notify_grants_changed();
DROP TYPE IF EXISTS mcp_transport, mcp_tool_status, grant_mode, credential_kind, cam_role;
"""


def upgrade() -> None:
    run_script(UPGRADE_SQL)


def downgrade() -> None:
    run_script(DOWNGRADE_SQL)
