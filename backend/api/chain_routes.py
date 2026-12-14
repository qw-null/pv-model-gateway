"""Model chain planning and single-point simulation endpoints."""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from core.model_chain import ChainConfig, ChainError, RunChainRequest, build_chain, execute_chain
from core.registry import registry
from db.database import get_db
from db.inverter import Inverter
from db.models import ModelRecord, ModelRelation
from db.panel import PVPanel

router = APIRouter(prefix="/api/chains", tags=["光伏模型链"])


def _http_error(error):
    status = {"stale_plan": 409, "execution_failed": 502}.get(error.code, 422)
    return HTTPException(status_code=status, detail={
        "code": error.code, "message": str(error), "node": error.node,
        "completed": error.completed,
    })


def _prepare(config, db):
    panel = db.get(PVPanel, config.panel_id)
    if panel is None:
        raise HTTPException(status_code=404, detail="组件不存在，请重新选择")
    inverter = db.get(Inverter, config.inverter_id)
    if inverter is None:
        raise HTTPException(status_code=404, detail="逆变器不存在，请重新选择")

    entries = registry.all()
    records = db.query(ModelRecord.id, ModelRecord.name, ModelRecord.is_active).all()
    active_names = {record.id: record.name for record in records if record.is_active}
    entries = {name: entries[name] for name in active_names.values() if name in entries}

    relations = {}
    if config.use_database_relations:
        names_by_id = {record.id: record.name for record in records}
        for relation in db.query(ModelRelation).filter(
            ModelRelation.relation_type.in_(("depends_on", "conflicts_with"))
        ):
            name = active_names.get(relation.from_model_id)
            target = names_by_id.get(relation.to_model_id)
            if name and target:
                relations.setdefault(name, {}).setdefault(relation.relation_type, []).append(target)
    try:
        return build_chain(config, panel, inverter, entries, relations), entries
    finally:
        db.rollback()


@router.post("/plan", summary="自动生成光伏模型链")
def plan_chain(config: ChainConfig, db: Session = Depends(get_db)):
    try:
        plan, _ = _prepare(config, db)
    except ChainError as exc:
        raise _http_error(exc) from exc
    return {"success": True, "data": plan}


@router.post("/run", summary="试算已生成的光伏模型链")
async def run_chain(request: RunChainRequest, db: Session = Depends(get_db)):
    try:
        plan, entries = await run_in_threadpool(_prepare, request.config, db)
        if plan["plan_id"] != request.plan_id:
            raise ChainError("方案、设备参数或模型已变更，请重新生成方案", code="stale_plan")
        result = await execute_chain(plan, entries)
    except ChainError as exc:
        raise _http_error(exc) from exc
    return {"success": True, "data": result}
