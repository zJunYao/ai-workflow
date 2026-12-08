from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from yaml import YAMLError

from runner.app.config import UNITY_RELATIVE, inside, path_parts, safe_absolute
from runner.app.schemas import RunnerError

from ..ai.project_detect import detect_project_config
from ..clients.runner_client import RunnerFailure
from ..config import QAWorkspace, persist_settings
from ..db.models import Batch, Project
from ..schemas import Model, Name, ProjectData, RelativeFile
from .settings import settings_origin

router = APIRouter(prefix='/api/projects', tags=['项目'])


class ProjectUpdate(ProjectData):
    unity_project_relative_path: RelativeFile | None = None
    status_paths: list[RelativeFile] | None = None


class ProjectSetup(ProjectUpdate):
    id: Name


class ProjectDetectRequest(Model):
    project_id: str = Field(default='', max_length=64)
    name: str = Field(default='', max_length=120)
    target_lang: str = Field(default='', max_length=32)
    res_size_limit_bytes: int = Field(default=5242880, ge=1, le=5242880)
    trunk_local_root: str = Field(default='', max_length=1000)
    branch_local_root: str = Field(default='', max_length=1000)
    art_export_root: str = Field(default='', max_length=1000)
    unity_project_relative_path: str = Field(default='', max_length=500)
    trunk_svn_url: str = Field(default='', max_length=1000)
    branch_svn_url: str = Field(default='', max_length=1000)
    export_modules_json: list[dict] = Field(default_factory=list)
    status_paths: list[str] = Field(default_factory=list)


def prepare_workspace(state, project_id, body):
    old = state.settings.qa_workspaces.get(project_id)
    roots = (body.trunk_local_root, body.branch_local_root, body.art_export_root)
    if not all(roots):
        if any(roots) or old:
            raise HTTPException(422, '同步工作区需要同时填写主干、分支、美术导出目录。')
        return None, None
    unity = body.unity_project_relative_path or (old.unity_path if old else UNITY_RELATIVE)
    statuses = body.status_paths if body.status_paths is not None else (old.status_paths if old else [])
    modules = {row.name: row.branch_relative_path or row.relative_path for row in body.export_modules_json}
    try:
        trunk, branch, art = (safe_absolute(Path(root)) for root in roots)
        workspace = QAWorkspace(art_root=art, branch_root=branch, unity_path=unity,
                                status_paths=statuses, module_paths=modules)
        for path in (unity, *statuses, *modules.values()):
            inside(branch, path)
        for row in body.export_modules_json:
            inside(trunk, row.relative_path)
            for folder in row.ignore_folders:
                path_parts(folder)
    except (RunnerError, ValueError, OSError):
        raise HTTPException(422, '工作区路径无效：须使用有效的绝对根目录和相对路径，且不能指向系统目录或重解析链接。') from None
    runner_project = {'name': body.name, 'target_lang': body.target_lang, 'trunk_local_root': str(trunk),
                      'branch_local_root': str(branch), 'art_export_root': str(art), 'unity_project_relative_path': unity,
                      'res_size_limit_bytes': body.res_size_limit_bytes,
                      'export_modules': [row.model_dump(mode='json') for row in body.export_modules_json]}
    return workspace, runner_project


async def save_project(request, project_id, body, sync_workspace, *, creating=False):
    settings_origin(request)
    state = request.app.state
    async with state.settings_lock:
        workspace, runner_project = prepare_workspace(state, project_id, body) if sync_workspace else (None, None)
        data = body.model_dump(exclude={'id', 'unity_project_relative_path', 'status_paths'})
        with state.db.write() as session:
            if creating:
                if session.get(Project, project_id):
                    raise HTTPException(409, '项目已存在。')
                row = Project(id=project_id, **data)
                session.add(row)
            else:
                row = get_project(session, project_id)
                if workspace and (workspace != state.settings.qa_workspaces.get(project_id) or any(
                    data[field] != getattr(row, field) for field in ('trunk_local_root', 'export_modules_json', 'res_size_limit_bytes')
                )):
                    active = session.scalar(select(Batch.id).where(Batch.project_id == project_id,
                        (Batch.status == 'RUNNING') | ((Batch.current_stage.in_(['S8', 'S9'])) &
                        (Batch.status == 'WAITING_APPROVAL'))).limit(1))
                    if active:
                        raise HTTPException(409, '该项目有批次执行中或等待提交，请先完成批次再更改工作区。')
                for key, value in data.items():
                    setattr(row, key, value)
            session.flush()
            project = row.view()

        sync = {'qa_workspace_synced': False, 'runner_synced': False,
                'runner_message': '未启用工作区同步。' if not sync_workspace else '未配置工作区目录。'}
        if workspace is not None:
            workspaces = {**state.settings.qa_workspaces, project_id: workspace}
            try:
                persist_settings(state, 'qa_workspaces', {key: value.model_dump(mode='json') for key, value in workspaces.items()})
                state.settings.qa_workspaces[project_id] = workspace
                sync['qa_workspace_synced'] = True
            except (OSError, ValueError, YAMLError):
                sync['runner_message'] = '无法写入质检工作区配置，未同步 Runner。'
                return {'project': project, 'sync': sync}
            try:
                await state.runner.config({'projects': {project_id: runner_project}})
                sync.update(runner_synced=True, runner_message='已同步至构建机 Runner 与质检工作区。')
            except RunnerFailure as exc:
                sync['runner_message'] = str(exc)
        return {'project': project, 'sync': sync}


def get_project(session, project_id):
    row = session.get(Project, project_id) if project_id != '_global' else None
    if not row:
        raise HTTPException(404, '项目不存在。')
    return row


@router.get('')
def projects(request: Request):
    with request.app.state.db.read() as session:
        return [row.view() for row in session.scalars(select(Project).where(Project.id != '_global').order_by(Project.id))]


@router.post('', status_code=201)
async def create(body: ProjectSetup, request: Request, sync_workspace: bool = True):
    return await save_project(request, body.id, body, sync_workspace, creating=True)


@router.post('/detect')
async def detect(body: ProjectDetectRequest, request: Request):
    settings_origin(request)
    return await detect_project_config(request.app.state, body)


@router.get('/{project_id}')
def detail(project_id: str, request: Request):
    with request.app.state.db.read() as session:
        return get_project(session, project_id).view()


@router.put('/{project_id}')
async def update(project_id: Name, body: ProjectUpdate, request: Request, sync_workspace: bool = True):
    return await save_project(request, project_id, body, sync_workspace)


@router.delete('/{project_id}', status_code=204)
def delete(project_id: str, request: Request):
    settings_origin(request)
    try:
        with request.app.state.db.write() as session:
            session.delete(get_project(session, project_id))
    except IntegrityError as exc:
        raise HTTPException(409, '项目被现有批次、规则或 AI 技能引用。') from exc


@router.get('/{project_id}/runner-health')
async def health(project_id: str, request: Request):
    with request.app.state.db.read() as session:
        get_project(session, project_id)
    try:
        health = await request.app.state.runner.health()
        return {'online': True, 'status': health['status'], 'project': health['projects'].get(project_id)}
    except RunnerFailure:
        return {'online': False, 'status': 'offline', 'project': None}


@router.get('/{project_id}/svn-log')
async def svn_log(project_id: str, module: str, request: Request, repo_side: Literal['trunk', 'branch'] = 'trunk',
                  limit: int = Query(10, ge=1, le=100)):
    with request.app.state.db.read() as session:
        project = get_project(session, project_id)
        config = next((row for row in project.export_modules_json if row['name'] == module), None)
        if not config:
            raise HTTPException(404, '项目未配置该模块。')
        path = ((config.get('branch_relative_path') if repo_side == 'branch' else None) or config['relative_path'])
    return await request.app.state.runner.svn_log(project_id, repo_side, path, limit)
