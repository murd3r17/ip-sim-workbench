"""Owner-scoped recovery of database-only submissions, never device execution."""
import hashlib
import json

from fastapi import HTTPException
from sqlalchemy import select

from core.redaction import redact_payload
from .models import DeployBatch, DeployBatchSubmission, DeployTask


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def scope(actor):
    return digest({key: actor.get(key) for key in ("user_id", "role", "token_version")})


async def recover(db, key, actor, *, input_hash=None):
    row = await db.get(DeployBatchSubmission, (actor["user_id"], key), populate_existing=True)
    if row is None:
        raise HTTPException(404, "提交记录不存在；尚不能据此判断另一个在途请求是否完成")
    if row.authorization_scope != scope(actor):
        raise HTTPException(409 if input_hash else 403, "权限已变化，不能复用原提交；请核对已有配置批次")
    if input_hash and row.input_hash != input_hash:
        raise HTTPException(409, "此提交编号已用于不同内容，请先查询原提交结果")
    batch = await db.get(DeployBatch, row.batch_id) if row.batch_id else None
    if batch is None or batch.operator_id != actor["user_id"]:
        raise HTTPException(409, "原提交结果不完整，需要管理员核对；不会重复创建")
    tasks = (await db.execute(select(DeployTask).where(DeployTask.batch_id == batch.id).order_by(DeployTask.id))).scalars().all()
    if not tasks or any(task.operator_id != actor["user_id"] for task in tasks):
        raise HTTPException(409, "原批次记录不完整，需要管理员核对；不会重复创建")
    return redact_payload({"id": batch.id, "name": batch.name, "source": batch.source,
                           "idempotency_key": key, "replayed": True,
                           "items": [{"id": task.id, "device_id": task.device_id,
                                      "config_content": task.config_content, "status": task.status.value} for task in tasks]})
