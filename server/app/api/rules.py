import regex
from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ..db.models import ApprovalCard, Project, ProjectRule
from ..schemas import RememberRule, RuleData
from .batches import get_batch
from .triage import get_asset

router = APIRouter(tags=['规则库'])


def rule_values(session, body):
    if not session.get(Project, body.project_id):
        raise HTTPException(404, '规则作用域不存在。')
    if body.match_mode == 'regex':
        try:
            regex.compile(body.pattern)
        except regex.error as exc:
            raise HTTPException(422, '正则表达式无效。') from exc
    return body.model_dump()


def get_rule(session, rule_id):
    row = session.get(ProjectRule, rule_id)
    if not row:
        raise HTTPException(404, '规则不存在。')
    return row


@router.get('/api/rules')
def rules(request: Request, project_id: str | None = None):
    with request.app.state.db.read() as session:
        query = select(ProjectRule).order_by(ProjectRule.created_at.desc(), ProjectRule.id.desc())
        if project_id:
            query = query.where(ProjectRule.project_id == project_id)
        return [row.view() for row in session.scalars(query)]


@router.post('/api/rules', status_code=201)
def create(body: RuleData, request: Request):
    try:
        with request.app.state.db.write() as session:
            row = ProjectRule(**rule_values(session, body))
            session.add(row)
            session.flush()
            return row.view()
    except IntegrityError as exc:
        raise HTTPException(409, '该匹配模式和路径已存在。') from exc


@router.put('/api/rules/{rule_id}')
def update(rule_id: str, body: RuleData, request: Request):
    try:
        with request.app.state.db.write() as session:
            row = get_rule(session, rule_id)
            for key, value in rule_values(session, body).items():
                setattr(row, key, value)
            session.flush()
            return row.view()
    except IntegrityError as exc:
        raise HTTPException(409, '该匹配模式和路径已存在。') from exc


@router.delete('/api/rules/{rule_id}', status_code=204)
def delete(rule_id: str, request: Request):
    with request.app.state.db.write() as session:
        session.delete(get_rule(session, rule_id))


@router.post('/api/batches/{batch_id}/assets/{asset_id}/remember-rule', status_code=201)
def remember(batch_id: str, asset_id: str, body: RememberRule, request: Request):
    with request.app.state.db.write() as session:
        batch, asset = get_batch(session, batch_id), get_asset(session, batch_id, asset_id)
        if (asset.human_decision, asset.ai_category) not in {('DROP', 'NEED_TRANSLATE'), ('KEEP', 'NO_TEXT_DROP')}:
            raise HTTPException(409, '请先保存与 AI 建议相反的人工决策。')
        scope = '_global' if body.scope == 'global' else batch.project_id
        path = asset.rel_path.replace('\\', '/').casefold()
        card = session.scalar(select(ApprovalCard).where(ApprovalCard.batch_id == batch_id,
            ApprovalCard.card_type == 'IMAGE_TRIAGE_CONFIRM', ApprovalCard.status != 'EXPIRED')
            .order_by(ApprovalCard.status.desc()).limit(1))
        if not card:
            raise HTTPException(409, '找不到对应的审图审批卡。')
        row = session.scalar(select(ProjectRule).where(ProjectRule.project_id == scope,
            ProjectRule.match_mode == 'exact', ProjectRule.pattern == path))
        if not row:
            row = ProjectRule(project_id=scope, match_mode='exact', pattern=path)
            session.add(row)
        row.rule_type = 'IMAGE_ALWAYS_KEEP' if asset.human_decision == 'KEEP' else 'IMAGE_ALWAYS_DROP'
        row.note, row.enabled, row.created_from_card_id = body.note, True, card.id
        session.flush()
        return row.view()
