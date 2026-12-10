from typing import Literal

from fastapi import APIRouter, Header, HTTPException, Query, Request
from sqlalchemy import select
from sse_starlette.sse import EventSourceResponse

from ..db.models import ApprovalCard, Batch, StageRun, now, uid
from ..schemas import Approve, BatchCreate, bounds
from ..workflow.engine import add_stage, latest, package_plan
from .projects import get_project

router = APIRouter(prefix='/api/batches', tags=['批次'])


def get_batch(session, batch_id):
    batch = session.get(Batch, batch_id)
    if not batch:
        raise HTTPException(404, '批次不存在。')
    return batch


def active_card(session, batch):
    run = latest(session, batch.id, batch.current_stage)
    if run:
        return session.scalar(select(ApprovalCard).where(ApprovalCard.stage_run_id == run.id,
                                                        ApprovalCard.status == 'PENDING'))


@router.get('')
def batches(request: Request, project_id: str | None = None, limit: int = Query(50, ge=1, le=200),
            offset: int = Query(0, ge=0)):
    with request.app.state.db.read() as session:
        query = select(Batch).order_by(Batch.created_at.desc(), Batch.id.desc()).limit(limit).offset(offset)
        if project_id:
            query = query.where(Batch.project_id == project_id)
        return [row.view() for row in session.scalars(query)]


@router.post('', status_code=201)
def create(body: BatchCreate, request: Request):
    with request.app.state.db.write() as session:
        batch, card = create_plan(session, body)
        return {**batch.view(), 'approval_card': card.view()}


def create_plan(session, body, *, reuse_matching=False):
    project = get_project(session, body.project_id)
    names = {row['name'] for row in project.export_modules_json}
    if body.version_ranges_json.keys() - names:
        raise HTTPException(422, '版本范围含未配置模块。')
    versions = [bounds(value) for value in body.version_ranges_json.values()]
    batch_id = uid()
    code = (f'UI{min(x[0] for x in versions)}-{max(x[1] for x in versions)}' if versions
            else f'TEXT-{batch_id[:12]}')
    existing = session.scalar(select(Batch).where(Batch.project_id == project.id, Batch.batch_code == code))
    if existing:
        if (reuse_matching and existing.workflow_type == body.workflow_type
                and existing.version_ranges_json == body.version_ranges_json):
            return existing, active_card(session, existing)
        raise HTTPException(409, '该项目已有同名 Runner 批次，请使用原批次。')
    batch = Batch(id=batch_id, batch_code=code, status='WAITING_APPROVAL', current_stage='S0', **body.model_dump())
    session.add(batch)
    session.flush()
    plan = add_stage(session, batch, 'S0', 'WAITING_HUMAN', body.model_dump())
    card = ApprovalCard(batch_id=batch_id, stage_run_id=plan.id, card_type='PLAN_CONFIRM', assignee_role='OPS',
                        title='确认导出计划', payload_json=body.model_dump())
    session.add(card)
    session.flush()
    return batch, card


@router.get('/{batch_id}')
def detail(batch_id: str, request: Request):
    with request.app.state.db.read() as session:
        batch = get_batch(session, batch_id)
        runs = session.scalars(select(StageRun).where(StageRun.batch_id == batch_id).order_by(StageRun.stage_key, StageRun.attempt))
        approvals = list(session.scalars(select(ApprovalCard).where(ApprovalCard.batch_id == batch_id)))
        card = active_card(session, batch)
        return {**batch.view(), 'stage_runs': [run.view() for run in runs],
                'approval_cards': [item.view() for item in approvals], 'approval_card': card.view() if card else None}


def start_export(session, batch):
    return add_stage(session, batch, 'S1', 'PENDING', {
        'version_ranges_json': batch.version_ranges_json, 'workflow_type': batch.workflow_type,
    })


@router.post('/{batch_id}/approve', status_code=202)
async def approve(batch_id: str, body: Approve, request: Request):
    with request.app.state.db.write() as session:
        batch = get_batch(session, batch_id)
        card = active_card(session, batch)
        if batch.status != 'WAITING_APPROVAL' or not card or card.id != body.card_id:
            raise HTTPException(409, '审批卡已失效，请刷新批次。')
        stage = session.get(StageRun, card.stage_run_id)
        if stage.stage_key == 'S0':
            action = 'APPROVE_AND_EXPORT'
            next_run = start_export(session, batch)
        elif stage.stage_key == 'S3':
            action = 'APPROVE_AND_FILTER'
            payload = package_plan(session, batch, confirm_pending_by=body.decided_by if body.confirm_pending else None)
            next_run = add_stage(session, batch, 'S4', 'PENDING', payload)
        else:
            raise HTTPException(409, '当前审批不属于 M2。')
        stage.status, stage.finished_at = 'SUCCEEDED', now()
        stage.output_payload = {'decision': action, 'pending_kept': body.confirm_pending if stage.stage_key == 'S3' else False}
        card.status, card.decided_at, card.decided_by = 'APPROVED', now(), body.decided_by
        card.decision_action, card.decision_comment = action, body.decision_comment
        batch.status = 'RUNNING'
        run_id = next_run.id
    request.app.state.workflow.schedule(batch_id)
    return {'stage_run_id': run_id}


@router.post('/{batch_id}/stages/{stage}/rerun', status_code=202)
async def rerun(batch_id: str, stage: Literal['S1', 'S2', 'S4'], request: Request):
    with request.app.state.db.write() as session:
        batch = get_batch(session, batch_id)
        previous = latest(session, batch_id, stage)
        packaging = latest(session, batch_id, 'S4')
        if batch.status == 'RUNNING' or previous is None or int(stage[1:]) > int(batch.current_stage[1:]):
            raise HTTPException(409, '阶段尚未执行、已过期或批次正在执行。')
        if latest(session, batch_id, 'S6'):
            raise HTTPException(409, '此批次已进入回流流程，不能改写已外发清单。')
        if packaging and stage != 'S4':
            raise HTTPException(409, '此批次已开始筛图，Runner 可能已删除图片，只能重跑 S4。')
        card = active_card(session, batch)
        if card:
            card.status = 'EXPIRED'
            old_review = session.get(StageRun, card.stage_run_id)
            old_review.status, old_review.finished_at = 'SKIPPED', now()
        if stage == 'S1':
            row = start_export(session, batch)
        else:
            payload = None
            if stage == 'S4':
                payload = package_plan(session, batch, skip_empty=bool(previous.input_payload.get('no_images')))
            row = add_stage(session, batch, stage, 'PENDING', payload)
        batch.status = 'RUNNING'
        run_id = row.id
    request.app.state.workflow.schedule(batch_id)
    return {'stage_run_id': run_id}


@router.get('/{batch_id}/stages/{run_id}/logs')
async def stream(batch_id: str, run_id: str, request: Request,
                 last_event_id: str = Header('0', pattern=r'^\d{1,18}$'), after: int = Query(0, ge=0, le=10**18-1)):
    with request.app.state.db.read() as session:
        row = session.get(StageRun, run_id)
        if not row or row.batch_id != batch_id:
            raise HTTPException(404, '阶段执行记录不存在。')
    return EventSourceResponse(request.app.state.workflow.logs(run_id, int(last_event_id) or after),
                               ping=15, send_timeout=30, headers={'X-Accel-Buffering': 'no'})
