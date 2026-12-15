"""Phase 4: pipelines, their versions and steps, pipeline runs and step runs.

Revision ID: 0004_pipelines
Revises: 0003_runs
Create Date: 2026-12-13
"""

from __future__ import annotations

from cam.db.sqlexec import run_script

revision = "0004_pipelines"
down_revision = "0003_runs"
branch_labels = None
depends_on = None

UPGRADE_SQL = r"""
SET LOCAL search_path = agent_manager;

-- 'router' and 'approval' are reserved for Phase 5; the spec refuses them until then.
CREATE TYPE step_type AS ENUM ('agent', 'parallel', 'transform', 'router', 'approval');
CREATE TYPE step_status AS ENUM ('running', 'waiting', 'succeeded', 'failed', 'skipped', 'cancelled');

CREATE TABLE pipelines (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  application_id uuid NOT NULL REFERENCES applications ON DELETE CASCADE,
  name           text NOT NULL CHECK (name ~ '^[a-z][a-z0-9-]{0,63}$'),
  description    text,
  created_at     timestamptz NOT NULL DEFAULT now(),
  archived_at    timestamptz,
  UNIQUE (application_id, name)
);

CREATE TABLE pipeline_versions (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  pipeline_id     uuid NOT NULL REFERENCES pipelines ON DELETE CASCADE,
  version         int  NOT NULL CHECK (version > 0),
  status          version_status NOT NULL DEFAULT 'draft',
  description     text,
  input_schema    jsonb NOT NULL DEFAULT '{"type": "object"}',
  output_expr     text,                         -- Jinja2 expression over input and steps; NULL = leaf outputs
  max_concurrency smallint NOT NULL DEFAULT 4 CHECK (max_concurrency BETWEEN 1 AND 64),
  content_hash    char(64),
  change_note     text,
  created_by      text,
  created_at      timestamptz NOT NULL DEFAULT now(),
  published_at    timestamptz,
  UNIQUE (pipeline_id, version),
  UNIQUE (id, pipeline_id),
  CHECK (status = 'draft' OR (content_hash IS NOT NULL AND published_at IS NOT NULL))
);
CREATE UNIQUE INDEX pipeline_versions_one_draft ON pipeline_versions (pipeline_id) WHERE status = 'draft';

CREATE TABLE pipeline_steps (
  pipeline_version_id uuid NOT NULL REFERENCES pipeline_versions ON DELETE CASCADE,
  key            text NOT NULL CHECK (key ~ '^[a-z][a-z0-9_]{0,63}$'),
  position       smallint NOT NULL,
  type           step_type NOT NULL,
  agent_ref      text,                          -- agent steps: name, name@label or name:version
  entry_agent    text,
  input_template text NOT NULL DEFAULT '',
  vars           jsonb NOT NULL DEFAULT '{}',   -- prompt variable -> Jinja2 expression
  output_schema  jsonb,
  depends_on     text[] NOT NULL DEFAULT '{}',
  when_expr      text,
  config         jsonb NOT NULL DEFAULT '{}',
  retry          jsonb NOT NULL DEFAULT '{}',
  timeout_s      int CHECK (timeout_s > 0),
  PRIMARY KEY (pipeline_version_id, key),
  CHECK ((type IN ('agent', 'parallel')) = (agent_ref IS NOT NULL))
);

CREATE TABLE pipeline_labels (
  pipeline_id         uuid NOT NULL REFERENCES pipelines ON DELETE CASCADE,
  label               text NOT NULL CHECK (label ~ '^[a-z][a-z0-9_-]{0,31}$'),
  pipeline_version_id uuid NOT NULL,
  updated_at          timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (pipeline_id, label),
  FOREIGN KEY (pipeline_version_id, pipeline_id) REFERENCES pipeline_versions (id, pipeline_id)
);

CREATE FUNCTION pipeline_version_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF OLD.status = 'draft' THEN
    RETURN NEW;
  END IF;
  IF (to_jsonb(NEW) - 'status') IS DISTINCT FROM (to_jsonb(OLD) - 'status') THEN
    RAISE EXCEPTION 'cam: pipeline version % is % and cannot be changed', OLD.version, OLD.status
      USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.status = 'draft' THEN
    RAISE EXCEPTION 'cam: a % pipeline version cannot go back to draft', OLD.status
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER pipeline_versions_guard BEFORE UPDATE ON pipeline_versions
  FOR EACH ROW EXECUTE FUNCTION pipeline_version_guard();

CREATE FUNCTION pipeline_step_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  vid uuid := CASE WHEN TG_OP = 'DELETE' THEN OLD.pipeline_version_id ELSE NEW.pipeline_version_id END;
  parent_status agent_manager.version_status;
BEGIN
  SELECT status INTO parent_status FROM agent_manager.pipeline_versions WHERE id = vid;
  IF parent_status IS NOT NULL AND parent_status <> 'draft' THEN
    RAISE EXCEPTION 'cam: steps of a % pipeline version cannot be changed', parent_status
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
END $$;
CREATE TRIGGER pipeline_steps_guard BEFORE INSERT OR UPDATE OR DELETE ON pipeline_steps
  FOR EACH ROW EXECUTE FUNCTION pipeline_step_guard();

CREATE FUNCTION pipeline_label_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  target_status agent_manager.version_status;
BEGIN
  SELECT status INTO target_status FROM agent_manager.pipeline_versions WHERE id = NEW.pipeline_version_id;
  IF target_status IS DISTINCT FROM 'published' THEN
    RAISE EXCEPTION 'cam: label % can only point at a published version (target is %)', NEW.label, target_status
      USING ERRCODE = 'check_violation';
  END IF;
  NEW.updated_at := now();
  RETURN NEW;
END $$;
CREATE TRIGGER pipeline_labels_guard BEFORE INSERT OR UPDATE ON pipeline_labels
  FOR EACH ROW EXECUTE FUNCTION pipeline_label_guard();
CREATE TRIGGER pipeline_labels_notify AFTER INSERT OR UPDATE ON pipeline_labels
  FOR EACH ROW EXECUTE FUNCTION notify_label_moved();

-- Runs ----------------------------------------------------------------------
CREATE TABLE pipeline_runs (
  id                  uuid PRIMARY KEY,
  application_id      uuid NOT NULL REFERENCES applications ON DELETE CASCADE,
  pipeline_version_id uuid NOT NULL REFERENCES pipeline_versions,
  status              run_status NOT NULL DEFAULT 'pending',
  input               jsonb NOT NULL,
  output              jsonb,
  error               jsonb,
  correlation_id      text,
  tenant_id           text,
  requested_by        text,
  lease_owner         text,                     -- used by workers (Phase 5)
  lease_expires_at    timestamptz,
  created_at          timestamptz NOT NULL DEFAULT now(),
  started_at          timestamptz,
  finished_at         timestamptz
);
CREATE INDEX pipeline_runs_app_created ON pipeline_runs (application_id, created_at DESC);
CREATE INDEX pipeline_runs_claimable ON pipeline_runs (status, lease_expires_at)
  WHERE status IN ('pending', 'running');

CREATE TABLE step_runs (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  pipeline_run_id uuid NOT NULL REFERENCES pipeline_runs ON DELETE CASCADE,
  step_key        text NOT NULL,
  attempt         smallint NOT NULL DEFAULT 1 CHECK (attempt > 0),
  status          step_status NOT NULL,
  input           jsonb,
  output          jsonb,
  error           jsonb,
  started_at      timestamptz NOT NULL DEFAULT now(),
  finished_at     timestamptz,
  UNIQUE (pipeline_run_id, step_key, attempt)
);

ALTER TABLE agent_runs
  ADD CONSTRAINT agent_runs_step_run_fk FOREIGN KEY (step_run_id) REFERENCES step_runs ON DELETE SET NULL,
  ADD COLUMN step_item int;                     -- index of the item in a parallel step
CREATE INDEX agent_runs_step_run ON agent_runs (step_run_id) WHERE step_run_id IS NOT NULL;
"""

DOWNGRADE_SQL = r"""
SET LOCAL search_path = agent_manager;
DROP INDEX IF EXISTS agent_runs_step_run;
ALTER TABLE agent_runs DROP CONSTRAINT IF EXISTS agent_runs_step_run_fk, DROP COLUMN IF EXISTS step_item;
DROP TABLE IF EXISTS step_runs, pipeline_runs, pipeline_labels, pipeline_steps, pipeline_versions, pipelines CASCADE;
DROP FUNCTION IF EXISTS pipeline_version_guard(), pipeline_step_guard(), pipeline_label_guard();
DROP TYPE IF EXISTS step_status, step_type;
"""


def upgrade() -> None:
    run_script(UPGRADE_SQL)


def downgrade() -> None:
    run_script(DOWNGRADE_SQL)
