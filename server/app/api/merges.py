import asyncio
import json
import logging
import mimetypes
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse
from PIL import Image
from sse_starlette.sse import EventSourceResponse
from sqlalchemy import select

from runner.app.adapters.svn_cli import SvnCli, peg
from runner.app.config import inside, safe_absolute
from runner.app.schemas import RunnerError

from ..ai.config_verify import verify_xlsdata_config
from ..ai.conflict_analysis import (
    analyze_merge_conflicts, channel_ledger_hits, find_conflict_image_sides, load_channel_ledger,
)
from ..ai.llm_client import redact_text
from ..clients.runner_client import RunnerFailure
from ..clients.webhook import send_notice
from ..db.models import ChannelLedger, MergeBatch, MergeModuleRun, now, uid
from ..schemas import BatchCreate, Name, bounds
from ..workflow.conflict_review import rate_conflict_review_priority, review_priority_counts
from ..workflow.merge_catalog import CATALOG_BY_NAME, catalog_view, resolve_branch_rel_path
from ..workflow.merge_schemas import Abort, Commit, Execute, MergeCreate, Resolve, Rollback, RunId, Translation
from .batches import create_plan
from .projects import get_project
from .settings import settings_origin

router = APIRouter(prefix='/api/merges', tags=['版本合并'])
logger = logging.getLogger(__name__)
ACTIVE = {'MERGING', 'RESOLVING', 'COMMITTING', 'ROLLING_BACK'}
STARTABLE = {'PENDING', 'PREVIEWED', 'ABORTED'}
RUNNING = {'svn/merge': 'MERGING', 'svn/resolve': 'RESOLVING',
           'svn/merge-commit': 'COMMITTING', 'svn/merge-abort': 'RESOLVING', 'svn/merge-reverse': 'ROLLING_BACK'}
AUTO_PAUSE = '触发安全熔断：存在无法自动处理的冲突，已暂停自动提交。'
INCOMPLETE_PAUSE = '触发安全熔断：SVN 跳过路径或未完整应用合并，请人工核对。'
REVERSE_CONFLICT = '反向回滚产生冲突，请查看本地工作副本手工处理或点放弃回退。'
MAX_MERGE_PASSES = 120


def max_merge_passes(version_range: str) -> int:
    segments = len([part for part in (version_range or '').split(',') if part.strip()])
    return min(MAX_MERGE_PASSES, max(30, segments + 5))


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


def _strip_merged_content(analysis):
    if not isinstance(analysis, dict) or not isinstance(analysis.get('items'), list):
        return analysis
    return {
        **analysis,
        'items': [{k: v for k, v in item.items() if k != 'merged_content'} if isinstance(item, dict) else item
                  for item in analysis['items']],
    }


def view_run(row):
    data = row.view()
    operation = data.pop('operation_json') or {}
    resolve_json = data.get('resolve_result_json')
    if isinstance(resolve_json, dict) and 'ai_analysis' in resolve_json:
        data['resolve_result_json'] = {**resolve_json, 'ai_analysis': _strip_merged_content(resolve_json['ai_analysis'])}
    return {**data, 'active_operation': operation.get('operation'),
            'recovery_required': bool(operation and row.status == 'FAILED'),
            'can_retry_atlas': can_retry_atlas(row),
            'review_priority_counts': review_priority_counts((resolve_json or {}).get('auto_resolutions', []))}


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
        conflict_meta = conflicts_by_path(conflicts(run))
        ai_by_path = {
            item['path']: item for item in ((run.resolve_result_json or {}).get('ai_analysis') or {}).get('items', [])
            if isinstance(item, dict) and item.get('path')
        }
        runner_resolutions = []
        for item in body.resolutions:
            if item.accept == 'ai-merge':
                content = item.merged_content
                if content is None:
                    content = (ai_by_path.get(item.path) or {}).get('merged_content')
                if content is None:
                    raise HTTPException(422, f'缺少 {item.path} 的 AI 融合代码，请先重新运行 AI 冲突研判。')
                accept = 'working'
            elif item.merged_content is not None:
                content, accept = item.merged_content, item.accept
            else:
                content, accept = None, item.accept
            resolution = {'path': item.path, 'accept': accept}
            if content is not None:
                if not fusion_is_supported(conflict_meta[item.path]):
                    raise HTTPException(422, f'{item.path}：AI 融合仅支持非二进制文本冲突。')
                if accept != 'working' or not valid_fusion(item.path, content):
                    raise HTTPException(422, f'{item.path}：融合策略或内容未通过校验。')
                resolution['merged_content'] = content
            runner_resolutions.append(resolution)
        return {'project_id': project_id, 'module_rel_path': run.module_rel_path,
                'branch_rel_path': run.branch_rel_path,
                'resolutions': runner_resolutions,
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
    if 'ROLLING_BACK' in statuses:
        batch.status = 'ROLLING_BACK'
    elif statuses == {'ROLLED_BACK'}:
        batch.status = 'ROLLED_BACK'
    elif statuses == {'COMMITTED'}:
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
    dir_statuses = {'A', 'D', 'R', 'C'} if original else {'A', 'D', 'R'}
    dirs = set(result.get('mergeinfo_dirs', [])) | {
        item['path'] for item in result.get('changed_files', [])
        if item.get('is_dir') and item['status'] in dir_statuses
    }
    return (dirs,
            {item['path'] for item in result.get('changed_files', [])
              if not item['is_dir'] and item['status'] in statuses})


def save_committed_scope(run, payload, result):
    scope = (run.resolve_result_json or {}).get('commit_scope') or run.merge_result_json or {}
    files = set(result.get('committed_files', payload['paths']))
    dirs = result.get('committed_mergeinfo_dirs', payload['mergeinfo_dirs'])
    run.resolve_result_json = {**(run.resolve_result_json or {}), 'committed_scope': {
        'changed_files': [item for item in scope.get('changed_files', []) if item['path'] in files],
        'mergeinfo_dirs': dirs,
    }}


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
        if path in by_path and (
            (by_path[path]['item'] == 'normal' and by_path[path]['properties'] == 'modified'
             and by_path[path]['status'] == 'M')
            or by_path[path]['status'] in {'A', 'D', 'R'}
        )]
    return snapshot


def queue_operation(run, operation, payload, **options):
    run.status = RUNNING[operation]
    run.started_at, run.finished_at = now(), None
    run.error_message = ''
    run.log_path = f'merge-{run.id}.jsonl'
    run.runner_job_id = None
    run.operation_json = {'operation': operation, 'payload': payload, 'key': uid(), **options}


def merge_ai_analysis(prev, current):
    if not prev:
        return current
    if not current:
        return prev
    by_path = {}
    for item in prev.get('items', []):
        if isinstance(item, dict) and item.get('path'):
            by_path[item['path']] = item
    for item in current.get('items', []):
        if isinstance(item, dict) and item.get('path'):
            by_path[item['path']] = item
    return {**with_analysis_items(current, list(by_path.values())),
            'degraded': bool(prev.get('degraded') or current.get('degraded'))}


def with_analysis_items(analysis, items):
    theirs = sum(1 for item in items if item.get('recommended') == 'theirs-full')
    mine = sum(1 for item in items if item.get('recommended') == 'mine-full')
    fusion = sum(1 for item in items if item.get('recommended') == 'ai-merge')
    manual = len(items) - theirs - mine - fusion
    fallback = sum(1 for item in items if item.get('rule_source') == 'auto_fallback')
    summary = (f'共分析 {len(items)} 个冲突文件：{theirs} 个建议采用主干，{mine} 个建议保留分支，'
               f'{fusion} 个 AI 融合代码，{manual} 个需人工确认'
               + (f'；其中 {fallback} 个按自动兜底策略处理。' if fallback else '。'))
    return {**analysis, 'items': items, 'summary': summary,
            'degraded': any(item.get('degraded', analysis.get('degraded', False)) for item in items)}


def merge_auto_resolutions(prev, current):
    merged = {}
    for item in [*(prev or []), *current]:
        if isinstance(item, dict) and item.get('path'):
            merged[(item['path'], item.get('pass_no'))] = item
    return list(merged.values())


def queue_merge(run, batch, body):
    mode = {'auto_resolve': body.auto_resolve or body.auto_commit, 'auto_commit': body.auto_commit,
            'confidence_threshold': body.confidence_threshold}
    queue_operation(run, 'svn/merge', job_payload(run, batch.project_id, 'svn/merge', body),
                    decided_by=batch.created_by, **mode, merge_pass=1)
    run.workspace_owned = True
    run.merge_result_json = None
    run.resolve_result_json = {'auto_mode': mode}


def job_auto_mode(job):
    return {'auto_resolve': bool(job.get('auto_resolve') or job.get('auto_commit')),
            'auto_commit': bool(job.get('auto_commit')), 'confidence_threshold': job.get('confidence_threshold', .80)}


def queue_continuation_merge(run, batch, job, *, next_pass):
    payload = {
        'project_id': batch.project_id,
        'module_rel_path': run.module_rel_path,
        'branch_rel_path': run.branch_rel_path,
        'version_range': run.version_range,
        'allow_dirty_workspace': True,
    }
    prev_resolve = dict(run.resolve_result_json or {})
    for stale_key in ('remaining_conflicts', 'commit_scope', 'config_verify'):
        prev_resolve.pop(stale_key, None)
    if prev_resolve.get('ai_analysis'):
        # 旧轮融合文本已失效，不能被当前轮的人工处理再次应用。
        prev_resolve['ai_analysis'] = _strip_merged_content(prev_resolve['ai_analysis'])
    prev_resolve.setdefault('auto_mode', job_auto_mode(job))
    prev_resolve['merge_passes'] = next_pass
    run.resolve_result_json = prev_resolve
    queue_operation(
        run, 'svn/merge', payload,
        decided_by=job.get('decided_by') or batch.created_by,
        **job_auto_mode(job),
        merge_pass=next_pass,
    )
    run.workspace_owned = True


def queue_rollback(run, batch, body, *, batch_rollback=False):
    queue_operation(run, 'svn/merge-reverse', {
        'project_id': batch.project_id, 'module_rel_path': run.module_rel_path,
        'branch_rel_path': run.branch_rel_path, 'revision': run.commit_rev,
        'message': f'[合并回滚] {run.module_name} r{run.commit_rev} · {body.decided_by}\n{body.reason}',
        'allow_dirty_workspace': False,
    }, decided_by=body.decided_by, reason=body.reason, batch_rollback=batch_rollback)
    run.workspace_owned = True


def finish_run(run):
    run.finished_at, run.operation_json = now(), None


async def pause_for_review(state, run_id, reason, *, analysis):
    state.workflow.log(f'merge-{run_id}', reason)
    with state.db.write() as session:
        row = session.get(MergeModuleRun, run_id)
        batch = session.get(MergeBatch, row.merge_batch_id)
        prev_resolve = dict(row.resolve_result_json or {})
        prev_resolve.setdefault('auto_mode', job_auto_mode(row.operation_json or {}))
        for stale_key in ('remaining_conflicts', 'commit_scope'):
            prev_resolve.pop(stale_key, None)
        if analysis is not None or 'ai_analysis' in prev_resolve:
            prev_resolve['ai_analysis'] = merge_ai_analysis(prev_resolve.get('ai_analysis'), analysis)
        else:
            prev_resolve['ai_analysis'] = None
        row.resolve_result_json = prev_resolve
        row.status, row.error_message = 'CONFLICT_REVIEW', reason
        finish_run(row)
        update_batch(session, batch)
    await notify_merge(state, batch.project_id, batch.id, batch.title, f'{row.module_name} · {reason}')


def completion_summary(session, batch):
    lines = ['版本合并全自动完成汇总']
    for run in session.scalars(select(MergeModuleRun).where(MergeModuleRun.merge_batch_id == batch.id)
                               .order_by(MergeModuleRun.sort_order)):
        resolved = (run.resolve_result_json or {}).get('auto_resolutions', [])
        fusion_count = sum(item['accept'] == 'ai-merge' for item in resolved)
        counts = review_priority_counts(resolved)
        lines.append(f'{run.module_name}：r{run.commit_rev} · AI 解冲突 {len(resolved)} · 融合代码 {fusion_count}'
                     f' · P0 × {counts["P0"]} · P1 × {counts["P1"]}')
    return '\n'.join(lines)


async def notify_merge(state, project_id, batch_id, title, message):
    settings = state.settings.webhook
    if not settings.url.get_secret_value():
        return
    text = f'{project_id} / {title}\n{message}'
    if settings.public_url:
        text += f'\n{settings.public_url.rstrip("/")}/workflows/merge/{batch_id}'
    try:
        if not (await send_notice(settings, state.webhook_http, text))['ok']:
            logger.warning('合并通知发送失败：%s', batch_id)
    except Exception:
        logger.warning('合并通知发送异常：%s', batch_id)


def reject_json_constant(token):
    raise ValueError(f'JSON 不支持数值常量 {token}')


def valid_fusion(path, content):
    if (not isinstance(content, str) or not content.strip() or len(content) > 4_000_000 or '\x00' in content
            or any(line.lstrip().startswith(('<<<<<<<', '|||||||', '=======', '>>>>>>>'))
                   for line in content.splitlines())):
        return False
    try:
        if Path(path).suffix.lower() == '.json':
            json.loads(content, parse_constant=reject_json_constant)
        elif Path(path).suffix.lower() == '.xml':
            ET.fromstring(content)
    except (ValueError, ET.ParseError, RecursionError):
        return False
    return True


def conflicts_by_path(entries):
    by_path = {}
    for entry in entries:
        by_path.setdefault(entry['path'], []).append(entry)
    return by_path


def fusion_is_supported(entries):
    return bool(entries) and all(entry.get('kind') == 'text' and not entry.get('is_binary')
                                 and not entry.get('tree_conflicted') for entry in entries)


def auto_review_reason(path, entries, advice):
    strategy = advice.get('recommended')
    if strategy not in {'mine-full', 'theirs-full', 'ai-merge'}:
        return f'{path}：需人工选择处理策略。'
    if strategy == 'ai-merge':
        if not fusion_is_supported(entries):
            return f'{path}：AI 融合仅支持非二进制文本冲突。'
        if not valid_fusion(path, advice.get('merged_content')):
            return f'{path}：融合内容未通过校验。'
    return ''


def auto_decision_issue(path, entries, advice):
    return auto_review_reason(path, entries, advice) or (
        f'{path}：AI 研判已降级。' if advice.get('degraded') or advice.get('rule_source') == 'fallback' else ''
    )


def advice_by_path(analysis):
    return {item['path']: {'degraded': analysis.get('degraded', False), **item}
            for item in analysis.get('items', []) if isinstance(item, dict) and item.get('path')}


async def read_conflict_analysis(state, run_id, project_id, run_view, branch_root, inputs):
    try:
        analysis = await analyze_merge_conflicts(project_id, run_view, read_session=state.db.read,
                                                  branch_root=branch_root, **inputs)
        if isinstance(analysis, dict):
            return analysis
    except Exception as exc:
        state.workflow.log(f'merge-{run_id}', f'AI 冲突研判失败：{exc}')
    return {'items': [], 'degraded': True, 'summary': 'AI 冲突研判失败，未取得建议。'}


async def retry_and_fallback(state, run_id, project_id, run_view, branch_root, inputs, conflict_meta, analysis, by_path):
    retry_paths = [path for path, entries in conflict_meta.items()
                   if auto_decision_issue(path, entries, by_path.get(path, {}))]
    if not retry_paths:
        return analysis

    state.workflow.log(f'merge-{run_id}', f'检测到 {len(retry_paths)} 项未能自动决策，正在自动重试 AI 研判…')
    retry_view = {**run_view, 'resolve_result_json': {**(run_view.get('resolve_result_json') or {}),
        'remaining_conflicts': [entry for path in retry_paths for entry in conflict_meta[path]]}}
    retry = await read_conflict_analysis(state, run_id, project_id, retry_view, branch_root, inputs)
    retried = advice_by_path(retry)
    ledger = None
    fallback_count = 0
    for path in retry_paths:
        first = by_path.get(path, {})
        latest = retried.get(path)
        issue = auto_decision_issue(path, conflict_meta[path], latest or {})
        if not issue:
            by_path[path] = latest
            continue

        original = {**first, **(latest or {})}
        hits = (latest or {}).get('ledger_hits') or first.get('ledger_hits')
        if not hits:
            if ledger is None:
                with state.db.read() as session:
                    ledger = load_channel_ledger(session, project_id, inputs['clean'])
            hits = channel_ledger_hits(ledger, path)
        confidence = original.get('confidence')
        if type(confidence) not in (int, float) or not 0 < confidence <= 1:
            confidence = .50
        issue = issue.removeprefix(f'{path}：')
        notes = dict.fromkeys(note for note in (first.get('reason'), (latest or {}).get('reason'), issue) if note)
        reason = '；'.join(notes) + '（已按自动兜底策略执行，如有误请一键回滚此模块）'
        original.pop('merged_content', None)
        original.pop('merged_preview', None)
        by_path[path] = {**original, 'path': path, 'ledger_hits': hits,
                         'recommended': 'mine-full' if hits else 'theirs-full', 'rule_source': 'auto_fallback',
                         'degraded': True, 'confidence': min(confidence, .50), 'reason': reason,
                         'suggest_save_ledger': False}
        fallback_count += 1

    if fallback_count:
        state.workflow.log(f'merge-{run_id}', f'{fallback_count} 项冲突将按台账选择单边兜底策略，列为 P0 优先复核。')
    return with_analysis_items(analysis, [by_path[path] for path in conflict_meta if path in by_path])


def update_auto_resolutions(resolve_result, job, remaining):
    resolved_now = [item for item in job.get('auto_resolutions', []) if item['path'] not in remaining]
    if resolved_now:
        resolve_result.update(auto_resolved=True, auto_resolutions=merge_auto_resolutions(
            resolve_result.get('auto_resolutions'), resolved_now))


async def config_report(state, project_id, xlsdata_path, version_range):
    with state.db.read() as session:
        modules = {row['name']: row for row in get_project(session, project_id).export_modules_json}
    workspace = state.settings.qa_workspaces.get(project_id)
    overrides = workspace.module_paths if workspace else {}
    lua = modules.get('Lua', {})
    trunk_lua = lua.get('relative_path', CATALOG_BY_NAME['Lua']['module_rel_path'])
    branch_lua = overrides.get('Lua') or lua.get('branch_relative_path') or trunk_lua
    trunk_config = modules.get('LuaConfig', {}).get('relative_path') or trunk_lua + '/config'
    branch_config = (overrides.get('LuaConfig') or modules.get('LuaConfig', {}).get('branch_relative_path')
                     or (trunk_config if 'LuaConfig' in modules else branch_lua + '/config'))
    return await verify_xlsdata_config(project_id, svn_status=state.runner.svn_status,
        branch_config_path=branch_config.replace('\\', '/'), trunk_config_path=trunk_config.replace('\\', '/'),
        xlsdata_path=xlsdata_path, version_range=version_range, **report_inputs(state))


def queue_auto_commit(run, batch, job):
    merge_result = run.merge_result_json or {}
    if merge_result.get('incomplete'):
        return INCOMPLETE_PAUSE
    if merge_result.get('more_revisions_pending'):
        return '触发安全熔断：SVN 仍有剩余未合并修订（E155015），禁止提交残缺合并结果。'
    dirs, files = commit_candidates(run)
    scope = (run.resolve_result_json or {}).get('commit_scope') or run.merge_result_json or {}
    unsupported = [item['path'] for item in scope.get('changed_files', [])
                   if item['path'] not in dirs | files]
    if unsupported:
        return f'触发安全熔断：存在不在精准提交范围内的改动（{unsupported[0]}），请人工核对。'
    if not dirs and not files:
        return '触发安全熔断：没有可精准提交的变更，请人工核对。'
    queue_operation(run, 'svn/merge-commit', {
        'project_id': batch.project_id, 'mergeinfo_dirs': sorted(dirs), 'paths': sorted(files),
        'strict_scope': run.branch_rel_path,
        'message': f'[AI自动合并] {run.module_name} r{run.version_range}',
    }, auto_commit=True, confidence_threshold=job.get('confidence_threshold', .80), auto_next=True)
    return ''


async def drive(state, run_id):
    with state.db.read() as session:
        run = session.get(MergeModuleRun, run_id)
        job = run.operation_json
    operation = job['operation']
    runner = state.runner
    next_run_id = None
    notice = None

    def accepted(value):
        save_run(state, run_id, runner_job_id=value)

    def report(message, cursor):
        state.workflow.log(f'merge-{run_id}', message)
        job['cursor'] = cursor
        save_run(state, run_id, operation_json=job)

    try:
        current_pass = int(job.get('merge_pass') or (run.resolve_result_json or {}).get('merge_passes') or 1)
        more_pending_before = bool((run.merge_result_json or {}).get('more_revisions_pending'))
        incomplete_before = bool((run.merge_result_json or {}).get('incomplete'))
        async with state.workflow.runner_lock:
            result = await runner.run_job(operation, job['payload'], key=job['key'], job_id=run.runner_job_id,
                on_job=accepted, cursor=job.get('cursor', '0'), log=report)
            if operation == 'svn/resolve' and not result['remaining_conflicts'] and not more_pending_before:
                # mine-full 可能使文件回到 BASE；只保留仍有改动的已知精确提交目标。
                dirs, files = commit_candidates(run, original=True)
                snapshot = await build_commit_scope(runner, job['payload']['project_id'], run.branch_rel_path,
                                                    run.merge_result_json, dirs, files)
            else:
                snapshot = None

        if operation == 'svn/merge' and result.get('incomplete'):
            save_run(state, run_id, merge_result_json=result)
            await pause_for_review(state, run_id, INCOMPLETE_PAUSE, analysis=None)
            return

        # 自动研判与解冲突后，根据是否启用自动提交决定推进到提交还是人工审批。
        if operation == 'svn/merge' and result['has_conflicts'] and job.get('auto_resolve'):
            state.workflow.log(f'merge-{run_id}', f"检测到 {len(result['conflicts'])} 项冲突，正在自动调用 AI 研判并尝试自动处理…")
            with state.db.write() as session:
                row = session.get(MergeModuleRun, run_id)
                batch = session.get(MergeBatch, row.merge_batch_id)
                row.merge_result_json = result
                row.status = 'RESOLVING'
                project_id = batch.project_id
                run_view = {**row.view(), 'target_lang': get_project(session, project_id).target_lang}
                module_rel_path = row.module_rel_path
                branch_rel_path = row.branch_rel_path
                decided_by = job.get('decided_by') or batch.created_by
                try:
                    branch_root = _resolve_branch_root(state, session, project_id)
                except HTTPException:
                    branch_root = None
                update_batch(session, batch)
            inputs = report_inputs(state)
            analysis = await read_conflict_analysis(state, run_id, project_id, run_view, branch_root, inputs)
            by_path = advice_by_path(analysis)
            conflict_meta = conflicts_by_path(result['conflicts'])
            if job.get('auto_commit'):
                if not conflict_meta:
                    await pause_for_review(state, run_id, AUTO_PAUSE, analysis=analysis)
                    return
                analysis = await retry_and_fallback(
                    state, run_id, project_id, run_view, branch_root, inputs, conflict_meta, analysis, by_path,
                )
            reasons = {path: auto_review_reason(path, entries, by_path.get(path, {}))
                       for path, entries in conflict_meta.items()}
            runner_resolutions = []
            auto_resolutions = []
            auto_ledger = []
            for path, entries in conflict_meta.items():
                if reasons[path]:
                    continue
                advice = by_path[path]
                recommended = advice['recommended']
                if recommended == 'ai-merge':
                    runner_resolutions.append({'path': path, 'accept': 'working', 'merged_content': advice['merged_content']})
                else:
                    runner_resolutions.append({'path': path, 'accept': recommended})
                tree_conflicted = any(entry.get('tree_conflicted') or entry.get('kind') == 'tree' for entry in entries)
                rating = rate_conflict_review_priority(
                    run.module_name, path, {'tree_conflicted': tree_conflicted},
                    {'degraded': analysis.get('degraded', False), **advice}, recommended,
                    job.get('confidence_threshold', .80),
                )
                auto_resolutions.append({'path': path, 'accept': recommended, 'pass_no': current_pass,
                                         'reason': advice.get('reason') or '', 'degraded': bool(advice.get('degraded')),
                                         **rating})
                if recommended != 'theirs-full' and advice.get('suggest_save_ledger') and advice.get('reason'):
                    auto_ledger.append({'path': path, 'ledger_summary': advice['reason'][:2000], 'ledger_category': 'OTHER'})

            if not runner_resolutions:
                state.workflow.log(f'merge-{run_id}', 'AI 研判建议全部冲突需人工精细合并，已停留在冲突处理界面。')
                with state.db.write() as session:
                    row = session.get(MergeModuleRun, run_id)
                    prev_resolve = dict(row.resolve_result_json or {})
                    prev_resolve.setdefault('auto_mode', job_auto_mode(job))
                    prev_resolve['ai_analysis'] = merge_ai_analysis(prev_resolve.get('ai_analysis'), analysis)
                    row.resolve_result_json = prev_resolve
                    row.status, row.finished_at, row.operation_json = 'CONFLICT_REVIEW', now(), None
                    update_batch(session, session.get(MergeBatch, row.merge_batch_id))
                return

            # 自动解冲突阶段不自动拉起无头 Unity + TexturePacker（合并批次通常后续会直接合并 UIAtlas，且超大图集易耗时/卡死；如需重建可在界面手动勾选）。
            pass_hint = f'（第 {current_pass} 轮）' if (current_pass > 1 or result.get('more_revisions_pending')) else ''
            state.workflow.log(f'merge-{run_id}', f'AI 研判完成{pass_hint}，正在自动处理 {len(runner_resolutions)}/{len(conflict_meta)} 个冲突路径…')
            resolve_payload = {
                'project_id': project_id, 'module_rel_path': module_rel_path, 'branch_rel_path': branch_rel_path,
                'resolutions': runner_resolutions, 'rebuild_atlas': False,
                'bundle_ui_atlas': False, 'build_target': None,
            }
            with state.db.write() as session:
                row = session.get(MergeModuleRun, run_id)
                prev_resolve = dict(row.resolve_result_json or {})
                prev_resolve.setdefault('auto_mode', job_auto_mode(job))
                prev_resolve['ai_analysis'] = merge_ai_analysis(prev_resolve.get('ai_analysis'), analysis)
                prev_resolve['merge_passes'] = current_pass
                row.resolve_result_json = prev_resolve
                queue_operation(row, 'svn/resolve', resolve_payload, auto_resolve=True,
                                auto_commit=job.get('auto_commit', False),
                                confidence_threshold=job.get('confidence_threshold', .80), decided_by=decided_by,
                                ledger=auto_ledger, auto_resolutions=auto_resolutions, merge_pass=current_pass)
                update_batch(session, session.get(MergeBatch, row.merge_batch_id))
            schedule_job(state, run_id)
            return

        verification = None
        pause_reason = ''
        need_continue_merge = (
            operation == 'svn/resolve'
            and not result['remaining_conflicts']
            and more_pending_before
        )
        if operation == 'svn/resolve' and incomplete_before:
            need_continue_merge = False
            pause_reason = INCOMPLETE_PAUSE
        elif need_continue_merge:
            pass_limit = max_merge_passes(run.version_range)
            if current_pass >= pass_limit:
                need_continue_merge = False
                pause_reason = f'触发安全熔断：已连续续合 {current_pass} 轮仍有未应用修订（E155015），请人工检查冲突或拆分版本区间。'
        ready_automatically = (
            job.get('auto_commit')
            and not need_continue_merge
            and not pause_reason
            and (
                (operation == 'svn/merge' and not result['has_conflicts'] and not result.get('more_revisions_pending'))
                or (operation == 'svn/resolve' and not result['remaining_conflicts'] and not more_pending_before)
            )
        )
        if ready_automatically and run.module_name == 'XlsData':
            try:
                verification = await config_report(state, job['payload']['project_id'], run.module_rel_path,
                                                   run.version_range)
                if verification.get('status') == 'BLOCKER':
                    pause_reason = '触发安全熔断：XlsData 配置核验发现阻断项，已暂停自动提交。'
            except Exception:
                logger.exception('自动提交前配置核验失败：%s', run_id)
                pause_reason = '触发安全熔断：XlsData 配置核验失败，已暂停自动提交。'

        if not need_continue_merge:
            state.workflow.log(f'merge-{run_id}', '操作完成。')
        with state.db.write() as session:
            row = session.get(MergeModuleRun, run_id)
            batch = session.get(MergeBatch, row.merge_batch_id)
            finish_run(row)
            if operation == 'svn/merge':
                row.merge_result_json = result
                if result['has_conflicts']:
                    row.status = 'CONFLICT_REVIEW'
                elif result.get('more_revisions_pending'):
                    pause_reason = pause_reason or 'SVN 报告仍有未应用修订（E155015），未进入可提交状态，请核对工作区。'
                    row.status = 'CONFLICT_REVIEW'
                else:
                    row.status = 'READY_COMMIT'
            elif operation == 'svn/resolve':
                merged_resolve = {**(row.resolve_result_json or {}), **result}
                merged_resolve.pop('atlas_retry', None)
                if snapshot is not None:
                    merged_resolve['commit_scope'] = snapshot
                remaining = {item['path'] for item in result['remaining_conflicts']}
                update_auto_resolutions(merged_resolve, job, remaining)
                if remaining and job.get('auto_commit') and not pause_reason:
                    pause_reason = f'{AUTO_PAUSE} SVN 仍有 {len(remaining)} 项冲突。'
                row.resolve_result_json = merged_resolve
                record_ledger(session, batch.project_id, row, job, remaining)
                if need_continue_merge:
                    next_pass = current_pass + 1
                    state.workflow.log(
                        f'merge-{run_id}',
                        f'第 {current_pass} 轮冲突已全部处理，SVN 存在剩余未合并修订（E155015），正在自动续合第 {next_pass} 轮…',
                    )
                    queue_continuation_merge(row, batch, job, next_pass=next_pass)
                    next_run_id = row.id
                else:
                    row.status = 'CONFLICT_REVIEW' if (remaining or pause_reason) else 'READY_COMMIT'
            elif operation == 'svn/merge-commit':
                if job.get('auto_commit') and not (type(result['revision']) is int and result['revision'] > 0):
                    raise RunnerFailure('Runner 未返回自动提交的修订号，请核对 SVN 日志。', terminal=True)
                row.status, row.commit_rev = 'COMMITTED', result['revision']
                row.commit_message = job['payload']['message']
                row.workspace_owned = False
                save_committed_scope(row, job['payload'], result)
                if job.get('auto_next'):
                    candidate = session.scalar(select(MergeModuleRun).where(
                        MergeModuleRun.merge_batch_id == batch.id,
                        MergeModuleRun.status == 'PENDING',
                    ).order_by(MergeModuleRun.sort_order, MergeModuleRun.id).limit(1))
                    if candidate:
                        next_auto_commit = bool(job.get('auto_commit') or job.get('auto_next_commit'))
                        body = Execute(auto_resolve=True, auto_commit=next_auto_commit,
                                       confidence_threshold=job.get('confidence_threshold', .80))
                        try:
                            validate_operation(session, batch, candidate, 'svn/merge', body)
                        except HTTPException as exc:
                            if next_auto_commit:
                                candidate.error_message = f'自动串联已暂停：{exc.detail}'
                                notice = f'{candidate.module_name} · {candidate.error_message}'
                        else:
                            queue_merge(candidate, batch, body)
                            next_run_id = candidate.id
            elif operation == 'svn/merge-reverse':
                if result['has_conflicts']:
                    row.status, row.workspace_owned, row.error_message = 'FAILED', True, REVERSE_CONFLICT
                    row.resolve_result_json = {**(row.resolve_result_json or {}), 'rollback_conflicts': result['conflicts']}
                elif result['rolled_back'] and (
                    (result.get('already_clean') is True and result['rollback_revision'] is None)
                    or (type(result['rollback_revision']) is int and result['rollback_revision'] > 0)
                ):
                    row.status, row.workspace_owned = 'ROLLED_BACK', False
                    row.rollback_rev, row.rolled_back_at, row.rolled_back_by = (
                        result['rollback_revision'], now(), job['decided_by'])
                    if job.get('batch_rollback'):
                        candidate = session.scalar(select(MergeModuleRun).where(
                            MergeModuleRun.merge_batch_id == batch.id, MergeModuleRun.status == 'COMMITTED',
                            MergeModuleRun.commit_rev.is_not(None),
                        ).order_by(MergeModuleRun.sort_order.desc()).limit(1))
                        if candidate:
                            try:
                                check_workspace_overlap(session, batch, candidate)
                            except HTTPException as exc:
                                candidate.error_message = f'整批回滚已暂停：{exc.detail}'
                            else:
                                body = Rollback(decided_by=job['decided_by'], reason=job['reason'])
                                queue_rollback(candidate, batch, body, batch_rollback=True)
                                next_run_id = candidate.id
                        elif not session.scalar(select(MergeModuleRun.id).where(
                            MergeModuleRun.merge_batch_id == batch.id, MergeModuleRun.commit_rev.is_not(None),
                            MergeModuleRun.status != 'ROLLED_BACK',
                        ).limit(1)):
                            batch.status = 'ROLLED_BACK'
                else:
                    raise RunnerFailure('Runner 未确认回滚成功，请核对 SVN 工作副本。', terminal=True,
                                        result={'workspace_owned': True})
            else:
                row.status, row.workspace_owned = ('COMMITTED' if row.commit_rev is not None else 'ABORTED'), False
                if row.resolve_result_json and 'rollback_conflicts' in row.resolve_result_json:
                    row.resolve_result_json = {key: value for key, value in row.resolve_result_json.items()
                                               if key != 'rollback_conflicts'}
            if verification is not None:
                row.resolve_result_json = {**(row.resolve_result_json or {}), 'config_verify': verification}
            if ready_automatically and not pause_reason:
                pause_reason = queue_auto_commit(row, batch, job)
                if not pause_reason:
                    next_run_id = row.id
            if pause_reason:
                row.status = 'CONFLICT_REVIEW'
                row.error_message = pause_reason
                notice = f'{row.module_name} · {pause_reason}'
            if not (operation == 'svn/merge-reverse' and batch.status == 'ROLLED_BACK'):
                update_batch(session, batch)
            else:
                batch.updated_at = now()
            if operation == 'svn/merge-commit' and job.get('auto_commit') and batch.status == 'COMPLETED':
                notice = completion_summary(session, batch)
            notice_context = (batch.project_id, batch.id, batch.title)

        if next_run_id:
            schedule_job(state, next_run_id)
        if notice:
            await notify_merge(state, *notice_context, notice)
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
                if operation == 'svn/merge' and int(job.get('merge_pass') or 1) == 1 and (not row.runner_job_id or exc.code in {
                        'DIRTY_WORKING_COPY', 'MERGE_TARGET_NOT_FOUND'}):
                    row.workspace_owned = False
                    row.status = 'PREVIEWED' if row.preview_json else 'PENDING'
                if operation == 'svn/merge-commit':
                    row.status = 'CONFLICT_REVIEW' if job.get('auto_commit') else 'READY_COMMIT'
                result = getattr(exc, 'result', None)
                if operation == 'svn/merge-reverse':
                    row.workspace_owned = bool(isinstance(result, dict) and result.get('workspace_owned'))
                    if ((rejected and not row.runner_job_id and exc.code != 'IDEMPOTENCY_CONFLICT') or
                            isinstance(result, dict) and result.get('workspace_owned') is False):
                        # 回滚未改动工作副本，修复预检问题后可重新发起。
                        row.status = 'COMMITTED'
                    elif exc.code == 'RUNNER_RESTARTED':
                        # 重启后无法确认提交是否已发生，不提供递归 revert。
                        row.error_message += ' 请核对工作副本及 SVN 提交日志后再处理。'
                if operation == 'svn/resolve' and isinstance(result, dict) and 'remaining_conflicts' in result:
                    row.resolve_result_json = {**(row.resolve_result_json or {}), **result}
                    remaining = {item['path'] for item in result['remaining_conflicts']}
                    update_auto_resolutions(row.resolve_result_json, job, remaining)
                    record_ledger(session, job['payload']['project_id'], row, job, remaining)
                    if remaining:
                        row.status = 'CONFLICT_REVIEW'
                    elif job['payload']['rebuild_atlas']:
                        row.resolve_result_json = {**row.resolve_result_json, 'atlas_retry': {
                            'bundle_ui_atlas': job['payload']['bundle_ui_atlas'],
                            'build_target': job['payload']['build_target'],
                        }}
                elif operation == 'svn/resolve':
                    row.status = 'CONFLICT_REVIEW' if conflicts(row) else 'FAILED'
            batch = session.get(MergeBatch, row.merge_batch_id)
            if job.get('auto_commit'):
                row.error_message = f'触发安全熔断：{message}'
            update_batch(session, batch)
            if not isinstance(exc, (RunnerFailure, TimeoutError)):
                logger.exception('合并任务异常：%s', run_id)
        if job.get('auto_commit'):
            await notify_merge(state, batch.project_id, batch.id, batch.title,
                               f'{row.module_name} · {row.error_message}')


def schedule_job(state, run_id):
    task = asyncio.create_task(drive(state, run_id))
    state.merge_tasks.add(task)
    task.add_done_callback(state.merge_tasks.discard)


def check_workspace_overlap(session, batch, run):
    target = run.branch_rel_path.replace('\\', '/').casefold().strip('/')
    scopes = session.scalars(select(MergeModuleRun.branch_rel_path).join(MergeBatch).where(
        MergeBatch.project_id == batch.project_id, MergeModuleRun.workspace_owned.is_(True), MergeModuleRun.id != run.id))
    for scope in scopes:
        scope = scope.replace('\\', '/').casefold().strip('/')
        if not target or not scope or target == scope or target.startswith(scope + '/') or scope.startswith(target + '/'):
            raise HTTPException(409, '目标目录与另一条未提交或未回退的合并重叠。')


def validate_operation(session, batch, run, operation, body):
    if batch.status == 'ROLLING_BACK':
        raise HTTPException(409, '批次正在回滚，请等待回滚完成。')
    if run.status in ACTIVE or run.operation_json:
        raise HTTPException(409, '该模块已有操作正在执行或等待恢复。')
    if operation == 'svn/merge':
        if body.auto_commit and body.allow_dirty_workspace:
            raise HTTPException(422, '自动提交要求目标工作副本干净，不能允许已有本地改动。')
        if run.status not in STARTABLE or run.workspace_owned:
            raise HTTPException(409, '请先完成当前操作或回退，再执行合并。')
        check_workspace_overlap(session, batch, run)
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
        if (run.merge_result_json or {}).get('incomplete'):
            raise HTTPException(409, INCOMPLETE_PAUSE)
        if (run.merge_result_json or {}).get('more_revisions_pending'):
            raise HTTPException(409, 'SVN 仍有剩余未合并修订（E155015），请先完成全部续合后再提交。')
        if not run.workspace_owned or not (run.status == 'READY_COMMIT' or
                                           run.status == 'CONFLICT_REVIEW' and not conflicts(run)):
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
        if operation == 'svn/merge':
            queue_merge(run, batch, body)
        else:
            payload = job_payload(run, batch.project_id, operation, body)
            ledger = [{'path': item.path, 'ledger_summary': item.ledger_summary,
                       'ledger_category': item.ledger_category} for item in getattr(body, 'resolutions', [])
                      if item.save_to_ledger]
            mode = {}
            if operation == 'svn/resolve':
                resolve_result = dict(run.resolve_result_json or {})
                resolve_result.pop('config_verify', None)
                run.resolve_result_json = resolve_result
                if body.continue_auto:
                    mode = job_auto_mode(resolve_result.get('auto_mode') or {})
            queue_operation(run, operation, payload, ledger=ledger,
                            decided_by=getattr(body, 'decided_by', batch.created_by),
                            auto_next=bool(getattr(body, 'auto_next', False)),
                            auto_next_commit=bool(getattr(body, 'auto_next_commit', False)),
                             merge_pass=int((run.resolve_result_json or {}).get('merge_passes') or 1), **mode)
        update_batch(session, batch)
    schedule_job(request.app.state, run_id)
    return {'batch_id': batch_id, 'run_id': run_id, 'status': RUNNING[operation]}


def start_auto_merge(state, run_id, *, auto_commit, confidence_threshold) -> bool:
    body = Execute(auto_resolve=True, auto_commit=auto_commit, confidence_threshold=confidence_threshold)
    with state.db.write() as session:
        run = session.get(MergeModuleRun, run_id)
        if not run or run.status not in STARTABLE or run.workspace_owned or run.operation_json:
            return False
        batch = session.get(MergeBatch, run.merge_batch_id)
        if not batch:
            return False
        try:
            validate_operation(session, batch, run, 'svn/merge', body)
        except HTTPException:
            return False
        queue_merge(run, batch, body)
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
        ws = request.app.state.settings.qa_workspaces.get(project.id)
        ws_overrides = ws.module_paths if ws else None
        try:
            branch_root = _resolve_branch_root(request.app.state, session, project.id)
        except HTTPException:
            branch_root = None
        created_runs = []
        for item in sorted(body.modules, key=lambda value: CATALOG_BY_NAME[value.module_name]['sort_order']):
            catalog_item = CATALOG_BY_NAME[item.module_name]
            project_item = configured.get(item.module_name, {})
            module_path = project_item.get('relative_path', catalog_item['module_rel_path']).replace('\\', '/')
            branch_path = resolve_branch_rel_path(
                item.module_name, module_path,
                project_branch_path=project_item.get('branch_relative_path'),
                workspace_overrides=ws_overrides,
                branch_root=branch_root,
            )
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
    start_auto_merge(request.app.state, first_run_id, auto_commit=body.auto_commit,
                     confidence_threshold=body.confidence_threshold)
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
            if batch.status == 'ROLLING_BACK' or run.status not in STARTABLE or run.workspace_owned:
                raise HTTPException(409, '请先完成或回退当前合并。')
            started_at = run.started_at
            payload = (batch.project_id, run.module_rel_path, run.branch_rel_path, run.version_range)
        result = await request.app.state.runner.merge_preview(*payload)
        with state.db.write() as session:
            batch = get_batch(session, batch_id)
            run = get_run(session, batch_id, run_id)
            if (batch.status == 'ROLLING_BACK' or run.status not in STARTABLE or run.workspace_owned
                    or run.started_at != started_at):
                raise HTTPException(409, '模块状态已变化，请刷新后重试。')
            run.preview_json, run.status, run.error_message = result, 'PREVIEWED', ''
            update_batch(session, batch)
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
        try:
            branch_root = _resolve_branch_root(state, session, project_id)
        except HTTPException:
            branch_root = None
    task = asyncio.current_task()
    state.copilot_requests.add(task)
    try:
        result = await analyze_merge_conflicts(project_id, run_view, read_session=state.db.read,
                                               branch_root=branch_root, **report_inputs(state))
        save_report(state, batch_id, run_id, snapshot, 'ai_analysis', result)
        return _strip_merged_content(result)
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
        snapshot = report_snapshot(run)
        xlsdata_path, version_range = run.module_rel_path, run.version_range if run.merge_result_json else ''
    task = asyncio.current_task()
    state.copilot_requests.add(task)
    try:
        result = await config_report(state, project_id, xlsdata_path, version_range)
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


def start_rollback(request, batch_id, body, run_id=None):
    settings_origin(request)
    state = request.app.state
    with state.db.write() as session:
        batch = get_batch(session, batch_id)
        requested = get_run(session, batch_id, run_id) if run_id else None
        runs = list(session.scalars(select(MergeModuleRun).where(MergeModuleRun.merge_batch_id == batch.id)
                                    .order_by(MergeModuleRun.sort_order.desc())))
        if any(run.status in ACTIVE or run.operation_json for run in runs):
            raise HTTPException(409, '请先完成批次中正在运行或等待恢复的操作。')
        eligible = [run for run in runs if run.status == 'COMMITTED' and run.commit_rev is not None
                    and (requested is None or run.id == requested.id)]
        if not eligible:
            raise HTTPException(409, '没有可回滚的已提交模块。')
        if any(run.commit_rev is not None and run.status == 'FAILED' for run in runs):
            raise HTTPException(409, '请先核对 SVN 并处理现有的失败回滚。')
        for run in eligible:
            check_workspace_overlap(session, batch, run)
        first = eligible[0]
        queue_rollback(first, batch, body, batch_rollback=requested is None)
        update_batch(session, batch)
    schedule_job(state, first.id)
    return {'batch_id': batch_id, 'run_id': first.id, 'status': 'ROLLING_BACK'}


@router.post('/{batch_id}/modules/{run_id}/rollback', status_code=202)
async def rollback_module(batch_id: RunId, run_id: RunId, body: Rollback, request: Request):
    return start_rollback(request, batch_id, body, run_id)


@router.post('/{batch_id}/rollback', status_code=202)
async def rollback_batch(batch_id: RunId, body: Rollback, request: Request):
    return start_rollback(request, batch_id, body)


@router.post('/{batch_id}/modules/{run_id}/abort', status_code=202)
async def abort(batch_id: RunId, run_id: RunId, request: Request, body: Abort = Abort()):
    return start_operation(request, batch_id, run_id, 'svn/merge-abort', body)


@router.post('/{batch_id}/modules/{run_id}/continue', status_code=202)
async def continue_merge(batch_id: RunId, run_id: RunId, request: Request):
    settings_origin(request)
    state = request.app.state
    with state.db.write() as session:
        batch = get_batch(session, batch_id)
        run = get_run(session, batch_id, run_id)
        if batch.status == 'ROLLING_BACK':
            raise HTTPException(409, '批次正在回滚，请等待回滚完成。')
        if run.status in ACTIVE or run.operation_json:
            raise HTTPException(409, '该模块已有操作正在执行或等待恢复。')
        merge_res = run.merge_result_json or {}
        if not run.workspace_owned or run.status != 'CONFLICT_REVIEW' or conflicts(run):
            raise HTTPException(409, '当前模块不在可继续续合的状态，请先处理冲突或重新发起。')
        if merge_res.get('incomplete'):
            raise HTTPException(409, INCOMPLETE_PAUSE)
        if not merge_res.get('more_revisions_pending'):
            raise HTTPException(409, '该模块没有剩余未合并修订，无需续合。')
        resolve_res = dict(run.resolve_result_json or {})
        stored_mode = resolve_res.get('auto_mode') or {}
        auto_job = {
            'decided_by': batch.created_by,
            'auto_resolve': bool(stored_mode.get('auto_resolve', True)),
            'auto_commit': bool(stored_mode.get('auto_commit', True)),
            'confidence_threshold': stored_mode.get('confidence_threshold', .80),
        }
        next_pass = int(resolve_res.get('merge_passes') or 1) + 1
        queue_continuation_merge(run, batch, auto_job, next_pass=next_pass)
        update_batch(session, batch)
    state.workflow.log(f'merge-{run_id}', f'人工触发继续续合，保留前序已合成果，开始第 {next_pass} 轮续合…')
    schedule_job(state, run_id)
    return {'batch_id': batch_id, 'run_id': run_id, 'status': 'MERGING'}


@router.post('/{batch_id}/modules/{run_id}/resume', status_code=202)
async def resume(batch_id: RunId, run_id: RunId, request: Request):
    settings_origin(request)
    with request.app.state.db.write() as session:
        run = get_run(session, batch_id, run_id)
        if run.status != 'FAILED' or not run.operation_json:
            raise HTTPException(409, '当前没有需要恢复的 Runner 任务。')
        status = RUNNING[run.operation_json['operation']]
        run.status, run.finished_at, run.error_message = status, None, ''
        update_batch(session, get_batch(session, batch_id))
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


_IMAGE_EXTS = {'.png', '.jpg', '.jpeg', '.webp', '.gif', '.bmp'}
_TABLE_EXTS = {'.xlsx', '.xlsm'}
_TEXT_EXTS = {'.lua', '.cs', '.cpp', '.cc', '.c', '.h', '.hpp', '.py', '.js', '.ts', '.tsx', '.sh', '.bat', '.ps1',
              '.xml', '.json', '.yaml', '.yml', '.txt', '.csv', '.tsv', '.ini', '.cfg', '.shader', '.cginc', '.meta'}


def _decode_bytes(raw: bytes) -> str:
    try:
        return raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        return raw.decode('gbk', errors='replace')


def _find_svn_bin() -> str | None:
    found = shutil.which('svn')
    if found:
        return found
    for candidate in (r'C:\Program Files\TortoiseSVN\bin\svn.exe', r'C:\Program Files (x86)\TortoiseSVN\bin\svn.exe'):
        if Path(candidate).is_file():
            return candidate
    return None


def _read_excel_preview(path: Path) -> list[dict]:
    try:
        import openpyxl
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        sheets = []
        try:
            for name in wb.sheetnames[:3]:
                ws = wb[name]
                rows = []
                for idx, row in enumerate(ws.iter_rows(values_only=True)):
                    if idx >= 30:
                        break
                    cells = ['' if v is None else str(v)[:120] for v in row[:12]]
                    if any(cells):
                        rows.append(cells)
                sheets.append({'name': name, 'rows': rows})
        finally:
            wb.close()
        return sheets
    except Exception:
        return []


def _svn_diff_text(path: Path, revision: int | None = None) -> str:
    svn = _find_svn_bin()
    if not svn:
        return ''
    try:
        target = peg(path)
        args = ['-c', str(revision)] if revision else []
        if revision:
            # 从当前存在的祖先取得 URL；被删除的文件则使用删除前的 peg。
            anchor = next(candidate for candidate in path.parents if candidate.is_dir())
            url = SvnCli(svn, 8).url(anchor)
            url = f'{url.rstrip("/")}/{quote(path.relative_to(anchor).as_posix())}'
            target = f'{url}@{revision}'
        proc = subprocess.run([svn, 'diff', '--non-interactive', *SvnCli._auth_args(), *args, '--', target],
                              capture_output=True, timeout=8, check=False)
        if revision and proc.returncode:
            proc = subprocess.run([svn, 'diff', '--non-interactive', *SvnCli._auth_args(), *args, '--',
                                   f'{url}@{revision - 1}'], capture_output=True, timeout=8, check=False)
        if proc.returncode == 0 and proc.stdout:
            # SVN 的路径标题按系统代码页写入，而差异正文保留原文件字节。
            raw_lines = proc.stdout.splitlines()
            text = '\n'.join(_decode_bytes(line) for line in raw_lines[:300])
            if len(raw_lines) > 300:
                text += f'\n...（共 {len(raw_lines)} 行，已截断前 300 行）'
            return text[:24000]
    except (OSError, subprocess.SubprocessError, RunnerError, StopIteration):
        return ''
    return ''


def _allowed_preview_paths(run) -> set[str]:
    allowed = set()
    for source in (run.merge_result_json, (run.resolve_result_json or {}).get('commit_scope')):
        if isinstance(source, dict):
            for item in source.get('changed_files', []):
                if isinstance(item, dict) and item.get('path'):
                    allowed.add(item['path'])
            for item in source.get('conflicts', []):
                if isinstance(item, dict) and item.get('path'):
                    allowed.add(item['path'])
    for item in (run.resolve_result_json or {}).get('auto_resolutions', []):
        if isinstance(item, dict) and item.get('path'):
            allowed.add(item['path'])
    return allowed


def _resolve_branch_root(state, session, project_id: str) -> Path:
    ws = state.settings.qa_workspaces.get(project_id)
    if ws:
        return safe_absolute(ws.branch_root)
    project = get_project(session, project_id)
    if not project.branch_local_root:
        raise HTTPException(409, '项目未配置本地分支工作副本，无法预览文件。')
    return safe_absolute(Path(project.branch_local_root))


def _image_meta(path: Path | None) -> dict:
    if not path or not path.is_file():
        return {'exists': False, 'size_bytes': 0, 'width': None, 'height': None}
    size_bytes = path.stat().st_size
    width = height = None
    try:
        with Image.open(path) as img:
            width, height = img.size
    except Exception:
        pass
    return {'exists': True, 'size_bytes': size_bytes, 'width': width, 'height': height}


@router.get('/{batch_id}/modules/{run_id}/file-preview')
async def file_preview(batch_id: RunId, run_id: RunId, request: Request,
                       path: str = Query(..., min_length=1, max_length=1000),
                       raw: bool = Query(False),
                       side: Literal['current', 'mine', 'theirs'] = Query('current')):
    state = request.app.state
    with state.db.read() as session:
        batch = get_batch(session, batch_id)
        run = get_run(session, batch_id, run_id)
        allowed = _allowed_preview_paths(run)
        if path not in allowed:
            raise HTTPException(404, '该路径不在当前合并模块的变更或冲突清单中。')
        branch_root = _resolve_branch_root(state, session, batch.project_id)
        merge_conflicts = (run.merge_result_json or {}).get('conflicts', [])
        snippet = next((c.get('conflict_snippet') for c in merge_conflicts
                        if c.get('path') == path and c.get('conflict_snippet')), None)
        conflict_kind = next((c.get('kind') for c in merge_conflicts if c.get('path') == path), None)
        ai_items = ((run.resolve_result_json or {}).get('ai_analysis') or {}).get('items', [])
        ai_advice = next(({key: value for key, value in item.items() if key != 'merged_content'}
                          for item in ai_items if item.get('path') == path), None)
        auto_res = next((item for item in reversed((run.resolve_result_json or {}).get('auto_resolutions', []))
                         if item.get('path') == path), None)
        scope = ((run.resolve_result_json or {}).get('committed_scope') or
                 (run.resolve_result_json or {}).get('commit_scope') or run.merge_result_json or {})
        file_status = next((f.get('status') for f in scope.get('changed_files', []) if f.get('path') == path), None)
        diff_revision = run.commit_rev

    try:
        full_path = inside(branch_root, path)
    except (RunnerError, ValueError, OSError):
        raise HTTPException(422, '文件路径无效。') from None

    ext = full_path.suffix.lower()
    if raw:
        if ext not in _IMAGE_EXTS:
            raise HTTPException(404, '非图片文件不支持原始预览。')
        if side == 'current':
            target_file = full_path
        else:
            target_file = find_conflict_image_sides(full_path).get(side)
        if not target_file or not target_file.is_file():
            raise HTTPException(404, '图片文件不存在或已被删除。')
        media = mimetypes.guess_type(full_path.name)[0] or 'application/octet-stream'
        return FileResponse(target_file, media_type=media, headers={'Cache-Control': 'no-store'})

    def _inspect():
        exists = full_path.is_file()
        size_bytes = full_path.stat().st_size if exists else 0
        base = {
            'path': path, 'status': file_status, 'exists': exists, 'size_bytes': size_bytes,
            'conflict_kind': conflict_kind, 'conflict_snippet': snippet,
            'ai_advice': ai_advice, 'auto_resolution': auto_res,
        }
        if ext in _IMAGE_EXTS:
            meta = _image_meta(full_path if exists else None)
            sides = find_conflict_image_sides(full_path)
            conflict_sides = None
            if sides['theirs'] is not None:
                conflict_sides = {'mine': _image_meta(sides['mine']), 'theirs': _image_meta(sides['theirs'])}
            return {**base, 'kind': 'image', 'width': meta['width'], 'height': meta['height'],
                    'conflict_sides': conflict_sides}
        if ext in _TABLE_EXTS:
            sheets = _read_excel_preview(full_path) if exists else []
            return {**base, 'kind': 'table', 'sheets': sheets}
        if ext in _TEXT_EXTS:
            diff_text = _svn_diff_text(full_path, diff_revision) if exists or diff_revision else ''
            file_text = ''
            if exists and not diff_text and size_bytes <= 512 * 1024:
                try:
                    lines = _decode_bytes(full_path.read_bytes()[:65536]).splitlines()
                    file_text = '\n'.join(lines[:150]) + (f'\n...（共 {len(lines)} 行，已截断）' if len(lines) > 150 else '')
                except OSError:
                    pass
            return {**base, 'kind': 'code', 'diff_text': diff_text, 'diff_revision': diff_revision, 'file_preview': file_text}
        return {**base, 'kind': 'binary'}

    return await asyncio.to_thread(_inspect)
