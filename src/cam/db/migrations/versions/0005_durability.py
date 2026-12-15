"""Phase 5: workers, leases, approvals and cancellation for pipeline runs.

Revision ID: 0005_durability
Revises: 0004_pipelines
Create Date: 2026-12-15
"""

from __future__ import annotations

from cam.db.sqlexec import run_script

revision = "0005_durability"
down_revision = "0004_pipelines"
branch_labels = None
depends_on = None

UPGRADE_SQL = r"""
SET LOCAL search_path = agent_manager;

ALTER TABLE pipeline_runs
  ADD COLUMN wake_at             timestamptz,   -- a waiting run is claimable again at this time (approval timeout)
  ADD COLUMN cancel_requested_at timestamptz,
  ADD COLUMN cancel_requested_by text,
  ADD COLUMN claims              int NOT NULL DEFAULT 0,  -- how many times an executor took the run
  ADD COLUMN heartbeat_at        timestamptz;

DROP INDEX pipeline_runs_claimable;
CREATE INDEX pipeline_runs_claimable ON pipeline_runs (application_id, created_at)
  WHERE status IN ('pending', 'running', 'waiting');

ALTER TABLE step_runs
  ADD COLUMN decided_by text,                   -- approval steps
  ADD COLUMN decided_at timestamptz;

-- Wake idle workers as soon as a run becomes claimable; they also poll, so this is only a shortcut.
CREATE FUNCTION notify_run_ready() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.status = 'pending' AND (TG_OP = 'INSERT' OR OLD.status IS DISTINCT FROM 'pending') THEN
    PERFORM pg_notify('cam_run_ready', NEW.application_id::text);
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER pipeline_runs_ready AFTER INSERT OR UPDATE OF status ON pipeline_runs
  FOR EACH ROW EXECUTE FUNCTION notify_run_ready();
"""

DOWNGRADE_SQL = r"""
SET LOCAL search_path = agent_manager;
DROP TRIGGER IF EXISTS pipeline_runs_ready ON pipeline_runs;
DROP FUNCTION IF EXISTS notify_run_ready();
ALTER TABLE step_runs DROP COLUMN IF EXISTS decided_by, DROP COLUMN IF EXISTS decided_at;
DROP INDEX IF EXISTS pipeline_runs_claimable;
CREATE INDEX pipeline_runs_claimable ON pipeline_runs (status, lease_expires_at)
  WHERE status IN ('pending', 'running');
ALTER TABLE pipeline_runs
  DROP COLUMN IF EXISTS wake_at, DROP COLUMN IF EXISTS cancel_requested_at,
  DROP COLUMN IF EXISTS cancel_requested_by, DROP COLUMN IF EXISTS claims, DROP COLUMN IF EXISTS heartbeat_at;
"""


def upgrade() -> None:
    run_script(UPGRADE_SQL)


def downgrade() -> None:
    run_script(DOWNGRADE_SQL)
