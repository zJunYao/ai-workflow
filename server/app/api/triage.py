from fastapi import APIRouter, HTTPException, Query, Request, Response
from sqlalchemy import func, select

from ..db.models import Asset, now
from ..schemas import Adopt, Bucket, BulkReview, Review
from ..workflow.engine import latest
from .batches import get_batch

router = APIRouter(prefix='/api/batches/{batch_id}', tags=['图文审核'])


def get_asset(session, batch_id, asset_id):
    asset = session.get(Asset, asset_id)
    if not asset or asset.batch_id != batch_id:
        raise HTTPException(404, '图片不存在。')
    return asset


def editable(session, batch):
    if latest(session, batch.id, 'S6'):
        raise HTTPException(409, '回流质检已开始，外发图片清单已锁定。')
    if not ((batch.current_stage == 'S3' and batch.status == 'WAITING_APPROVAL') or
            (batch.current_stage == 'S4' and batch.status == 'FAILED') or batch.status == 'WAITING_EXTERNAL'):
        raise HTTPException(409, '该批次当前不能编辑审图结果。')


def bucket_filter(bucket):
    return (Asset.ai_category.in_(['UNCERTAIN', 'EFFECT_NEED_FOLLOWUP']) if bucket == 'UNCERTAIN'
            else Asset.ai_category == bucket)


def filtered(batch_id, module, effects_only):
    filters = [Asset.batch_id == batch_id]
    if module:
        filters.append(Asset.module_name == module)
    if effects_only:
        filters.append(Asset.is_effect_risk.is_(True))
    return filters


@router.get('/assets')
def assets(batch_id: str, request: Request, bucket: Bucket = 'UNCERTAIN', module: str | None = None,
           effects_only: bool = False, page: int = Query(1, ge=1, le=100000), size: int = Query(24, ge=1, le=100)):
    with request.app.state.db.read() as session:
        batch = get_batch(session, batch_id)
        filters = filtered(batch_id, module, effects_only)
        counts = dict(session.execute(select(Asset.ai_category, func.count()).where(*filters)
                                     .group_by(Asset.ai_category)).all())
        counts['UNCERTAIN'] = counts.get('UNCERTAIN', 0) + counts.pop('EFFECT_NEED_FOLLOWUP', 0)
        rows = session.scalars(select(Asset).where(*filters, bucket_filter(bucket)).order_by(
            Asset.module_name, Asset.rel_path).offset((page - 1) * size).limit(size))
        pending = session.scalar(select(func.count()).select_from(Asset).where(
            Asset.batch_id == batch_id, Asset.human_decision == 'PENDING'))
        return {'items': [row.view() for row in rows], 'total': counts.get(bucket, 0), 'counts': counts,
                'pending': pending, 'modules': list(batch.version_ranges_json)}


def apply_review(asset, body, *, after_package=False):
    if 'human_decision' in body.model_fields_set:
        if body.human_decision is None or (after_package and body.human_decision == 'PENDING'):
            raise HTTPException(422, '请输入有效的人工决策。')
        if asset.may_be_removed and body.human_decision in {'KEEP', 'PENDING'}:
            raise HTTPException(409, '此图片可能已被移除，不能直接重新纳入外发包。')
        asset.human_decision = body.human_decision
    for field in ('human_final_text', 'highlight_hint'):
        if field in body.model_fields_set:
            setattr(asset, field, getattr(body, field))
    asset.reviewer, asset.reviewed_at = body.reviewer, now()


@router.post('/assets/review')
def bulk(batch_id: str, body: BulkReview, request: Request):
    with request.app.state.db.write() as session:
        batch = get_batch(session, batch_id)
        editable(session, batch)
        ids = set(body.asset_ids)
        rows = list(session.scalars(select(Asset).where(Asset.batch_id == batch_id, Asset.id.in_(ids))))
        if len(rows) != len(ids):
            raise HTTPException(404, '批量决策包含其他批次或不存在的图片。')
        for row in rows:
            apply_review(row, body, after_package=batch.current_stage != 'S3')
        return {'updated': len(rows)}


@router.post('/assets/adopt')
def adopt(batch_id: str, body: Adopt, request: Request):
    with request.app.state.db.write() as session:
        editable(session, get_batch(session, batch_id))
        rows = list(session.scalars(select(Asset).where(*filtered(batch_id, body.module, body.effects_only),
            bucket_filter(body.bucket), Asset.human_decision == 'PENDING')))
        decision = 'KEEP' if body.bucket == 'NEED_TRANSLATE' else 'DROP'
        for row in rows:
            apply_review(row, Review(reviewer=body.reviewer, human_decision=decision))
        return {'updated': len(rows)}


@router.patch('/assets/{asset_id}')
def review(batch_id: str, asset_id: str, body: Review, request: Request):
    with request.app.state.db.write() as session:
        batch = get_batch(session, batch_id)
        editable(session, batch)
        row = get_asset(session, batch_id, asset_id)
        apply_review(row, body, after_package=batch.current_stage != 'S3')
        return row.view()


@router.get('/assets/{asset_id}/preview')
async def preview(batch_id: str, asset_id: str, request: Request, thumb: bool = True):
    with request.app.state.db.read() as session:
        batch, asset = get_batch(session, batch_id), get_asset(session, batch_id, asset_id)
        identity = (batch.project_id, batch.batch_code, asset.module_name, asset.rel_path)
    data = await request.app.state.runner.preview(*identity, thumb)
    return Response(data, media_type='image/png', headers={'Cache-Control': 'private, no-store',
                                                          'X-Content-Type-Options': 'nosniff'})
