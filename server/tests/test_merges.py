import asyncio
import json
from time import monotonic, sleep

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from runner.app.adapters.svn_cli import peg
from runner.app.main import create_app as create_runner
from runner.tests.test_svn_merge import AUTH, MAIN, MODULE, SVN, SVNADMIN, TARGET, Repository
from server.app.main import create_app
from server.app.db.models import Batch, ChannelLedger, MergeBatch, MergeModuleRun
from server.app.db.session import Database


def create_merge(client, *names, **options):
    response = client.post('/api/merges', json={'project_id': 'f8tw', 'title': '主干同步',
        'created_by': '测试员', 'modules': [{'module_name': name, 'version_range': '40,42-43'} for name in names], **options})
    assert response.status_code == 201, response.text
    return response.json()


def wait_module(client, batch_id, run_id, status):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        batch = client.get(f'/api/merges/{batch_id}').json()
        run = next(row for row in batch['modules'] if row['id'] == run_id)
        if run['status'] == status:
            return batch, run
        assert run['status'] in {'MERGING', 'RESOLVING', 'COMMITTING', 'ROLLING_BACK'}, run
        sleep(.02)
    raise AssertionError(f'未进入 {status}：{run}')


def wait_for(check):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        if result := check():
            return result
        sleep(.02)
    pytest.fail('未收到预期的合并状态或通知。')


@pytest.mark.parametrize(('strategy', 'confidence', 'content', 'degraded', 'threshold', 'expected', 'retry_mode'), [
    ('ai-merge', .80, '{"merged": true}', False, .80, 'ai-merge', ''),
    ('theirs-full', .70, None, False, .80, 'theirs-full', ''),
    ('theirs-full', .85, None, False, .90, 'theirs-full', ''),
    ('mine-full', .92, None, True, .80, 'theirs-full', 'fallback'),
    ('manual', .70, None, False, .80, 'theirs-full', 'recovered'),
    ('manual', .40, None, False, .80, 'theirs-full', 'fallback'),
    ('manual', .99, None, False, .80, 'mine-full', 'fallback'),
    ('manual', .99, None, False, .80, None, 'approval'),
    ('ai-merge', .99, None, False, .80, 'theirs-full', 'fallback'),
    ('ai-merge', .99, '<<<<<<< 未清理', False, .80, 'theirs-full', 'fallback'),
    ('ai-merge', .99, '{不合法 JSON}', False, .80, 'mine-full', 'fallback'),
    ('ai-merge', .99, '{"invalid": NaN}', False, .80, 'theirs-full', 'fallback'),
    ('ai-merge-xml', .99, '<unclosed>', False, .80, 'theirs-full', 'fallback'),
    ('ai-merge-binary', .99, '{"merged": true}', False, .80, 'theirs-full', 'fallback'),
    ('ai-merge-property', .99, '{"merged": true}', False, .80, 'theirs-full', 'fallback'),
    ('svn-skipped', .99, None, False, .80, None, ''),
    (None, None, None, True, .80, 'theirs-full', 'fallback'),
    (None, None, None, True, .80, 'mine-full', 'fallback'),
    ('timeout', None, None, True, .80, 'mine-full', 'fallback'),
])
def test_automatic_merge_commit_chain_and_safety_breaker(fake, monkeypatch, strategy, confidence, content,
                                                         degraded, threshold, expected, retry_mode):
    from server.app.api import merges

    requests, notices, analysis_calls = [], [], []
    first_path = None
    auto_commit = retry_mode != 'approval'
    fallback = retry_mode == 'fallback'
    with_ledger = fallback and expected == 'mine-full'

    def runner(request):
        nonlocal first_path
        if request.url.path.startswith('/api/v1/jobs/'):
            return fake.runner(request)
        operation = request.url.path.rsplit('/', 1)[1]
        body = json.loads(request.content)
        if operation == 'status':
            return httpx.Response(200, json=[{'path': first_path, 'status': 'M', 'item': 'modified', 'properties': 'none'}])
        key = request.headers['Idempotency-Key']
        assert key not in {previous for _, _, previous in requests}
        requests.append((operation, body, key))
        if operation == 'merge':
            ext = 'xml' if strategy == 'ai-merge-xml' else 'json'
            path = f"{body['branch_rel_path']}/config.{ext}"
            conflicted = first_path is None
            if conflicted:
                first_path = path
            result = {'has_conflicts': conflicted, 'mergeinfo_dirs': [],
                      'conflicts': [{'path': path, 'kind': 'property' if strategy == 'ai-merge-property' else 'text',
                                     'is_binary': strategy == 'ai-merge-binary'}] if conflicted else [],
                      'changed_files': [{'path': path, 'is_dir': False, 'properties': 'none',
                          'item': 'conflicted' if conflicted else 'modified', 'status': 'C' if conflicted else 'M'}]}
            if strategy == 'svn-skipped':
                result.update(incomplete=True, has_conflicts=False, conflicts=[])
        elif operation == 'resolve':
            resolution = {'accept': 'working', 'merged_content': content} if expected == 'ai-merge' else {'accept': expected}
            assert body['resolutions'] == [{'path': first_path, **resolution}]
            result = {'remaining_conflicts': [], 'resolved_count': 1, 'unity_result': None}
        else:
            assert operation == 'merge-commit'
            assert body['mergeinfo_dirs'] == [] and len(body['paths']) == 1
            assert body['message'].startswith('[AI自动合并] ') and body['strict_scope']
            result = {'revision': 100 + len(requests), 'committed_files': body['paths'], 'committed_mergeinfo_dirs': []}
        job_id = f'{len(requests):032x}'
        fake.jobs[job_id] = {'status': 'SUCCEEDED', 'result': result}
        return httpx.Response(202, json={'job_id': job_id})

    async def analyze(project_id, run_view, **kwargs):
        analysis_calls.append(run_view)
        if strategy == 'timeout':
            raise TimeoutError('模拟模型超时')
        if strategy is None:
            return {'items': [], 'degraded': True}
        recovered = retry_mode == 'recovered' and len(analysis_calls) == 2
        recommendation = 'ai-merge' if strategy.startswith('ai-merge') else strategy
        return {'degraded': degraded, 'summary': '测试研判', 'items': [{
            'path': first_path, 'recommended': 'theirs-full' if recovered else recommendation,
            'confidence': .89 if recovered else confidence, 'merged_content': content,
            'rule_source': 'llm', 'suggest_save_ledger': True,
            'reason': f'第 {len(analysis_calls)} 次研判：保留渠道定制及主干新功能'}]}

    def webhook(request):
        notices.append(json.loads(request.content)['text']['content'])
        return httpx.Response(200, json={'errcode': 0})

    monkeypatch.setattr(merges, 'analyze_merge_conflicts', analyze)
    fake.settings.webhook.url = type(fake.settings.webhook.url)('https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test')
    with TestClient(create_app(fake.settings, runner_transport=httpx.MockTransport(runner),
                               webhook_transport=httpx.MockTransport(webhook))) as client:
        options = {'confidence_threshold': threshold} if threshold != .80 else {}
        batch = create_merge(client, 'UISprite', 'UITexture')
        first, second = batch['modules']
        bid = batch['id']
        if with_ledger:
            with client.app.state.db.write() as session:
                session.add(ChannelLedger(project_id='f8tw', file_path=first['branch_rel_path'].upper().replace('/', '\\'),
                    summary='渠道目录定制', category='CONFIG', created_by='测试员'))
        assert client.post(f'/api/merges/{bid}/modules/{first["id"]}/execute',
                           json={'auto_resolve': True, 'auto_commit': auto_commit, **options}).status_code == 202
        if expected:
            def completed():
                data = client.get(f'/api/merges/{bid}').json()
                return data if data['status'] == 'COMPLETED' else None

            batch = wait_for(completed)
            first, second = batch['modules']
            assert batch['status'] == 'COMPLETED' and (first['commit_rev'], second['commit_rev']) == (103, 105)
            assert not first['workspace_owned'] and not second['workspace_owned']
            audit, = first['resolve_result_json']['auto_resolutions']
            expected_confidence = min(confidence or .50, .50) if fallback else .89 if retry_mode == 'recovered' else confidence
            assert (audit['path'], audit['accept'], audit['confidence'], audit['pass_no']) == (first_path, expected, expected_confidence, 1)
            assert (audit['review_priority'], audit['priority_label']) == ('P0', '优先复核')
            item, = first['resolve_result_json']['ai_analysis']['items']
            assert item['reason'] == audit['reason'] and item['recommended'] == expected
            assert 'merged_content' not in item
            if expected_confidence < threshold:
                assert f'置信度低于 {threshold:.0%}' in audit['priority_reasons']
            if fallback:
                assert audit['rule_source'] == item['rule_source'] == 'auto_fallback'
                assert audit['degraded'] and item['degraded'] and bool(item['ledger_hits']) == with_ledger
                assert '研判降级' in audit['priority_reasons']
                assert 'AI 未给出明确可执行结论，已按兜底策略自动执行，请务必事后复核' in audit['priority_reasons']
                assert '如有误请一键回滚此模块' in audit['reason'] and '1 个按自动兜底策略处理' in first['resolve_result_json']['ai_analysis']['summary']
                if strategy not in (None, 'timeout'):
                    assert '第 1 次研判' in audit['reason'] and '第 2 次研判' in audit['reason']
            else:
                assert audit['rule_source'] == 'llm' and not audit['degraded']
                assert audit['reason'].startswith(f'第 {len(analysis_calls)} 次研判')
            assert first['review_priority_counts'] == {'P0': 1, 'P1': 0, 'P2': 0, 'P3': 0}
            assert second['resolve_result_json']['auto_mode'] == {
                'auto_resolve': True, 'auto_commit': True, 'confidence_threshold': threshold,
            }
            assert [op for op, _, _ in requests] == ['merge', 'resolve', 'merge-commit', 'merge', 'merge-commit']
            assert requests[2][1]['paths'] == [first_path]
            ledger = client.get('/api/ledger?project_id=f8tw').json()
            assert [item['file_path'] for item in ledger] == (
                [first['branch_rel_path'].upper().replace('/', '\\')] if with_ledger else [first_path] if expected == 'ai-merge' else [])
            notice, = wait_for(lambda: notices)
            assert '版本合并全自动完成汇总' in notice
            assert f'r103 · AI 解冲突 1 · 融合代码 {int(expected == "ai-merge")} · P0 × 1 · P1 × 0' in notice
            assert 'r105 · AI 解冲突 0 · 融合代码 0 · P0 × 0 · P1 × 0' in notice
        else:
            batch, run = wait_module(client, bid, first['id'], 'CONFLICT_REVIEW')
            assert run['workspace_owned']
            if strategy == 'svn-skipped':
                assert '触发安全熔断' in run['error_message'] and 'SVN 跳过路径' in run['error_message']
                notice, = wait_for(lambda: notices)
                assert all(term in notice for term in ('f8tw', '主干同步', first['module_name'], '触发安全熔断'))
            else:
                assert run['resolve_result_json']['ai_analysis']['items'][0]['recommended'] == 'manual'
                assert not run['resolve_result_json'].get('auto_resolutions')
            assert batch['modules'][1]['status'] == 'PENDING'
            assert [op for op, _, _ in requests] == ['merge']
        assert len(analysis_calls) == (0 if strategy == 'svn-skipped' else 2 if fallback or retry_mode == 'recovered' else 1)


def test_auto_retry_only_replaces_paths_without_a_usable_decision(client, monkeypatch):
    from server.app.api import merges

    good = {'path': 'ui/good.png', 'recommended': 'mine-full', 'confidence': .72,
            'rule_source': 'vlm', 'reason': '已有本地化文字', 'degraded': False}
    retry_path, fallback_path = 'ui/banner29.png', 'ui/custom.png'
    entries = [{'path': path, 'kind': 'text', 'is_binary': True} for path in (good['path'], retry_path, fallback_path)]
    analysis = {'degraded': True, 'items': [good, {'path': retry_path, 'recommended': 'manual', 'degraded': True},
        {'path': fallback_path, 'recommended': 'manual', 'confidence': .45, 'reason': '分支有渠道定制',
         'ledger_hits': [{'id': 'test-ledger'}], 'degraded': True}]}
    recovered = {'path': retry_path, 'recommended': 'theirs-full', 'confidence': .89,
                 'reason': '主干已改版，需在后续导图阶段重翻', 'rule_source': 'vlm', 'degraded': False}
    calls = []

    async def analyze(project_id, view, **kwargs):
        calls.append(view['resolve_result_json']['remaining_conflicts'])
        return {'degraded': True, 'items': [recovered, {**good, 'recommended': 'theirs-full'},
            {'path': fallback_path, 'recommended': 'manual', 'reason': '仍无法判断', 'ledger_hits': []}]}

    monkeypatch.setattr(merges, 'analyze_merge_conflicts', analyze)
    state = client.app.state
    by_path = merges.advice_by_path(analysis)
    updated = asyncio.run(merges.retry_and_fallback(
        state, 'test', 'f8tw', {'merge_result_json': {'conflicts': entries}}, None,
        merges.report_inputs(state), merges.conflicts_by_path(entries), analysis, by_path,
    ))
    assert calls == [entries[1:]]
    assert updated['items'][:2] == [good, recovered]
    fallback = by_path[fallback_path]
    assert (fallback['recommended'], fallback['confidence'], fallback['rule_source']) == ('mine-full', .45, 'auto_fallback')
    assert '分支有渠道定制' in fallback['reason'] and '仍无法判断' in fallback['reason']


@pytest.mark.parametrize('mode', ['single', 'batch', 'conflict', 'failure', 'preflight'])
def test_rollback_module_and_batch_in_reverse_order(fake, mode):
    calls = []

    def runner(request):
        if request.url.path.startswith('/api/v1/jobs/'):
            return fake.runner(request)
        assert request.url.path == '/api/v1/svn/merge-reverse'
        payload = json.loads(request.content)
        revision = payload['revision']
        assert request.headers['Idempotency-Key'] and payload['allow_dirty_workspace'] is False
        assert '测试回滚' in payload['message'] and f'r{revision}' in payload['message']
        calls.append(revision)
        if mode == 'preflight' and revision == 102:
            return httpx.Response(409, json={'error': {'code': 'DIRTY_WORKING_COPY', 'message': '已有本地改动'}})
        conflict = mode == 'conflict' and revision == 102
        failed = mode == 'failure' and revision == 102
        job_id = f'{len(calls):032x}'
        fake.jobs[job_id] = {'status': 'FAILED' if failed else 'SUCCEEDED',
            'result': {'rolled_back': not conflict, 'has_conflicts': conflict, 'rollback_revision': None if conflict else 200 + len(calls),
                       'conflicts': [{'path': payload['branch_rel_path'] + '/file.txt', 'kind': 'text'}] if conflict else []},
            'error': {'code': 'SVN_FAILED', 'message': '测试错误'} if failed else None}
        return httpx.Response(202, json={'job_id': job_id})

    with TestClient(create_app(fake.settings, runner_transport=httpx.MockTransport(runner))) as client:
        catalog = client.get('/api/merges/catalog').json()
        names = [next(item['module_name'] for item in catalog if item['priority_group'] == group)
                 for group in ('P1-A', 'P1-B', 'P2')]
        batch = create_merge(client, *names)
        bid = batch['id']
        first, second, last = batch['modules']
        body = {'decided_by': '审核员', 'reason': '测试回滚'}
        assert client.post(f'/api/merges/{bid}/rollback', json=body).status_code == 409
        with client.app.state.db.write() as session:
            session.get(MergeBatch, bid).status = 'COMPLETED'
            for index, module in enumerate(batch['modules'], 101):
                row = session.get(MergeModuleRun, module['id'])
                row.status, row.commit_rev = 'COMMITTED', index
            row.status = 'COMMITTING'
        assert client.post(f'/api/merges/{bid}/rollback', json=body).status_code == 409
        with client.app.state.db.write() as session:
            session.get(MergeModuleRun, last['id']).status = 'COMMITTED'
        api = f'/api/merges/{bid}' + (f"/modules/{second['id']}" if mode == 'single' else '') + '/rollback'
        response = client.post(api, json=body)
        assert response.status_code == 202 and response.json()['status'] == 'ROLLING_BACK'
        expected_calls = {'single': [102], 'batch': [103, 102, 101], 'conflict': [103, 102],
                          'failure': [103, 102], 'preflight': [103, 102]}[mode]
        expected_statuses = {'single': ['COMMITTED', 'ROLLED_BACK', 'COMMITTED'], 'batch': ['ROLLED_BACK'] * 3,
                             'conflict': ['COMMITTED', 'FAILED', 'ROLLED_BACK'],
                             'failure': ['COMMITTED', 'FAILED', 'ROLLED_BACK'],
                             'preflight': ['COMMITTED', 'COMMITTED', 'ROLLED_BACK']}[mode]

        def finished():
            state = client.get(f'/api/merges/{bid}').json()
            return state if [module['status'] for module in state['modules']] == expected_statuses else None

        batch = wait_for(finished)
        assert calls == expected_calls
        assert batch['status'] == ('ROLLED_BACK' if mode == 'batch' else 'IN_PROGRESS')
        for run in batch['modules']:
            if run['status'] == 'ROLLED_BACK':
                assert run['rollback_rev'] == 201 + calls.index(run['commit_rev'])
                assert run['rolled_back_at'] and run['rolled_back_by'] == '审核员' and not run['workspace_owned']
        if mode == 'conflict':
            _, run, _ = batch['modules']
            assert run['workspace_owned'] and '反向回滚产生冲突' in run['error_message']
            assert run['resolve_result_json']['rollback_conflicts'][0]['kind'] == 'text'
        if mode == 'preflight':
            _, run, _ = batch['modules']
            assert 'DIRTY_WORKING_COPY' in run['error_message'] and not run['workspace_owned']
            assert client.post(f"/api/merges/{bid}/modules/{run['id']}/abort").status_code == 409
        else:
            assert client.post(api, json=body).status_code == 409


def test_rollback_columns_migrate_existing_sqlite_database(fake):
    with TestClient(fake.app()) as client:
        batch = create_merge(client, 'UISprite')
        run_id = batch['modules'][0]['id']
        with client.app.state.db.engine.begin() as connection:
            for name in ('rollback_rev', 'rolled_back_at', 'rolled_back_by'):
                connection.exec_driver_sql(f'ALTER TABLE merge_module_runs DROP COLUMN {name}')
    for _ in range(2):
        db = Database(fake.settings.db_path)
        with db.read() as session:
            run = session.get(MergeModuleRun, run_id)
            assert (run.rollback_rev, run.rolled_back_at, run.rolled_back_by) == (None, None, '')
        db.engine.dispose()


def test_xlsdata_config_blocker_pauses_auto_commit(fake, monkeypatch):
    from server.app.api import merges

    operations, notices = [], []

    def runner(request):
        if request.url.path.startswith('/api/v1/jobs/'):
            return fake.runner(request)
        body = json.loads(request.content)
        operation = request.url.path.rsplit('/', 1)[1]
        operations.append(operation)
        if operation == 'status':
            path, = body['target_paths']
            return httpx.Response(200, json=[{'path': f'{path}/config_goods.lua', 'status': 'C'}])
        assert operation == 'merge'
        path = body['branch_rel_path'] + '/goods.csv'
        job_id = 'a' * 32
        fake.jobs[job_id] = {'status': 'SUCCEEDED', 'result': {'has_conflicts': False, 'conflicts': [],
            'mergeinfo_dirs': [], 'changed_files': [{'path': path, 'is_dir': False, 'status': 'M'}]}}
        return httpx.Response(202, json={'job_id': job_id})

    async def notify(state, project, batch_id, title, message):
        notices.append(message)

    monkeypatch.setattr(merges, 'notify_merge', notify)
    with TestClient(create_app(fake.settings, runner_transport=httpx.MockTransport(runner))) as client:
        batch = create_merge(client, 'Lua', 'XlsData')
        next_run, run = batch['modules']
        assert run['module_name'] == 'XlsData'
        url = f"/api/merges/{batch['id']}/modules/{run['id']}/execute"
        assert client.post(url, json={'auto_commit': True}).status_code == 202
        batch, run = wait_module(client, batch['id'], run['id'], 'CONFLICT_REVIEW')
        report = run['resolve_result_json']['config_verify']
        assert report['status'] == 'BLOCKER' and report['blocking_paths'][0].endswith('/config_goods.lua')
        assert run['workspace_owned'] and run['commit_rev'] is None
        assert next_run['id'] == batch['modules'][0]['id'] and batch['modules'][0]['status'] == 'PENDING'
        assert operations == ['merge', 'status']
        assert 'XlsData 配置核验发现阻断项' in wait_for(lambda: notices)[0]


def test_catalog_and_batch_order(client):
    catalog = client.get('/api/merges/catalog').json()
    assert len(catalog) == 20
    assert [row['priority_group'] for row in catalog] == ['P1-A'] * 7 + ['P1-B'] * 8 + ['P2'] * 3 + ['P3'] * 2
    assert {row['module_name'] for row in catalog if row['supports_atlas_rebuild']} == {'UISprite', 'UIAtlas'}
    expected = [row['module_name'] for row in catalog]
    batch = create_merge(client, *reversed(expected))
    assert [run['module_name'] for run in batch['modules']] == expected
    assert batch['status'] == 'OPEN' and batch['module_count'] == 20
    assert not client.get('/api/merges', params={'project_id': 'f8vn'}).json()


@pytest.mark.parametrize('retry_atlas', [False, True], ids=['正常重建', '失败后重建'])
def test_merge_resolve_ledger_precise_commit_abort_and_translation(fake, monkeypatch, retry_atlas):
    sprite = next(row for row in fake.settings.projects[0].export_modules_json if row.name == 'UISprite')
    source = sprite.relative_path.replace('\\', '/')
    target = (sprite.branch_relative_path or source).replace('\\', '/')
    mine = f'{target}/渠道配置.txt'
    theirs = f'{target}/hd.png'
    target_fields = {'project_id': 'f8tw', 'module_rel_path': source, 'branch_rel_path': target}
    revisions = {'version_range': '40,42-43'}
    calls, keys = [], set()

    def change(path, item='modified', status='M', properties='none', is_dir=False):
        return dict(path=path, item=item, status=status, properties=properties, is_dir=is_dir)

    def runner(request):
        path = request.url.path
        if path.startswith('/api/v1/jobs/'):
            return original(request)
        assert request.headers['X-Runner-Token'] == fake.token
        body = json.loads(request.content)
        operation = path.rsplit('/', 1)[1]
        if operation == 'merge-preview':
            assert body == {**target_fields, **revisions}
            assert 'Idempotency-Key' not in request.headers
            return httpx.Response(200, json={'changes': [{'path': mine, 'action': 'M'}],
                'conflicts': [{'path': mine, 'kind': 'text'}], 'has_conflicts': True})
        if operation == 'status':
            assert body == {'project_id': 'f8tw', 'target_paths': [target]}
            entries = [change(theirs), change(target, item='normal', properties='modified'), change(f'{target}/unrelated.png')]
            return httpx.Response(200, json=[{k: v for k, v in row.items() if k != 'is_dir'} for row in entries])
        key = request.headers['Idempotency-Key']
        assert key and key not in keys
        keys.add(key)
        calls.append(operation)
        error = None
        if operation == 'merge':
            assert body == {**target_fields, **revisions, 'allow_dirty_workspace': False}
            result = {'changed_files': [change(mine, item='conflicted', status='C'), change(theirs),
                change(target, item='normal', properties='modified', is_dir=True)], 'mergeinfo_dirs': [target],
                'conflicts': [{'path': mine, 'kind': 'text', 'conflict_snippet': '<<<<<<< .working'}], 'has_conflicts': True}
        elif operation == 'resolve':
            first = calls.count('resolve') == 1
            assert body == {**target_fields, 'resolutions': [{'path': mine, 'accept': 'mine-full'}] if first else [],
                'rebuild_atlas': True, 'bundle_ui_atlas': True, 'build_target': 'Android'}
            if retry_atlas and first:
                error = {'code': 'UNITY_FAILED', 'message': '图集重建失败'}
            result = {'remaining_conflicts': [], 'unity_result': None if error else {'success': True},
                      'resolved_count': int(first)}
        elif operation == 'merge-commit':
            assert body == {'project_id': 'f8tw', 'mergeinfo_dirs': [target], 'paths': [theirs], 'message': '合并 HD'}
            result = {'revision': 105, 'committed_files': [theirs], 'committed_mergeinfo_dirs': [target]}
        else:
            assert operation == 'merge-abort' and body == {**target_fields, 'remove_unversioned': True}
            result = {'reverted': True}
        job_id = f'{len(keys):032x}'
        fake.jobs[job_id] = {'status': 'FAILED' if error else 'SUCCEEDED', 'result': result, 'error': error}
        return httpx.Response(202, json={'job_id': job_id})

    original = fake.runner
    monkeypatch.setattr(fake, 'runner', runner)
    with TestClient(fake.app()) as client:
        batch = create_merge(client, 'UISprite')
        bid, rid = batch['id'], batch['modules'][0]['id']
        url = f'/api/merges/{bid}/modules/{rid}'
        assert client.post(f'/api/merges/{bid}/translation', json={'created_by': '测试员'}).status_code == 409
        assert client.post(url + '/abort').status_code == 409
        assert client.post(url + '/preview').json()['status'] == 'PREVIEWED'
        assert client.post(url + '/execute').status_code == 202
        _, run = wait_module(client, bid, rid, 'CONFLICT_REVIEW')
        assert run['merge_result_json']['conflicts'][0]['conflict_snippet'].startswith('<<<<<<<')
        overlapping = create_merge(client, 'Client')
        other_url = f"/api/merges/{overlapping['id']}/modules/{overlapping['modules'][0]['id']}"
        assert client.post(other_url + '/execute').status_code == 409
        assert client.get(f"/api/merges/{overlapping['id']}/modules/{rid}/logs").status_code == 404
        resolution = {'resolutions': [{'path': mine, 'accept': 'mine-full', 'save_to_ledger': True,
            'ledger_summary': '保留渠道配置', 'ledger_category': 'CONFIG'}], 'decided_by': '测试员',
            'rebuild_atlas': True, 'bundle_ui_atlas': True, 'build_target': 'Android'}
        for field, value in [('path', f'{target}/无关文件.png'), ('accept', 'theirs-full'), ('ledger_summary', '')]:
            invalid = {**resolution, 'resolutions': [{**resolution['resolutions'][0], field: value}]}
            assert client.post(url + '/resolve', json=invalid).status_code == 422
        assert client.post(url + '/resolve', json=resolution).status_code == 202
        if retry_atlas:
            _, run = wait_module(client, bid, rid, 'FAILED')
            assert run['can_retry_atlas'] and not run['recovery_required']
            assert run['resolve_result_json']['atlas_retry'] == {'bundle_ui_atlas': True, 'build_target': 'Android'}
            assert client.post(url + '/resolve', json={**resolution, 'resolutions': []}).status_code == 202
        wait_module(client, bid, rid, 'READY_COMMIT')
        ledger, = client.get('/api/ledger', params={'project_id': 'f8tw'}).json()
        assert (ledger['file_path'], ledger['related_rev'], ledger['source_merge_run_id']) == (mine, 43, rid)
        approval = {'mergeinfo_dirs': [target], 'paths': [theirs], 'message': '合并 HD', 'decided_by': '测试员'}
        for invalid_path in (mine, target, f'{target}/unrelated.png'):
            assert client.post(url + '/commit', json={**approval, 'paths': [invalid_path]}).status_code == 422
        assert client.post(url + '/commit', json=approval).status_code == 202
        batch, run = wait_module(client, bid, rid, 'COMMITTED')
        assert run['commit_rev'] == 105 and batch['status'] == 'COMPLETED'
        assert batch['translation_ranges'] == {'UISprite': revisions['version_range']}
        stream = client.get(url + '/logs')
        assert stream.headers['content-type'].startswith('text/event-stream')
        assert 'Runner 执行日志' in stream.text and 'event: done' in stream.text
        link = f'/api/merges/{bid}/translation'
        result = client.post(link, json={'created_by': '测试员'})
        assert result.status_code == 201, result.text
        translation_id = result.json()['id']
        assert client.get(f'/api/batches/{translation_id}').json()['approval_card']['card_type'] == 'PLAN_CONFIRM'
        assert client.post(link, json={'created_by': '测试员'}).json()['id'] == translation_id
        assert client.post(url + '/abort').status_code == 409

        batch = create_merge(client, 'UISprite')
        bid, rid = batch['id'], batch['modules'][0]['id']
        url = f'/api/merges/{bid}/modules/{rid}'
        assert client.post(url + '/execute').status_code == 202
        wait_module(client, bid, rid, 'CONFLICT_REVIEW')
        assert client.post(url + '/abort').status_code == 202
        batch, run = wait_module(client, bid, rid, 'ABORTED')
        assert batch['status'] == 'ABORTED' and not run['workspace_owned']
        assert client.post(url + '/preview').json()['status'] == 'PREVIEWED'
        assert calls == ['merge'] + ['resolve'] * (1 + retry_atlas) + ['merge-commit', 'merge', 'merge-abort']


def test_recover_resolve_after_status_failure_without_resubmitting(fake, monkeypatch):
    original = fake.runner
    submissions = []
    status_reads = 0
    sprite = next(row for row in fake.settings.projects[0].export_modules_json if row.name == 'UISprite')
    target = sprite.branch_relative_path or sprite.relative_path
    path = f'{target}/配置.txt'

    def runner(request):
        nonlocal status_reads
        operation = request.url.path.rsplit('/', 1)[1]
        if operation == 'status':
            status_reads += 1
            if status_reads == 1:
                return httpx.Response(200, json=[{}])  # 不符合契约，Runner 写操作已结束。
            return httpx.Response(200, json=[])
        if operation not in {'merge', 'resolve'}:
            return original(request)
        submissions.append((operation, request.headers['Idempotency-Key']))
        job_id = f'{len(submissions):032x}'
        result = ({'has_conflicts': True, 'conflicts': [{'path': path, 'kind': 'text'}], 'mergeinfo_dirs': [],
                   'changed_files': [{'path': path, 'status': 'C', 'item': 'conflicted',
                                      'properties': 'none', 'is_dir': False}]}
                  if operation == 'merge' else {'remaining_conflicts': [], 'resolved_count': 1, 'unity_result': None})
        fake.jobs[job_id] = {'status': 'SUCCEEDED', 'result': result}
        return httpx.Response(202, json={'job_id': job_id})

    monkeypatch.setattr(fake, 'runner', runner)
    with TestClient(fake.app()) as client:
        batch = create_merge(client, 'UISprite')
        bid, rid = batch['id'], batch['modules'][0]['id']
        url = f'/api/merges/{bid}/modules/{rid}'
        assert client.post(url + '/execute').status_code == 202
        wait_module(client, bid, rid, 'CONFLICT_REVIEW')
        body = {'decided_by': '测试员', 'resolutions': [{'path': path, 'accept': 'mine-full',
                'save_to_ledger': True, 'ledger_summary': '渠道定制'}]}
        assert client.post(url + '/resolve', json=body).status_code == 202
        _, run = wait_module(client, bid, rid, 'FAILED')
        assert run['recovery_required'] and run['runner_job_id'] == f'{2:032x}'
        assert client.post(url + '/abort').status_code == 409
        assert client.get('/api/ledger?project_id=f8tw').json() == []
        assert client.post(url + '/resume').status_code == 202
        wait_module(client, bid, rid, 'READY_COMMIT')
        ledger, = client.get('/api/ledger?project_id=f8tw').json()
        # 模拟上次已写入台账、服务重启时恢复同一 Runner 收据。
        with client.app.state.db.write() as session:
            row = session.get(MergeModuleRun, rid)
            row.status = 'RESOLVING'
            row.operation_json = {'operation': 'svn/resolve', 'payload': {'project_id': 'f8tw'},
                'key': submissions[-1][1], 'cursor': '10', 'ledger': [{'path': path,
                'ledger_summary': '渠道定制', 'ledger_category': None}], 'decided_by': '测试员'}
    with TestClient(fake.app()) as client:
        wait_module(client, bid, rid, 'READY_COMMIT')
        assert client.get('/api/ledger?project_id=f8tw').json() == [ledger]
        assert [operation for operation, _ in submissions] == ['merge', 'resolve']


@pytest.mark.skipif(not SVN or not SVNADMIN, reason='需要本机 svn 和 svnadmin')
def test_merge_workbench_against_real_svn(fake, tmp_path):
    repo = Repository(tmp_path)
    untouched = '另一个.txt'
    repo.write(repo.branch / MAIN, '分支定制\n')
    repo.commit(repo.branch, '分支定制')
    repo.write(repo.trunk / MAIN, '主干修改\n')
    repo.write(repo.trunk / untouched, '主干图片改动\n')
    revision = repo.commit(repo.trunk, '主干更新')
    repo.update()
    project = fake.settings.projects[0]
    project.id = 'test'
    project.branch_local_root = str(repo.settings.project('test').branch_local_root)
    project.export_modules_json = [row.model_copy(update={'relative_path': MODULE, 'branch_relative_path': TARGET})
                                   for row in project.export_modules_json if row.name == 'UISprite']
    fake.settings.runner.token = type(fake.settings.runner.token)(AUTH['X-Runner-Token'])

    with TestClient(create_runner(repo.settings)) as runner:
        def forward(request):
            response = runner.request(request.method, request.url.raw_path.decode('ascii'),
                                      headers=request.headers, content=request.content)
            return httpx.Response(response.status_code, headers=response.headers, content=response.content)

        with TestClient(create_app(fake.settings, runner_transport=httpx.MockTransport(forward))) as client:
            def new_run(rev):
                response = client.post('/api/merges', json={'project_id': 'test', 'title': '临时仓库验证',
                    'created_by': '测试员', 'modules': [{'module_name': 'UISprite', 'version_range': str(rev)}]})
                assert response.status_code == 201, response.text
                batch = response.json()
                bid, rid = batch['id'], batch['modules'][0]['id']
                return bid, rid, f'/api/merges/{bid}/modules/{rid}'

            bid, rid, url = new_run(revision)
            preview = client.post(url + '/preview')
            assert preview.status_code == 200, preview.text
            assert preview.json()['preview_json']['conflicts'] == [{'kind': 'text', 'path': f'{TARGET}/{MAIN}'}]
            assert repo.status() == []
            assert client.post(url + '/execute').status_code == 202
            wait_module(client, bid, rid, 'CONFLICT_REVIEW')
            assert client.post(url + '/resolve', json={'decided_by': '测试员', 'resolutions': [{
                'path': f'{TARGET}/{MAIN}', 'accept': 'mine-full', 'save_to_ledger': True,
                'ledger_summary': '保留分支定制'}]}).status_code == 202
            _, run = wait_module(client, bid, rid, 'READY_COMMIT')
            scope = run['resolve_result_json']['commit_scope']
            assert scope['mergeinfo_dirs'] == [TARGET]
            assert {item['path'] for item in scope['changed_files']} == {TARGET, f'{TARGET}/{untouched}'}
            assert client.post(url + '/commit', json={'decided_by': '测试员', 'message': '精准提交',
                'mergeinfo_dirs': [TARGET], 'paths': [f'{TARGET}/{untouched}']}).status_code == 202
            batch, run = wait_module(client, bid, rid, 'COMMITTED')
            assert run['commit_rev'] == repo.head() == revision + 1
            assert repo.status() == []
            assert (repo.branch / MAIN).read_text(encoding='utf-8') == '分支定制\n'
            assert (repo.branch / untouched).read_text(encoding='utf-8') == '主干图片改动\n'
            assert repo.svn('propget', 'svn:mergeinfo', '--', peg(repo.branch)).strip() == f'/trunk/{MODULE}:{revision}'
            ledger, = client.get('/api/ledger?project_id=test').json()
            assert ledger['source_merge_run_id'] == rid
            assert batch['translation_ranges'] == {'UISprite': str(revision)}

            repo.write(repo.trunk / untouched, '待回退的修改\n')
            revision = repo.commit(repo.trunk, '验证回退')
            bid, rid, url = new_run(revision)
            assert client.post(url + '/execute').status_code == 202
            wait_module(client, bid, rid, 'READY_COMMIT')
            assert client.post(url + '/abort').status_code == 202
            wait_module(client, bid, rid, 'ABORTED')
            assert (repo.branch / untouched).read_text(encoding='utf-8') == '主干图片改动\n'
            assert repo.status() == [] and repo.head() == revision

            bid, rid, url = new_run(revision)
            assert client.post(url + '/execute', json={'auto_commit': True}).status_code == 202
            batch, run = wait_module(client, bid, rid, 'COMMITTED')
            assert batch['status'] == 'COMPLETED' and run['commit_rev'] == revision + 1
            assert repo.status() == []
            assert client.post(url + '/rollback', json={'decided_by': '回滚测试员'}).status_code == 202
            _, run = wait_module(client, bid, rid, 'ROLLED_BACK')
            assert run['rollback_rev'] == repo.head() == revision + 2
            assert run['rolled_back_by'] == '回滚测试员'
            preview = client.get(url + '/file-preview', params={'path': f'{TARGET}/{untouched}'})
            assert preview.status_code == 200, preview.text
            assert preview.json()['diff_revision'] == revision + 1
            assert '+待回退的修改' in preview.json()['diff_text']
            assert (repo.branch / untouched).read_text(encoding='utf-8') == '主干图片改动\n'
            assert repo.status() == []


def test_explicit_merge_plan_is_read_only(client, fake):
    response = client.post('/api/copilot/chat', json={'project_id': 'f8tw',
        'message': '把主干 r417127-417774 的 UISprite 合并到 f8tw'})
    assert response.status_code == 200, response.text
    card, = response.json()['action_cards']
    assert card['card_type'] == 'CREATE_MERGE_PLAN' and card['project_id'] == 'f8tw'
    assert [(item['module_name'], item['version_range']) for item in card['modules']] == [('UISprite', '417127-417774')]
    mismatch = client.post('/api/copilot/chat', json={'project_id': 'f8tw',
        'message': '把主干 r417127-417774 的 UISprite 合并到 f8vn'})
    assert not mismatch.json()['action_cards']
    with client.app.state.db.read() as session:
        for model in (MergeBatch, Batch, ChannelLedger):
            assert session.scalar(select(func.count()).select_from(model)) == 0
    assert not fake.calls


def test_auto_run_ai_resolve_and_auto_next_module(fake, monkeypatch):
    sprite = 'trunk/config/3dclient/Assets/_Resource/UI/UISprite'
    lua = 'trunk/src/mobile/3dscripts/lua_source'
    conflict_file = f'{sprite}/icon.png'
    jobs = {}
    calls = []

    def runner(request):
        url = request.url.path
        if url == '/api/v1/svn/log':
            return httpx.Response(200, json=[])
        if url == '/api/v1/svn/status':
            return httpx.Response(200, json=[
                {'path': sprite, 'status': 'M', 'item': 'normal', 'properties': 'modified', 'is_dir': True},
                {'path': conflict_file, 'status': 'M', 'item': 'modified', 'properties': 'none', 'is_dir': False},
            ])
        if url.startswith('/api/v1/jobs/'):
            jid = url.split('/')[4]
            if url.endswith('/logs'):
                return httpx.Response(200, headers={'content-type': 'text/event-stream'}, text='event: done\ndata: {}\n\n')
            return httpx.Response(200, json={'job_id': jid, 'status': 'SUCCEEDED', 'result': jobs[jid]})
        op = url.removeprefix('/api/v1/svn/')
        data = json.loads(request.content)
        calls.append((op, data))
        jid = f'{len(calls):032x}'
        if op == 'merge' and data['module_rel_path'] == sprite:
            jobs[jid] = {'source_url': 'svn://trunk', 'target_rel_path': sprite, 'merged_ranges': [[42, 42]],
                         'mergeinfo_dirs': [sprite], 'changed_files': [{'path': conflict_file, 'status': 'C',
                         'item': 'conflicted', 'properties': 'none', 'is_dir': False}],
                         'conflicts': [{'path': conflict_file, 'kind': 'text', 'is_binary': True}], 'has_conflicts': True}
        elif op == 'merge':
            jobs[jid] = {'source_url': 'svn://trunk', 'target_rel_path': lua, 'merged_ranges': [[43, 43]],
                         'mergeinfo_dirs': [lua], 'changed_files': [{'path': f'{lua}/a.lua', 'status': 'M',
                         'item': 'modified', 'properties': 'none', 'is_dir': False}],
                         'conflicts': [], 'has_conflicts': False}
        elif op == 'resolve':
            assert data['resolutions'] == [{'path': conflict_file, 'accept': 'theirs-full'}]
            jobs[jid] = {'resolved_count': 1, 'remaining_conflicts': []}
        elif op == 'merge-commit':
            jobs[jid] = {'revision': 500}
        return httpx.Response(202, json={'job_id': jid})

    monkeypatch.setattr(fake, 'runner', runner)
    with TestClient(fake.app()) as client:
        response = client.post('/api/merges', json={
            'project_id': 'f8tw', 'title': '自动合并测试', 'created_by': '测试员', 'auto_run': True,
            'modules': [{'module_name': 'UISprite', 'version_range': '42'}, {'module_name': 'Lua', 'version_range': '43'}],
        })
        assert response.status_code == 201, response.text
        batch = response.json()
        bid = batch['id']
        rid1, rid2 = batch['modules'][0]['id'], batch['modules'][1]['id']
        # 第一个模块自动合并 + 自动 AI 冲突研判 + 自动 resolve，直达 READY_COMMIT！
        _, run1 = wait_module(client, bid, rid1, 'READY_COMMIT')
        assert run1['resolve_result_json']['auto_resolved'] is True
        resolved, = run1['resolve_result_json']['auto_resolutions']
        assert (resolved['path'], resolved['accept'], resolved['review_priority']) == (conflict_file, 'theirs-full', 'P3')
        # 人工审批提交后，自动触发下一个模块（Lua）直达 READY_COMMIT！
        commit_resp = client.post(f'/api/merges/{bid}/modules/{rid1}/commit', json={
            'mergeinfo_dirs': [sprite], 'paths': [conflict_file], 'message': '合并 UISprite',
            'decided_by': '测试员', 'auto_next': True,
        })
        assert commit_resp.status_code == 202, commit_resp.text
        wait_module(client, bid, rid1, 'COMMITTED')
        _, run2 = wait_module(client, bid, rid2, 'READY_COMMIT')
        assert run2['status'] == 'READY_COMMIT'
        assert [op for op, _ in calls] == ['merge', 'resolve', 'merge-commit', 'merge']


def test_multipass_e155015_continuation_and_auto_commit(fake, monkeypatch):
    sprite = 'trunk/config/3dclient/Assets/_Resource/UI/UISprite'
    lua = 'trunk/src/mobile/3dscripts/lua_source'
    added_dir = f'{sprite}/icons_activity_hd_merged'
    icon1 = f'{sprite}/icon_1.png'
    icon2 = f'{added_dir}/icon_2.png'
    jobs = {}
    calls = []
    sprite_merge_count = 0

    def runner(request):
        nonlocal sprite_merge_count
        url = request.url.path
        if url == '/api/v1/svn/log':
            return httpx.Response(200, json=[])
        if url == '/api/v1/svn/status':
            return httpx.Response(200, json=[
                {'path': sprite, 'status': 'M', 'item': 'normal', 'properties': 'modified', 'is_dir': True},
                {'path': added_dir, 'status': 'A', 'item': 'added', 'properties': 'none', 'is_dir': True},
                {'path': icon1, 'status': 'M', 'item': 'modified', 'properties': 'none', 'is_dir': False},
                {'path': icon2, 'status': 'A', 'item': 'added', 'properties': 'none', 'is_dir': False},
            ])
        if url.startswith('/api/v1/jobs/'):
            jid = url.split('/')[4]
            if url.endswith('/logs'):
                return httpx.Response(200, headers={'content-type': 'text/event-stream'}, text='event: done\ndata: {}\n\n')
            return httpx.Response(200, json={'job_id': jid, 'status': 'SUCCEEDED', 'result': jobs[jid]})
        op = url.removeprefix('/api/v1/svn/')
        data = json.loads(request.content)
        calls.append((op, data))
        jid = f'{len(calls):032x}'
        if op == 'merge' and data['module_rel_path'] == sprite:
            sprite_merge_count += 1
            if sprite_merge_count == 1:
                assert data['allow_dirty_workspace'] is False
                jobs[jid] = {
                    'source_url': 'svn://trunk', 'target_rel_path': sprite,
                    'merged_ranges': [[416417, 416417], [417127, 417127], [421838, 421838]],
                    'mergeinfo_dirs': [sprite],
                    'changed_files': [{'path': icon1, 'status': 'C', 'item': 'conflicted', 'properties': 'none', 'is_dir': False}],
                    'conflicts': [{'path': icon1, 'kind': 'text', 'is_binary': True}],
                    'has_conflicts': True, 'more_revisions_pending': True, 'incomplete': False,
                }
            else:
                assert data['allow_dirty_workspace'] is True
                jobs[jid] = {
                    'source_url': 'svn://trunk', 'target_rel_path': sprite,
                    'merged_ranges': [[416417, 416417], [417127, 417127], [421838, 421838]],
                    'mergeinfo_dirs': [sprite, added_dir],
                    'changed_files': [
                        {'path': sprite, 'status': 'M', 'item': 'normal', 'properties': 'modified', 'is_dir': True},
                        {'path': added_dir, 'status': 'A', 'item': 'added', 'properties': 'none', 'is_dir': True},
                        {'path': icon1, 'status': 'M', 'item': 'modified', 'properties': 'none', 'is_dir': False},
                        {'path': icon2, 'status': 'A', 'item': 'added', 'properties': 'none', 'is_dir': False},
                    ],
                    'conflicts': [], 'has_conflicts': False, 'more_revisions_pending': False, 'incomplete': False,
                }
        elif op == 'merge':
            jobs[jid] = {
                'source_url': 'svn://trunk', 'target_rel_path': lua, 'merged_ranges': [[43, 43]],
                'mergeinfo_dirs': [lua],
                'changed_files': [{'path': f'{lua}/a.lua', 'status': 'M', 'item': 'modified', 'properties': 'none', 'is_dir': False}],
                'conflicts': [], 'has_conflicts': False, 'more_revisions_pending': False, 'incomplete': False,
            }
        elif op == 'resolve':
            jobs[jid] = {'resolved_count': 1, 'remaining_conflicts': []}
        elif op == 'merge-commit':
            jobs[jid] = {'revision': 600 + len(calls)}
        return httpx.Response(202, json={'job_id': jid})

    monkeypatch.setattr(fake, 'runner', runner)
    with TestClient(fake.app()) as client:
        response = client.post('/api/merges', json={
            'project_id': 'f8tw', 'title': '多轮 E155015 续合全自动测试', 'created_by': '测试员',
            'auto_run': True, 'auto_commit': True,
            'modules': [
                {'module_name': 'UISprite', 'version_range': '416417,417127,421838'},
                {'module_name': 'Lua', 'version_range': '43'},
            ],
        })
        assert response.status_code == 201, response.text
        batch = response.json()
        bid = batch['id']
        rid1, rid2 = batch['modules'][0]['id'], batch['modules'][1]['id']
        _, run1 = wait_module(client, bid, rid1, 'COMMITTED')
        _, run2 = wait_module(client, bid, rid2, 'COMMITTED')
        assert run1['resolve_result_json']['merge_passes'] == 2
        resolved, = run1['resolve_result_json']['auto_resolutions']
        assert (resolved['path'], resolved['accept'], resolved['pass_no']) == (icon1, 'theirs-full', 1)
        assert [op for op, _ in calls] == ['merge', 'resolve', 'merge', 'merge-commit', 'merge', 'merge-commit']
        sprite_commit = calls[3][1]
        assert sorted(sprite_commit['paths']) == sorted([icon1, icon2])
        assert sorted(sprite_commit['mergeinfo_dirs']) == sorted([sprite, added_dir])
        assert run2['status'] == 'COMMITTED'


@pytest.mark.parametrize('scenario', ['resume', 'final-pass', 'opt-out', 'manual', 'pass-limit', 'incomplete'])
def test_manual_resolve_resumes_auto_mode_on_next_pass(fake, monkeypatch, scenario):
    from server.app.api import merges

    calls, sprite_passes = [], []
    original_runner = fake.runner
    if scenario == 'pass-limit':
        monkeypatch.setattr(merges, 'MAX_MERGE_PASSES', 2)

    def runner(request):
        if request.url.path.startswith('/api/v1/jobs/'):
            return original_runner(request)
        op = request.url.path.rsplit('/', 1)[1]
        body = json.loads(request.content)
        if op == 'status':
            return httpx.Response(200, json=[dict(sprite_passes[-1]['changed_files'][0], status='M', item='modified')])
        calls.append((op, body, request.headers['Idempotency-Key']))
        if op == 'merge':
            is_sprite = body['module_rel_path'].endswith('/UISprite')
            path = body['branch_rel_path'] + '/icon.png'
            pass_no = len(sprite_passes) + 1
            conflicted = is_sprite
            pending = is_sprite and (pass_no == 1 or (pass_no == 2 and scenario not in {'final-pass', 'opt-out', 'manual'}))
            result = {'conflicts': [{'path': path, 'kind': 'text', 'is_binary': True}] if conflicted else [],
                      'has_conflicts': conflicted, 'more_revisions_pending': pending,
                      'incomplete': scenario == 'incomplete' and pass_no == 2,
                      'mergeinfo_dirs': [], 'changed_files': [{'path': path, 'is_dir': False, 'properties': 'none',
                          'status': 'C' if conflicted else 'M', 'item': 'conflicted' if conflicted else 'modified'}]}
            if is_sprite:
                assert body['allow_dirty_workspace'] == (pass_no > 1)
                sprite_passes.append(result)
        elif op == 'resolve':
            # SVN 拒绝第二轮的自动选择时仍可人工介入，并按原模式恢复。
            second_pass_auto = len(sprite_passes) == 2 and sum(op == 'resolve' for op, _, _ in calls) == 2
            remaining = sprite_passes[-1]['conflicts'] if second_pass_auto and scenario not in {'manual', 'incomplete'} else []
            result = {'remaining_conflicts': remaining, 'resolved_count': 0 if remaining else 1}
        else:
            assert op == 'merge-commit' and body['strict_scope']
            result = {'revision': 100 + len(calls)}
        job_id = f'{len(calls):032x}'
        fake.jobs[job_id] = {'status': 'SUCCEEDED', 'result': result}
        return httpx.Response(202, json={'job_id': job_id})

    async def analyze(*args, **kwargs):
        pass_no = len(sprite_passes)
        path = sprite_passes[-1]['conflicts'][0]['path']
        return {'degraded': False, 'items': [{'path': path, 'recommended': 'manual' if pass_no == 2 else 'theirs-full',
                                             'confidence': .88, 'reason': f'第 {pass_no} 轮建议'}]}

    monkeypatch.setattr(merges, 'analyze_merge_conflicts', analyze)
    monkeypatch.setattr(fake, 'runner', runner)
    with TestClient(fake.app()) as client:
        manual = scenario == 'manual'
        batch = create_merge(client, 'UISprite', 'UITexture', auto_run=not manual, auto_commit=not manual,
                             confidence_threshold=.91)
        first, second = batch['modules']
        bid, rid = batch['id'], first['id']
        url = f'/api/merges/{bid}/modules/{rid}'
        if manual:
            assert client.post(f'{url}/execute', json={'confidence_threshold': .91}).status_code == 202
            _, first = wait_module(client, bid, rid, 'CONFLICT_REVIEW')
            path = first['merge_result_json']['conflicts'][0]['path']
            body = {'resolutions': [{'path': path, 'accept': 'theirs-full'}], 'decided_by': '审核员'}
            assert client.post(f'{url}/resolve', json=body).status_code == 202

        _, first = wait_for(lambda: _paused_on_second_pass(client, bid, rid))
        mode = {'auto_resolve': not manual, 'auto_commit': not manual, 'confidence_threshold': .91}
        assert first['resolve_result_json']['auto_mode'] == mode
        path = first['merge_result_json']['conflicts'][0]['path']
        prior = first['resolve_result_json'].get('auto_resolutions', [])
        if not manual:
            assert len(prior) == 1 and prior[0]['pass_no'] == 1 and prior[0]['reason'] == '第 1 轮建议'

    # 审核中断后重启 Server，确认恢复依赖数据库中的模式而不是进程状态。
    with TestClient(fake.app()) as client:
        body = {'resolutions': [{'path': path, 'accept': 'theirs-full'}], 'decided_by': '审核员'}
        if scenario == 'opt-out':
            body['continue_auto'] = False
        assert client.post(f'{url}/resolve', json=body).status_code == 202
        if scenario in {'pass-limit', 'incomplete'}:
            _, first = wait_for(lambda: _paused_on_second_pass(client, bid, rid, resolved=True))
            assert ('已连续续合 2 轮' if scenario == 'pass-limit' else 'SVN 跳过路径') in first['error_message']
            assert client.post(f'{url}/commit', json={'paths': [path], 'mergeinfo_dirs': [], 'message': '审批',
                                                      'decided_by': '审核员'}).status_code == 409
        else:
            expected = 'COMMITTED' if scenario in {'resume', 'final-pass'} else 'READY_COMMIT'
            _, first = wait_module(client, bid, rid, expected)
            if expected == 'COMMITTED':
                _, second = wait_module(client, bid, second['id'], 'COMMITTED')
                assert second['resolve_result_json']['auto_mode'] == mode
        history = first['resolve_result_json'].get('auto_resolutions', [])
        assert first['resolve_result_json']['auto_mode'] == mode and history[:len(prior)] == prior
        if scenario == 'resume':
            assert [(item['path'], item['pass_no'], item['reason']) for item in history] == [
                (path, 1, '第 1 轮建议'), (path, 3, '第 3 轮建议'),
            ]
            assert first['review_priority_counts']['P0'] == 2
        else:
            assert history == prior
        expected_calls = ['merge', 'resolve'] * 2
        if scenario not in {'manual', 'incomplete'}:
            expected_calls += ['resolve']
        if scenario == 'resume':
            expected_calls += ['merge', 'resolve']
        if scenario in {'resume', 'final-pass'}:
            expected_calls += ['merge-commit', 'merge', 'merge-commit']
        assert [op for op, _, _ in calls] == expected_calls
        assert len({key for _, _, key in calls}) == len(calls)


def _paused_on_second_pass(client, bid, rid, *, resolved=False):
    batch = client.get(f'/api/merges/{bid}').json()
    run = next(item for item in batch['modules'] if item['id'] == rid)
    result = run['resolve_result_json'] or {}
    if run['status'] == 'CONFLICT_REVIEW' and result.get('merge_passes') == 2:
        if (result.get('remaining_conflicts') == []) == resolved:
            return batch, run


def test_view_run_counts_legacy_and_rated_resolutions(client):
    batch = create_merge(client, 'UISprite')
    run_id = batch['modules'][0]['id']
    with client.app.state.db.write() as session:
        session.get(MergeModuleRun, run_id).resolve_result_json = {'auto_resolutions': [
            {'path': 'fused.lua', 'accept': 'ai-merge'},
            {'path': 'kept.png', 'accept': 'mine-full'},
            {'path': 'incoming.png', 'accept': 'theirs-full'},
            {'path': 'template.prefab', 'accept': 'theirs-full', 'review_priority': 'P2'},
        ]}
    run, = client.get(f'/api/merges/{batch["id"]}').json()['modules']
    assert run['review_priority_counts'] == {'P0': 1, 'P1': 1, 'P2': 1, 'P3': 1}
