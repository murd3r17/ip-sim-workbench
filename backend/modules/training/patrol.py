"""Validate and summarize the existing records used in the introductory patrol."""
from fastapi import HTTPException
from sqlalchemy import select

from core.redaction import redact_payload
from core.time_utils import iso_utc
from modules.auth.models import AuditLog
from modules.deploy.models import DeployStatus, DeployTask
from modules.device.models import Device
from modules.training.models import TrainingLab, TrainingSession
from modules.trust.models import ReadOnlyObservation


TASK_ORIGIN = "patrol_task_created"


def patrol_resource(session_id: int) -> str:
    return f"training_session:{session_id}"


async def patrol_session_for_task(db, task: DeployTask) -> int | None:
    resource = await db.scalar(select(AuditLog.resource_type).where(
        AuditLog.module == "deploy", AuditLog.action == TASK_ORIGIN,
        AuditLog.resource_id == str(task.id),
        AuditLog.user_id == task.operator_id,
    ).limit(1))
    scope, _, session_id = (resource or "").partition(":")
    return int(session_id) if scope == "training_session" and session_id.isdecimal() else None


async def patrol_device(db, session_id: int, device_id: int, user: dict):
    session = await db.get(TrainingSession, session_id)
    if not session or session.trainee_id != user["user_id"]:
        raise HTTPException(404, "巡检会话不存在或不属于当前账号")
    if session.status != "in_progress":
        raise HTTPException(409, "巡检已结束，只能回看")
    lab = await db.get(TrainingLab, session.lab_id)
    spec = (session.content_snapshot or {}).get("environment_spec") or (lab.environment_spec if lab else {})
    if not isinstance(spec, dict) or spec.get("kind") != "workflow_demo":
        raise HTTPException(422, "该会话未使用入门巡检流程")
    device = await db.get(Device, device_id)
    if not lab or not device or device.topology_id != lab.topology_id:
        raise HTTPException(422, "设备不在本次巡检的拓扑中，请返回拓扑重新选择")
    return device


async def summarize_reference(db, session_id: int, data, user: dict) -> dict:
    device = await patrol_device(db, session_id, data.device_id, user)
    summary = {"kind": data.kind, "source_id": data.source_id,
               "device_id": device.id, "device_name": device.hostname}
    if data.kind == "observation":
        row = await db.get(ReadOnlyObservation, data.source_id)
        if not row or row.created_by != user["user_id"] or row.device_id != device.id:
            raise HTTPException(404, "观察不存在、不属于当前账号或与设备不符")
        facts = row.facts if isinstance(row.facts, dict) else {}
        matches = [
            item for item in (facts.get("interfaces") or [])
            if isinstance(item, dict) and item.get("name") == data.interface
        ]
        if row.action_id != "interface_brief" or row.completeness not in {"complete", "partial"} or len(matches) != 1:
            raise HTTPException(422, "此记录没有可保存的对应接口行")
        interface = matches[0]
        return redact_payload({
            **summary, "interface": interface["name"], "address": interface.get("address"),
            "state": interface.get("state"), "time": iso_utc(row.collected_at),
            "mode": row.mode, "source": row.source, "completeness": row.completeness,
        })

    if user.get("role") != "admin":
        raise HTTPException(403, "只有管理员可以关联模拟变更")
    if data.interface is not None:
        raise HTTPException(422, "模拟变更引用不带接口")
    task = await db.get(DeployTask, data.source_id)
    if (not task or task.device_id != device.id or task.operator_id != user["user_id"]
            or await patrol_session_for_task(db, task) != session_id):
        raise HTTPException(404, "没有从本次巡检为该设备发起的任务")
    if task.execution_mode != "simulated" or task.status not in {DeployStatus.SUCCESS, DeployStatus.FAILED}:
        raise HTTPException(409, "等待模拟任务产生最终结果后再记录")
    return redact_payload({
        **summary, "mode": task.execution_mode, "time": iso_utc(task.completed_at),
        "result": "no_readback" if task.status == DeployStatus.SUCCESS else "failed",
    })


def reference_identity(item: dict) -> tuple:
    return item.get("kind"), item.get("source_id"), item.get("interface")
