from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from modules.auth.models import User
from modules.device.models import Device
from modules.training.models import TrainingLab
from modules.trust.models import ReadOnlyObservation
from tests.test_training.test_v7a_state_and_reports import _admin_token, _lab, _session, auth_header
from tests.test_trust.test_v7b_trust import _device


@pytest.mark.asyncio
async def test_patrol_preserves_partial_evidence_and_checks_identity(client, test_session_factory):
    token = await _admin_token(test_session_factory, "patrol-owner")
    headers = auth_header(token)
    lab_id = await _lab(client, token)
    device_id = await _device(test_session_factory, hostname="patrol-target")
    other_device_id = await _device(test_session_factory, hostname="patrol-other")
    async with test_session_factory() as db:
        owner = await db.scalar(select(User).where(User.username == "patrol-owner"))
        device = await db.get(Device, device_id)
        lab = await db.get(TrainingLab, lab_id)
        lab.topology_id = device.topology_id
        lab.environment_spec = {"kind": "workflow_demo"}
        row = ReadOnlyObservation(
            device_id=device_id, created_by=owner.id, action_id="interface_brief",
            command="display ip interface brief", mode="sim", status="error", completeness="partial",
            facts={"interfaces": [{"name": "GE0/0/1", "state": "up"}]},
            collected_at=datetime.now(timezone.utc),
        )
        db.add(row)
        await db.flush()
        source_id = row.id
        await db.commit()

    session_id = await _session(client, token, lab_id)
    workspace = f"/api/v1/training/sessions/{session_id}/workspace"
    reference = {"kind": "observation", "source_id": source_id, "device_id": device_id,
                 "interface": "GE0/0/1", "revision": 0}
    assert (await client.post(f"{workspace}/references", headers=headers,
                              json={**reference, "device_id": other_device_id})).status_code == 422
    assert (await client.post(f"{workspace}/references", headers=headers,
                              json={**reference, "interface": "GE0/0/2"})).status_code == 422
    other_token = await _admin_token(test_session_factory)
    assert (await client.post(f"{workspace}/references", headers=auth_header(other_token),
                              json=reference)).status_code == 404

    saved = await client.post(f"{workspace}/references", headers=headers, json=reference)
    assert saved.status_code == 200, saved.text
    summary, = saved.json()["references"]
    assert summary["address"] is None and summary["state"] == "up" and summary["completeness"] == "partial"
    repeated = await client.post(f"{workspace}/references", headers=headers, json=reference)
    assert repeated.json() == saved.json()

    draft = {"notes": "User interpretation", "steps": [], "revision": 0}
    assert (await client.put(workspace, headers=headers, json=draft)).status_code == 409
    latest = await client.put(workspace, headers=headers, json={**draft, "revision": 1})
    assert latest.json()["notes"] == draft["notes"]
    assert latest.json()["references"] == [summary]
    exported = await client.get(f"/api/v1/training/sessions/{session_id}/export?format=markdown", headers=headers)
    assert exported.status_code == 200
    assert "GE0/0/1" in exported.text and "部分采集" in exported.text
    await client.post(f"/api/v1/training/sessions/{session_id}/complete", headers=headers)
    assert (await client.post(f"{workspace}/references", headers=headers, json=reference)).status_code == 409
    assert (await client.get(workspace, headers=headers)).json()["references"] == [summary]
