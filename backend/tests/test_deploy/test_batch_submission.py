"""Batch creation has database effects only: retries never create another batch."""
import asyncio
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from core.database import Base
from core.security import create_access_token
from modules.auth.models import AuditLog
from modules.deploy.models import DeployBatch, DeployTask
from modules.deploy.service import DeployService
from tests.test_deploy.test_cancel_task import _seed


@pytest_asyncio.fixture
async def batches(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'batches.db').as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        owner, other, _, device, _ = await _seed(db, with_lock=False)
        actor = {"user_id": owner.id, "username": owner.username, "role": "user", "token_version": 0}
        args = dict(name="original", description=None, source="manual", planned_at=None,
                    items=[SimpleNamespace(device_id=device.id, config_content="sysname Test", template_id=None)],
                    engine="netmiko", operator_id=owner.id, actor=actor, idempotency_key="batch-request-123")
    yield factory, args, other.id
    await engine.dispose()


@pytest.mark.asyncio
async def test_lost_commit_response_retries_original_once(batches, monkeypatch):
    factory, args, _ = batches
    async with factory() as db:
        commit = db.commit
        async def lost_response():
            await commit()
            raise ConnectionError("synthetic connection lost after commit")
        monkeypatch.setattr(db, "commit", lost_response)
        with pytest.raises(ConnectionError):
            await DeployService.create_batch(db, **args)
    async with factory() as db:
        result = await DeployService.create_batch(db, **args)
        assert result["replayed"] is True
        recovered = await DeployService.recover_batch(db, args["idempotency_key"], args["actor"])
        assert recovered["id"] == result["id"]
        assert await db.scalar(select(func.count()).select_from(DeployBatch)) == 1
        assert await db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == "deploy_task_created")) == 1


@pytest.mark.asyncio
async def test_concurrent_same_request_is_atomic(batches):
    factory, args, _ = batches
    async def submit():
        async with factory() as db:
            return await DeployService.create_batch(db, **args)
    results = await asyncio.gather(*(submit() for _ in range(5)))
    assert len({r["id"] for r in results}) == 1
    assert sum(not r["replayed"] for r in results) == 1
    async with factory() as db:
        assert await db.scalar(select(func.count()).select_from(DeployBatch)) == 1
        assert await db.scalar(select(func.count()).select_from(DeployTask).where(DeployTask.batch_id.is_not(None))) == 1


@pytest.mark.asyncio
async def test_key_cannot_change_input_or_authority(batches):
    from fastapi import HTTPException
    factory, args, other_id = batches
    async with factory() as db:
        created = await DeployService.create_batch(db, **args)
        for altered in ({**args, "name": "different"}, {**args, "actor": {**args["actor"], "token_version": 1}}):
            with pytest.raises(HTTPException) as raised:
                await DeployService.create_batch(db, **altered)
            assert raised.value.status_code == 409
        with pytest.raises(HTTPException) as raised:
            await DeployService.recover_batch(db, args["idempotency_key"], {**args["actor"], "user_id": other_id})
        assert raised.value.status_code == 404
        with pytest.raises(HTTPException) as raised:
            await DeployService.recover_batch(db, args["idempotency_key"], {**args["actor"], "role": "admin"})
        assert raised.value.status_code == 403
        separate = await DeployService.create_batch(db, **{**args, "operator_id": other_id, "actor": {**args["actor"], "user_id": other_id}})
        assert separate["id"] != created["id"]


@pytest.mark.asyncio
async def test_validation_and_audit_failure_leave_no_reservation(batches, monkeypatch):
    factory, args, _ = batches
    async with factory() as db:
        with pytest.raises(ValueError):
            await DeployService.create_batch(db, **{**args, "items": [SimpleNamespace(device_id=999999, config_content="sysname Test", template_id=None)]})
        async def fail_audit(*_a, **_kw):
            raise RuntimeError("audit unavailable")
        with monkeypatch.context() as patch:
            patch.setattr("modules.deploy.service.AuditService.log", fail_audit)
            with pytest.raises(RuntimeError):
                await DeployService.create_batch(db, **args)
        assert await db.scalar(select(func.count()).select_from(DeployBatch)) == 0
        result = await DeployService.create_batch(db, **args)
        assert result["replayed"] is False


@pytest.mark.asyncio
async def test_cancellation_rolls_back_receipt_and_completed_tasks_are_not_recreated(batches, monkeypatch):
    from modules.deploy.models import DeployStatus
    factory, args, _ = batches
    async with factory() as db:
        async def cancelled(*_a, **_kw):
            raise asyncio.CancelledError()
        with monkeypatch.context() as patch:
            patch.setattr("modules.deploy.service.AuditService.log", cancelled)
            with pytest.raises(asyncio.CancelledError):
                await DeployService.create_batch(db, **args)
        result = await DeployService.create_batch(db, **args)
        task = await db.get(DeployTask, result["items"][0]["id"])
        task.status = DeployStatus.CANCELLED
        await db.commit()
        retry = await DeployService.create_batch(db, **args)
        assert retry["id"] == result["id"] and retry["items"][0]["status"] == "cancelled"
        assert await db.scalar(select(func.count()).select_from(DeployBatch)) == 1


@pytest.mark.asyncio
async def test_api_recovery_is_owner_scoped_and_redacted(client, test_session_factory):
    async with test_session_factory() as db:
        owner, other, _, device, _ = await _seed(db, with_lock=False)
        header = lambda user: {"Authorization": "Bearer " + create_access_token(user.id, user.username, "user")}
        first, second = header(owner), header(other)
        body = {"name": "test", "idempotency_key": "api-retry-123", "items": [{"device_id": device.id, "config_content": "sysname Test"}]}
    created = await client.post("/api/v1/deploy/batches", json=body, headers=first)
    assert created.status_code == 200
    retry = await client.post("/api/v1/deploy/batches", json=body, headers=first)
    assert retry.status_code == 200 and retry.json()["replayed"] is True
    assert retry.json()["id"] == created.json()["id"]
    path = "/api/v1/deploy/batch-submissions/api-retry-123"
    assert (await client.get(path, headers=second)).status_code == 404
    response = await client.get(path, headers=first)
    assert response.status_code == 200 and response.json()["id"] == created.json()["id"]
    async with test_session_factory() as db:
        task = await db.get(DeployTask, created.json()["items"][0]["id"])
        task.config_content = "password cipher synthetic-private-marker"
        await db.commit()
    assert "synthetic-private-marker" not in (await client.get(path, headers=first)).text
    assert (await client.post("/api/v1/deploy/batches", json={**body, "name": "edited"}, headers=first)).status_code == 409
    assert (await client.post("/api/v1/deploy/batches", json={**body, "idempotency_key": " "}, headers=first)).status_code == 422
