"""Phase 6: tenant Copilot tokens, telemetry, KMS key providers, key rotation and retention."""

from __future__ import annotations

import base64
import json
import os
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import SecretStr
from sqlalchemy import select, text

from cam import AgentManager, CamSettings, LocalKeyring, ToolRegistry, generate_key
from cam.crypto.keys import KeyError_
from cam.crypto.kms import AwsKmsKeys, AzureKeyVaultKeys, VaultTransitKeys, key_provider_from_settings
from cam.crypto.vault import CredentialVault
from cam.db import models as m
from cam.db.engine import Database
from cam.errors import NotAuthorizedError, ValidationFailedError
from cam.services.maintenance import MaintenanceService, partition_name
from cam.specs import CredentialSpec
from cam.testing.fakes import FakeCopilotClient, FakeSession

from .crash_worker import make_script, make_transforms, setup

FP_KEY = secrets.token_bytes(32)


def use_fake(am: AgentManager, script: Any) -> FakeCopilotClient:
    fake = FakeCopilotClient(script)
    am.clients._factory = lambda: fake
    am.clients._client = None
    return fake


# -- tenant Copilot tokens ---------------------------------------------------------------------
async def test_each_tenant_runs_on_its_own_copilot_token(admin_am: AgentManager, tmp_path: Path) -> None:
    am = admin_am
    await setup(am)
    for name, token in [
        ("copilot-default", "ghu_default_token_1234"),
        ("copilot-acme", "ghu_acme_token_5678"),
    ]:
        await am.admin.put_credential(CredentialSpec(name=f"{name}-{am.application_name}", kind="bearer",
                                                     secret={"token": token}))  # fmt: skip
    default, acme = f"copilot-default-{am.application_name}", f"copilot-acme-{am.application_name}"

    async def leaky(session: FakeSession, prompt: str) -> str:
        token = (session.kwargs.get("github") or {}).get("token", "none")
        session.emit("assistant.message", {"content": f"my token is {token}"})
        return f"token={token}"

    fake = use_fake(am, leaky)
    no_binding = await am.run_agent("crash-agent", "hi", tenant_id="acme")
    assert "github" not in fake.sessions[-1].kwargs  # nothing bound and no process token in tests

    await am.admin.bind_copilot_token(am.application_name, default)
    await am.admin.bind_copilot_token(am.application_name, acme, tenant_id="acme")
    r_acme = await am.run_agent("crash-agent", "hi", tenant_id="acme")
    r_other = await am.run_agent("crash-agent", "hi", tenant_id="globex")
    assert fake.sessions[-2].kwargs["github"]["token"] == "ghu_acme_token_5678"
    assert fake.sessions[-1].kwargs["github"]["token"] == "ghu_default_token_1234"
    assert no_binding.ok and r_acme.ok and r_other.ok

    # The token never reaches a stored row: events, outputs and the run snapshot are scrubbed.
    async with am.db.transaction() as s:
        events = [
            e.payload
            for e in await s.scalars(select(m.RunEvent).where(m.RunEvent.agent_run_id == r_acme.run_id))
        ]
        row = await s.get_one(m.AgentRun, r_acme.run_id)
    stored = json.dumps(events) + json.dumps(row.resolved_spec) + str(row.output_text)
    assert "ghu_acme_token_5678" not in stored
    assert row.resolved_spec["credentials"]["copilot"].startswith("tenant:")

    listed = await am.admin.copilot_tokens(am.application_name)
    assert {(b.tenant_id, b.credential) for b in listed} == {(None, default), ("acme", acme)}
    assert await am.admin.unbind_copilot_token(am.application_name, tenant_id="acme")
    await am.run_agent("crash-agent", "hi", tenant_id="acme")
    assert fake.sessions[-1].kwargs["github"]["token"] == "ghu_default_token_1234"

    basic = CredentialSpec(name=f"basic-{am.application_name}", kind="basic", secret={"password": "pw-123456"},
                           public_meta={"username": "u"})  # fmt: skip
    await am.admin.put_credential(basic)
    with pytest.raises(ValidationFailedError, match="bearer"):
        await am.admin.bind_copilot_token(am.application_name, f"basic-{am.application_name}")
    am.actor = "nobody@example.com"
    with pytest.raises(NotAuthorizedError):
        await am.admin.bind_copilot_token(am.application_name, default)


# -- telemetry ------------------------------------------------------------------------------------
@pytest.fixture(scope="module")
def otel() -> Any:
    from opentelemetry import metrics, trace
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter, reader = InMemorySpanExporter(), InMemoryMetricReader()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    metrics.set_meter_provider(MeterProvider(metric_readers=[reader]))
    return exporter, reader


async def test_spans_nest_and_metrics_count(am: AgentManager, tmp_path: Path, otel: Any) -> None:
    exporter, reader = otel
    exporter.clear()
    marker = tmp_path / "m"
    marker.mkdir()
    await setup(am)
    base = make_script(marker, None)

    async def script(session: FakeSession, prompt: str) -> str:
        if prompt == "SLOW":  # one step uses a sub-agent that calls a tool
            sub = session.start_subagent("helper")
            session.emit("tool.execution_start", {"tool_call_id": "t1", "tool_name": "grep"}, agent_id=sub)
            session.emit("tool.execution_complete", {"tool_call_id": "t1", "success": True}, agent_id=sub)
            session.finish_subagent(sub, "helper")
        return await base(session, prompt)

    use_fake(am, script)
    am.pipelines._engine._transforms = make_transforms(marker)
    result = await am.pipelines.run("crashy", {}, tenant_id="acme")
    assert result.ok

    spans = exporter.get_finished_spans()
    by_id = {s.context.span_id: s for s in spans}
    names = [s.name for s in spans]
    assert names.count("cam.pipeline_run") == 1 and names.count("cam.step_run") == 4
    assert (
        names.count("cam.agent_run") == 5
        and names.count("cam.subagent") == 1
        and names.count("cam.tool_call") == 1
    )

    def parent(sp: Any) -> Any:
        return by_id.get(sp.parent.span_id) if sp.parent else None

    tool = next(s for s in spans if s.name == "cam.tool_call")
    chain = [tool]
    while parent(chain[-1]) is not None:
        chain.append(parent(chain[-1]))
    assert [s.name for s in chain] == ["cam.tool_call", "cam.subagent", "cam.agent_run", "cam.step_run",
                                       "cam.pipeline_run"]  # fmt: skip
    run_span = chain[-1]
    assert (
        run_span.attributes["cam.pipeline"] == "crashy" and run_span.attributes["cam.status"] == "succeeded"
    )
    assert run_span.attributes["cam.tenant"] == "acme"
    agent_span = chain[2]
    assert (
        agent_span.attributes["cam.agent"] == "crash-agent"
        and agent_span.attributes["gen_ai.usage.input_tokens"] == 10
    )
    assert chain[3].attributes["cam.step"] == "slow"
    assert all("SLOW" not in json.dumps(dict(s.attributes or {})) for s in spans)  # no prompts on spans

    data = reader.get_metrics_data()
    points: dict[str, list[Any]] = {}
    for rm in data.resource_metrics:
        for sm in rm.scope_metrics:
            for metric in sm.metrics:
                points.setdefault(metric.name, []).extend(metric.data.data_points)

    def total(name: str, **labels: Any) -> float:
        return sum(
            p.value for p in points.get(name, []) if all(p.attributes.get(k) == v for k, v in labels.items())
        )

    assert total("cam_agent_runs_total", agent="crash-agent", status="succeeded") >= 5
    assert total("cam_pipeline_runs_total", pipeline="crashy", status="succeeded") >= 1
    assert total("cam_pipeline_steps_total", pipeline="crashy", step="fan", status="succeeded") >= 1
    assert total("cam_tool_calls_total", tool="grep", outcome="ok") >= 1
    assert total("cam_tokens_total", agent="crash-agent", direction="input") >= 50
    assert total("cam_sessions_active") == 0
    assert "cam_agent_run_duration_seconds" in points


# -- KMS key providers ---------------------------------------------------------------------------
async def _drill(db: Database, before: Any, after: Any, rotate: Any = None) -> None:
    """Store a credential under ``before``, rotate to ``after``, rekey, and read it back."""
    vault = CredentialVault(db, before, cache_ttl_s=0)
    name = f"drill-{uuid.uuid4().hex[:8]}"
    info = await vault.put(CredentialSpec(name=name, kind="bearer", secret={"token": "tok-abcdef-123"}))
    assert info.kek_id == before.current_kek_id
    assert (await vault.open(info.id))["token"] == "tok-abcdef-123"
    if rotate is not None:
        await rotate()
    rotated = CredentialVault(db, after, cache_ttl_s=0)
    assert (await rotated.open(info.id))["token"] == "tok-abcdef-123"  # the old key still unwraps
    report = await rotated.rekey()
    assert report.moved >= 1 and not [f for f in report.failed if f == name]
    assert (await rotated.info(name)).kek_id == after.current_kek_id != before.current_kek_id
    assert (await rotated.open(info.id))["token"] == "tok-abcdef-123"
    async with db.transaction() as s:
        row = await s.scalar(select(m.Credential).where(m.Credential.name == name))
        assert row is not None and b"tok-abcdef" not in bytes(row.ciphertext)


@pytest.fixture
async def db(dsn: str) -> Any:
    from cam.db import migrate

    await migrate.upgrade(dsn)
    d = Database(dsn)
    yield d
    await d.dispose()


async def test_aws_kms_rotation_drill(db: Database) -> None:
    import boto3
    from moto import mock_aws

    with mock_aws():
        kms = boto3.client("kms", region_name="eu-west-1")
        old = kms.create_key(Description="cam old")["KeyMetadata"]["Arn"]
        new = kms.create_key(Description="cam new")["KeyMetadata"]["Arn"]
        before = AwsKmsKeys([old], fingerprint_key=FP_KEY, client=kms)
        after = AwsKmsKeys([new, old], fingerprint_key=FP_KEY, client=kms)
        wrapped, kid = await before.wrap(b"k" * 32)
        assert kid == f"awskms:{old}" and await before.unwrap(wrapped, kid) == b"k" * 32
        with pytest.raises(KeyError_):
            await before.unwrap(wrapped, f"awskms:{new}")
        await _drill(db, before, after)


class FakeTransit:
    """The slice of hvac's transit API cam uses, with real versioned AES-GCM keys."""

    def __init__(self) -> None:
        self.keys: dict[str, list[bytes]] = {}

    def create(self, name: str) -> None:
        self.keys[name] = [AESGCM.generate_key(bit_length=256)]

    def rotate(self, name: str) -> None:
        self.keys[name].append(AESGCM.generate_key(bit_length=256))

    def read_key(self, name: str, mount_point: str = "transit") -> dict[str, Any]:
        return {"data": {"latest_version": len(self.keys[name])}}

    def encrypt_data(self, name: str, plaintext: str, key_version: int | None = None,
                     mount_point: str = "transit") -> dict[str, Any]:  # fmt: skip
        v = key_version or len(self.keys[name])
        nonce = os.urandom(12)
        ct = AESGCM(self.keys[name][v - 1]).encrypt(nonce, plaintext.encode(), None)
        return {"data": {"ciphertext": f"vault:v{v}:" + base64.b64encode(nonce + ct).decode()}}

    def decrypt_data(self, name: str, ciphertext: str, mount_point: str = "transit") -> dict[str, Any]:
        _, ver, blob = ciphertext.split(":", 2)
        raw = base64.b64decode(blob)
        pt = AESGCM(self.keys[name][int(ver[1:]) - 1]).decrypt(raw[:12], raw[12:], None)
        return {"data": {"plaintext": pt.decode()}}


class FakeHvac:
    def __init__(self) -> None:
        self.transit = FakeTransit()
        self.secrets = type("S", (), {"transit": self.transit})()


async def test_vault_transit_rotation_drill_with_a_fake(db: Database) -> None:
    client = FakeHvac()
    client.transit.create("cam")
    keys = VaultTransitKeys("cam", fingerprint_key=FP_KEY, client=client)
    with pytest.raises(KeyError_, match="not ready"):
        _ = keys.current_kek_id
    await keys.refresh()
    assert keys.current_kek_id == "vault:transit/cam:v1"
    before = VaultTransitKeys("cam", fingerprint_key=FP_KEY, client=client)
    await before.refresh()
    after = VaultTransitKeys("cam", fingerprint_key=FP_KEY, client=client)

    async def rotate() -> None:
        client.transit.rotate("cam")  # `vault write -f transit/keys/cam/rotate`
        await after.refresh()
        assert after.current_kek_id == "vault:transit/cam:v2"

    await _drill(db, before, after, rotate)


@pytest.mark.skipif(not os.environ.get("VAULT_ADDR"), reason="needs a Vault server (CI runs one)")
async def test_vault_transit_rotation_drill_against_real_vault(db: Database) -> None:
    import hvac

    client = hvac.Client(url=os.environ["VAULT_ADDR"], token=os.environ.get("VAULT_TOKEN", "root"))
    if "transit/" not in client.sys.list_mounted_secrets_engines()["data"]:
        client.sys.enable_secrets_engine("transit")
    name = f"cam-{uuid.uuid4().hex[:6]}"
    client.secrets.transit.create_key(name=name)
    before = VaultTransitKeys(name, fingerprint_key=FP_KEY, client=client)
    await before.refresh()
    after = VaultTransitKeys(name, fingerprint_key=FP_KEY, client=client)

    async def rotate() -> None:
        client.secrets.transit.rotate_key(name=name)
        await after.refresh()
        assert after.current_kek_id.endswith(":v2")

    await _drill(db, before, after, rotate)


class FakeAzureCrypto:
    """azure.keyvault.keys.crypto.CryptographyClient's wrap/unwrap, with a real RSA key."""

    def __init__(self, key: rsa.RSAPrivateKey) -> None:
        self._key = key
        self._pad = padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)

    def wrap_key(self, algorithm: Any, key: bytes) -> Any:
        assert "oaep" in str(algorithm).lower().replace("-", "_") or str(algorithm) == "RSA-OAEP-256"
        return type("R", (), {"encrypted_key": self._key.public_key().encrypt(key, self._pad)})()

    def unwrap_key(self, algorithm: Any, encrypted_key: bytes) -> Any:
        return type("R", (), {"key": self._key.decrypt(encrypted_key, self._pad)})()


async def test_azure_key_vault_rotation_drill_with_a_fake(db: Database) -> None:
    keys = {f"https://kv.example.vault.azure.net/keys/cam/{v}": rsa.generate_private_key(65537, 2048)
            for v in ("v1", "v2")}  # fmt: skip
    urls = list(keys)

    def factory(url: str) -> FakeAzureCrypto:
        return FakeAzureCrypto(keys[url])

    before = AzureKeyVaultKeys([urls[0]], fingerprint_key=FP_KEY, client_factory=factory)
    after = AzureKeyVaultKeys([urls[1], urls[0]], fingerprint_key=FP_KEY, client_factory=factory)
    await _drill(db, before, after)


def test_provider_from_settings() -> None:
    from moto import mock_aws

    fp = base64.b64encode(FP_KEY).decode()
    assert isinstance(key_provider_from_settings(CamSettings(dsn="x", master_keys=SecretStr(f"v1:{generate_key()}"))),
                      LocalKeyring)  # fmt: skip
    assert key_provider_from_settings(CamSettings(dsn="x")) is None
    with pytest.raises(KeyError_, match="CAM_FINGERPRINT_KEY"):
        key_provider_from_settings(CamSettings(dsn="x", key_provider="awskms", kms_key_id="k"))
    with mock_aws():
        p = key_provider_from_settings(CamSettings(dsn="x", key_provider="awskms", kms_key_id="arn:a,arn:b",
                                                   kms_region="us-east-1", fingerprint_key=SecretStr(fp)))  # fmt: skip
        assert isinstance(p, AwsKmsKeys) and p.kek_ids() == ["awskms:arn:a", "awskms:arn:b"]
    v = key_provider_from_settings(CamSettings(dsn="x", key_provider="vault", kms_key_id="cam",
                                               vault_addr="http://127.0.0.1:1", fingerprint_key=SecretStr(fp)))  # fmt: skip
    assert isinstance(v, VaultTransitKeys)
    with pytest.raises(KeyError_, match="one Vault transit key"):
        key_provider_from_settings(CamSettings(dsn="x", key_provider="vault", kms_key_id="a,b",
                                               fingerprint_key=SecretStr(fp)))  # fmt: skip


# -- retention -------------------------------------------------------------------------------------
async def test_partitions_and_retention(am: AgentManager, tmp_path: Path) -> None:
    marker = tmp_path / "m"
    marker.mkdir()
    await setup(am)
    use_fake(am, make_script(marker, None))
    am.pipelines._engine._transforms = make_transforms(marker)
    old = await am.pipelines.run("crashy", {})
    new = await am.pipelines.run("crashy", {})
    lone = await am.run_agent("crash-agent", "FIRST")
    svc = MaintenanceService(am.db)

    future = datetime(2031, 1, 1, tzinfo=UTC)
    report = await svc.ensure_partitions(1, now=future)
    names = {p.name for p in await svc.partitions()}
    assert {"run_events_y2031m01", "run_events_y2031m02"} <= names and "run_events_default" in names
    again = await svc.ensure_partitions(1, now=future)
    assert set(again.existing) == set(report.created) | set(report.existing)

    # Backdate one pipeline run and the lone agent run by 60 days.
    async with am.db.transaction() as s:
        old_agents = [r[0] for r in (await s.execute(text(
            "SELECT a.id FROM agent_manager.agent_runs a JOIN agent_manager.step_runs st ON st.id = a.step_run_id "
            "WHERE st.pipeline_run_id = :r"), {"r": old.run_id})).all()]  # fmt: skip
        ids = [*old_agents, lone.run_id]
        await s.execute(text("UPDATE agent_manager.agent_runs SET finished_at = now() - interval '60 days' "
                             "WHERE id = ANY(:ids)"), {"ids": ids})  # fmt: skip
        await s.execute(text("UPDATE agent_manager.pipeline_runs SET finished_at = now() - interval '60 days' "
                             "WHERE id = :r"), {"r": old.run_id})  # fmt: skip
        events_before = await s.scalar(text("SELECT count(*) FROM agent_manager.run_events WHERE agent_run_id = ANY(:ids)"),
                                       {"ids": ids})  # fmt: skip

    dry = await svc.prune(30, application=am.application_name, dry_run=True)
    assert (dry.pipeline_runs, dry.agent_runs, dry.run_events) == (1, len(ids), events_before)
    done = await svc.prune(30, application=am.application_name)
    assert (done.pipeline_runs, done.agent_runs, done.run_events) == (1, len(ids), events_before)
    assert not done.partitions_dropped  # application-scoped prunes never drop shared partitions
    runs = {r.id for r in await am.pipelines.runs.list("crashy")}
    assert runs == {new.run_id}
    assert (await am.pipelines.result(new.run_id)).ok

    # A whole month older than the cutoff is dropped as a partition.
    async with am.db.transaction() as s:
        await s.execute(
            text(
                f'CREATE TABLE agent_manager."{partition_name(datetime(2020, 1, 1, tzinfo=UTC))}" '
                "PARTITION OF agent_manager.run_events FOR VALUES FROM ('2020-01-01') TO ('2020-02-01')"
            )
        )
        await s.execute(text("INSERT INTO agent_manager.run_events (agent_run_id, seq, type, payload, created_at) "
                             "VALUES (gen_random_uuid(), 1, 'x', '{}', '2020-01-15')"))  # fmt: skip
    dropped = await svc.prune(3650, now=datetime(2031, 6, 1, tzinfo=UTC) - timedelta(days=0))
    assert "run_events_y2020m01" in dropped.partitions_dropped
    for name in ("run_events_y2031m01", "run_events_y2031m02"):  # leave the shared test database tidy
        async with am.db.transaction() as s:
            await s.execute(text(f'DROP TABLE IF EXISTS agent_manager."{name}"'))
    assert ToolRegistry
