"""Phase 6: per-application and per-tenant Copilot tokens.

Revision ID: 0006_hardening
Revises: 0005_durability
Create Date: 2026-12-15
"""

from __future__ import annotations

from cam.db.sqlexec import run_script

revision = "0006_hardening"
down_revision = "0005_durability"
branch_labels = None
depends_on = None

UPGRADE_SQL = r"""
SET LOCAL search_path = agent_manager;

-- Which Copilot token a session uses: (application, tenant) -> (application) -> the process's
-- COPILOT_GITHUB_TOKEN. The token itself is an encrypted 'bearer' credential.
CREATE TABLE copilot_auth (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  application_id uuid NOT NULL REFERENCES applications ON DELETE CASCADE,
  tenant_id      text,
  credential_id  uuid NOT NULL REFERENCES credentials,
  created_by     text,
  created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX copilot_auth_scope ON copilot_auth (application_id, coalesce(tenant_id, ''));

-- Monthly partitions of run_events are created by 'cam db maintain' ahead of time; old ones are
-- dropped by retention. This index serves pruning by run.
CREATE INDEX IF NOT EXISTS agent_runs_finished ON agent_runs (application_id, finished_at)
  WHERE finished_at IS NOT NULL;
"""

DOWNGRADE_SQL = r"""
SET LOCAL search_path = agent_manager;
DROP INDEX IF EXISTS agent_runs_finished;
DROP TABLE IF EXISTS copilot_auth;
"""


def upgrade() -> None:
    run_script(UPGRADE_SQL)


def downgrade() -> None:
    run_script(DOWNGRADE_SQL)
