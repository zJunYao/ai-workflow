import asyncio
import json
from pathlib import PurePosixPath
from types import SimpleNamespace

import httpx
from fastapi.testclient import TestClient

from server.app.api.copilot import ChatRequest, chat_stream
from server.app.db.models import Batch, ChannelLedger, MergeBatch, MergeModuleRun, Project


def setup_skill_runner(fake, monkeypatch, *, broad_scope=False):
    directory = next(module.relative_path for module in fake.settings.projects[0].export_modules_json if module.name == 'UISprite')
    calls = []

    def runner(request):
        path = request.url.path
        if path == '/health':
            return httpx.Response(200, json={'status': 'ok'})
        data = json.loads(request.content)
        assert path in {'/api/v1/svn/log', '/api/v1/files/scan'}, f'意外调用：{path}'
        assert data['project_id'] == 'f8tw' and 'Idempotency-Key' not in request.headers
        calls.append((path, data))
        if path == '/api/v1/svn/log':
            assert data['verbose'] and data['path_filter'] == '*HD*'
            revisions = [43, 42, 40] if data['repo_side'] == 'trunk' else [93]
            root = 'f8' if data['repo_side'] == 'trunk' else 'f8tw'
            rows = [{'rev': rev, 'author': '测试', 'message': f'更新图片 {fake.token}',
                     'changed_paths': [{'action': 'M', 'path': f'/{root}/{directory}/HD-{rev}.png'}]}
                    for rev in revisions]
            if broad_scope and data['repo_side'] == 'trunk':
                ui_root = PurePosixPath(directory).parent
                rows.extend([
                    {'rev': 41, 'changed_paths': [{'action': 'M', 'path': f'/f8/{ui_root}/UIAtlas'}]},
                    {'rev': 39, 'changed_paths': [{'action': 'M', 'path': f'/f8/{directory}-old/HD-39.png'}]},
                ])
            return httpx.Response(200, json=rows)
        return httpx.Response(200, json={'files': [{'rel_path': 'HD.png', 'size_bytes': 123, 'width': 10, 'height': 20}],
                                        'total_matched': 1, 'truncated': False})

    monkeypatch.setattr(fake, 'runner', runner)
    scope = str(PurePosixPath(directory).parent) if broad_scope else directory
    return {'project_id': 'f8tw', 'name': 'HD 图片改动检索', 'target_dirs_json': [scope],
            'trigger_keywords_json': ['HD', '高清'], 'retrieval_config_json': {'path_filter': '*HD*'}}, calls


def test_skill_crud_and_read_only_trial(fake, monkeypatch):
    data, calls = setup_skill_runner(fake, monkeypatch)
    app = fake.app()
    with TestClient(app) as client:
        assert client.post('/api/skills', json={**data, 'target_dirs_json': ['a/../b']}).status_code == 422
        assert client.post('/api/skills', json={**data, 'project_id': 'missing'}).status_code == 404
        response = client.post('/api/skills', json=data)
        assert response.status_code == 201, response.text
        row = response.json()
        assert row['created_at'] and row['updated_at']
        url = f"/api/skills/{row['id']}"
        assert client.post('/api/skills', json=data).status_code == 409
        global_row = client.post('/api/skills', json={**data, 'project_id': '_global'}).json()
        listings = '/api/skills?project_id=f8tw'
        assert [item['id'] for item in client.get(listings).json()] == [row['id'], global_row['id']]
        assert len(client.get(listings + '&include_global=false').json()) == 1
        modified = client.put(url, json={**data, 'enabled': False, 'repo_side': 'both', 'retrieval_mode': 'both'})
        assert modified.status_code == 200 and not modified.json()['enabled']
        trial = client.post(url + '/test')
        assert trial.status_code == 200, trial.text
        report = trial.json()
        assert (report['svn_commit_count'], report['file_count'], report['successful_queries']) == (4, 2, 4)
        assert report['files'][0]['width'] == 10 and not report['errors']
        assert fake.token not in trial.text
        assert len(calls) == 4
        assert client.post(f"/api/skills/{global_row['id']}/test").status_code == 422
        assert client.post(url + '/test', json={'project_id': 'other'}).status_code == 404
        assert client.delete(url).status_code == 204
        assert client.post(url + '/test').status_code == 404
        with app.state.db.read() as session:
            assert session.query(Batch).count() == 0
        assert not fake.vlm_requests


def test_chat_scope_precedence_explicit_and_plan_without_writing(fake, monkeypatch):
    data, calls = setup_skill_runner(fake, monkeypatch, broad_scope=True)
    app = fake.app()
    with TestClient(app) as client:
        local = client.post('/api/skills', json={**data, 'allow_plan_card': True, 'repo_side': 'both'}).json()
        public = client.post('/api/skills', json={**data, 'project_id': '_global', 'name': '公共 HD', 'repo_side': 'branch', 'allow_plan_card': True}).json()
        with app.state.db.write() as session:
            session.add(Project(id='other', name='其他项目', target_lang='und', export_modules_json=[]))
        other = client.post('/api/skills', json={**data, 'project_id': 'other'}).json()

        def chat(message, **kwargs):
            return client.post('/api/copilot/chat', json={'project_id': 'f8tw', 'message': message, **kwargs})

        result = chat('帮我找下 hd图片相关的改动').json()
        assert result['tools_used'][0]['skill_name'] == local['name']
        assert '| 工作副本 | 版本 | 作者 |' in result['reply_md']
        assert 'HD-43.png' in result['reply_md'] and fake.token not in result['reply_md']
        summary, merge, card = result['action_cards']
        assert summary['card_type'] == 'COMMIT_SUMMARY_BOARD' and summary['total_commits'] > 0
        assert merge['card_type'] == 'CREATE_MERGE_PLAN'
        assert [(row['module_name'], row['version_range']) for row in merge['modules']] == [
            ('UISprite', '40,42-43'), ('UIAtlas', '41'), ('Client', '39'),
        ]
        assert card['card_type'] == 'CREATE_BATCH_PLAN' and card['workflow_type'] == 'ART_ONLY'
        assert {row['name']: row['version_range'] for row in card['modules'] if row['version_range']} == {'UISprite': '40,42-43'}
        explicit = chat('查询提交', skill_id=public['id']).json()
        assert explicit['tools_used'][0]['skill_name'] == public['name']
        assert 'r93' in explicit['reply_md']
        assert [c['card_type'] for c in explicit['action_cards']] == ['COMMIT_SUMMARY_BOARD']
        assert chat('HD', skill_id=other['id']).status_code == 404
        assert client.put(f"/api/skills/{local['id']}", json={**data, 'enabled': False}).status_code == 200
        assert chat('HD', skill_id=local['id']).status_code == 409
        assert chat('HD').json()['tools_used'][0]['skill_name'] == public['name']
        assert all(path == '/api/v1/svn/log' for path, _ in calls)
        with app.state.db.read() as session:
            for model in (Batch, MergeBatch, MergeModuleRun, ChannelLedger):
                assert session.query(model).count() == 0


def test_chat_passes_only_bounded_retrieval_data_to_model(fake, monkeypatch):
    data, calls = setup_skill_runner(fake, monkeypatch)
    original_runner = fake.runner

    def runner(request):
        if request.url.path == '/api/v1/files/scan':
            return httpx.Response(404, json={'error': {'code': 'NOT_FOUND', 'message': '目录不存在'}})
        return original_runner(request)

    monkeypatch.setattr(fake, 'runner', runner)
    app = fake.app()
    with TestClient(app) as client:
        async def model(messages, *, secrets):
            assert '不得调用工具' in messages[0]['content']
            content = json.loads(messages[1]['content'])
            assert content['query'] == '查询 HD'
            assert content['instructions'] == '按提交版本排序'
            assert content['svn_commit_count'] == 3
            assert content['commits'][0]['changed_paths'][0]['path'].endswith('HD-43.png')
            assert fake.token not in messages[1]['content']
            return {'reply_md': '模型摘要：最近提交为 r43。', 'action_cards': [{'card_type': 'CREATE_BATCH_PLAN'}]}

        monkeypatch.setattr(app.state.copilot.llm, 'chat_json', model)
        row = client.post('/api/skills', json={**data, 'retrieval_mode': 'both', 'instructions': '按提交版本排序'}).json()
        trial = client.post(f"/api/skills/{row['id']}/test", json={'query': '不应交给模型'}).json()
        assert trial['successful_queries'] == 1 and trial['errors'][0]['mode'] == 'dir_scan'
        result = client.post('/api/copilot/chat', json={'project_id': 'f8tw', 'message': '查询 HD'}).json()
        assert '模型摘要：最近提交为 r43。' in result['reply_md']
        assert '部分目录检索失败' in result['reply_md']
        assert [c['card_type'] for c in result['action_cards']] == ['COMMIT_SUMMARY_BOARD']
        assert len(calls) == 2


def test_chat_llm_semantic_selection_filters_cards_and_drops_hallucinated_revs(fake, monkeypatch):
    data, _ = setup_skill_runner(fake, monkeypatch)
    app = fake.app()
    with TestClient(app) as client:
        async def model(messages, *, secrets):
            content = json.loads(messages[1]['content'])
            assert [row['rev'] for row in content['commits']] == [43, 42, 40]
            return {
                'reply_md': '经大模型思考，仅 r43、r42 属于高清图需求，排除无关的 r40。',
                'selected_revs': [43, 42, 999999],
                'filter_label': '高清图适配',
            }

        monkeypatch.setattr(app.state.copilot.llm, 'chat_json', model)
        row = client.post('/api/skills', json={**data, 'allow_plan_card': True}).json()
        result = client.post('/api/copilot/chat', json={
            'project_id': 'f8tw', 'message': '帮我挑出高清图相关的提交', 'skill_id': row['id'],
        }).json()
        summary, merge, batch = result['action_cards']
        assert summary['card_type'] == 'COMMIT_SUMMARY_BOARD'
        assert summary['ai_filtered'] is True
        assert summary['candidate_commits'] == 3 and summary['total_commits'] == 2
        assert summary['keyword'] == '高清图适配'
        assert summary['sections'][0]['version_range'] == '42-43'
        assert merge['modules'][0]['version_range'] == '42-43'
        assert {m['name']: m['version_range'] for m in batch['modules'] if m['version_range']} == {'UISprite': '42-43'}


def test_skill_chat_stream_waits_past_model_timeout_and_returns_progress(fake, monkeypatch):
    data, _ = setup_skill_runner(fake, monkeypatch)
    fake.settings.llm.timeout_seconds = 0.01

    async def model(request):
        limits = request.extensions['timeout']
        assert limits == {'read': None, 'connect': 0.01, 'write': 0.01, 'pool': 0.01}
        await asyncio.sleep(0.03)
        answer = {'reply_md': '### 筛选依据\nr43 修改了高清图片。', 'selected_revs': [43]}
        return httpx.Response(200, json={'choices': [{'message': {'content': json.dumps(answer)}}]})

    monkeypatch.setattr(fake, 'vlm', model)
    with TestClient(fake.app()) as client:
        skill = client.post('/api/skills', json={**data, 'allow_plan_card': True}).json()
        with client.stream('POST', '/api/copilot/chat/stream', json={
            'project_id': 'f8tw', 'message': '筛选高清图提交', 'skill_id': skill['id'],
        }) as response:
            assert response.status_code == 200
            assert 'application/x-ndjson' in response.headers['content-type']
            events = [json.loads(line) for line in response.iter_lines() if line.strip()]

        assert [event['type'] for event in events] == ['progress', 'progress', 'progress', 'progress', 'reply']
        assert '3 条候选提交' in events[-2]['message']
        reply = events[-1]['reply']
        assert '### 筛选依据' in reply['reply_md']
        assert reply['action_cards'][0]['total_commits'] == 1


def test_chat_stream_cancels_model_work_on_disconnect():
    async def check_disconnect():
        model_started = asyncio.Event()
        model_stopped = asyncio.Event()

        async def chat(**kwargs):
            try:
                model_started.set()
                await asyncio.Future()
            finally:
                model_stopped.set()

        state = SimpleNamespace(copilot=SimpleNamespace(chat=chat), copilot_requests=set())
        request = SimpleNamespace(app=SimpleNamespace(state=state))
        response = await chat_stream(ChatRequest(project_id='f8tw', message='查询高清图'), request)

        async def receive():
            await model_started.wait()
            return {'type': 'http.disconnect'}

        async def send(event):
            pass

        await response({'type': 'http', 'asgi': {'spec_version': '2.3'}}, receive, send)
        await model_stopped.wait()
        await asyncio.sleep(0)
        assert not state.copilot_requests

    asyncio.run(asyncio.wait_for(check_disconnect(), timeout=2))
