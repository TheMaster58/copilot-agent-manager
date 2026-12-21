"""Agents: drafts, validated publishing, labels and rollback."""

from __future__ import annotations

import builtins
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from cam.db import models as m
from cam.db.engine import Database
from cam.errors import CamError, NotFoundError, ValidationFailedError
from cam.hashing import content_hash
from cam.mcp.scoping import ToolScope
from cam.refs import check_label, parse_ref
from cam.registry.tools import ToolRegistry
from cam.services._common import application_id, next_version, record_label_move, template_problems
from cam.services.prompts import resolve_prompt_version
from cam.services.skills import resolve_skill_version
from cam.specs import AgentSpec
from cam.views import AgentSummary, AgentVersionInfo, McpBindingInfo, SubAgentInfo


class AgentService:
    def __init__(
        self,
        db: Database,
        application: str,
        *,
        registry: ToolRegistry | None = None,
        allowed_models: Iterable[str] = (),
    ) -> None:
        self._db = db
        self._app = application
        self._registry = registry
        self._allowed_models = frozenset(allowed_models)

    # -- drafts -------------------------------------------------------------
    async def save_draft(self, spec: AgentSpec, *, actor: str | None = None) -> AgentVersionInfo:
        """Create or replace the agent's draft version. Refs are resolved and pinned now."""
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            problems: list[str] = []

            prompt_version_id: uuid.UUID | None = None
            try:
                _, pv = await resolve_prompt_version(s, app_id, spec.prompt)
                prompt_version_id = pv.id
            except CamError as exc:
                problems.append(f"prompt {spec.prompt!r}: {exc}")

            tools: list[m.Tool] = []
            for name in dict.fromkeys(spec.tools):
                t = await s.scalar(select(m.Tool).where(m.Tool.application_id == app_id, m.Tool.name == name))
                if t is None:
                    problems.append(f"tool {name!r} is not registered for application {self._app!r}")
                else:
                    tools.append(t)

            skills: list[tuple[str, m.Skill, m.SkillVersion]] = []
            for ref in dict.fromkeys(spec.skills):
                try:
                    sk, sv = await resolve_skill_version(s, app_id, ref)
                    skills.append((ref, sk, sv))
                except CamError as exc:
                    problems.append(f"skill {ref!r}: {exc}")

            children: list[tuple[int, m.Agent, Any]] = []
            seen: set[str] = set()
            for pos, sub in enumerate(spec.subagents):
                sub_ref = parse_ref(sub.agent)
                if sub_ref.name == spec.name:
                    problems.append("an agent cannot be its own sub-agent")
                    continue
                if sub_ref.name in seen:
                    problems.append(f"sub-agent {sub_ref.name!r} is listed twice")
                    continue
                seen.add(sub_ref.name)
                child = await s.scalar(
                    select(m.Agent).where(m.Agent.application_id == app_id, m.Agent.name == sub_ref.name)
                )
                if child is None:
                    problems.append(f"sub-agent {sub_ref.name!r} does not exist in application {self._app!r}")
                    continue
                children.append((pos, child, sub))

            mcp_rows: list[tuple[m.McpServer, list[str], set[str]]] = []
            for binding in spec.mcp_servers:
                srv = await s.scalar(select(m.McpServer).where(m.McpServer.name == binding.server))
                if srv is None:
                    problems.append(f"MCP server {binding.server!r} does not exist")
                    continue
                grant = await s.get(m.ApplicationMcpServer, (app_id, srv.id))
                if grant is None or not grant.enabled:
                    problems.append(
                        f"MCP server {binding.server!r} is not available to application {self._app!r}"
                    )
                    continue
                if any(r[0].id == srv.id for r in mcp_rows):
                    problems.append(f"MCP server {binding.server!r} is listed twice")
                    continue
                mcp_rows.append((srv, list(dict.fromkeys(binding.tools)), set(binding.required)))

            if spec.output_schema is not None:
                problems.extend(_schema_problems(spec.output_schema))
            if problems:
                raise ValidationFailedError(f"agent {spec.name!r} draft", problems)
            assert prompt_version_id is not None

            await s.execute(
                insert(m.Agent)
                .values(
                    application_id=app_id,
                    name=spec.name,
                    description=spec.description,
                    display_name=spec.display_name,
                )
                .on_conflict_do_nothing(index_elements=["application_id", "name"])
            )
            agent = await s.scalar(
                select(m.Agent)
                .where(m.Agent.application_id == app_id, m.Agent.name == spec.name)
                .with_for_update()
            )
            assert agent is not None
            agent.description = spec.description
            agent.display_name = spec.display_name

            draft = await s.scalar(
                select(m.AgentVersion).where(
                    m.AgentVersion.agent_id == agent.id, m.AgentVersion.status == "draft"
                )
            )
            if draft is not None:
                number = draft.version
                await s.delete(draft)
                await s.flush()
            else:
                number = await next_version(s, m.AgentVersion.version, m.AgentVersion.agent_id, agent.id)

            av = m.AgentVersion(
                agent_id=agent.id,
                version=number,
                status="draft",
                description=spec.description,
                display_name=spec.display_name,
                model=spec.model,
                reasoning_effort=spec.reasoning_effort,
                prompt_ref=spec.prompt,
                prompt_version_id=prompt_version_id,
                output_schema=spec.output_schema,
                session_options=spec.session_options.model_dump(),
                permission_policy=spec.permission_policy.model_dump(),
                provider_ref=spec.provider_ref,
                change_note=spec.change_note,
                created_by=actor,
                tools=[m.AgentVersionTool(tool_id=t.id) for t in tools],
                skills=[
                    m.AgentVersionSkill(skill_id=sk.id, skill_ref=ref, skill_version_id=sv.id)
                    for ref, sk, sv in skills
                ],
                mcp_servers=[
                    m.AgentVersionMcpServer(
                        mcp_server_id=srv.id,
                        tools=[
                            m.AgentVersionMcpTool(mcp_server_id=srv.id, tool_name=t, required=t in required)
                            for t in tools
                        ],
                    )
                    for srv, tools, required in mcp_rows
                ],
                subagents=[
                    m.AgentVersionSubagent(
                        child_agent_id=child.id,
                        child_version_id=None,
                        child_label=parse_ref(sub.agent).label,
                        infer=sub.infer,
                        description_override=sub.description_override,
                        position=pos,
                    )
                    for pos, child, sub in children
                ],
            )
            # A pinned child version is resolved to its id now.
            for row, (_, child, sub) in zip(av.subagents, children, strict=True):
                pin = parse_ref(sub.agent)
                if pin.version is not None:
                    cv = await s.scalar(
                        select(m.AgentVersion).where(
                            m.AgentVersion.agent_id == child.id, m.AgentVersion.version == pin.version
                        )
                    )
                    if cv is None:
                        raise ValidationFailedError(
                            f"agent {spec.name!r} draft", [f"sub-agent {sub.agent!r} does not exist"]
                        )
                    row.child_version_id, row.child_label = cv.id, None
            s.add(av)
            await s.flush()
            # Reload so relationships (tool, skill, child agent) are populated for the read model.
            fresh = await s.scalar(
                select(m.AgentVersion)
                .where(m.AgentVersion.id == av.id)
                .execution_options(populate_existing=True)
            )
            assert fresh is not None
            return await self._info(s, agent, fresh)

    # -- publishing ---------------------------------------------------------
    async def publish(
        self,
        name: str,
        *,
        version: int | None = None,
        label: str | None = None,
        actor: str | None = None,
        reason: str | None = None,
    ) -> AgentVersionInfo:
        """Validate and freeze the draft (or ``version``). Optionally move ``label`` to it.

        If the draft is identical to the latest published version, the draft is
        dropped and that version is returned with ``reused=True``.
        """
        if label is not None:
            check_label(label)
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            agent = await self._agent(s, app_id, name, lock=True)
            if version is None:
                av = await s.scalar(
                    select(m.AgentVersion).where(
                        m.AgentVersion.agent_id == agent.id, m.AgentVersion.status == "draft"
                    )
                )
                if av is None:
                    raise NotFoundError("draft", name, "save a draft first")
            else:
                av = await self._version(s, agent, version)
            if av.status != "draft":
                if av.status != "published":
                    raise ValidationFailedError(f"agent {name}:{av.version}", [f"version is {av.status}"])
                if label is not None:
                    await self._move_label(s, agent, label, av, actor, reason)
                return await self._info(s, agent, av)

            # Re-resolve label refs so the version pins what the labels point at now.
            _, pv = await resolve_prompt_version(s, app_id, av.prompt_ref)
            av.prompt_version_id = pv.id
            for b in av.skills:
                _, sv = await resolve_skill_version(s, app_id, b.skill_ref)
                b.skill_version_id = sv.id
            await s.flush()

            mcp_problems = await self._pin_mcp_tools(s, app_id, av)
            problems, child_pins = await self._publish_problems(s, app_id, agent, av, pv)
            problems = mcp_problems + problems
            if problems:
                raise ValidationFailedError(f"agent {name}:{av.version}", problems)

            digest = content_hash(self._hash_input(av, child_pins))
            latest = await s.scalar(
                select(m.AgentVersion)
                .where(m.AgentVersion.agent_id == agent.id, m.AgentVersion.status == "published")
                .order_by(m.AgentVersion.version.desc())
                .limit(1)
            )
            if latest is not None and latest.content_hash == digest:
                await s.delete(av)
                await s.flush()
                if label is not None:
                    await self._move_label(s, agent, label, latest, actor, reason)
                info = await self._info(s, agent, latest)
                return _replace(info, reused=True)

            av.content_hash = digest
            av.status = "published"
            av.published_at = datetime.now(UTC)
            await s.flush()
            if label is not None:
                await self._move_label(s, agent, label, av, actor, reason)
            return await self._info(s, agent, av)

    async def _publish_problems(
        self, s: AsyncSession, app_id: uuid.UUID, agent: m.Agent, av: m.AgentVersion, pv: m.PromptVersion
    ) -> tuple[list[str], dict[str, str]]:
        problems: list[str] = []
        if self._allowed_models and av.model not in self._allowed_models:
            problems.append(f"model {av.model!r} is not in the allowed list {sorted(self._allowed_models)}")
        for b in av.tools:
            if not b.tool.enabled:
                problems.append(f"tool {b.tool.name!r} is disabled")
            if (
                b.tool.kind == "custom"
                and self._registry is not None
                and b.tool.registry_key not in self._registry
            ):
                problems.append(f"custom tool {b.tool.name!r} is not registered in this process")
        problems.extend(
            f"prompt {av.prompt_ref!r}: {p}" for p in template_problems(pv.template, pv.variables_schema)
        )
        if av.output_schema is not None:
            problems.extend(_schema_problems(av.output_schema))

        child_pins: dict[str, str] = {}
        for sub in av.subagents:
            child = sub.child_agent
            ref = (
                f"{child.name}:{sub.child_version_id}"
                if sub.child_version_id
                else f"{child.name}@{sub.child_label}"
            )
            try:
                cv = await self._resolve_child(s, child, sub)
            except NotFoundError as exc:
                problems.append(f"sub-agent {ref}: {exc}")
                continue
            if cv.status != "published":
                problems.append(f"sub-agent {child.name} version {cv.version} is {cv.status}, not published")
            if cv.subagents:
                problems.append(
                    f"sub-agent {child.name} v{cv.version} has its own sub-agents; only one level is supported "
                    "inside a session (use a pipeline step instead)"
                )
            if not (sub.description_override or cv.description).strip():
                problems.append(f"sub-agent {child.name} has an empty description")
            child_pins[child.name] = (
                f"pinned:{cv.content_hash}" if sub.child_version_id else f"label:{sub.child_label}"
            )
        return problems, child_pins

    @staticmethod
    def _hash_input(av: m.AgentVersion, child_pins: dict[str, str]) -> dict[str, Any]:
        return {
            "description": av.description,
            "display_name": av.display_name,
            "model": av.model,
            "reasoning_effort": av.reasoning_effort,
            "prompt_version_id": str(av.prompt_version_id),
            "output_schema": av.output_schema,
            "session_options": av.session_options,
            "permission_policy": av.permission_policy,
            "provider_ref": av.provider_ref,
            "tools": sorted(b.tool.name for b in av.tools),
            "mcp": sorted(
                (
                    b.server.name,
                    sorted(t.tool_name for t in b.tools),
                    sorted(t.tool_name for t in b.tools if t.required),
                )
                for b in av.mcp_servers
            ),
            "skills": sorted((b.skill.name, str(b.skill_version_id)) for b in av.skills),
            "subagents": [
                {
                    "agent": sub.child_agent.name,
                    "ref": child_pins.get(sub.child_agent.name),
                    "infer": sub.infer,
                    "description_override": sub.description_override,
                }
                for sub in av.subagents
            ],
        }

    # -- labels ---------------------------------------------------------------
    async def set_label(
        self, name: str, label: str, *, version: int, actor: str | None = None, reason: str | None = None
    ) -> AgentVersionInfo:
        check_label(label)
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            agent = await self._agent(s, app_id, name, lock=True)
            av = await self._version(s, agent, version)
            if av.status != "published":
                raise ValidationFailedError(
                    f"label {label!r} on {name}:{version}",
                    [f"version is {av.status}; only published versions take labels"],
                )
            await self._move_label(s, agent, label, av, actor, reason)
            return await self._info(s, agent, av)

    async def deprecate(self, name: str, *, version: int) -> AgentVersionInfo:
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            agent = await self._agent(s, app_id, name, lock=True)
            av = await self._version(s, agent, version)
            labelled = await s.scalar(
                select(func.count()).select_from(m.AgentLabel).where(m.AgentLabel.agent_version_id == av.id)
            )
            if labelled:
                raise ValidationFailedError(
                    f"deprecate {name}:{version}", ["a label still points at this version; move it first"]
                )
            av.status = "deprecated"
            await s.flush()
            return await self._info(s, agent, av)

    async def label_history(self, name: str) -> builtins.list[dict[str, Any]]:
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            agent = await self._agent(s, app_id, name)
            rows = await s.scalars(
                select(m.LabelHistory)
                .where(m.LabelHistory.entity == "agent", m.LabelHistory.entity_id == agent.id)
                .order_by(m.LabelHistory.moved_at.desc(), m.LabelHistory.id.desc())
            )
            versions = {
                v.id: v.version
                for v in await s.scalars(select(m.AgentVersion).where(m.AgentVersion.agent_id == agent.id))
            }
            return [
                {
                    "label": r.label,
                    "from_version": versions.get(r.from_version_id) if r.from_version_id else None,
                    "to_version": versions.get(r.to_version_id),
                    "moved_by": r.moved_by,
                    "reason": r.reason,
                    "moved_at": r.moved_at,
                }
                for r in rows
            ]

    # -- reads ----------------------------------------------------------------
    async def get(self, ref: str) -> AgentVersionInfo:
        """``name`` (prod label), ``name@label``, ``name:version``, or ``name:draft`` via :meth:`draft`."""
        r = parse_ref(ref)
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            agent = await self._agent(s, app_id, r.name)
            if r.version is not None:
                av = await self._version(s, agent, r.version)
            else:
                lbl = await s.scalar(
                    select(m.AgentLabel).where(
                        m.AgentLabel.agent_id == agent.id, m.AgentLabel.label == r.label
                    )
                )
                if lbl is None:
                    raise NotFoundError("agent label", str(r), f"agent {r.name!r} has no label {r.label!r}")
                av = await s.get_one(m.AgentVersion, lbl.agent_version_id)
            return await self._info(s, agent, av)

    async def draft(self, name: str) -> AgentVersionInfo | None:
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            agent = await self._agent(s, app_id, name)
            av = await s.scalar(
                select(m.AgentVersion).where(
                    m.AgentVersion.agent_id == agent.id, m.AgentVersion.status == "draft"
                )
            )
            return await self._info(s, agent, av) if av else None

    async def versions(self, name: str) -> list[AgentVersionInfo]:
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            agent = await self._agent(s, app_id, name)
            rows = await s.scalars(
                select(m.AgentVersion)
                .where(m.AgentVersion.agent_id == agent.id)
                .order_by(m.AgentVersion.version)
            )
            return [await self._info(s, agent, av) for av in rows]

    async def list(self) -> list[AgentSummary]:
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            agents = await s.scalars(
                select(m.Agent)
                .where(m.Agent.application_id == app_id, m.Agent.archived_at.is_(None))
                .order_by(m.Agent.name)
            )
            out = []
            for a in agents:
                latest = await s.scalar(
                    select(m.AgentVersion)
                    .where(m.AgentVersion.agent_id == a.id)
                    .order_by(m.AgentVersion.version.desc())
                    .limit(1)
                )
                labels = await s.execute(
                    select(m.AgentLabel.label, m.AgentVersion.version)
                    .join(m.AgentVersion, m.AgentVersion.id == m.AgentLabel.agent_version_id)
                    .where(m.AgentLabel.agent_id == a.id)
                )
                out.append(
                    AgentSummary(
                        name=a.name,
                        description=a.description,
                        latest_version=latest.version if latest else None,
                        latest_status=latest.status if latest else None,
                        labels={lbl: v for lbl, v in labels},
                    )
                )
            return out

    async def diff(self, name: str, a: int, b: int) -> dict[str, tuple[Any, Any]]:
        """Fields that differ between two versions: ``{field: (value_in_a, value_in_b)}``."""
        va, vb = await self.get(f"{name}:{a}"), await self.get(f"{name}:{b}")
        fields = (
            "description", "model", "reasoning_effort", "prompt", "prompt_version", "tools", "mcp",
            "skills", "subagents", "output_schema",
        )  # fmt: skip
        return {f: (getattr(va, f), getattr(vb, f)) for f in fields if getattr(va, f) != getattr(vb, f)}

    async def archive(self, name: str) -> None:
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
            agent = await self._agent(s, app_id, name, lock=True)
            await s.execute(delete(m.AgentLabel).where(m.AgentLabel.agent_id == agent.id))
            agent.archived_at = datetime.now(UTC)

    async def mcp_access(self, ref: str) -> dict[str, dict[str, str]]:
        """For each MCP server an agent version binds: ``{tool: status}`` right now.

        Only tools whose status is ``allowed`` would be given to a session.
        """
        info = await self.get(ref)
        async with self._db.transaction() as s:
            app_id = await application_id(s, self._app)
        return await ToolScope(self._db).effective(info.id, app_id)

    async def _pin_mcp_tools(
        self, s: AsyncSession, app_id: uuid.UUID, av: m.AgentVersion
    ) -> builtins.list[str]:
        """Expand ['*'] to what the application allows now, then check every pinned tool."""
        problems: builtins.list[str] = []
        for b in av.mcp_servers:
            statuses = await ToolScope.allowed_names(s, app_id, b.mcp_server_id)
            names = [t.tool_name for t in b.tools]
            if names == ["*"]:
                b.tools.clear()
                await s.flush()
                allowed = sorted(n for n, st in statuses.items() if st == "allowed")
                if not allowed:
                    problems.append(
                        f"MCP server {b.server.name!r}: the application allows no tools, so '*' is empty"
                    )
                b.tools.extend(
                    m.AgentVersionMcpTool(mcp_server_id=b.mcp_server_id, tool_name=n, required=False)
                    for n in allowed
                )
                await s.flush()
                continue
            for t in b.tools:
                status = statuses.get(t.tool_name, "unknown")
                if status != "allowed":
                    hint = {
                        "unknown": "the server does not expose it (run discovery?)",
                        "removed": "the server no longer exposes it",
                        "not_granted": "the server is not available to this application",
                        "denied": "the application denies it",
                        "not_allowed": "the application has not allowed it",
                        "needs_review": "it is new or its schema changed since it was approved; approve it",
                        "above_ceiling": "it is above the ceiling a platform admin set for this application",
                    }.get(status, status)
                    problems.append(f"MCP tool {b.server.name}-{t.tool_name}: {status} ({hint})")
            if b.server.requires_auth:
                bound = await s.scalar(
                    select(m.McpServerAuth.id)
                    .where(
                        m.McpServerAuth.mcp_server_id == b.mcp_server_id,
                        (m.McpServerAuth.application_id == app_id) | m.McpServerAuth.application_id.is_(None),
                    )
                    .limit(1)
                )
                if bound is None:
                    problems.append(f"MCP server {b.server.name!r} needs a credential and none is bound")
        return problems

    # -- internals --------------------------------------------------------------
    async def _agent(self, s: AsyncSession, app_id: uuid.UUID, name: str, *, lock: bool = False) -> m.Agent:
        q = select(m.Agent).where(
            m.Agent.application_id == app_id, m.Agent.name == name, m.Agent.archived_at.is_(None)
        )
        agent = await s.scalar(q.with_for_update() if lock else q)
        if agent is None:
            raise NotFoundError("agent", name)
        return agent

    async def _version(self, s: AsyncSession, agent: m.Agent, version: int) -> m.AgentVersion:
        av = await s.scalar(
            select(m.AgentVersion).where(
                m.AgentVersion.agent_id == agent.id, m.AgentVersion.version == version
            )
        )
        if av is None:
            raise NotFoundError("agent version", f"{agent.name}:{version}")
        return av

    async def _resolve_child(
        self, s: AsyncSession, child: m.Agent, sub: m.AgentVersionSubagent
    ) -> m.AgentVersion:
        if sub.child_version_id is not None:
            return await s.get_one(m.AgentVersion, sub.child_version_id)
        lbl = await s.scalar(
            select(m.AgentLabel).where(
                m.AgentLabel.agent_id == child.id, m.AgentLabel.label == sub.child_label
            )
        )
        if lbl is None:
            raise NotFoundError("agent label", f"{child.name}@{sub.child_label}")
        return await s.get_one(m.AgentVersion, lbl.agent_version_id)

    async def _move_label(
        self,
        s: AsyncSession,
        agent: m.Agent,
        label: str,
        av: m.AgentVersion,
        actor: str | None,
        reason: str | None,
    ) -> None:
        current = await s.scalar(
            select(m.AgentLabel)
            .where(m.AgentLabel.agent_id == agent.id, m.AgentLabel.label == label)
            .with_for_update()
        )
        previous = current.agent_version_id if current else None
        if current is None:
            s.add(m.AgentLabel(agent_id=agent.id, label=label, agent_version_id=av.id))
        else:
            current.agent_version_id = av.id
        await record_label_move(
            s,
            entity="agent",
            entity_id=agent.id,
            label=label,
            from_version_id=previous,
            to_version_id=av.id,
            actor=actor,
            reason=reason,
        )
        await s.flush()

    async def _info(self, s: AsyncSession, agent: m.Agent, av: m.AgentVersion) -> AgentVersionInfo:
        pv = await s.get_one(m.PromptVersion, av.prompt_version_id)
        prompt = await s.get_one(m.Prompt, pv.prompt_id)
        skills = []
        for b in av.skills:
            sv = await s.get_one(m.SkillVersion, b.skill_version_id)
            skills.append((b.skill.name, sv.version))
        subs = []
        for sub in av.subagents:
            pinned = None
            if sub.child_version_id is not None:
                pinned = (await s.get_one(m.AgentVersion, sub.child_version_id)).version
            subs.append(
                SubAgentInfo(
                    agent=sub.child_agent.name,
                    pinned_version=pinned,
                    label=sub.child_label,
                    infer=sub.infer,
                    description_override=sub.description_override,
                )
            )
        mcp = tuple(
            McpBindingInfo(
                server=b.server.name,
                tools=tuple(t.tool_name for t in b.tools),
                required=tuple(t.tool_name for t in b.tools if t.required),
            )
            for b in sorted(av.mcp_servers, key=lambda b: b.server.name)
        )
        labels = await s.scalars(select(m.AgentLabel.label).where(m.AgentLabel.agent_version_id == av.id))
        return AgentVersionInfo(
            agent=agent.name,
            version=av.version,
            id=av.id,
            status=av.status,
            description=av.description,
            model=av.model,
            reasoning_effort=av.reasoning_effort,
            prompt_ref=av.prompt_ref,
            prompt=prompt.name,
            prompt_version=pv.version,
            tools=tuple(sorted(b.tool.name for b in av.tools)),
            skills=tuple(sorted(skills)),
            subagents=tuple(subs),
            output_schema=av.output_schema,
            content_hash=av.content_hash,
            created_at=av.created_at,
            published_at=av.published_at,
            labels=tuple(sorted(labels)),
            mcp=mcp,
        )


def _schema_problems(schema: dict[str, Any]) -> list[str]:
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        return [f"output_schema is not valid JSON Schema: {exc.message}"]
    return []


def _replace(info: AgentVersionInfo, **changes: Any) -> AgentVersionInfo:
    from dataclasses import replace

    return replace(info, **changes)
