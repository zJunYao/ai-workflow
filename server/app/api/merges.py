import asyncio
import json
import logging

from fastapi import APIRouter, Header, HTTPException, Query, Request
from sse_starlette.sse import EventSourceResponse
from sqlalchemy import select

from ..ai.config_verify import verify_xlsdata_config
from ..ai.conflict_analysis import analyze_merge_conflicts
from ..ai.llm_client import redact_text
from ..clients.runner_client import RunnerFailure
from ..db.models import ChannelLedger, MergeBatch, MergeModuleRun, now, uid
from ..schemas import BatchCreate, Name, bounds
from ..workflow.merge_catalog import CATALOG_BY_NAME, catalog_view
from ..workflow.merge_schemas import Abort, Commit, Execute, MergeCreate, Resolve, RunId, Translation
from .batches import create_plan
from .projects import get_project
from .settings import settings_origin

router = APIRouter(prefix='/api/merges', tags=['版本合并'])
logger = logging.getLogger(__name__)
ACTIVE = {'MERGING', 'RESOLVING', 'COMMITTING'}
STARTABLE = {'PENDING', 'PREVIEWED', 'ABORTED'}
RUNNING = {'svn/merge': 'MERGING', 'svn/resolve': 'RESOLVING',
           'svn/merge-commit': 'COMMITTING', 'svn/merge-abort': 'RESOLVING'}


def get_batch(session, batch_id):
    row = session.get(MergeBatch, batch_id)
    if row is None:
        raise HTTPException(404, '合并批次不存在。')
    return row


def get_run(session, batch_id, run_id):
    row = session.get(MergeModuleRun, run_id)
    if row is None or row.merge_batch_id != batch_id:
        raise HTTPException(404, '合并模块不存在。')
    return row


def details(session, batch):
    result = batch.view()
    result['modules'] = [view_run(row) for row in session.scalars(select(MergeModuleRun)
        .where(MergeModuleRun.merge_batch_id == batch.id)
        .order_by(MergeModuleRun.sort_order, MergeModuleRun.id))]
    result['committed_count'] = sum(row['status'] == 'COMMITTED' for row in result['modules'])
    result['module_count'] = len(result['modules'])
    result['translation_ranges'] = translation_ranges(session, batch)
    return result


def view_run(row):
    data = row.view()
    operation = data.pop('operation_json') or {}
    return {**data, 'active_operation': operation.get('operation'),
            'recovery_required': bool(operation and row.status == 'FAILED'),
            'can_retry_atlas': can_retry_atlas(row)}


def log_path(state, run_id):
    return state.workflow.path(f'merge-{run_id}')


def save_run(state, run_id, **values):
    with state.db.write() as session:
        run = session.get(MergeModuleRun, run_id)
        if run:
            for key, value in values.items():
                setattr(run, key, value)


def job_payload(run, project_id, operation, body):
    if operation == 'svn/merge':
        return {'project_id': project_id, 'module_rel_path': run.module_rel_path,
                'branch_rel_path': run.branch_rel_path, 'version_range': run.version_range,
                'allow_dirty_workspace': body.allow_dirty_workspace}
    if operation == 'svn/resolve':
        return {'project_id': project_id, 'module_rel_path': run.module_rel_path,
                'branch_rel_path': run.branch_rel_path,
                'resolutions': [{'path': item.path, 'accept': item.accept} for item in body.resolutions],
                'rebuild_atlas': body.rebuild_atlas, 'bundle_ui_atlas': body.bundle_ui_atlas,
                'build_target': body.build_target}
    if operation == 'svn/merge-abort':
        return {'project_id': project_id, 'module_rel_path': run.module_rel_path,
                'branch_rel_path': run.branch_rel_path, 'remove_unversioned': body.remove_unversioned}
    return {'project_id': project_id, 'mergeinfo_dirs': body.mergeinfo_dirs,
            'paths': body.paths, 'message': body.message}


def update_batch(session, batch):
    session.flush()
    statuses = set(session.scalars(select(MergeModuleRun.status).where(MergeModuleRun.merge_batch_id == batch.id)))
    if statuses == {'COMMITTED'}:
        batch.status = 'COMPLETED'
    elif statuses == {'ABORTED'}:
        batch.status = 'ABORTED'
    else:
        batch.status = 'IN_PROGRESS'
    batch.updated_at = now()


def conflicts(run):
    remaining = (run.resolve_result_json or {}).get('remaining_conflicts')
    if remaining is not None:
        return remaining
    return (run.merge_result_json or {}).get('conflicts', [])


def can_retry_atlas(run):
    return (run.status == 'FAILED' and run.workspace_owned and not run.operation_json
            and (run.resolve_result_json or {}).get('atlas_retry') is not None and not conflicts(run)
            and CATALOG_BY_NAME[run.module_name]['supports_atlas_rebuild'])


def commit_candidates(run, *, original=False):
    resolved = (run.resolve_result_json or {}).get('commit_scope')
    result = (None if original else resolved) or run.merge_result_json or {}
    statuses = {'A', 'M', 'D', 'R', 'C'} if original else {'A', 'M', 'D', 'R'}
    return (set(result.get('mergeinfo_dirs', [])),
            {item['path'] for item in result.get('changed_files', [])
             if not item['is_dir'] and item['status'] in statuses})


def record_ledger(session, project_id, run, job, remaining):
    for item in job['ledger']:
        if item['path'] in remaining:
            continue
        exists = session.scalar(select(ChannelLedger.id).where(
            ChannelLedger.project_id == project_id,
            ChannelLedger.file_path == item['path'],
            ChannelLedger.source_merge_run_id == run.id,
        ))
        if exists:
            continue
        session.add(ChannelLedger(project_id=project_id, file_path=item['path'],
            category=item['ledger_category'] or 'OTHER', summary=item['ledger_summary'],
            related_rev=bounds(run.version_range)[1], source_merge_run_id=run.id,
            created_by=job['decided_by']))


async def build_commit_scope(runner, project_id, branch_rel_path, merge_result, dirs, files):
    status = await runner.svn_status(project_id, [branch_rel_path])
    by_path = {item['path']: item for item in status}
    snapshot = dict(merge_result)
    snapshot['changed_files'] = [{**item, **by_path[item['path']]} for item in snapshot['changed_files']
        if item['path'] in dirs | files and item['path'] in by_path]
    snapshot['mergeinfo_dirs'] = [path for path in snapshot['mergeinfo_dirs']
        if path in by_path and by_path[path]['item'] == 'normal'
        and by_path[path]['properties'] == 'modified' and by_path[path]['status'] == 'M']
    return snapshot


async def drive(state, run_id):
    with state.db.read() as session:
        run = session.get(MergeModuleRun, run_id)
        job = run.operation_json
    operation = job['operation']
    runner = state.runner
    next_run_id = None

    def accepted(value):
        save_run(state, run_id, runner_job_id=value)

    def report(message, cursor):
        state.workflow.log(f'merge-{run_id}', message)
        job['cursor'] = cursor
        save_run(state, run_id, operation_json=job)

    try:
        async with state.workflow.runner_lock:
            result = await runner.run_job(operation, job['payload'], key=job['key'], job_id=run.runner_job_id,
                on_job=accepted, cursor=job.get('cursor', '0'), log=report)
            if operation == 'svn/resolve' and not result['remaining_conflicts']:
                # mine-full 可能使文件回到 BASE；只保留仍有改动的已知精确提交目标。
                dirs, files = commit_candidates(run, original=True)
                snapshot = await build_commit_scope(runner, job['payload']['project_id'], run.branch_rel_path,
                                                    run.merge_result_json, dirs, files)
            else:
                snapshot = None

        # 自动合并模式：若合并产生冲突且开启 auto_resolve，自动调用 AI 研判并解决可自动处理的冲突，直接推进到待审批提交。
        if operation == 'svn/merge' and result['has_conflicts'] and job.get('auto_resolve'):
            state.workflow.log(f'merge-{run_id}', f"检测到 {len(result['conflicts'])} 项冲突，正在自动调用 AI 研判并尝试自动处理…")
            with state.db.write() as session:
                row = session.get(MergeModuleRun, run_id)
                batch = session.get(MergeBatch, row.merge_batch_id)
                row.merge_result_json = result
                row.status = 'RESOLVING'
                project_id = batch.project_id
                run_view = {**row.view(), 'target_lang': get_project(session, project_id).target_lang}
                module_name = row.module_name
                module_rel_path = row.module_rel_path
                branch_rel_path = row.branch_rel_path
                decided_by = job.get('decided_by') or batch.created_by
                update_batch(session, batch)
            try:
                analysis = await analyze_merge_conflicts(project_id, run_view, read_session=state.db.read, **report_inputs(state))
            except Exception as exc:
                state.workflow.log(f'merge-{run_id}', f'AI 冲突研判失败，转为人工处理：{exc}')
                with state.db.write() as session:
                    row = session.get(MergeModuleRun, run_id)
                    row.status, row.finished_at, row.operation_json = 'CONFLICT_REVIEW', now(), None
                    update_batch(session, session.get(MergeBatch, row.merge_batch_id))
                return

            by_path = {item['path']: item for item in analysis.get('items', [])}
            conflict_paths = list(dict.fromkeys(item['path'] for item in result['conflicts']))
            auto_resolutions = []
            auto_ledger = []
            for path in conflict_paths:
                advice = by_path.get(path)
                recommended = advice.get('recommended') if advice else None
                if recommended in {'theirs-full', 'mine-full'}:
                    auto_resolutions.append({'path': path, 'accept': recommended})
                    if recommended == 'mine-full' and advice.get('suggest_save_ledger') and advice.get('reason'):
                        auto_ledger.append({'path': path, 'ledger_summary': advice['reason'][:2000], 'ledger_category': 'OTHER'})

            if not auto_resolutions:
                state.workflow.log(f'merge-{run_id}', 'AI 研判建议全部冲突需人工精细合并，已停留在冲突处理界面。')
                with state.db.write() as session:
                    row = session.get(MergeModuleRun, run_id)
                    row.resolve_result_json = {'ai_analysis': analysis}
                    row.status, row.finished_at, row.operation_json = 'CONFLICT_REVIEW', now(), None
                    update_batch(session, session.get(MergeBatch, row.merge_batch_id))
                return

            rebuild_atlas = bool(analysis.get('suggest_rebuild_atlas') and CATALOG_BY_NAME[module_name]['supports_atlas_rebuild'])
            state.workflow.log(f'merge-{run_id}', f'AI 研判完成，正在自动处理 {len(auto_resolutions)}/{len(conflict_paths)} 个冲突路径…')
            resolve_payload = {
                'project_id': project_id, 'module_rel_path': module_rel_path, 'branch_rel_path': branch_rel_path,
                'resolutions': auto_resolutions, 'rebuild_atlas': rebuild_atlas,
                'bundle_ui_atlas': False, 'build_target': None,
            }
            async with state.workflow.runner_lock:
                resolve_result = await runner.run_job('svn/resolve', resolve_payload, key=uid(),
                                                      job_id=None, on_job=lambda _: None, cursor='0',
                                                      log=lambda msg, cur: state.workflow.log(f'merge-{run_id}', msg))
                if not resolve_result['remaining_conflicts']:
                    dirs = set(result.get('mergeinfo_dirs', []))
                    files = {item['path'] for item in result.get('changed_files', [])
                             if not item['is_dir'] and item['status'] in {'A', 'M', 'D', 'R', 'C'}}
                    auto_snapshot = await build_commit_scope(runner, project_id, branch_rel_path, result, dirs, files)
                else:
                    auto_snapshot = None
            state.workflow.log(f'merge-{run_id}', 'AI 自动冲突处理完成。')
            with state.db.write() as session:
                row = session.get(MergeModuleRun, run_id)
                batch = session.get(MergeBatch, row.merge_batch_id)
                merged_resolve = {
                    **resolve_result,
                    'ai_analysis': analysis,
                    'auto_resolved': True,
                    'auto_resolutions': auto_resolutions,
                }
                if auto_snapshot is not None:
                    merged_resolve['commit_scope'] = auto_snapshot
                row.resolve_result_json = merged_resolve
                remaining = {item['path'] for item in resolve_result['remaining_conflicts']}
                row.status = 'CONFLICT_REVIEW' if remaining else 'READY_COMMIT'
                record_ledger(session, batch.project_id, row, {'ledger': auto_ledger, 'decided_by': decided_by}, remaining)
                row.finished_at, row.operation_json = now(), None
                update_batch(session, batch)
            return

        state.workflow.log(f'merge-{run_id}', '操作完成。')
        with state.db.write() as session:
            row = session.get(MergeModuleRun, run_id)
            batch = session.get(MergeBatch, row.merge_batch_id)
            if operation == 'svn/merge':
                row.merge_result_json = result
                row.status = 'CONFLICT_REVIEW' if result['has_conflicts'] else 'READY_COMMIT'
            elif operation == 'svn/resolve':
                prev_analysis = (row.resolve_result_json or {}).get('ai_analysis')
                merged_resolve = dict(result)
                if snapshot is not None:
                    merged_resolve['commit_scope'] = snapshot
                if prev_analysis is not None:
                    merged_resolve['ai_analysis'] = prev_analysis
                row.resolve_result_json = merged_resolve
                remaining = {item['path'] for item in result['remaining_conflicts']}
                row.status = 'CONFLICT_REVIEW' if remaining else 'READY_COMMIT'
                record_ledger(session, batch.project_id, row, job, remaining)
            elif operation == 'svn/merge-commit':
                row.status, row.commit_rev = 'COMMITTED', result['revision']
                row.commit_message = job['payload']['message']
                row.workspace_owned = False
                if job.get('auto_next'):
                    candidate = session.scalar(select(MergeModuleRun).where(
                        MergeModuleRun.merge_batch_id == batch.id,
                        MergeModuleRun.status == 'PENDING',
                    ).order_by(MergeModuleRun.sort_order, MergeModuleRun.id).limit(1))
                    if candidate:
                        next_run_id = candidate.id
            else:
                row.status, row.workspace_owned = 'ABORTED', False
            row.finished_at, row.operation_json = now(), None
            update_batch(session, batch)

        if next_run_id:
            start_auto_merge(state, next_run_id)
    except Exception as exc:
        # 已接受的任务可能仍在 Runner 上运行；恢复时继续原任务/幂等键，绝不再次提交。
        terminal = isinstance(exc, RunnerFailure) and exc.terminal
        rejected = isinstance(exc, RunnerFailure) and exc.status in {404, 409, 422}
        message = str(exc) if isinstance(exc, RunnerFailure) else '操作尚未确认完成，请恢复 Runner 任务。'
        state.workflow.log(f'merge-{run_id}', message)
        with state.db.write() as session:
            row = session.get(MergeModuleRun, run_id)
            row.status, row.finished_at, row.error_message = 'FAILED', now(), message
            if terminal or (rejected and not row.runner_job_id):
                row.operation_json = None
                if operation == 'svn/merge' and (not row.runner_job_id or exc.code in {
                        'DIRTY_WORKING_COPY', 'MERGE_TARGET_NOT_FOUND'}):
                    row.workspace_owned = False
                    row.status = 'PREVIEWED' if row.preview_json else 'PENDING'
                if operation == 'svn/merge-commit':
                    row.status = 'READY_COMMIT'
                result = getattr(exc, 'result', None)
                if operation == 'svn/resolve' and isinstance(result, dict) and 'remaining_conflicts' in result:
                    row.resolve_result_json = result
                    remaining = {item['path'] for item in result['remaining_conflicts']}
                    record_ledger(session, job['payload']['project_id'], row, job, remaining)
                    if remaining:
                        row.status = 'CONFLICT_REVIEW'
                    elif job['payload']['rebuild_atlas']:
                        row.resolve_result_json = {**result, 'atlas_retry': {
                            'bundle_ui_atlas': job['payload']['bundle_ui_atlas'],
                            'build_target': job['payload']['build_target'],
                        }}
                elif operation == 'svn/resolve':
                    row.status = 'CONFLICT_REVIEW' if conflicts(row) else 'FAILED'
            update_batch(session, session.get(MergeBatch, row.merge_batch_id))
            if not isinstance(exc, (RunnerFailure, TimeoutError)):
                logger.exception('合并任务异常：%s', run_id)


def schedule_job(state, run_id):
    task = asyncio.create_task(drive(state, run_id))
    state.merge_tasks.add(task)
    task.add_done_callback(state.merge_tasks.discard)


def validate_operation(session, batch, run, operation, body):
    if run.status in ACTIVE or run.operation_json:
        raise HTTPException(409, '该模块已有操作正在执行或等待恢复。')
    if operation == 'svn/merge':
        if run.status not in STARTABLE or run.workspace_owned:
            raise HTTPException(409, '请先完成当前操作或回退，再执行合并。')
        target = run.branch_rel_path.replace('\\', '/').casefold().rstrip('/')
        scopes = session.scalars(select(MergeModuleRun.branch_rel_path).join(MergeBatch).where(
            MergeBatch.project_id == batch.project_id, MergeModuleRun.workspace_owned.is_(True)))
        for scope in scopes:
            scope = scope.replace('\\', '/').casefold().rstrip('/')
            if target == scope or target.startswith(scope + '/') or scope.startswith(target + '/'):
                raise HTTPException(409, '目标目录与另一条未提交或未回退的合并重叠。')
    elif operation == 'svn/resolve':
        retry_atlas = can_retry_atlas(run)
        if not (run.status == 'CONFLICT_REVIEW' or retry_atlas) or not run.workspace_owned:
            raise HTTPException(409, '当前模块没有可处理的冲突或重建任务。')
        paths = [item.path for item in body.resolutions]
        if len(set(paths)) != len(paths) or set(paths) - {item['path'] for item in conflicts(run)}:
            raise HTTPException(422, '仅可选择当前冲突列表中的文件，每个文件只能选择一次。')
        if not paths and not (retry_atlas and body.rebuild_atlas):
            raise HTTPException(422, '请选择至少一个冲突文件。')
        if (body.rebuild_atlas or body.bundle_ui_atlas) and not CATALOG_BY_NAME[run.module_name]['supports_atlas_rebuild']:
            raise HTTPException(422, '该模块不支持图集重建。')
        if body.bundle_ui_atlas and not body.rebuild_atlas:
            raise HTTPException(422, '打包 UIAtlas 需要启用图集重建。')
    elif operation == 'svn/merge-commit':
        if run.status != 'READY_COMMIT' or not run.workspace_owned:
            raise HTTPException(409, '该模块尚未达到可提交状态。')
        dirs, files = commit_candidates(run)
        if set(body.mergeinfo_dirs) - dirs or set(body.paths) - files:
            raise HTTPException(422, '只能审批该模块合并结果中的目录属性和变更文件。')
    elif not run.workspace_owned:
        raise HTTPException(409, '当前模块没有可回退的合并现场。')


def start_operation(request, batch_id, run_id, operation, body):
    settings_origin(request)
    with request.app.state.db.write() as session:
        batch = get_batch(session, batch_id)
        run = get_run(session, batch_id, run_id)
        validate_operation(session, batch, run, operation, body)
        payload = job_payload(run, batch.project_id, operation, body)
        ledger = [{'path': item.path, 'ledger_summary': item.ledger_summary,
                   'ledger_category': item.ledger_category} for item in getattr(body, 'resolutions', [])
                  if item.save_to_ledger]
        run.status = RUNNING[operation]
        run.started_at = now()
        run.finished_at = None
        run.error_message = ''
        run.log_path = f'merge-{run_id}.jsonl'
        run.runner_job_id = None
        if operation == 'svn/merge':
            run.workspace_owned = True
            run.merge_result_json = run.resolve_result_json = None
        elif operation in {'svn/resolve', 'svn/merge-abort'} and run.resolve_result_json:
            run.resolve_result_json = {key: value for key, value in run.resolve_result_json.items()
                                       if key not in {'ai_analysis', 'config_verify'}} or None
        run.operation_json = {'operation': operation, 'payload': payload, 'key': uid(),
                              'ledger': ledger, 'decided_by': getattr(body, 'decided_by', batch.created_by),
                              'auto_resolve': bool(getattr(body, 'auto_resolve', False)),
                              'auto_next': bool(getattr(body, 'auto_next', False))}
        update_batch(session, batch)
    schedule_job(request.app.state, run_id)
    return {'batch_id': batch_id, 'run_id': run_id, 'status': RUNNING[operation]}


def start_auto_merge(state, run_id) -> bool:
    with state.db.write() as session:
        run = session.get(MergeModuleRun, run_id)
        if not run or run.status not in STARTABLE or run.workspace_owned or run.operation_json:
            return False
        batch = session.get(MergeBatch, run.merge_batch_id)
        if not batch:
            return False
        try:
            validate_operation(session, batch, run, 'svn/merge', Execute(auto_resolve=True))
        except HTTPException:
            return False
        payload = job_payload(run, batch.project_id, 'svn/merge', Execute(auto_resolve=True))
        run.status = RUNNING['svn/merge']
        run.started_at = now()
        run.finished_at = None
        run.error_message = ''
        run.log_path = f'merge-{run_id}.jsonl'
        run.runner_job_id = None
        run.workspace_owned = True
        run.merge_result_json = run.resolve_result_json = None
        run.operation_json = {'operation': 'svn/merge', 'payload': payload, 'key': uid(),
                              'ledger': [], 'decided_by': batch.created_by, 'auto_resolve': True}
        update_batch(session, batch)
    schedule_job(state, run_id)
    return True


def resume_jobs(state):
    with state.db.read() as session:
        for run_id in session.scalars(select(MergeModuleRun.id).where(MergeModuleRun.status.in_(ACTIVE))):
            schedule_job(state, run_id)


@router.get('/catalog')
def catalog():
    return catalog_view()


@router.post('', status_code=201)
async def create(body: MergeCreate, request: Request):
    settings_origin(request)
    first_run_id = None
    with request.app.state.db.write() as session:
        project = get_project(session, body.project_id)
        names = set()
        for item in body.modules:
            if item.module_name in names or item.module_name not in CATALOG_BY_NAME:
                raise HTTPException(422, f'合并模块不在 20 模块目录中：{item.module_name}')
            names.add(item.module_name)
        batch = MergeBatch(project_id=project.id, title=body.title, created_by=body.created_by)
        session.add(batch)
        session.flush()
        configured = {row['name']: row for row in project.export_modules_json}
        created_runs = []
        for item in sorted(body.modules, key=lambda value: CATALOG_BY_NAME[value.module_name]['sort_order']):
            catalog_item = CATALOG_BY_NAME[item.module_name]
            project_item = configured.get(item.module_name, {})
            module_path = project_item.get('relative_path', catalog_item['module_rel_path']).replace('\\', '/')
            branch_path = (project_item.get('branch_relative_path') or module_path).replace('\\', '/')
            row = MergeModuleRun(merge_batch_id=batch.id, priority_group=catalog_item['priority_group'],
                sort_order=catalog_item['sort_order'], module_name=item.module_name,
                module_rel_path=module_path, branch_rel_path=branch_path, version_range=item.version_range)
            session.add(row)
            created_runs.append(row)
        session.flush()
        batch_id = batch.id
        if body.auto_run and created_runs:
            first_run_id = created_runs[0].id
        if not first_run_id:
            return details(session, batch)
    start_auto_merge(request.app.state, first_run_id)
    with request.app.state.db.read() as session:
        return details(session, get_batch(session, batch_id))


@router.get('/catalog/{module_name}/svn-log')
async def module_log(module_name: str, request: Request, project_id: Name):
    if module_name not in CATALOG_BY_NAME:
        raise HTTPException(404, '合并模块不存在。')
    with request.app.state.db.read() as session:
        project = get_project(session, project_id)
        path = next((item['relative_path'] for item in project.export_modules_json if item['name'] == module_name),
                    CATALOG_BY_NAME[module_name]['module_rel_path'])
    return await request.app.state.runner.svn_log(project_id, 'trunk', path, 10)


@router.get('')
def list_batches(request: Request, project_id: Name, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    with request.app.state.db.read() as session:
        get_project(session, project_id)
        query = select(MergeBatch).where(MergeBatch.project_id == project_id).order_by(
            MergeBatch.updated_at.desc(), MergeBatch.id.desc()).limit(limit).offset(offset)
        result = []
        for batch in session.scalars(query):
            statuses = list(session.scalars(select(MergeModuleRun.status).where(MergeModuleRun.merge_batch_id == batch.id)))
            result.append({**batch.view(), 'module_count': len(statuses), 'committed_count': statuses.count('COMMITTED')})
        return result


@router.get('/{batch_id}')
def get(batch_id: RunId, request: Request):
    with request.app.state.db.read() as session:
        return details(session, get_batch(session, batch_id))


@router.post('/{batch_id}/modules/{run_id}/preview')
async def preview(batch_id: RunId, run_id: RunId, request: Request):
    settings_origin(request)
    state = request.app.state
    async with state.workflow.runner_lock:
        with state.db.read() as session:
            batch = get_batch(session, batch_id)
            run = get_run(session, batch_id, run_id)
            if run.status not in STARTABLE or run.workspace_owned:
                raise HTTPException(409, '请先完成或回退当前合并。')
            started_at = run.started_at
            payload = (batch.project_id, run.module_rel_path, run.branch_rel_path, run.version_range)
        result = await request.app.state.runner.merge_preview(*payload)
        with state.db.write() as session:
            run = get_run(session, batch_id, run_id)
            if run.status not in STARTABLE or run.workspace_owned or run.started_at != started_at:
                raise HTTPException(409, '模块状态已变化，请刷新后重试。')
            run.preview_json, run.status, run.error_message = result, 'PREVIEWED', ''
        update_batch(session, get_batch(session, batch_id))
        return view_run(run)


def report_snapshot(run):
    return (run.status, run.started_at, run.finished_at, run.runner_job_id, run.operation_json)


def save_report(state, batch_id, run_id, snapshot, key, result):
    with state.db.write() as session:
        run = get_run(session, batch_id, run_id)
        if report_snapshot(run) != snapshot:
            raise HTTPException(409, '模块状态已变化，请刷新后重新生成报告。')
        run.resolve_result_json = {**(run.resolve_result_json or {}), key: result}
    return result


def report_inputs(state):
    settings = state.settings
    secrets = (settings.runner.token.get_secret_value(), settings.llm.api_key.get_secret_value(),
               settings.webhook.url.get_secret_value())

    def clean(value, limit):
        return redact_text(str(value), secrets)[:limit]

    return {'svn_log': state.runner.svn_log, 'llm': state.llm if settings.llm.copilot_enabled else None,
            'clean': clean, 'secrets': secrets}


@router.post('/{batch_id}/modules/{run_id}/analyze-conflicts')
async def analyze_conflicts(batch_id: RunId, run_id: RunId, request: Request):
    settings_origin(request)
    state = request.app.state
    with state.db.read() as session:
        batch = get_batch(session, batch_id)
        run = get_run(session, batch_id, run_id)
        if (run.operation_json or not conflicts(run) or not (run.status == 'CONFLICT_REVIEW'
                or (run.status == 'FAILED' and run.workspace_owned))):
            raise HTTPException(409, '当前模块没有可研判的待处理冲突。')
        project_id = batch.project_id
        run_view = {**run.view(), 'target_lang': get_project(session, project_id).target_lang}
        snapshot = report_snapshot(run)
    task = asyncio.current_task()
    state.copilot_requests.add(task)
    try:
        result = await analyze_merge_conflicts(project_id, run_view, read_session=state.db.read, **report_inputs(state))
        return save_report(state, batch_id, run_id, snapshot, 'ai_analysis', result)
    finally:
        state.copilot_requests.discard(task)


@router.post('/{batch_id}/modules/{run_id}/verify-config')
async def verify_config(batch_id: RunId, run_id: RunId, request: Request):
    settings_origin(request)
    state = request.app.state
    with state.db.read() as session:
        batch = get_batch(session, batch_id)
        run = get_run(session, batch_id, run_id)
        if run.module_name != 'XlsData':
            raise HTTPException(422, '仅 XlsData 模块可核验 Lua 配置。')
        if run.status in ACTIVE or run.operation_json:
            raise HTTPException(409, '请等待当前操作完成后再核验配置。')
        project_id = batch.project_id
        project = get_project(session, project_id)
        snapshot = report_snapshot(run)
        xlsdata_path, version_range = run.module_rel_path, run.version_range if run.merge_result_json else ''
        modules = {row['name']: row for row in project.export_modules_json}
    workspace = state.settings.qa_workspaces.get(project_id)
    overrides = workspace.module_paths if workspace else {}
    lua = modules.get('Lua', {})
    trunk_lua = lua.get('relative_path', CATALOG_BY_NAME['Lua']['module_rel_path'])
    branch_lua = overrides.get('Lua') or lua.get('branch_relative_path') or trunk_lua
    trunk_config = modules.get('LuaConfig', {}).get('relative_path') or trunk_lua + '/config'
    branch_config = (overrides.get('LuaConfig') or modules.get('LuaConfig', {}).get('branch_relative_path')
                     or (trunk_config if 'LuaConfig' in modules else branch_lua + '/config'))
    task = asyncio.current_task()
    state.copilot_requests.add(task)
    try:
        result = await verify_xlsdata_config(project_id, svn_status=state.runner.svn_status,
            branch_config_path=branch_config.replace('\\', '/'), trunk_config_path=trunk_config.replace('\\', '/'),
            xlsdata_path=xlsdata_path, version_range=version_range, **report_inputs(state))
        return save_report(state, batch_id, run_id, snapshot, 'config_verify', result)
    finally:
        state.copilot_requests.discard(task)


@router.post('/{batch_id}/modules/{run_id}/execute', status_code=202)
async def execute(batch_id: RunId, run_id: RunId, request: Request, body: Execute = Execute()):
    return start_operation(request, batch_id, run_id, 'svn/merge', body)


@router.post('/{batch_id}/modules/{run_id}/resolve', status_code=202)
async def resolve(batch_id: RunId, run_id: RunId, body: Resolve, request: Request):
    return start_operation(request, batch_id, run_id, 'svn/resolve', body)


@router.post('/{batch_id}/modules/{run_id}/commit', status_code=202)
async def commit(batch_id: RunId, run_id: RunId, body: Commit, request: Request):
    return start_operation(request, batch_id, run_id, 'svn/merge-commit', body)


@router.post('/{batch_id}/modules/{run_id}/abort', status_code=202)
async def abort(batch_id: RunId, run_id: RunId, request: Request, body: Abort = Abort()):
    return start_operation(request, batch_id, run_id, 'svn/merge-abort', body)


@router.post('/{batch_id}/modules/{run_id}/resume', status_code=202)
async def resume(batch_id: RunId, run_id: RunId, request: Request):
    settings_origin(request)
    with request.app.state.db.write() as session:
        run = get_run(session, batch_id, run_id)
        if run.status != 'FAILED' or not run.operation_json:
            raise HTTPException(409, '当前没有需要恢复的 Runner 任务。')
        status = RUNNING[run.operation_json['operation']]
        run.status, run.finished_at, run.error_message = status, None, ''
    schedule_job(request.app.state, run_id)
    return {'batch_id': batch_id, 'run_id': run_id, 'status': status}


def translation_ranges(session, batch):
    project = get_project(session, batch.project_id)
    committed = list(session.scalars(select(MergeModuleRun).where(
        MergeModuleRun.merge_batch_id == batch.id, MergeModuleRun.status == 'COMMITTED')))
    ranges = {}
    for module in project.export_modules_json:
        name = module['name']
        if name not in {'UISprite', 'UITexture', 'Texture'}:
            continue
        path = module['relative_path'].replace('\\', '/').casefold()
        hits = [row.version_range for row in committed if row.module_name == name or (
            name == 'Texture' and row.module_name == '美术工程' and
            path.startswith(row.module_rel_path.casefold() + '/'))]
        if hits:
            ranges[name] = ','.join(hits)
    return ranges


@router.post('/{batch_id}/translation', status_code=201)
def start_translation(batch_id: RunId, body: Translation, request: Request):
    settings_origin(request)
    with request.app.state.db.write() as session:
        batch = get_batch(session, batch_id)
        if linked := batch.linked_translation_batch_id:
            return {'id': linked}
        ranges = translation_ranges(session, batch)
        if not ranges:
            raise HTTPException(409, '请先提交可衔接图片翻译的模块。')
        plan, _ = create_plan(session, BatchCreate(project_id=batch.project_id, created_by=body.created_by,
                                  workflow_type='ART_ONLY', version_ranges_json=ranges), reuse_matching=True)
        batch.linked_translation_batch_id = plan.id
        return {'id': plan.id}


async def stream_logs(request, run_id, offset):
    path = log_path(request.app.state, run_id)
    while True:
        if path.is_file():
            with path.open('rb') as stream:
                offset = min(offset, path.stat().st_size)
                stream.seek(offset)
                lines = stream.readlines(65536)
            for line in lines:
                if line.endswith(b'\n'):
                    offset += len(line)
                    yield {'event': 'log', 'id': str(offset), 'data': line.decode('utf-8').rstrip('\n')}
            if lines and lines[-1].endswith(b'\n'):
                continue
        with request.app.state.db.read() as session:
            run = session.get(MergeModuleRun, run_id)
            status = run.status if run else 'FAILED'
        if status not in ACTIVE:
            yield {'event': 'done', 'data': json.dumps({'status': status}, ensure_ascii=False)}
            return
        await asyncio.sleep(.2)


@router.get('/{batch_id}/modules/{run_id}/logs')
async def logs(batch_id: RunId, run_id: RunId, request: Request,
               last_event_id: str = Header('0', pattern=r'^\d{1,18}$')):
    with request.app.state.db.read() as session:
        get_batch(session, batch_id)
        get_run(session, batch_id, run_id)
    return EventSourceResponse(stream_logs(request, run_id, int(last_event_id)))
