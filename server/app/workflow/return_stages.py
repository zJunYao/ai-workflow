import asyncio
import hashlib
import re
from pathlib import Path

from sqlalchemy import select

from ..ai.translation_qa import QAError, TranslationQA, digest, fix_mask, read_return, returned_signatures, under
from ..clients.runner_client import RunnerFailure
from ..db.models import Asset, Project, QAIssue, StageRun


def record(engine, run, **values):
    with engine.db.write() as session:
        row = session.get(StageRun, run['id'])
        row.output_payload = {**row.output_payload, **values}


def returned_assets(session, batch_id, package_id):
    package = session.get(StageRun, package_id)
    snapshot = package.input_payload.get('keep_by_module', {})
    keys = {(module, item['rel_path']) for module, items in snapshot.items() for item in items}
    rows = [row.view() for row in session.scalars(select(Asset).where(Asset.batch_id == batch_id))
            if (row.module_name, row.rel_path) in keys]
    if len(rows) != len(keys) or any(not row['width'] or not row['height'] or not row['src_md5'] for row in rows):
        raise QAError('外发包和原图清单不一致，请回到 S4 检查。')
    return sorted(rows, key=lambda row: (row['module_name'], row['rel_path']))


async def qa(engine, run, batch):
    payload = run['input_payload']
    options = payload['return']
    workspace = engine.settings.qa_workspaces.get(batch['project_id'])
    with engine.db.read() as session:
        assets = returned_assets(session, batch['id'], payload['package_id'])
        language = session.get(Project, batch['project_id']).target_lang
    if patches := payload.get('patches'):
        if not workspace:
            raise QAError('尚未配置回传共享目录。')
        backup = engine.settings.db_path.parent / 'backups' / run['id'] / 'language_mask.lua'
        await asyncio.to_thread(fix_mask, workspace, options['mask_lua_path'], payload['mask_digest'],
                                [patch['edit'] for patch in patches], backup)
        with engine.db.write() as session:
            for patch in patches:
                session.get(QAIssue, patch['id']).status = 'AUTO_FIXED'
        engine.log(run['id'], f'已备份屏蔽词文件并应用 {len(patches)} 条质检补丁。')
    skill = TranslationQA(engine.runner, engine.llm, workspace, lambda message: engine.log(run['id'], message))
    issues, result = await skill.run(batch, language, options, assets)
    engine.log(run['id'], f"图片校验数：{result['checked']}；待下批：{len(result['pending_next_batch'])}；质检项：{len(issues)}。")
    return {**result, 'issues': issues}


def file_signature(root, relative):
    path = under(root, relative)
    if not path.is_file():
        return None
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def status_snapshot(workspace, entries):
    result = {}
    for entry in entries:
        path = entry['path']
        result[path] = {'entry': entry, 'sha256': file_signature(workspace.branch_root, path)}
    return result


def commit_ready(value):
    entry = value['entry']
    # M1 还会核对 SVN 文件类型；本地无法证明类型的删除条目不自动列为可提交。
    return value['sha256'] is not None and entry['status'] in {'A', 'M', 'R'} and not entry.get('tree_conflicted')


def read_output(engine, run):
    with engine.db.read() as session:
        return session.get(StageRun, run['id']).output_payload


async def status(engine, workspace, project, paths):
    entries = await engine.runner.svn_status(project, paths)
    return await asyncio.to_thread(status_snapshot, workspace, entries)


async def import_build(engine, run, batch):
    payload, project = run['input_payload'], batch['project_id']
    workspace = engine.settings.qa_workspaces.get(project)
    if not workspace:
        raise QAError('请先在服务端配置该项目的 qa_workspaces。')
    outputs = read_output(engine, run)
    mode, modules = payload['return']['mode'], payload['modules']
    scope = payload['status_paths']
    if 'baseline' not in outputs:
        # 忽略外部变化之前先保留整份状态；重启恢复时不重新取基线。
        baseline = await status(engine, workspace, project, scope)
        if any(row['entry']['status'] in {'C', '~', '!'} for row in baseline.values()):
            raise QAError('工作区含冲突或缺失，不能回导。')
        if baseline and not payload['build']['allow_dirty_workspace']:
            raise QAError('工作区已有改动，请先处理本地变更或确认允许脏工作区。')
        if payload['game_json'] in baseline:
            raise QAError('game.json 已有本地改动，不能安全合并或回滚。')
        for field, limit in [('text_excel_path', 24 * 1024**2), ('mask_lua_path', 8 * 1024**2)]:
            if path := payload['return'].get(field):
                _, content = await asyncio.to_thread(read_return, workspace.art_root, path, limit)
                if digest(content) != payload['text_checksums'].get(field):
                    raise QAError('回传文本在质检后有变化，请重新质检。')
        if modules:
            validation = await engine.runner.validate_returned_images(project, batch['batch_code'], mode, False, payload['expected'])
            pending = {(row['module'], row['rel_path']) for row in validation['pending_next_batch']}
            passing = {(row['module'], row['rel_path']) for row in payload['expected']} - pending
            if not validation['valid'] or pending != {(row['module'], row['rel_path']) for row in payload['pending_next_batch']}:
                raise QAError('回传图片状态在质检后有变化，请重新质检。')
            if await asyncio.to_thread(returned_signatures, workspace, batch['batch_code'], passing) != payload['image_checksums']:
                raise QAError('回传图片内容在质检后有变化，请重新质检。')
        baseline_game = None
        if payload['return'].get('text_excel_path'):
            baseline_game = await asyncio.to_thread(file_signature, workspace.branch_root, payload['game_json'])
            if baseline_game is None:
                raise QAError('分支中缺少 game.json，无法安全合并。')
        record(engine, run, baseline=baseline, baseline_game=baseline_game)
    else:
        baseline = outputs['baseline']
    merged = None
    if excel := payload['return'].get('text_excel_path'):
        if 'merge' not in read_output(engine, run).get('runner_jobs', {}):
            _, content = await asyncio.to_thread(read_return, workspace.art_root, excel, 24 * 1024**2)
            if digest(content) != payload['text_checksums']['text_excel_path']:
                raise QAError('回传 Excel 在质检后有变化，请重新质检。')
        merged = await engine.runner_job(run, 'merge', 'translate/merge-excel', {'project_id': project, 'excel_path': excel})
        game = payload['game_json']
        expected = under(workspace.branch_root, game).resolve()
        if Path(merged['game_json_path']).resolve() != expected:
            raise QAError('合并回报的 game.json 不在配置位置，请人工核对。')
        if merged.get('backup_path') and 'merged_game' not in read_output(engine, run):
            signature = await asyncio.to_thread(file_signature, workspace.branch_root, game)
            record(engine, run, merged_game={'path': game, 'sha256': signature})

    result = {'backup_id': None, 'applied_files': [], 'skipped_over_limit': [], 'skipped_not_in_branch': [], 'unity': []}
    if modules:
        # 合并后 game.json 会使工作区变脏；仅在原基线只允许当前合并时打开 Runner 跳过脏区检查。
        build = dict(payload['build'])
        if 'apply' not in read_output(engine, run).get('runner_jobs', {}):
            after_merge = await status(engine, workspace, project, scope)
            game_change = payload['game_json'] if merged and merged.get('backup_path') else None
            if {path: value for path, value in after_merge.items() if path != game_change} != baseline:
                raise QAError('回导前发现其他工作区变更，未执行回导。')
        if merged and merged.get('backup_path'):
            build['allow_dirty_workspace'] = True
        try:
            result = await engine.runner_job(run, 'apply', 'import/apply-and-build', {
                'project_id': project, 'batch_code': batch['batch_code'], 'mode': mode, 'modules': modules, **build,
            })
        except RunnerFailure as exc:
            if exc.terminal and isinstance(exc.result, dict) and exc.result.get('backup_id'):
                record(engine, run, backup_id=exc.result['backup_id'])
            raise
        record(engine, run, backup_id=result['backup_id'])
    changes = await status(engine, workspace, project, scope)
    if any(changes.get(path) != value for path, value in baseline.items()):
        raise QAError('回导前已有的改动发生变化，暂停提交审批，请核对工作区。')
    files = [{**value['entry'], 'commit_allowed': path not in baseline and commit_ready(value)}
             for path, value in sorted(changes.items())]
    return {**result, 'merge': merged, 'changes': changes, 'files': files,
            'message': f"[前端][本地化] 合入 {project} {batch['batch_code']} 翻译资源"}


async def revert(engine, run, batch):
    payload, project = run['input_payload'], batch['project_id']
    workspace = engine.settings.qa_workspaces[project]
    before = payload['baseline']
    if before is None:
        return {'backup_id': None, 'baseline_restored': True, 'no_import_started': True}
    current = await status(engine, workspace, project, payload['status_paths'])
    if game := payload.get('merged_game'):
        entry = current.get(game['path'])
        if entry and (entry['sha256'] != game['sha256'] or not commit_ready(entry)):
            raise QAError('game.json 已有后续修改，拒绝覆盖。')
    if backup_id := payload.get('backup_id'):
        await engine.runner_job(run, 'revert-import', 'import/revert', {'project_id': project, 'backup_id': backup_id, 'target_paths': []})
    if game and game['path'] in current:
        # game.json 在合并前已确认干净，独立于 M1 的图片/构建备份。
        refreshed = await status(engine, workspace, project, [game['path']])
        if refreshed and refreshed != {game['path']: current[game['path']]}:
            raise QAError('game.json 在回滚期间有变化。')
        if refreshed:
            await engine.runner_job(run, 'revert-text', 'import/revert', {
                'project_id': project, 'backup_id': None, 'target_paths': [game['path']],
            })
    remaining = await status(engine, workspace, project, payload['status_paths'])
    if remaining != before:
        raise QAError('回滚后工作区未恢复到回导前状态，请人工检查 SVN 状态。')
    if payload.get('baseline_game') is not None:
        signature = await asyncio.to_thread(file_signature, workspace.branch_root, payload['game_json'])
        if signature != payload['baseline_game']:
            raise QAError('回滚后 game.json 内容与回导前不一致，请核对 Runner 备份。')
    return {'backup_id': backup_id, 'baseline_restored': True}


async def commit(engine, run, batch):
    payload, project = run['input_payload'], batch['project_id']
    workspace = engine.settings.qa_workspaces[project]
    if 'commit' not in read_output(engine, run).get('runner_jobs', {}):
        current = await status(engine, workspace, project, payload['status_paths'])
        if current != payload['changes']:
            raise QAError('工作区在提交审批后发生变化，未提交。')
        if any(not commit_ready(current[path]) for path in payload['paths']):
            raise QAError('提交清单含有不符合条件的文件。')
    result = {'revision': None, 'paths': []}
    if payload['paths']:
        result = await engine.runner_job(run, 'commit', 'svn/commit', {
            'project_id': project, 'paths': payload['paths'], 'message': payload['message'],
        })
        if set(result['paths']) != set(payload['paths']) or not result.get('revision'):
            raise QAError('Runner 未确认完整提交版本号，请人工核对 SVN。')
    untouched = sorted(set(payload['changes']) - set(payload['paths']))

    def line(value):
        return re.sub(r'[\r\n]+', ' ', value).replace('`', "'")

    summary = [f"# {batch['project_id']} / {batch['batch_code']} 本地化交付", '',
               f"- SVN 版本：{'r' + str(result['revision']) if result['revision'] else '无待提交文件'}",
               f"- 审批人：{line(payload['decided_by'])}", f"- 已提交文件：{len(result['paths'])} 项",
               f"- 未纳入本次提交：{len(untouched)} 项", f"- 待下批回传：{payload['pending_count']} 张"]
    for title, items in [('已提交文件', result['paths']), ('未纳入提交', untouched),
                         ('分支缺失，已跳过', payload['skipped_not_in_branch']), ('超过体积限制，已跳过', payload['skipped_over_limit'])]:
        if items:
            summary.extend(['', f'## {title}', *[f'- `{line(path)}`' for path in items]])
    return {**result, 'summary_md': '\n'.join(summary)}
