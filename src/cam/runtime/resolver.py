"""AgentResolver: turn ``name@label`` into a ResolvedAgent tree, with effective MCP tools."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from cam.db import models as m
from cam.db.engine import Database
from cam.errors import CamError, NotFoundError, ValidationFailedError
from cam.mcp.scoping import ToolScope
from cam.refs import parse_ref
from cam.registry.tools import ToolRegistry
from cam.runtime.resolved import ResolvedAgent, ResolvedMcp, ResolvedSkill, ResolvedSubAgent, ResolvedTool
from cam.services._common import application_id


class RunPreconditionError(CamError):
    """The agent cannot run right now (for example, a required MCP tool was revoked)."""


class AgentResolver:
    def __init__(self, db: Database, application: str, registry: ToolRegistry) -> None:
        self._db = db
        self._app = application
        self._registry = registry

    async def resolve(self, ref: str) -> ResolvedAgent:
        r = parse_ref(ref)
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            agent = await s.scalar(
                select(m.Agent).where(
                    m.Agent.application_id == app_id, m.Agent.name == r.name, m.Agent.archived_at.is_(None)
                )
            )
            if agent is None:
                raise NotFoundError("agent", r.name)
            if r.version is not None:
                av = await s.scalar(
                    select(m.AgentVersion).where(
                        m.AgentVersion.agent_id == agent.id, m.AgentVersion.version == r.version
                    )
                )
                if av is None:
                    raise NotFoundError("agent version", str(r))
            else:
                lbl = await s.scalar(
                    select(m.AgentLabel).where(
                        m.AgentLabel.agent_id == agent.id, m.AgentLabel.label == r.label
                    )
                )
                if lbl is None:
                    raise NotFoundError("agent label", str(r), f"agent {r.name!r} has no label {r.label!r}")
                av = await s.get_one(m.AgentVersion, lbl.agent_version_id)
            if av.status != "published":
                raise ValidationFailedError(
                    f"run {ref}", [f"version {av.version} is {av.status}; publish it first"]
                )

            children = []
            for sub in av.subagents:
                cv = await self._child_version(s, sub)
                child = await self._build(s, app_id, sub.child_agent, cv, children=())
                desc = sub.description_override or cv.description
                children.append(ResolvedSubAgent(agent=child, infer=sub.infer, description=desc))
            return await self._build(s, app_id, agent, av, children=tuple(children))

    async def _child_version(self, s: AsyncSession, sub: m.AgentVersionSubagent) -> m.AgentVersion:
        if sub.child_version_id is not None:
            return await s.get_one(m.AgentVersion, sub.child_version_id)
        lbl = await s.scalar(
            select(m.AgentLabel).where(
                m.AgentLabel.agent_id == sub.child_agent_id, m.AgentLabel.label == sub.child_label
            )
        )
        if lbl is None:
            raise RunPreconditionError(
                f"sub-agent {sub.child_agent.name}@{sub.child_label} has no such label"
            )
        return await s.get_one(m.AgentVersion, lbl.agent_version_id)

    async def _build(
        self,
        s: AsyncSession,
        app_id: uuid.UUID,
        agent: m.Agent,
        av: m.AgentVersion,
        *,
        children: tuple[ResolvedSubAgent, ...],
    ) -> ResolvedAgent:
        pv = await s.get_one(m.PromptVersion, av.prompt_version_id)
        prompt = await s.get_one(m.Prompt, pv.prompt_id)

        tools = []
        for b in av.tools:
            t = b.tool
            registered = None
            if t.kind == "custom":
                if t.registry_key is None or t.registry_key not in self._registry:
                    raise RunPreconditionError(
                        f"agent {agent.name}: custom tool {t.name!r} is not registered in this process"
                    )
                registered = self._registry.get(t.registry_key)
            tools.append(
                ResolvedTool(
                    name=t.name, kind=t.kind, description=t.description, parameters_schema=t.parameters_schema,
                    registered=registered, skip_permission=t.skip_permission,
                    overrides_built_in=t.overrides_built_in, defer=t.defer,
                )
            )  # fmt: skip

        mcp = []
        for bm in av.mcp_servers:
            srv = bm.server
            if not srv.enabled:
                raise RunPreconditionError(f"agent {agent.name}: MCP server {srv.name!r} is disabled")
            statuses = await ToolScope.allowed_names(s, app_id, srv.id)
            effective, dropped = [], {}
            for mt in bm.tools:
                st = statuses.get(mt.tool_name, "removed")
                if st == "allowed":
                    effective.append(mt.tool_name)
                else:
                    dropped[mt.tool_name] = st
                    if mt.required:
                        raise RunPreconditionError(
                            f"agent {agent.name}: required MCP tool {srv.name}-{mt.tool_name} is {st}"
                        )
            mcp.append(
                ResolvedMcp(
                    server_id=srv.id, name=srv.name, transport=srv.transport, command=srv.command,
                    args=tuple(srv.args), cwd=srv.cwd, url=srv.url, env=dict(srv.env), headers=dict(srv.headers),
                    timeout_ms=srv.timeout_ms, requires_auth=srv.requires_auth, tools=tuple(effective),
                    dropped=dropped, config_hash=srv.config_hash,
                )
            )  # fmt: skip

        skills = []
        for bs in av.skills:
            sv = await s.get_one(m.SkillVersion, bs.skill_version_id)
            skills.append(ResolvedSkill(bs.skill.name, sv.version, sv.id, sv.content_hash))

        return ResolvedAgent(
            application_id=app_id, agent_id=agent.id, version_id=av.id, version=av.version, name=agent.name,
            display_name=av.display_name or agent.name, description=av.description, model=av.model,
            reasoning_effort=av.reasoning_effort, prompt_name=prompt.name, prompt_version=pv.version,
            prompt_template=pv.template, prompt_mode=pv.system_message_mode, variables_schema=pv.variables_schema,
            tools=tuple(tools), mcp=tuple(mcp), skills=tuple(skills), output_schema=av.output_schema,
            session_options=av.session_options, permission_policy=av.permission_policy,
            provider_ref=av.provider_ref, content_hash=av.content_hash or "", children=children,
        )  # fmt: skip
