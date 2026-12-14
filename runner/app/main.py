import functools
import hmac
import logging
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, FastAPI, Header, Request, Security
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import JSONResponse, Response
from fastapi.security import APIKeyHeader
from PIL import Image
from sse_starlette import EventSourceResponse
from starlette.exceptions import HTTPException
from pydantic import ValidationError
from yaml import YAMLError

from config_files import read_yaml, save_yaml

from .adapters import image_ops, unity_batch
from .adapters.svn_cli import SvnCli
from .config import ConfigUpdate, Settings, ToolPaths, config_path, executable, inside, load_config, safe_absolute, validate_config, validate_tool_path
from .job_manager import JobManager
from .lock import DirectoryLocks, single_instance
from . import schemas as s
from . import workflows as w

logger = logging.getLogger(__name__)
TOKEN_HEADER = APIKeyHeader(name='X-Runner-Token', description='Runner 接口令牌。仅在此会话中使用。', auto_error=False)
TAGS = [
    {'name': '运行状态', 'description': '无需鉴权，查看工具可用性和当前锁状态。'},
    {'name': 'SVN', 'description': '只读查询、无头合并预演、冲突处理与审批后精确提交。仅显式提交接口会写入仓库。'},
    {'name': '图片', 'description': '增量导出、整理外发包、校验回传和预览。'},
    {'name': '文本', 'description': '通过 Unity 导出文本，将已质检的 Excel 合入 game.json。'},
    {'name': '回导', 'description': '覆盖前备份，并按需调用 Unity；回导不会自动提交。'},
    {'name': '任务', 'description': '提交后使用返回的 job_id 查状态，或订阅 SSE 日志。'},
]


def create_app(settings: Settings | None = None, *, settings_path=None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        config = settings or load_config(settings_path)
        app.state.config = config
        app.state.locks = DirectoryLocks(config.runner.max_unity_concurrency)
        async with single_instance(config.runner.data_dir):
            manager = JobManager(config.runner.data_dir)
            manager.recover()
            app.state.jobs = manager
            try:
                yield
            finally:
                await manager.shutdown()

    app = FastAPI(title='UET Runner · M1 接口自测', version='1.0.0', lifespan=lifespan,
                  summary='图片本地化与 Unity 无头构建', openapi_tags=TAGS, docs_url=None, redoc_url=None,
                  description='先调用 `/health` 检查构建机。点击 **Authorize** 输入 `X-Runner-Token`。'
                              '耗时接口返回 `202` 和 `job_id`；在「任务」分组查询结果。'
                              '实时日志使用携带同一请求头的 SSE 客户端；流结束时发送 `done`。')

    @app.get('/docs', include_in_schema=False)
    async def docs(request: Request):
        response = get_swagger_ui_html(openapi_url=request.scope.get('root_path', '').rstrip('/') + app.openapi_url,
            title=app.title, swagger_ui_parameters={'docExpansion': 'none', 'filter': True, 'persistAuthorization': False})
        html = response.body.decode().replace('<html>', '<html lang="zh-CN">').replace('<head>', '''<head>
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <style>
          #swagger-ui :focus-visible { outline: 3px solid #145c9e; outline-offset: 3px; }
          .skip-link { position: absolute; top: .5rem; left: .5rem; background: white; color: #123d63;
            padding: .65rem 1rem; z-index: 9; transform: translateY(-180%); }
          .skip-link:focus { transform: none; }
          @media (prefers-reduced-motion: reduce) { #swagger-ui * { scroll-behavior: auto !important;
            transition-duration: 0s !important; animation-duration: 0s !important; } }
        </style>''').replace('<div id="swagger-ui">', '<a class="skip-link" href="#swagger-ui">跳至接口文档</a>\n'
                             '<div id="swagger-ui" role="main" tabindex="-1">')
        return Response(html, media_type='text/html')

    @app.exception_handler(s.RunnerError)
    async def handle_runner(request, exc):
        return JSONResponse(status_code=exc.status, content=s.ErrorResponse(error=exc.info).model_dump(mode='json'))

    @app.exception_handler(RequestValidationError)
    async def handle_validation(request, exc):
        details = [{'loc': list(error['loc']), 'message': error['msg']} for error in exc.errors()]
        return await handle_runner(request, s.RunnerError('INVALID_REQUEST', '请求参数校验失败。', 422, details))

    @app.exception_handler(HTTPException)
    async def handle_http(request, exc):
        return await handle_runner(request, s.RunnerError('HTTP_ERROR', str(exc.detail), exc.status_code))

    @app.exception_handler(Exception)
    async def handle_internal(request, exc):
        logger.error('Runner 请求出错', exc_info=exc)
        return await handle_runner(request, s.RunnerError('INTERNAL_ERROR', 'Runner 内部错误，请查看服务日志。', 500))

    async def authorize(token: str | None = Security(TOKEN_HEADER)):
        expected = app.state.config.runner.token.get_secret_value().encode()
        if not token or not hmac.compare_digest(token.encode(), expected):
            raise s.RunnerError('UNAUTHORIZED', '缺少正确的 X-Runner-Token。', 401)

    api = APIRouter(prefix='/api/v1', dependencies=[Depends(authorize)], responses={
        401: {'model': s.ErrorResponse, 'description': '令牌缺失或不正确'},
        422: {'model': s.ErrorResponse, 'description': '请求参数无效'},
    })
    JobKey = functools.partial(Header, alias='Idempotency-Key', min_length=1, max_length=128,
                              description='可选。同项目、同接口、同键和同参数会返回原任务。')

    def project(project_id):
        return app.state.config.project(project_id)

    def svn(log=lambda _: None):
        defaults = app.state.config.runner.defaults
        return SvnCli(defaults.svn_exe, defaults.svn_timeout_seconds, log)

    def submit(body, operation, key, paths, function, *, unity=False):
        async def work(ctx):
            async with app.state.locks.hold(*paths):
                if unity:
                    async with app.state.locks.unity():
                        return await run_in_threadpool(function, ctx)
                return await run_in_threadpool(function, ctx)
        return app.state.jobs.submit(body.project_id, operation, body.model_dump_json(), key, work)

    def available(check):
        try:
            return bool(check())
        except (OSError, ValueError, s.RunnerError):
            return False

    def tool_checks(defaults):
        def check(value):
            validate_tool_path(value)
            return executable(value)

        return {f'{name}_ok': available(lambda: check(getattr(defaults, f'{name}_exe')))
                for name in ('svn', 'ite', 'unity')}

    def config_view():
        config = app.state.config
        defaults = config.runner.defaults
        return {'defaults': defaults.model_dump(mode='json'),
                'max_unity_concurrency': config.runner.max_unity_concurrency,
                'projects': {name: item.model_dump(mode='json') for name, item in config.projects.items()},
                'checks': {**tool_checks(defaults),
                           'projects': {name: {
                               'trunk_ok': available(item.trunk_local_root.is_dir),
                               'branch_ok': available(item.branch_local_root.is_dir),
                               'art_export_ok': available(item.art_export_root.is_dir),
                                'headless_entry_ok': available(lambda: inside(item.unity_project, 'Assets').is_dir()
                                                               and unity_batch.TEMPLATE.is_file()),
                           } for name, item in config.projects.items()}}}

    @api.get('/config', tags=['设置'])
    async def get_config(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return config_view()

    @api.post('/config/check-tools', tags=['设置'])
    async def check_tools(body: ToolPaths):
        return await run_in_threadpool(tool_checks, body)

    @api.put('/config', tags=['设置'])
    async def put_config(body: ConfigUpdate, response: Response):
        locks = app.state.locks
        if any(not task.done() for task in app.state.jobs.tasks) or locks.busy:
            raise s.RunnerError('RUNNER_BUSY', '当前有构建/导出任务运行中，请任务结束后再保存构建机配置。', 409)
        path = settings_path or (config_path() if settings is None else None)
        if path is None:
            raise s.RunnerError('CONFIG_PATH_REQUIRED', '此实例未配置可写的 Runner YAML。', 503)
        # 单事件循环内无 await，检查、持久化和切换之间不会接纳新任务。
        try:
            payload = read_yaml(path)
            runner = payload['runner']
            runner['defaults'] = {**runner.get('defaults', {}), **(body.defaults or {})}
            if body.max_unity_concurrency is not None:
                runner['max_unity_concurrency'] = body.max_unity_concurrency
            projects = payload.setdefault('projects', {})
            for name, values in body.projects.items():
                if values is None:
                    projects.pop(name, None)
                else:
                    projects[name] = {**projects.get(name, {}), **values}
            previous = app.state.config
            effective = validate_config(payload, previous.runner.token.get_secret_value())
            if any(getattr(effective.runner, key) != getattr(previous.runner, key) for key in ('data_dir', 'host', 'port')):
                raise s.RunnerError('RESTART_REQUIRED', 'Runner 启动配置已变更，请重启后重试。', 409)
            save_yaml(path, payload)
        except ValidationError as exc:
            raise s.RunnerError('INVALID_CONFIG', '配置字段或类型无效。', 422,
                                [{'loc': list(error['loc'])} for error in exc.errors()]) from None
        except (YAMLError, ValueError, TypeError, KeyError, AttributeError):
            raise s.RunnerError('INVALID_CONFIG', 'Runner 配置无效。', 422) from None
        except OSError:
            raise s.RunnerError('CONFIG_IO_ERROR', '无法读取或写入 Runner 配置文件。', 503) from None
        if effective.runner.max_unity_concurrency != previous.runner.max_unity_concurrency:
            app.state.locks = DirectoryLocks(effective.runner.max_unity_concurrency)
        app.state.config = effective
        return await get_config(response)

    @app.get('/health', tags=['运行状态'], response_model=s.Health, summary='检查构建机与工作区锁')
    async def health():
        config = app.state.config
        defaults = config.runner.defaults
        locks = app.state.locks
        projects = {name: s.ProjectHealth(trunk_locked=locks.locked(item.trunk_local_root),
                     branch_locked=locks.locked(item.branch_local_root), art_export_locked=locks.locked(item.art_export_root),
                     unity_available=bool(executable(config.unity_exe(item))),
                     unity_project_in_use=inside(item.unity_project, 'Temp/UnityLockfile').exists())
                    for name, item in config.projects.items()}
        svn_available = bool(executable(defaults.svn_exe))
        ite_available = bool(executable(defaults.ite_exe))
        unity_available = all(item.unity_available for item in projects.values()) if projects else bool(executable(defaults.unity_exe))
        return s.Health(status='ok' if svn_available and ite_available and unity_available else 'degraded',
                        svn_available=svn_available, ite_available=ite_available, unity_available=unity_available,
                        unity_in_use=locks.unity_in_use, max_unity_concurrency=config.runner.max_unity_concurrency,
                        projects=projects)

    @api.post('/svn/log', tags=['SVN'], response_model=list[s.LogEntry], response_model_exclude_unset=True, summary='查看最近提交')
    async def svn_log(body: s.LogRequest):
        item = project(body.project_id)
        root = item.trunk_local_root if body.repo_side == 'trunk' else item.branch_local_root
        async with app.state.locks.hold(root):
            if not (body.verbose or body.path_filter or body.keyword):
                return await run_in_threadpool(svn().log, inside(root, body.rel_path), body.limit)
            target = inside(safe_absolute(root), body.rel_path)
            return await run_in_threadpool(svn().log, target, body.limit, verbose=body.verbose,
                                           path_filter=body.path_filter, keyword=body.keyword)

    @api.post('/files/scan', tags=['目录检索'], response_model=s.ScanResult, summary='只读扫描白名单工作副本目录')
    async def files_scan(body: s.ScanRequest):
        item = project(body.project_id)
        root = item.trunk_local_root if body.repo_side == 'trunk' else item.branch_local_root
        async with app.state.locks.hold(root):
            return await run_in_threadpool(image_ops.scan_files, root, body)

    @api.post('/svn/revision-files', tags=['SVN'], response_model=list[s.RevisionFile], summary='只读核对已提交文件')
    async def svn_revision_files(body: s.RevisionFilesRequest):
        item = project(body.project_id)
        async with app.state.locks.hold(item.branch_local_root):
            unity = item.unity_project
            paths = list(dict.fromkeys(inside(unity, path).relative_to(unity).as_posix() for path in body.paths))
            return await run_in_threadpool(svn().revision_files, unity, paths, body.revision)

    @api.post('/export/images', tags=['图片'], status_code=202, response_model=s.Accepted, summary='按 SVN 版本增量导出 PNG')
    async def export_images(body: s.ExportRequest, key: str | None = JobKey(None)):
        item = project(body.project_id)
        for module in body.modules:
            item.module(module.name)
        defaults = app.state.config.runner.defaults
        return submit(body, 'export/images', key, [item.trunk_local_root, item.art_export_root],
                      lambda ctx: image_ops.export_images(item, body, svn(ctx.log), defaults.ite_exe,
                                                          defaults.ite_timeout_seconds, ctx.log))

    @api.post('/translate/export', tags=['文本'], status_code=202, response_model=s.Accepted, summary='导出 game.xlsx')
    async def translate_export(body: s.ProjectRequest, key: str | None = JobKey(None)):
        item = project(body.project_id)
        return submit(body, 'translate/export', key, [item.trunk_local_root, item.branch_local_root],
                      lambda ctx: w.translate_export(app.state.config, item, ctx), unity=True)

    @api.post('/translate/merge-excel', tags=['文本'], status_code=202, response_model=s.Accepted, summary='合并已质检的翻译 Excel')
    async def translate_merge(body: s.MergeExcelRequest, key: str | None = JobKey(None)):
        item = project(body.project_id)

        def merge(ctx):
            unity_batch.check_lock(item.unity_project)
            return w.merge_excel(item, body.excel_path, ctx.directory)

        return submit(body, 'translate/merge-excel', key, [item.branch_local_root, item.art_export_root], merge)

    @api.post('/translate/apply', tags=['文本'], status_code=202, response_model=s.Accepted, summary='应用 game.json 翻译到多语言产出文件')
    async def translate_apply(body: s.TranslateApplyRequest, key: str | None = JobKey(None)):
        item = project(body.project_id)
        return submit(body, 'translate/apply', key, [item.trunk_local_root, item.branch_local_root],
                      lambda ctx: w.translate_apply(app.state.config, item, body, svn(ctx.log), ctx), unity=True)

    @api.post('/filter/package', tags=['图片'], status_code=202, response_model=s.Accepted, summary='按保留清单筛图并生成外发包')
    async def filter_package(body: s.FilterRequest, key: str | None = JobKey(None)):
        item = project(body.project_id)
        item.module(body.module_name)
        batch = inside(item.art_export_root, body.batch_code)
        for keep in body.keep_items:
            image_ops.png_path(inside(batch, body.module_name), keep.rel_path)
        return submit(body, 'filter/package', key, [item.art_export_root],
                      lambda ctx: image_ops.filter_package(batch, body, ctx.log))

    @api.post('/validate/returned-images', tags=['图片'], response_model=s.ValidationResult, summary='校验 PNG 格式、尺寸和体积')
    async def validate_images(body: s.ValidateRequest):
        item = project(body.project_id)
        batch = inside(item.art_export_root, body.batch_code)
        for expected in body.expected_items:
            item.module(expected.module)
            image_ops.png_path(inside(batch, expected.module), expected.rel_path)

        def validate():
            if body.svn_update_first:
                svn().update(batch)
            return image_ops.validate_images(batch, body.expected_items, body.mode, item.res_size_limit_bytes)

        async with app.state.locks.hold(item.art_export_root):
            return await run_in_threadpool(validate)

    @api.post('/import/apply-and-build', tags=['回导'], status_code=202, response_model=s.Accepted, summary='备份后回导并按需构建')
    async def import_build(body: s.ImportRequest, key: str | None = JobKey(None)):
        item = project(body.project_id)
        for name in body.modules:
            item.module(name)
        paths = [item.branch_local_root, item.art_export_root]
        if body.translate_types:
            paths.append(item.trunk_local_root)
        return submit(body, 'import/apply-and-build', key, paths,
                      lambda ctx: w.import_build(app.state.config, item, body, svn(ctx.log), ctx), unity=True)

    @api.post('/import/revert', tags=['回导'], status_code=202, response_model=s.Accepted, summary='恢复回导备份或回退指定文件')
    async def import_revert(body: s.RevertRequest, key: str | None = JobKey(None)):
        item = project(body.project_id)
        for path in body.target_paths:
            inside(item.branch_local_root, path)
        return submit(body, 'import/revert', key, [item.branch_local_root],
                      lambda ctx: w.revert_import(app.state.jobs, item, body, svn(ctx.log)))

    @api.post('/svn/status', tags=['SVN'], response_model=list[s.StatusEntry], summary='列出分支工作副本改动')
    async def svn_status(body: s.StatusRequest):
        root = project(body.project_id).branch_local_root
        targets = [inside(root, path) for path in body.target_paths]
        async with app.state.locks.hold(root):
            entries = await run_in_threadpool(w.status_map, svn(), root, targets)
        return [entry.model_copy(update={'path': path}) for path, entry in entries.items()]

    @api.post('/svn/commit', tags=['SVN'], status_code=202, response_model=s.Accepted, summary='审批后仅提交指定文件')
    async def svn_commit(body: s.CommitRequest, key: str | None = JobKey(None)):
        item = project(body.project_id)
        targets = list(dict.fromkeys(inside(item.branch_local_root, path) for path in body.paths))

        def commit(ctx):
            unity_batch.check_lock(item.unity_project)
            revision = svn(ctx.log).commit(targets, body.message, ctx.directory)
            return {'revision': revision, 'paths': [w.relative(item.branch_local_root, path) for path in targets]}

        return submit(body, 'svn/commit', key, [item.branch_local_root], commit)

    @api.post('/svn/mergeinfo-eligible', tags=['SVN'],
              summary='只读查询主干尚未合并到分支的真实修订号与日志')
    async def svn_mergeinfo_eligible(body: s.MergeinfoEligibleRequest):
        item = project(body.project_id)
        trunk, branch = w.merge_source(item, body), w.merge_target(item, body)
        async with app.state.locks.hold(trunk, branch):
            return await run_in_threadpool(w.mergeinfo_eligible, svn(), item, body)

    @api.post('/svn/merge-preview', tags=['SVN'], response_model=s.MergePreviewResult,
              summary='无写入预演主干到分支的 SVN 合并')
    async def svn_merge_preview(body: s.MergePreviewRequest):
        item = project(body.project_id)
        async with app.state.locks.hold(item.branch_local_root):
            return await run_in_threadpool(w.merge_preview, svn(), item, body)

    @api.post('/svn/merge', tags=['SVN'], status_code=202, response_model=s.Accepted,
              summary='执行无头 SVN 合并并返回待审批变更',
              responses={409: {'model': s.ErrorResponse, 'description': '工作副本有本地改动或冲突，或幂等键参数不一致。'}})
    async def svn_merge(body: s.MergeRequest, key: str | None = JobKey(None)):
        item = project(body.project_id)
        root = item.branch_local_root
        jobs = app.state.jobs
        fingerprint = body.model_dump_json()
        replay = jobs.replay(body.project_id, 'svn/merge', fingerprint, key)
        if replay is not None:
            return replay
        async with app.state.locks.hold(root):
            replay = jobs.replay(body.project_id, 'svn/merge', fingerprint, key)
            if replay is not None:
                return replay
            w.merge_source(item, body)
            target = w.merge_target(item, body)
            await run_in_threadpool(w.check_merge_status, svn(), root, target, body.allow_dirty_workspace)
            return submit(body, 'svn/merge', key, [root], lambda ctx: w.merge_result(svn(ctx.log), item, body))

    @api.post('/svn/resolve', tags=['SVN'], status_code=202, response_model=s.Accepted,
              summary='按审批策略解决 SVN 冲突，可选无头重建图集')
    async def svn_resolve(body: s.ResolveRequest, key: str | None = JobKey(None)):
        item = project(body.project_id)
        return submit(body, 'svn/resolve', key, [item.branch_local_root],
                      lambda ctx: w.merge_resolve(app.state.config, item, body, svn(ctx.log), ctx),
                      unity=body.rebuild_atlas)

    @api.post('/svn/merge-abort', tags=['SVN'], status_code=202, response_model=s.Accepted,
              summary='回退并清理无头 SVN 合并现场', description='递归回退目标目录内所有未提交的纳管改动。')
    async def svn_merge_abort(body: s.MergeAbortRequest, key: str | None = JobKey(None)):
        item = project(body.project_id)
        return submit(body, 'svn/merge-abort', key, [item.branch_local_root],
                      lambda ctx: w.merge_abort(svn(ctx.log), item, body))

    @api.post('/svn/merge-commit', tags=['SVN'], status_code=202, response_model=s.Accepted,
              summary='以 depth empty 精确提交审批文件与 svn:mergeinfo')
    async def svn_merge_commit(body: s.MergeCommitRequest, key: str | None = JobKey(None)):
        item = project(body.project_id)
        return submit(body, 'svn/merge-commit', key, [item.branch_local_root],
                      lambda ctx: w.merge_commit(item, body, svn(ctx.log), ctx.directory))

    @api.post('/svn/merge-reverse', tags=['SVN'], status_code=202, response_model=s.Accepted,
              summary='反向合并已提交修订，无冲突时精准提交回滚',
              responses={409: {'model': s.ErrorResponse, 'description': '工作副本不干净或幂等键参数不一致。'}})
    async def svn_merge_reverse(body: s.MergeReverseRequest, key: str | None = JobKey(None)):
        item = project(body.project_id)
        root = item.branch_local_root
        jobs = app.state.jobs
        operation = 'svn/merge-reverse'
        fingerprint = body.model_dump_json()
        replay = jobs.replay(body.project_id, operation, fingerprint, key)
        if replay is not None:
            return replay
        async with app.state.locks.hold(root):
            replay = jobs.replay(body.project_id, operation, fingerprint, key)
            if replay is not None:
                return replay
            target = w.merge_target(item, body)
            await run_in_threadpool(w.check_merge_status, svn(), root, target, body.allow_dirty_workspace)
            return submit(body, operation, key, [root], lambda ctx: w.merge_reverse(svn(ctx.log), item, body, ctx))

    @api.get('/files/preview', tags=['图片'], summary='预览批次 PNG', response_class=Response,
             responses={200: {'content': {'image/png': {}}}})
    async def preview(project_id: s.Name, batch_code: s.Batch, module: s.Name, rel_path: s.RelPath, thumb: bool = False):
        item = project(project_id)
        item.module(module)
        async with app.state.locks.hold(item.art_export_root):
            path = image_ops.png_path(inside(item.art_export_root, f'{batch_code}/{module}'), rel_path)
            if not path.is_file():
                raise s.RunnerError('IMAGE_NOT_FOUND', '找不到此图片。', 404)
            try:
                content = await run_in_threadpool(image_ops.thumb_png if thumb else path.read_bytes, *([path] if thumb else []))
                if not thumb and not content.startswith(b'\x89PNG\r\n\x1a\n'):
                    raise ValueError('非 PNG')
            except (OSError, ValueError, SyntaxError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
                raise s.RunnerError('IMG_FORMAT_INVALID', '无法读取有效的 PNG。', 422) from exc
        return Response(content, media_type='image/png', headers={'X-Content-Type-Options': 'nosniff', 'Cache-Control': 'no-store'})

    @api.get('/jobs/{job_id}', tags=['任务'], response_model=s.JobView, summary='查询任务和结果')
    async def get_job(job_id: s.Id):
        return app.state.jobs.get(job_id)

    @api.get('/jobs/{job_id}/logs', tags=['任务'], response_class=Response, summary='订阅实时任务日志（SSE）',
             responses={200: {'content': {'text/event-stream': {}}, 'description': 'log 事件按字节偏移编号，done 事件结束流'}})
    async def job_logs(job_id: s.Id, last_event: str = Header('0', alias='Last-Event-ID', pattern=r'^\d{1,18}$')):
        manager = app.state.jobs
        manager.get(job_id)
        return EventSourceResponse(manager.stream(job_id, int(last_event)), ping=15, send_timeout=30)

    app.include_router(api)
    return app


app = create_app()


if __name__ == '__main__':
    import uvicorn

    config = load_config()
    uvicorn.run(create_app(config, settings_path=config_path()), host=config.runner.host, port=config.runner.port, workers=1)
