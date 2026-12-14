import re
from pathlib import PurePosixPath

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import select

from ..ai.text_translator import _needs_compression
from ..ai.translation_qa import QAError
from ..db.models import Batch, Project, QAIssue, StageRun, now
from ..schemas import AITranslateRequest, BuildOptions, ExternalDelivery, QADecision, ReturnReady, WaiveIssue
from ..workflow.engine import add_stage, latest
from ..workflow.return_stages import returned_assets
from .batches import active_card, get_batch

router = APIRouter(prefix='/api/batches/{batch_id}', tags=['回流质检与提交'])


def conflict(message):
    raise HTTPException(409, message)


def issues_for(session, run_id):
    return list(session.scalars(select(QAIssue).where(QAIssue.stage_run_id == run_id).order_by(QAIssue.id)))


def reject_list(batch, issues, pending, comment=''):
    lines = [f'{batch.project_id} / {batch.batch_code} 回传质检退回清单']
    if comment:
        lines.append(f'退回备注：{comment}')
    lines.extend(f'[{item.severity}] {item.title}：{item.detail}' for item in issues
                 if item.status == 'OPEN' and item.severity in {'BLOCKER', 'WARNING'})
    if pending:
        lines.append('待下批回传：')
        lines.extend(f"- {item['module']}/{item['rel_path']}" for item in pending)
    return '\n'.join(lines)


def external_build_source(workspace, imported):
    # 只处理已质检的单张 UISprite Windows 回导；文字合并及多个图集需要独立的交付规则。
    if not workspace or not imported or imported.status != 'FAILED' or not imported.output_payload.get('backup_id'):
        return None
    data = imported.input_payload
    expected, checksums = data.get('expected', []), data.get('image_checksums', {})
    if (data.get('modules') != ['UISprite'] or len(expected) != 1 or expected[0]['module'] != 'UISprite'
            or data['return'].get('text_excel_path') or data['build'].get('translate_types')
            or data['build'].get('build_target') not in (None, 'Win64') or data.get('pending_next_batch')
            or not data['build'].get('run_atlas_rebuild') or not data['build'].get('run_bundle')):
        return None
    relative = expected[0]['rel_path']
    source = f"{workspace.module_paths.get('UISprite', '')}/{relative}"
    prefix = f'{workspace.unity_path}/Assets/_Resource/UI/UISprite/'
    checksum = checksums.get(f'UISprite/{relative}')
    if not source.startswith(prefix) or not checksum or PurePosixPath(source).suffix.lower() != '.png':
        return None
    relative = source.removeprefix(workspace.unity_path + '/')
    if PurePosixPath(relative).parent.as_posix() == 'Assets/_Resource/UI/UISprite':
        return None
    return relative, checksum


def external_source(workflow, session, batch, current):
    if (batch.status != 'FAILED' or not current or not current.output_payload.get('terminal_failure')
            or batch.current_stage not in {'S8', 'S9'}
            or batch.current_stage == 'S9' and not current.input_payload.get('rollback')):
        return None
    return external_build_source(workflow.settings.qa_workspaces.get(batch.project_id), latest(session, batch.id, 'S8'))


@router.get('/qa')
def qa_detail(batch_id: str, request: Request):
    workflow = request.app.state.workflow
    with workflow.db.read() as session:
        batch = get_batch(session, batch_id)
        review = latest(session, batch_id, 'S7')
        source = session.get(StageRun, review.input_payload['qa_id']) if review else None
        issues = issues_for(session, source.id) if source else []
        pending = source.output_payload['pending_next_batch'] if source else []
        card = active_card(session, batch)
        current = latest(session, batch_id, batch.current_stage)
        return {**batch.view(), 'approval_card': card.view() if card else None,
                'run': current.view() if current else None,
                'issues': [issue.view() for issue in issues], 'pending_next_batch': pending,
                'checked': source.output_payload['checked'] if source else 0,
                'has_modules': bool(source and source.output_payload['modules']),
                'workspace_configured': batch.project_id in workflow.settings.qa_workspaces,
                'external_delivery_available': external_source(workflow, session, batch, current) is not None,
                'vlm_enabled': workflow.llm.enabled,
                'rejection_list': review.output_payload.get('rejection_list') if review else None,
                'issue_list': reject_list(batch, issues, pending)}


@router.post('/ai-translate', status_code=202)
async def ai_translate(batch_id: str, body: AITranslateRequest, request: Request):
    workflow = request.app.state.workflow
    with workflow.db.write() as session:
        batch = get_batch(session, batch_id)
        if batch.workflow_type != 'TEXT_ONLY':
            conflict('仅纯文本翻译批次支持一键 AI 增量翻译。')
        if batch.status == 'RUNNING':
            conflict('当前批次正在执行中，请等待本阶段完成后再操作。')
        mode = body.retranslate_mode
        override_sources: list[str] | None = None
        if mode == 'untranslated':
            if (batch.current_stage, batch.status) not in {
                ('S5', 'WAITING_EXTERNAL'), ('S3', 'WAITING_APPROVAL'), ('S2', 'FAILED'),
                ('S6', 'FAILED'), ('S7', 'WAITING_APPROVAL'),
            }:
                conflict('当前批次不在可触发 AI 翻译的阶段（需处于等待回传、待审批或翻译/质检失败阶段）。')
            s1 = latest(session, batch_id, 'S1')
            if not s1 or s1.status != 'SUCCEEDED':
                conflict('请先完成 S1 增量导出后再执行 AI 翻译。')
        else:
            s2_runs = list(session.scalars(
                select(StageRun)
                .where(StageRun.batch_id == batch_id, StageRun.stage_key == 'S2')
                .order_by(StageRun.attempt.desc())
            ))
            prev_tr = next(
                (tr for run_row in s2_runs
                 if (tr := (run_row.output_payload or {}).get('text_translation')) and tr.get('items')),
                {},
            )
            prev_items = prev_tr.get('items') or []
            if not prev_items:
                conflict('当前批次没有可重翻的历史 AI 翻译记录。')
            project = session.get(Project, batch.project_id)
            target_lang = prev_tr.get('target_lang') or (project.target_lang if project else 'th-TH')
            if mode == 'all':
                override_sources = list(dict.fromkeys(
                    item['source'] for item in prev_items if isinstance(item, dict) and item.get('source')
                ))
            else:
                override_sources = list(dict.fromkeys(
                    item['source'] for item in prev_items
                    if isinstance(item, dict) and item.get('source') and (
                        item.get('status') != 'OK'
                        or _needs_compression(item['source'], item.get('translation') or '', target_lang)[0]
                    )
                ))
            if not override_sources:
                conflict('本批次译文均已符合精简宽度标准，无需重翻偏长条目。')

        card = active_card(session, batch)
        if card:
            card.status = 'EXPIRED'
            old_review = session.get(StageRun, card.stage_run_id)
            old_review.status, old_review.finished_at = 'SKIPPED', now()
        batch.auto_translate = True
        if body.auto_commit_text is not None:
            batch.auto_commit_text = body.auto_commit_text
        if body.translate_types is not None:
            batch.translate_types_json = list(body.translate_types)
        payload = {'retranslate_mode': mode}
        if override_sources is not None:
            payload['override_sources'] = override_sources
        row = add_stage(session, batch, 'S2', 'PENDING', payload)
        batch.status = 'RUNNING'
        run_id = row.id
    workflow.schedule(batch_id)
    return {'stage_run_id': run_id, 'retranslate_mode': mode, 'count': len(override_sources) if override_sources is not None else None}


@router.post('/return-ready', status_code=202)
async def return_ready(batch_id: str, body: ReturnReady, request: Request):
    workflow = request.app.state.workflow
    with workflow.db.write() as session:
        batch = get_batch(session, batch_id)
        if (batch.current_stage, batch.status) not in {('S5', 'WAITING_EXTERNAL'), ('S6', 'FAILED')}:
            conflict('当前批次不在等待回传或质检失败阶段。')
        package = latest(session, batch_id, 'S4')
        if not package or package.status != 'SUCCEEDED':
            conflict('未找到已完成的 S4 外发清单。')
        if (batch.workflow_type == 'TEXT_ONLY' or package.input_payload.get('no_images')) and not body.text_excel_path:
            raise HTTPException(422, '纯文本批次须提供回传的 game.xlsx。')
        options = body.model_dump()
        if body.run_vlm_qa is None:
            options['run_vlm_qa'] = workflow.llm.enabled
        row = add_stage(session, batch, 'S6', 'PENDING', {'return': options, 'package_id': package.id})
        batch.status = 'RUNNING'
        run_id = row.id
    workflow.schedule(batch_id)
    return {'stage_run_id': run_id}


def require_card(session, batch, card_id, stage):
    card = active_card(session, batch)
    if batch.status != 'WAITING_APPROVAL' or batch.current_stage != stage or not card or card.id != card_id:
        conflict('审批卡已失效，请刷新批次。')
    return card, session.get(StageRun, card.stage_run_id)


@router.post('/qa/issues/{issue_id}/waive')
def waive(batch_id: str, issue_id: str, body: WaiveIssue, request: Request):
    with request.app.state.db.write() as session:
        batch = get_batch(session, batch_id)
        card, review = require_card(session, batch, body.card_id, 'S7')
        issue = session.get(QAIssue, issue_id)
        if not issue or issue.stage_run_id != review.input_payload['qa_id']:
            raise HTTPException(404, '当前质检记录内没有此问题。')
        if issue.severity != 'WARNING' or issue.status != 'OPEN':
            conflict('只有未处理的警告可以豁免。')
        issue.status = 'WAIVED'
        audit = dict(card.payload_json.get('waivers', {}))
        audit[issue_id] = {'decided_by': body.decided_by, 'reason': body.reason.strip(), 'at': now()}
        card.payload_json = {**card.payload_json, 'waivers': audit}
        return issue.view()


def import_plan(workflow, session, batch, source, body):
    workspace = workflow.settings.qa_workspaces.get(batch.project_id)
    if not workspace:
        conflict('请先在服务端配置此项目的 qa_workspaces。')
    occupied = session.scalars(select(Batch).where(Batch.id != batch.id,
        Batch.current_stage.in_(['S8', 'S9', 'S10']), Batch.status != 'COMPLETED'))
    for other in occupied:
        other_workspace = workflow.settings.qa_workspaces.get(other.project_id)
        if other.project_id == batch.project_id or other_workspace and other_workspace.branch_root.resolve() == workspace.branch_root.resolve():
            conflict(f'同一工作区已有批次 {other.batch_code} 等待提交、回滚或异常处理。')
    options = source.input_payload['return']
    build = body.build or BuildOptions()
    modules = source.output_payload['modules']
    if build.translate_types and not workspace.status_paths:
        conflict('启用 Unity 文本应用前，请在 qa_workspaces.status_paths 配置翻译输出目录。')
    try:
        assets = returned_assets(session, batch.id, source.input_payload['package_id'])
    except QAError as exc:
        conflict(str(exc))
    scope = [f'{workspace.unity_path}/Translated/Scripts' if not modules else workspace.unity_path, *workspace.status_paths]
    if set(modules) - workspace.module_paths.keys():
        conflict('请在 qa_workspaces.module_paths 配置本次回导模块对应的 Runner 分支路径。')
    scope.extend(workspace.module_paths[module] for module in modules)
    return {'qa_id': source.id, 'return': options, 'build': build.model_dump(), 'modules': modules,
            'status_paths': list(dict.fromkeys(scope)), 'game_json': f'{workspace.unity_path}/Translated/Scripts/game.json',
            'allow_exported_game_json': batch.workflow_type == 'TEXT_ONLY' and bool(build.allow_dirty_workspace),
            'text_checksums': source.output_payload['text_checksums'],
            'image_checksums': source.output_payload.get('image_checksums', {}),
            'expected': [dict(module=row['module_name'], rel_path=row['rel_path'], width=row['width'],
                              height=row['height'], src_md5=row['src_md5']) for row in assets],
            'pending_next_batch': source.output_payload['pending_next_batch']}


def rollback_plan(imported):
    output, data = imported.output_payload, imported.input_payload
    return {'rollback': True, 'qa_id': data['qa_id'], 'status_paths': data['status_paths'],
            'baseline': output.get('baseline'), 'backup_id': output.get('backup_id'),
            'baseline_game': output.get('baseline_game'), 'game_json': data['game_json'],
            'merged_game': output.get('merged_game')}


@router.post('/qa/decision', status_code=202)
async def decide(batch_id: str, body: QADecision, request: Request):
    workflow = request.app.state.workflow
    action = body.action
    with workflow.db.write() as session:
        batch = get_batch(session, batch_id)
        gated = action in {'AUTO_FIX_AND_RECHECK', 'REJECT_TO_VENDOR', 'APPROVE_AND_IMPORT'}
        card, review = require_card(session, batch, body.card_id, 'S7' if gated else 'S9')
        next_run = None
        if gated:
            source = session.get(StageRun, review.input_payload['qa_id'])
            issues = issues_for(session, source.id)
            if action == 'AUTO_FIX_AND_RECHECK':
                patches = [{'id': item.id, 'edit': item.suggested_fix_json} for item in issues
                           if item.status == 'OPEN' and item.auto_fixable]
                if not patches:
                    conflict('没有可自动修复的问题。')
                payload = {key: source.input_payload[key] for key in ('return', 'package_id')}
                payload['return'] = {**payload['return'], 'svn_update_first': False}
                next_run = add_stage(session, batch, 'S6', 'PENDING', {**payload, 'patches': patches,
                    'mask_digest': source.output_payload['text_checksums']['mask_lua_path']})
            elif action == 'REJECT_TO_VENDOR':
                comment = body.decision_comment.strip()
                if not comment:
                    raise HTTPException(422, '请填写退回备注。')
                review.output_payload = {'rejection_list': reject_list(batch, issues,
                    source.output_payload['pending_next_batch'], comment)}
                waiting = latest(session, batch.id, 'S5').output_payload
                next_run = add_stage(session, batch, 'S5', 'SUCCEEDED')
                next_run.output_payload = {**waiting, **review.output_payload}
            else:
                if any(item.severity == 'BLOCKER' and item.status == 'OPEN' for item in issues):
                    conflict('仍有未处理的阻断项，不能回导。')
                next_run = add_stage(session, batch, 'S8', 'PENDING', import_plan(workflow, session, batch, source, body))
        else:
            imported = session.get(StageRun, review.input_payload['import_id'])
            output = imported.output_payload
            if action == 'REVERT_AND_ABORT':
                next_run = add_stage(session, batch, 'S9', 'PENDING', rollback_plan(imported))
                next_run.executor_type = 'RUNNER'
            else:
                allowed = {entry['path'] for entry in output['files'] if entry['commit_allowed']}
                paths = list(dict.fromkeys(body.paths))
                if set(paths) - allowed or allowed and not paths:
                    conflict('请从审批清单中勾选可提交的已纳管文件。')
                message = body.message.strip()
                if paths and not message:
                    raise HTTPException(422, '请填写提交说明。')
                next_run = add_stage(session, batch, 'S10', 'PENDING', {
                    'paths': paths, 'message': message, 'decided_by': body.decided_by, 'changes': output['changes'],
                    'status_paths': imported.input_payload['status_paths'],
                    'pending_count': len(imported.input_payload['pending_next_batch']),
                    'skipped_not_in_branch': output['skipped_not_in_branch'], 'skipped_over_limit': output['skipped_over_limit'],
                })
        rejected = action in {'REJECT_TO_VENDOR', 'REVERT_AND_ABORT'}
        card.status = 'REJECTED' if rejected else 'APPROVED'
        card.decided_by, card.decided_at = body.decided_by, now()
        card.decision_action, card.decision_comment = action, body.decision_comment
        review.status, review.finished_at = 'SUCCEEDED', now()
        review.output_payload = {**review.output_payload, 'decision': action}
        batch.status = 'WAITING_EXTERNAL' if action == 'REJECT_TO_VENDOR' else 'RUNNING'
        run_id = next_run.id
    if action != 'REJECT_TO_VENDOR':
        workflow.schedule(batch_id)
    return {'stage_run_id': run_id}


@router.post('/qa/resume', status_code=202)
async def resume(batch_id: str, request: Request):
    workflow = request.app.state.workflow
    with workflow.db.write() as session:
        batch = get_batch(session, batch_id)
        row = latest(session, batch_id, batch.current_stage)
        if batch.status != 'FAILED' or batch.current_stage not in {'S8', 'S9', 'S10'} or row.output_payload.get('terminal_failure'):
            conflict('仅可续接尚未确认结果的 Runner 执行。')
        batch.status, row.status, row.error_message, row.finished_at = 'RUNNING', 'PENDING', '', None
        run_id = row.id
    workflow.schedule(batch_id)
    return {'stage_run_id': run_id}


@router.post('/qa/recover-import', status_code=202)
async def recover_import(batch_id: str, request: Request):
    workflow = request.app.state.workflow
    with workflow.db.write() as session:
        batch = get_batch(session, batch_id)
        if batch.status != 'FAILED' or batch.current_stage not in {'S8', 'S9'}:
            conflict('当前不是回导或回滚失败阶段。')
        failed = latest(session, batch_id, batch.current_stage)
        if batch.current_stage == 'S9' and not failed.input_payload.get('rollback'):
            conflict('当前不是回滚失败阶段。')
        if not failed.output_payload.get('terminal_failure'):
            conflict('Runner 结果未确认，请先续接原任务。')
        plan = failed.input_payload if batch.current_stage == 'S9' else rollback_plan(failed)
        # 新建阶段取得新的 Runner 幂等键，沿用原备份和回导前基线。
        row = add_stage(session, batch, 'S9', 'PENDING', plan)
        row.executor_type, batch.status = 'RUNNER', 'RUNNING'
        run_id = row.id
    workflow.schedule(batch_id)
    return {'stage_run_id': run_id}


@router.post('/qa/external-delivery', status_code=201)
async def external_delivery(batch_id: str, body: ExternalDelivery, request: Request):
    workflow = request.app.state.workflow
    manifest = body.manifest
    with workflow.db.read() as session:
        batch = get_batch(session, batch_id)
        failed = latest(session, batch_id, batch.current_stage)
        source = external_source(workflow, session, batch, failed)
        if not source:
            conflict('当前批次无法登记单图 Windows 补交付。')
        failed_id = failed.id
        project = batch.project_id
        workspace = workflow.settings.qa_workspaces[project]
        if (manifest.project_id != project or manifest.batch_code != batch.batch_code
                or (manifest.source_png, manifest.source_sha256) != source
                or body.revision <= manifest.source_svn_revision):
            conflict('验收清单的项目、批次、新版图片或 SVN 版本不匹配。')

    outputs = {entry.path: entry.sha256 for entry in manifest.files}
    atlas_root = 'Assets/_Resource/UI/UIAtlas/'
    atlas_maps = [path for path in outputs if path.startswith(atlas_root) and path.endswith('.txt')]
    sprite_folder = PurePosixPath(manifest.source_png).parent.name
    if len(atlas_maps) != 1:
        conflict('补交付清单必须包含对应图集映射。')
    atlas_name = atlas_maps[0][len(atlas_root):-4]
    if not re.fullmatch(re.escape(sprite_folder) + r'(?:_f[0-9]+)?', atlas_name):
        conflict('图集名称与质检图片目录不匹配。')
    bundle_root = 'StreamingAssets/assetbundle/windows/ugui/uiatlas/'
    atlas = atlas_root + atlas_name
    expected = {atlas + suffix for suffix in ('.asset', '.png', '.png.meta', '.txt')}
    expected.update(bundle_root + name for name in (atlas_name, atlas_name + '.manifest', 'uiatlas', 'uiatlas.manifest'))
    expected.add('StreamingAssets/misc/windows/bundle_info.json')
    if outputs.keys() != expected or any(entry.sha256 == entry.base_sha256 for entry in manifest.files):
        conflict('清单须包含目标图集、Windows 包和发布索引的完整变更。')

    async with workflow.runner_lock:
        for revision, files in ((manifest.source_svn_revision, {manifest.source_png: manifest.source_sha256}),
                                (body.revision, outputs)):
            verified = await workflow.runner.svn_revision_files(project, revision, list(files))
            if {row['path']: row['sha256'] for row in verified} != files:
                conflict(f'SVN r{revision} 的文件内容与验收清单不一致。')
        remaining = await workflow.runner.svn_status(project, [f'{workspace.unity_path}/{path}' for path in [manifest.source_png, *outputs]])
        if remaining:
            conflict('交付清单中有文件仍存在本地工作副本变更，请核对后再登记。')
        with workflow.db.write() as session:
            batch = get_batch(session, batch_id)
            failed = latest(session, batch_id, batch.current_stage)
            if not failed or failed.id != failed_id or not external_source(workflow, session, batch, failed):
                conflict('批次已变化，请刷新后再登记。')
            row = add_stage(session, batch, 'S10', 'SUCCEEDED', {
                **body.model_dump(), 'method': 'EXTERNAL_DELIVERY', 'failed_run_id': failed_id,
            })
            row.executor_type = 'HUMAN'
            person = ' '.join(body.decided_by.split())
            note = ' '.join(body.note.split())
            batch.summary_md = '\n'.join([
                f'# {project} / {batch.batch_code} 外部补交付', '',
                f'- 新版图片：SVN r{manifest.source_svn_revision}',
                f'- Win64 图集与资源包：SVN r{body.revision}',
                f'- 验收人：{person}', f'- 验收说明：{note}',
                '- SVN 已提交文件与验收清单哈希一致。原 S8/S9 结果保留。',
                '', '## 补交付文件', *(f'- `{path}`' for path in sorted(outputs)),
            ])
            row.output_payload = {'method': 'EXTERNAL_DELIVERY', 'revision': body.revision,
                                  'paths': sorted(outputs), 'summary_md': batch.summary_md}
            batch.status = 'COMPLETED'
            return {'stage_run_id': row.id}
