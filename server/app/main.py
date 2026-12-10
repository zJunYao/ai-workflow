import asyncio
import logging
import os
from contextlib import asynccontextmanager, contextmanager

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select

from .ai.llm_client import LLMClient
from .api import batches, copilot, ledger, merges, projects, qa, rules, skills, settings as settings_api, triage
from .clients.runner_client import RunnerClient, RunnerFailure
from .config import ROOT, config_path, load_settings
from .db.models import AISkill, Project
from .db.session import Database
from .workflow.engine import WorkflowEngine


@contextmanager
def worker_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as stream:
        stream.seek(0)
        if os.name == 'nt':
            import msvcrt
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError('此数据库已被其它 M2 服务实例使用。') from exc
        else:
            import fcntl
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise RuntimeError('此数据库已被其它 M2 服务实例使用。') from exc
        yield


def create_app(settings=None, *, settings_path=None, runner_transport=None, llm_transport=None, webhook_transport=None, dist=None):
    settings_path = settings_path or (config_path() if settings is None else None)
    settings = settings or load_settings(settings_path)
    dist = dist or ROOT / 'frontend/dist'

    @asynccontextmanager
    async def lifespan(app):
        # Webhook 的 URL 本身就是凭据，不能写入 HTTP 客户端请求日志。
        for name in ('httpx', 'httpcore'):
            logging.getLogger(name).setLevel(logging.WARNING)
        lock = settings.db_path.with_name(settings.db_path.name + '.worker.lock')
        with worker_lock(lock):
            db = Database(settings.db_path)
            with db.write() as session:
                if not session.get(Project, '_global'):
                    session.add(Project(id='_global', name='公共规则', target_lang='und', export_modules_json=[]))
                    for project in settings.projects:
                        if not session.get(Project, project.id):
                            session.add(Project(**project.model_dump()))
                if settings_path is not None:
                    default_skill_name = '全项目提交检索与工作流规划'
                    default_dirs = [
                        'trunk/config/3dclient/Assets/_Resource/UI/UISprite',
                        'trunk/config/3dclient/Assets/_Resource/UI/UITexture',
                        'editor/x3d_project/Assets/Particle_Project/_Resource/Effect/Texture',
                        'trunk/config/3dclient/Assets/_Resource/UI/UIAtlas',
                        'trunk/config/3dclient/Assets/_Resource/UI/UIPrefab',
                        'trunk/config/3dclient/Assets/_Resource/UI/DynamicFont',
                        'trunk/config/3dclient/Assets/_Resource/UI/StaticFont',
                        'trunk/config/3dclient/Assets/_Resource/UI/UIFont',
                        'trunk/config/3dclient/Assets/_Resource/components',
                        'trunk/config/3dclient/Assets/_Resource/map',
                        'trunk/config/3dclient/Assets/_Resource/Shader',
                        'trunk/config/3dclient/Assets/_Resource/sound',
                        'trunk/src/mobileclient',
                        'trunk/src/mobile/3dscripts/lua_source',
                        'editor/x3d_project',
                        'trunk/config/xlsdata',
                        'trunk/config/server',
                        'trunk/src/server/server',
                        'trunk/src/webtool',
                        'trunk/src/tools',
                    ]
                    default_desc = '首页全项目检索技能：全面检索主干 20 个核心模块（UI 图片/图集/Prefab/字体、客户端资源/Shader/音效/Mobileclient、Lua、美术工程、XlsData、服务端与工具），分段统计各模块待合并条数并生成完整的「版本合并 + 图片翻译」工作流计划卡。'
                    default_instructions = (
                        '按用户提问的目标或关键词，全面汇总主干检索到的相关 SVN 提交记录：\n'
                        '1. 简洁总结各模块命中情况（无需重复罗列已在分段统计卡片中展示的冗长明细）；\n'
                        '2. 明确指出本次涉及的完整合并优先级顺序（P1-A UI 与字体 → P1-B 客户端资源/Mobileclient/Lua/美术工程 → P2 XlsData 与服务端 → P3 WebTool/Tools），并提醒 UIAtlas/UISprite 冲突需重建图集、XlsData 合并后需做配置核验；\n'
                        '3. 引导用户按「① 确认下方版本合并确认卡完成全自动分模块合并与提交 → ② 确认图片翻译计划卡完成图片导出、AI 审图与回导打包」依次推进。'
                    )
                    exists = session.scalar(select(AISkill).where(
                        AISkill.project_id == '_global', AISkill.name == default_skill_name))
                    if not exists:
                        session.add(AISkill(
                            project_id='_global',
                            name=default_skill_name,
                            description=default_desc,
                            trigger_keywords_json=['查找', '搜一下', '搜索提交', '相关提交', '相关的提交', '相关改动', '相关的改动', 'HD', '图集提交', '功能提交'],
                            repo_side='trunk',
                            target_dirs_json=default_dirs,
                            retrieval_mode='svn_log_verbose',
                            retrieval_config_json={
                                'limit': 80,
                                'path_filter': '',
                                'keyword': '',
                                'file_pattern': '*.png',
                                'max_results': 200,
                                'inspect_image_size': False,
                            },
                            instructions=default_instructions,
                            allow_plan_card=True,
                            enabled=True,
                        ))
                    elif (len(exists.target_dirs_json or []) in {5, 9}
                          and 'trunk/config/3dclient/Assets/_Resource/Shader' not in (exists.target_dirs_json or [])):
                        # 自动把旧版 5/9 目录内置技能平滑升级为 20 目录全模块版本。
                        exists.target_dirs_json = default_dirs
                        exists.description = default_desc
                        exists.instructions = default_instructions
            async with (httpx.AsyncClient(transport=runner_transport, timeout=httpx.Timeout(35, connect=5),
                                          trust_env=False) as client,
                        httpx.AsyncClient(transport=webhook_transport, trust_env=False) as webhook_client):
                llm = LLMClient(settings.llm, transport=llm_transport)
                state = app.state
                state.settings = settings
                state.settings_path = settings_path
                state.settings_lock = asyncio.Lock()
                state.llm_transport = llm_transport
                state.llm = llm
                state.retiring_llms = set()
                state.copilot_requests = set()
                state.merge_tasks = set()
                state.webhook_http = webhook_client
                state.db = db
                state.runner = RunnerClient(settings.runner, client)
                state.workflow = WorkflowEngine(db, state.runner, llm, settings, webhook_client)
                settings_api.rebuild_copilot(state)
                merges.resume_jobs(state)
                app.state.workflow.resume()
                try:
                    yield
                finally:
                    await app.state.workflow.shutdown()
                    for task in list(state.merge_tasks):
                        task.cancel()
                    await asyncio.gather(*state.merge_tasks, return_exceptions=True)
                    await asyncio.gather(*state.retiring_llms, return_exceptions=True)
                    await state.llm.close()
                    db.engine.dispose()

    app = FastAPI(title='UET 工作流平台', version='0.5.0', lifespan=lifespan)
    app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origins,
                       allow_methods=['GET', 'POST', 'PATCH', 'PUT', 'DELETE'],
                       allow_headers=['Content-Type', 'Last-Event-ID'])

    @app.exception_handler(RunnerFailure)
    async def runner_error(request: Request, exc: RunnerFailure):
        return JSONResponse({'detail': str(exc)}, status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        return JSONResponse({'detail': [{'loc': item['loc'], 'msg': item['msg'], 'type': item['type']}
                                       for item in exc.errors()]}, status_code=422)

    @app.get('/api/health')
    def health():
        return {'status': 'ok'}

    for router in (projects.router, batches.router, merges.router, ledger.router, triage.router, rules.router, skills.router, qa.router, copilot.router, settings_api.router):
        app.include_router(router)
    if (dist / 'assets').is_dir():
        app.mount('/assets', StaticFiles(directory=dist / 'assets'), name='frontend-assets')

    @app.get('/{path:path}', include_in_schema=False)
    def frontend(path: str):
        if path.split('/')[0] in {'api', 'assets'}:
            raise HTTPException(404, '路径不存在。')
        index = dist / 'index.html'
        if not index.is_file():
            raise HTTPException(404, '请先在 frontend 目录构建 Web 前端。')
        return FileResponse(index, headers={'Cache-Control': 'no-cache'})

    return app


app = create_app()
