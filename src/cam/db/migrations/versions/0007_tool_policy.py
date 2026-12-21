"""Tool policy fixes: the ceiling binds allow rules, and new or changed tools are held for review.

* ``application_mcp_tools.set_by_admin``: a rule set by a platform admin may go beyond the ceiling
  (an admin override); an owner's allow above the ceiling is refused when written and ignored
  when a session starts (for example after the ceiling was lowered).
* ``application_mcp_servers.new_tools``: ``auto`` (tools the mode covers are enabled when first
  discovered) or ``review`` (every new tool waits for approval).
* ``application_tool_reviews``: the schema each application approved for each tool. A tool the
  application would use is held while its current schema differs from the approved one, however it
  was enabled (by name or by mode). Replaces ``application_mcp_tools.approved_schema_hash``.

Revision ID: 0007_tool_policy
Revises: 0006_hardening
Create Date: 2026-12-21
"""

from __future__ import annotations

from cam.db.sqlexec import run_script

revision = "0007_tool_policy"
down_revision = "0006_hardening"
branch_labels = None
depends_on = None

VIEW_V2 = r"""
CREATE VIEW v_app_mcp_tools AS
SELECT b.*,
       (b.server_enabled AND b.grant_enabled AND b.tool_status = 'active' AND b.wanted
        AND b.review_reason IS NULL) AS allowed,
       (b.wanted AND b.review_reason IS NOT NULL) AS needs_review
FROM (
  SELECT c.*,
         COALESCE(c.rule_effect, c.mode_effect) AS wanted,
         CASE
           WHEN c.approved_schema_hash IS NULL AND c.new_tools = 'review' THEN 'new'
           WHEN c.approved_schema_hash IS NOT NULL AND c.pin_tool_schemas
                AND c.approved_schema_hash <> c.schema_hash THEN 'changed'
         END AS review_reason
  FROM (
    SELECT g.application_id,
           s.id   AS mcp_server_id,
           s.name AS server,
           t.name AS tool,
           t.description,
           t.annotations,
           t.schema_hash,
           t.status AS tool_status,
           s.enabled AS server_enabled,
           g.enabled AS grant_enabled,
           g.mode,
           g.ceiling_mode,
           g.new_tools,
           a.pin_tool_schemas,
           x.allowed AS explicit_allowed,
           COALESCE(x.set_by_admin, false) AS set_by_admin,
           r.approved_schema_hash,
           q.within_ceiling,
           (x.allowed AND NOT x.set_by_admin AND NOT q.within_ceiling) AS above_ceiling,
           (x.allowed AND x.set_by_admin AND NOT q.within_ceiling) AS admin_override,
           CASE WHEN x.allowed IS NULL THEN NULL
                WHEN NOT x.allowed THEN false
                ELSE (x.set_by_admin OR q.within_ceiling) END AS rule_effect,
           CASE g.mode WHEN 'all' THEN true
                       WHEN 'read_only' THEN q.read_only
                       ELSE false END AS mode_effect
    FROM application_mcp_servers g
    JOIN applications a     ON a.id = g.application_id
    JOIN mcp_servers s      ON s.id = g.mcp_server_id
    JOIN mcp_server_tools t ON t.mcp_server_id = s.id
    CROSS JOIN LATERAL (
      SELECT COALESCE((t.annotations ->> 'readOnlyHint')::boolean, false) AS read_only,
             CASE g.ceiling_mode WHEN 'all' THEN true
                                 WHEN 'read_only' THEN COALESCE((t.annotations ->> 'readOnlyHint')::boolean, false)
                                 ELSE false END AS within_ceiling
    ) q
    LEFT JOIN application_mcp_tools x
           ON x.application_id = g.application_id AND x.mcp_server_id = s.id AND x.tool_name = t.name
    LEFT JOIN application_tool_reviews r
           ON r.application_id = g.application_id AND r.mcp_server_id = s.id AND r.tool_name = t.name
  ) c
) b;
"""

UPGRADE_SQL = (
    r"""
SET LOCAL search_path = agent_manager;

ALTER TABLE application_mcp_tools ADD COLUMN set_by_admin boolean NOT NULL DEFAULT false;
-- Rules written so far by someone who is a platform admin now count as admin rules.
UPDATE application_mcp_tools x SET set_by_admin = true
 WHERE EXISTS (SELECT 1 FROM role_bindings rb WHERE rb.principal = x.granted_by AND rb.role = 'platform_admin');

ALTER TABLE application_mcp_servers
  ADD COLUMN new_tools text NOT NULL DEFAULT 'auto' CHECK (new_tools IN ('auto', 'review'));

CREATE TABLE application_tool_reviews (
  application_id       uuid NOT NULL,
  mcp_server_id        uuid NOT NULL,
  tool_name            text NOT NULL,
  approved_schema_hash char(64) NOT NULL,
  approved_by          text,
  approved_at          timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (application_id, mcp_server_id, tool_name),
  FOREIGN KEY (application_id, mcp_server_id)
    REFERENCES application_mcp_servers ON DELETE CASCADE
);

-- Keep the schemas approved by explicit allows (a pending re-approval stays pending) ...
INSERT INTO application_tool_reviews (application_id, mcp_server_id, tool_name, approved_schema_hash, approved_by)
SELECT application_id, mcp_server_id, tool_name, approved_schema_hash, granted_by
  FROM application_mcp_tools WHERE approved_schema_hash IS NOT NULL;
-- ... and take today's schema as the approved one for every other tool, so later changes are noticed.
INSERT INTO application_tool_reviews (application_id, mcp_server_id, tool_name, approved_schema_hash, approved_by)
SELECT g.application_id, t.mcp_server_id, t.name, t.schema_hash, 'migration 0007'
  FROM application_mcp_servers g JOIN mcp_server_tools t ON t.mcp_server_id = g.mcp_server_id
 WHERE t.status = 'active'
ON CONFLICT DO NOTHING;

DROP VIEW v_app_mcp_tools;
ALTER TABLE application_mcp_tools DROP COLUMN approved_schema_hash;
"""
    + VIEW_V2
)

DOWNGRADE_SQL = r"""
SET LOCAL search_path = agent_manager;
DROP VIEW v_app_mcp_tools;
ALTER TABLE application_mcp_tools ADD COLUMN approved_schema_hash char(64);
UPDATE application_mcp_tools x SET approved_schema_hash = r.approved_schema_hash
  FROM application_tool_reviews r
 WHERE x.allowed AND r.application_id = x.application_id AND r.mcp_server_id = x.mcp_server_id
   AND r.tool_name = x.tool_name;
DROP TABLE application_tool_reviews;
ALTER TABLE application_mcp_servers DROP COLUMN new_tools;
ALTER TABLE application_mcp_tools DROP COLUMN set_by_admin;
CREATE VIEW v_app_mcp_tools AS
SELECT g.application_id, s.id AS mcp_server_id, s.name AS server, t.name AS tool, t.description, t.annotations,
       t.schema_hash, t.status AS tool_status, g.mode, x.allowed AS explicit_allowed, x.approved_schema_hash,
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
"""


def upgrade() -> None:
    run_script(UPGRADE_SQL)


def downgrade() -> None:
    run_script(DOWNGRADE_SQL)
