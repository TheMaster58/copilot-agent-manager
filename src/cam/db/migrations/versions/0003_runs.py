"""Phase 3: agent runs and their events.

Revision ID: 0003_runs
Revises: 0002_mcp_credentials
Create Date: 2026-12-13
"""

from __future__ import annotations

from cam.db.sqlexec import run_script

revision = "0003_runs"
down_revision = "0002_mcp_credentials"
branch_labels = None
depends_on = None

UPGRADE_SQL = r"""
SET LOCAL search_path = agent_manager;

CREATE TYPE run_status AS ENUM ('pending', 'running', 'waiting', 'succeeded', 'failed', 'cancelled');

CREATE TABLE agent_runs (
  id               uuid PRIMARY KEY,
  application_id   uuid NOT NULL REFERENCES applications ON DELETE CASCADE,
  agent_version_id uuid NOT NULL REFERENCES agent_versions,
  step_run_id      uuid,                       -- set by the pipeline engine (Phase 4)
  sdk_session_id   text NOT NULL UNIQUE,
  status           run_status NOT NULL DEFAULT 'running',
  tenant_id        text,
  actor            text,
  input            text NOT NULL,
  vars             jsonb NOT NULL DEFAULT '{}',
  resolved_spec    jsonb NOT NULL,             -- agent tree, effective tools, credential fingerprints; never secrets
  output_text      text,
  output_json      jsonb,
  error            jsonb,
  input_tokens     int,
  output_tokens    int,
  total_tool_calls int,
  subagent_runs    int,
  duration_ms      int,
  started_at       timestamptz NOT NULL DEFAULT now(),
  finished_at      timestamptz
);
CREATE INDEX agent_runs_app_started ON agent_runs (application_id, started_at DESC);
CREATE INDEX agent_runs_version ON agent_runs (agent_version_id, started_at DESC);

CREATE TABLE run_events (
  id            bigint GENERATED ALWAYS AS IDENTITY,
  agent_run_id  uuid NOT NULL,
  seq           int NOT NULL,
  type          text NOT NULL,
  sdk_agent_id  text,
  agent_name    text,
  tool_call_id  text,
  payload       jsonb NOT NULL,
  created_at    timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (id, created_at)
) PARTITION BY RANGE (created_at);
-- Monthly partitions arrive with 'cam db maintain' (Phase 6); until then everything lands here.
CREATE TABLE run_events_default PARTITION OF run_events DEFAULT;
CREATE INDEX run_events_run_seq ON run_events (agent_run_id, seq);
"""

DOWNGRADE_SQL = r"""
SET LOCAL search_path = agent_manager;
DROP TABLE IF EXISTS run_events, agent_runs CASCADE;
DROP TYPE IF EXISTS run_status;
"""


def upgrade() -> None:
    run_script(UPGRADE_SQL)


def downgrade() -> None:
    run_script(DOWNGRADE_SQL)
