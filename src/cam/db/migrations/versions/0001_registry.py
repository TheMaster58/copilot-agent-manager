"""Phase 1 registry: applications, prompts, skills, tools, agents, labels.

Revision ID: 0001_registry
Revises:
Create Date: 2026-12-13
"""

from __future__ import annotations

from cam.db.sqlexec import run_script

revision = "0001_registry"
down_revision = None
branch_labels = None
depends_on = None

UPGRADE_SQL = r"""
SET LOCAL search_path = agent_manager;

CREATE TYPE version_status AS ENUM ('draft', 'published', 'deprecated');
CREATE TYPE tool_kind      AS ENUM ('custom', 'builtin');

-- Applications -------------------------------------------------------------
CREATE TABLE applications (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name             text NOT NULL UNIQUE CHECK (name ~ '^[a-z][a-z0-9-]{0,63}$'),
  display_name     text,
  description      text,
  pin_tool_schemas boolean NOT NULL DEFAULT true,
  created_at       timestamptz NOT NULL DEFAULT now(),
  archived_at      timestamptz
);

-- Prompts ------------------------------------------------------------------
CREATE TABLE prompts (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  application_id uuid NOT NULL REFERENCES applications ON DELETE CASCADE,
  name           text NOT NULL CHECK (name ~ '^[a-z][a-z0-9-]{0,63}$'),
  description    text,
  created_at     timestamptz NOT NULL DEFAULT now(),
  UNIQUE (application_id, name)
);
CREATE TABLE prompt_versions (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  prompt_id           uuid NOT NULL REFERENCES prompts ON DELETE CASCADE,
  version             int  NOT NULL CHECK (version > 0),
  template            text NOT NULL,
  variables_schema    jsonb NOT NULL DEFAULT '{}',
  system_message_mode text NOT NULL DEFAULT 'replace'
                      CHECK (system_message_mode IN ('append', 'replace', 'customize')),
  content_hash        char(64) NOT NULL,
  change_note         text,
  created_by          text,
  created_at          timestamptz NOT NULL DEFAULT now(),
  UNIQUE (prompt_id, version),
  UNIQUE (prompt_id, content_hash),
  UNIQUE (id, prompt_id)
);
CREATE TABLE prompt_labels (
  prompt_id         uuid NOT NULL REFERENCES prompts ON DELETE CASCADE,
  label             text NOT NULL CHECK (label ~ '^[a-z][a-z0-9_-]{0,31}$'),
  prompt_version_id uuid NOT NULL,
  updated_at        timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (prompt_id, label),
  FOREIGN KEY (prompt_version_id, prompt_id) REFERENCES prompt_versions (id, prompt_id)
);

-- Skills -------------------------------------------------------------------
CREATE TABLE skills (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  application_id uuid NOT NULL REFERENCES applications ON DELETE CASCADE,
  name           text NOT NULL CHECK (name ~ '^[a-z][a-z0-9-]{0,63}$'),
  description    text,
  created_at     timestamptz NOT NULL DEFAULT now(),
  UNIQUE (application_id, name)
);
CREATE TABLE skill_versions (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  skill_id     uuid NOT NULL REFERENCES skills ON DELETE CASCADE,
  version      int  NOT NULL CHECK (version > 0),
  skill_md     text NOT NULL,
  content_hash char(64) NOT NULL,
  change_note  text,
  created_by   text,
  created_at   timestamptz NOT NULL DEFAULT now(),
  UNIQUE (skill_id, version),
  UNIQUE (skill_id, content_hash),
  UNIQUE (id, skill_id)
);
CREATE TABLE skill_files (
  skill_version_id uuid NOT NULL REFERENCES skill_versions ON DELETE CASCADE,
  path             text  NOT NULL CHECK (path !~ '(^/|(^|/)\.\.(/|$))' AND path <> ''),
  content          bytea NOT NULL,
  sha256           char(64) NOT NULL,
  PRIMARY KEY (skill_version_id, path)
);
CREATE TABLE skill_labels (
  skill_id         uuid NOT NULL REFERENCES skills ON DELETE CASCADE,
  label            text NOT NULL CHECK (label ~ '^[a-z][a-z0-9_-]{0,31}$'),
  skill_version_id uuid NOT NULL,
  updated_at       timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (skill_id, label),
  FOREIGN KEY (skill_version_id, skill_id) REFERENCES skill_versions (id, skill_id)
);

-- Tools --------------------------------------------------------------------
CREATE TABLE tools (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  application_id     uuid NOT NULL REFERENCES applications ON DELETE CASCADE,
  name               text NOT NULL CHECK (name ~ '^[A-Za-z0-9_-]{1,64}$'),
  kind               tool_kind NOT NULL,
  description        text,
  parameters_schema  jsonb,
  registry_key       text,
  skip_permission    boolean NOT NULL DEFAULT false,
  overrides_built_in boolean NOT NULL DEFAULT false,
  defer              text NOT NULL DEFAULT 'auto' CHECK (defer IN ('auto', 'never')),
  enabled            boolean NOT NULL DEFAULT true,
  updated_at         timestamptz NOT NULL DEFAULT now(),
  UNIQUE (application_id, name),
  CHECK (kind = 'builtin' OR registry_key IS NOT NULL)
);

-- Agents -------------------------------------------------------------------
CREATE TABLE agents (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  application_id uuid NOT NULL REFERENCES applications ON DELETE CASCADE,
  name           text NOT NULL CHECK (name ~ '^[a-z][a-z0-9-]{0,63}$'),
  display_name   text,
  description    text NOT NULL,
  created_at     timestamptz NOT NULL DEFAULT now(),
  archived_at    timestamptz,
  UNIQUE (application_id, name)
);
CREATE TABLE agent_versions (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  agent_id          uuid NOT NULL REFERENCES agents ON DELETE CASCADE,
  version           int  NOT NULL CHECK (version > 0),
  status            version_status NOT NULL DEFAULT 'draft',
  description       text NOT NULL CHECK (description <> ''),   -- the SDK picks sub-agents by it, so it is versioned
  display_name      text,
  model             text NOT NULL,
  reasoning_effort  text,
  prompt_ref        text NOT NULL,
  prompt_version_id uuid NOT NULL REFERENCES prompt_versions,
  output_schema     jsonb,
  session_options   jsonb NOT NULL DEFAULT '{}',
  permission_policy jsonb NOT NULL DEFAULT '{"default": "deny"}',
  provider_ref      text,
  content_hash      char(64),
  change_note       text,
  created_by        text,
  created_at        timestamptz NOT NULL DEFAULT now(),
  published_at      timestamptz,
  UNIQUE (agent_id, version),
  UNIQUE (id, agent_id),
  CHECK (status = 'draft' OR (content_hash IS NOT NULL AND published_at IS NOT NULL))
);
CREATE UNIQUE INDEX agent_versions_one_draft ON agent_versions (agent_id) WHERE status = 'draft';

CREATE TABLE agent_version_tools (
  agent_version_id uuid NOT NULL REFERENCES agent_versions ON DELETE CASCADE,
  tool_id          uuid NOT NULL REFERENCES tools,
  PRIMARY KEY (agent_version_id, tool_id)
);
CREATE TABLE agent_version_skills (
  agent_version_id uuid NOT NULL REFERENCES agent_versions ON DELETE CASCADE,
  skill_id         uuid NOT NULL REFERENCES skills,
  skill_ref        text NOT NULL,
  skill_version_id uuid NOT NULL REFERENCES skill_versions,
  PRIMARY KEY (agent_version_id, skill_id)
);
CREATE TABLE agent_version_subagents (
  parent_version_id    uuid NOT NULL REFERENCES agent_versions ON DELETE CASCADE,
  child_agent_id       uuid NOT NULL REFERENCES agents,
  child_version_id     uuid REFERENCES agent_versions,
  child_label          text,
  infer                boolean NOT NULL DEFAULT true,
  description_override text,
  position             smallint NOT NULL DEFAULT 0,
  PRIMARY KEY (parent_version_id, child_agent_id),
  CHECK ((child_version_id IS NULL) <> (child_label IS NULL))
);
CREATE TABLE agent_labels (
  agent_id         uuid NOT NULL REFERENCES agents ON DELETE CASCADE,
  label            text NOT NULL CHECK (label ~ '^[a-z][a-z0-9_-]{0,31}$'),
  agent_version_id uuid NOT NULL,
  updated_at       timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (agent_id, label),
  FOREIGN KEY (agent_version_id, agent_id) REFERENCES agent_versions (id, agent_id)
);

-- Audit --------------------------------------------------------------------
CREATE TABLE label_history (
  id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  entity          text NOT NULL CHECK (entity IN ('prompt', 'skill', 'agent', 'pipeline')),
  entity_id       uuid NOT NULL,
  label           text NOT NULL,
  from_version_id uuid,
  to_version_id   uuid NOT NULL,
  moved_by        text,
  reason          text,
  moved_at        timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX label_history_entity ON label_history (entity, entity_id, moved_at DESC);

-- Immutability -------------------------------------------------------------
CREATE FUNCTION forbid_update() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'cam: % rows are immutable', TG_TABLE_NAME USING ERRCODE = 'check_violation';
END $$;

CREATE TRIGGER prompt_versions_immutable BEFORE UPDATE ON prompt_versions
  FOR EACH ROW EXECUTE FUNCTION forbid_update();
CREATE TRIGGER skill_versions_immutable BEFORE UPDATE ON skill_versions
  FOR EACH ROW EXECUTE FUNCTION forbid_update();
CREATE TRIGGER skill_files_immutable BEFORE UPDATE ON skill_files
  FOR EACH ROW EXECUTE FUNCTION forbid_update();

CREATE FUNCTION agent_version_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF OLD.status = 'draft' THEN
    RETURN NEW;
  END IF;
  IF (to_jsonb(NEW) - 'status') IS DISTINCT FROM (to_jsonb(OLD) - 'status') THEN
    RAISE EXCEPTION 'cam: agent version % is % and cannot be changed', OLD.version, OLD.status
      USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.status = 'draft' THEN
    RAISE EXCEPTION 'cam: a % agent version cannot go back to draft', OLD.status
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER agent_versions_guard BEFORE UPDATE ON agent_versions
  FOR EACH ROW EXECUTE FUNCTION agent_version_guard();

-- Bindings may change only while their agent version is a draft.
CREATE FUNCTION agent_binding_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  row_json jsonb := CASE WHEN TG_OP = 'DELETE' THEN to_jsonb(OLD) ELSE to_jsonb(NEW) END;
  parent_status agent_manager.version_status;
BEGIN
  SELECT status INTO parent_status FROM agent_manager.agent_versions
   WHERE id = (row_json ->> TG_ARGV[0])::uuid;
  IF parent_status IS NOT NULL AND parent_status <> 'draft' THEN
    RAISE EXCEPTION 'cam: bindings of a % agent version cannot be changed', parent_status
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
END $$;
CREATE TRIGGER agent_version_tools_guard BEFORE INSERT OR UPDATE OR DELETE ON agent_version_tools
  FOR EACH ROW EXECUTE FUNCTION agent_binding_guard('agent_version_id');
CREATE TRIGGER agent_version_skills_guard BEFORE INSERT OR UPDATE OR DELETE ON agent_version_skills
  FOR EACH ROW EXECUTE FUNCTION agent_binding_guard('agent_version_id');
CREATE TRIGGER agent_version_subagents_guard BEFORE INSERT OR UPDATE OR DELETE ON agent_version_subagents
  FOR EACH ROW EXECUTE FUNCTION agent_binding_guard('parent_version_id');

-- An agent label may point only at a published version.
CREATE FUNCTION agent_label_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  target_status agent_manager.version_status;
BEGIN
  SELECT status INTO target_status FROM agent_manager.agent_versions WHERE id = NEW.agent_version_id;
  IF target_status IS DISTINCT FROM 'published' THEN
    RAISE EXCEPTION 'cam: label % can only point at a published version (target is %)', NEW.label, target_status
      USING ERRCODE = 'check_violation';
  END IF;
  NEW.updated_at := now();
  RETURN NEW;
END $$;
CREATE TRIGGER agent_labels_guard BEFORE INSERT OR UPDATE ON agent_labels
  FOR EACH ROW EXECUTE FUNCTION agent_label_guard();

-- Tell running processes that a label moved (runtime caches listen in phase 3).
CREATE FUNCTION notify_label_moved() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  PERFORM pg_notify('cam_label_moved', json_build_object('table', TG_TABLE_NAME, 'label', NEW.label)::text);
  RETURN NULL;
END $$;
CREATE TRIGGER prompt_labels_notify AFTER INSERT OR UPDATE ON prompt_labels
  FOR EACH ROW EXECUTE FUNCTION notify_label_moved();
CREATE TRIGGER skill_labels_notify AFTER INSERT OR UPDATE ON skill_labels
  FOR EACH ROW EXECUTE FUNCTION notify_label_moved();
CREATE TRIGGER agent_labels_notify AFTER INSERT OR UPDATE ON agent_labels
  FOR EACH ROW EXECUTE FUNCTION notify_label_moved();
"""

DOWNGRADE_SQL = r"""
SET LOCAL search_path = agent_manager;
DROP TABLE IF EXISTS label_history, agent_labels, agent_version_subagents, agent_version_skills,
  agent_version_tools, agent_versions, agents, tools, skill_labels, skill_files, skill_versions,
  skills, prompt_labels, prompt_versions, prompts, applications CASCADE;
DROP FUNCTION IF EXISTS forbid_update(), agent_version_guard(), agent_binding_guard(),
  agent_label_guard(), notify_label_moved();
DROP TYPE IF EXISTS version_status, tool_kind;
"""


def upgrade() -> None:
    run_script(UPGRADE_SQL)


def downgrade() -> None:
    run_script(DOWNGRADE_SQL)
