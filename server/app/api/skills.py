from fastapi import APIRouter, HTTPException, Request
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ..ai.llm_client import redact_text
from ..ai.skill_retrieval import SkillData, retrieve_skill
from ..db.models import AISkill, Project
from ..schemas import Model, Name


router = APIRouter(prefix='/api/skills', tags=['AI 技能'])


class TestRequest(Model):
    project_id: Name | None = None
    # 试运行始终使用已保存的过滤条件；提问文本不改变 Runner 查询。
    query: str = Field(default='', max_length=2000)


def get_skill(session, skill_id):
    row = session.get(AISkill, skill_id)
    if row is None:
        raise HTTPException(404, '技能不存在。')
    return row


@router.get('')
def list_skills(request: Request, project_id: str, include_global: bool = True):
    with request.app.state.db.read() as session:
        if not session.get(Project, project_id):
            raise HTTPException(404, '项目不存在。')
        scopes = (project_id, '_global') if include_global else (project_id,)
        rows = session.scalars(select(AISkill).where(AISkill.project_id.in_(scopes))
                               .order_by(AISkill.project_id != project_id, AISkill.name, AISkill.id))
        return [row.view() for row in rows]


def save(request, body, skill_id=None):
    try:
        with request.app.state.db.write() as session:
            if not session.get(Project, body.project_id):
                raise HTTPException(404, '技能作用域不存在。')
            values = body.model_dump()
            if skill_id is None:
                row = AISkill(**values)
                session.add(row)
            else:
                row = get_skill(session, skill_id)
                for key, value in values.items():
                    setattr(row, key, value)
            session.flush()
            return row.view()
    except IntegrityError as exc:
        raise HTTPException(409, '该作用域已有同名技能。') from exc


@router.post('', status_code=201)
def create_skill(body: SkillData, request: Request):
    return save(request, body)


@router.put('/{skill_id}')
def update_skill(skill_id: str, body: SkillData, request: Request):
    return save(request, body, skill_id)


@router.delete('/{skill_id}', status_code=204)
def delete_skill(skill_id: str, request: Request):
    with request.app.state.db.write() as session:
        session.delete(get_skill(session, skill_id))


@router.post('/{skill_id}/test')
async def test_skill(skill_id: str, request: Request, body: TestRequest | None = None):
    state = request.app.state
    with state.db.read() as session:
        skill = get_skill(session, skill_id).view()
        project_id = (body.project_id if body else None) or skill['project_id']
        if project_id == '_global':
            raise HTTPException(422, '试运行公共技能时请选择实际项目。')
        if skill['project_id'] not in {project_id, '_global'} or not session.get(Project, project_id):
            raise HTTPException(404, '当前项目中没有该技能。')

    secrets = tuple(filter(None, (state.settings.runner.token.get_secret_value(),
        state.settings.llm.api_key.get_secret_value(), state.settings.webhook.url.get_secret_value())))

    def clean(value, limit):
        return redact_text(str(value), secrets)[:limit]

    result, _ = await retrieve_skill(project_id, skill, svn_log=state.runner.svn_log,
                                     scan_files=state.runner.scan_files, clean=clean)
    return {**result, 'commits': result['commits'][:20], 'files': result['files'][:20]}
