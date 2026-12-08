from fastapi import APIRouter, HTTPException, Query, Request
from sqlalchemy import or_, select

from ..db.models import ChannelLedger
from ..schemas import Name
from ..workflow.merge_schemas import Category, LedgerData, RunId
from .projects import get_project
from .settings import settings_origin

router = APIRouter(prefix='/api/ledger', tags=['渠道定制台账'])


def entry(session, entry_id):
    row = session.get(ChannelLedger, entry_id)
    if row is None:
        raise HTTPException(404, '台账条目不存在。')
    return row


@router.get('')
def list_entries(request: Request, project_id: Name, category: Category | None = None,
                 q: str = Query('', max_length=200), limit: int = Query(50, ge=1, le=200),
                 offset: int = Query(0, ge=0)):
    with request.app.state.db.read() as session:
        get_project(session, project_id)
        query = select(ChannelLedger).where(ChannelLedger.project_id == project_id)
        if category:
            query = query.where(ChannelLedger.category == category)
        if term := q.strip():
            query = query.where(or_(ChannelLedger.file_path.icontains(term, autoescape=True),
                                    ChannelLedger.summary.icontains(term, autoescape=True)))
        query = query.order_by(ChannelLedger.updated_at.desc(), ChannelLedger.id.desc())
        return [row.view() for row in session.scalars(query.limit(limit).offset(offset))]


@router.post('', status_code=201)
def create(body: LedgerData, request: Request):
    settings_origin(request)
    with request.app.state.db.write() as session:
        get_project(session, body.project_id)
        row = ChannelLedger(**body.model_dump())
        session.add(row)
        session.flush()
        return row.view()


@router.put('/{entry_id}')
def update(entry_id: RunId, body: LedgerData, request: Request):
    settings_origin(request)
    with request.app.state.db.write() as session:
        row = entry(session, entry_id)
        if row.project_id != body.project_id:
            raise HTTPException(409, '台账条目不能跨项目移动。')
        for field, value in body.model_dump(exclude={'project_id', 'created_by'}).items():
            setattr(row, field, value)
        session.flush()
        return row.view()


@router.delete('/{entry_id}', status_code=204)
def delete(entry_id: RunId, request: Request):
    settings_origin(request)
    with request.app.state.db.write() as session:
        session.delete(entry(session, entry_id))
