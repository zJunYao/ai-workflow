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


def create_merge(client, *names):
    response = client.post('/api/merges', json={'project_id': 'f8tw', 'title': '主干同步',
        'created_by': '测试员', 'modules': [{'module_name': name, 'version_range': '40,42-43'} for name in names]})
    assert response.status_code == 201, response.text
    return response.json()


def wait_module(client, batch_id, run_id, status):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        batch = client.get(f'/api/merges/{batch_id}').json()
        run = next(row for row in batch['modules'] if row['id'] == run_id)
        if run['status'] == status:
            return batch, run
        assert run['status'] in {'MERGING', 'RESOLVING', 'COMMITTING'}, run
        sleep(.02)
    raise AssertionError(f'未进入 {status}：{run}')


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
        assert run1['resolve_result_json']['auto_resolutions'] == [{'path': conflict_file, 'accept': 'theirs-full'}]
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
