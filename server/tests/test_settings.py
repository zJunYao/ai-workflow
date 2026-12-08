import json
import sys

import httpx
import pytest
from fastapi.testclient import TestClient

from config_files import read_yaml, save_yaml
from runner.app.main import create_app as create_runner
from server.app.ai import project_detect
from server.app.main import create_app


RUNNER_KEY = 'runner-test-auth-1234'
MODEL_KEY = 'model-test-auth-5678'
HOOK = 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=webhook-test-9012'


@pytest.fixture
def setup(tmp_path, monkeypatch):
    for name in ('RUNNER_TOKEN', 'VLM_API_KEY', 'TRIAGE_WEBHOOK_URL'):
        monkeypatch.delenv(name, raising=False)
    runner_path = tmp_path / 'runner.yaml'
    server_path = tmp_path / 'server.yaml'
    save_yaml(runner_path, {'runner': {'token': RUNNER_KEY, 'data_dir': str(tmp_path / 'runner-data'),
        'defaults': {'svn_exe': sys.executable, 'ite_exe': sys.executable, 'unity_exe': str(tmp_path / 'missing.exe')}},
        'projects': {}})
    save_yaml(server_path, {'db_path': str(tmp_path / 'db.sqlite3'), 'runner': {'token': RUNNER_KEY},
        'llm': {'api_key': MODEL_KEY, 'vlm_model': '视觉', 'text_model': '文本'}, 'webhook': {'url': HOOK}})
    runner = create_runner(settings_path=runner_path)
    events = {'model': [], 'webhook': [], 'runner': [], 'offline': False}

    with TestClient(runner) as runner_client:
        def forward(request):
            if events['offline']:
                raise httpx.ConnectError('模拟离线', request=request)
            events['runner'].append((request.method, request.url.path))
            response = runner_client.request(request.method, request.url.path, headers=request.headers, content=request.content)
            return httpx.Response(response.status_code, content=response.content)

        def model(request):
            events['model'].append((request.url.path, json.loads(request.content), request.headers['Authorization']))
            return httpx.Response(200, json={'choices': [{'message': {'content': 'OK ' + MODEL_KEY}}]})

        def webhook(request):
            events['webhook'].append((str(request.url), json.loads(request.content)))
            if events.get('webhook_rejected'):
                return httpx.Response(200, json={'errcode': 40001, 'errmsg': HOOK})
            return httpx.Response(200, json={'errcode': 0})

        app = create_app(settings_path=server_path, runner_transport=httpx.MockTransport(forward),
                         llm_transport=httpx.MockTransport(model), webhook_transport=httpx.MockTransport(webhook))
        with TestClient(app, base_url='http://localhost:8000') as client:
            yield client, runner_client, server_path, runner_path, events


def test_aggregate_masks_secrets_checks_tools_and_handles_offline(setup):
    client, _, _, runner_path, events = setup
    response = client.get('/api/settings')
    assert response.status_code == 200 and response.headers['Cache-Control'] == 'no-store'
    assert all(secret not in response.text for secret in (RUNNER_KEY, MODEL_KEY, HOOK))
    data = response.json()
    assert data['runner_online']
    assert data['runner']['token']['masked'] == '****1234'
    assert data['llm']['api_key']['masked'] == '****5678'
    assert data['webhook']['url']['masked'] == '****9012'
    assert data['runner_config']['checks']['svn_ok'] and not data['runner_config']['checks']['unity_ok']
    before = runner_path.read_bytes()
    checks = client.post('/api/settings/runner-tools/check', json={
        'svn_exe': sys.executable, 'ite_exe': 'missing-ite.exe', 'unity_exe': sys.executable,
    })
    assert checks.json() == {'svn_ok': True, 'ite_ok': False, 'unity_ok': True}
    assert runner_path.read_bytes() == before
    response = client.put('/api/settings/runner-tools', json={'defaults': {'build_target': 'Android'}})
    assert response.json()['defaults']['build_target'] == 'Android'
    assert client.put('/api/settings/runner-tools', json={'projects': {}}).status_code == 422
    events['offline'] = True
    assert client.get('/api/settings').json()['runner_online'] is False
    assert client.get('/api/settings', headers={'Origin': 'https://other.example'}).status_code == 403


def test_llm_temporary_test_save_reload_and_explicit_clear(setup):
    client, _, path, _, events = setup
    original = path.read_bytes()
    response = client.post('/api/settings/llm/test', json={'text_model': '临时模型', 'api_key': ''})
    assert response.json()['ok'] and MODEL_KEY not in response.text
    endpoint, body, auth = events['model'][0]
    assert endpoint == '/v1/chat/completions' and auth == 'Bearer ' + MODEL_KEY
    assert body['model'] == '临时模型' and body['max_tokens'] == 16
    assert original == path.read_bytes()
    state = client.app.state
    old = state.llm
    response = client.put('/api/settings/llm', json={'text_model': '新模型', 'api_key': '', 'copilot_enabled': False})
    assert response.status_code == 200 and MODEL_KEY not in response.text
    assert state.llm is state.workflow.llm and state.llm is not old and old.text_sdk.is_closed()
    assert state.copilot is None
    assert read_yaml(path)['llm']['api_key'] == MODEL_KEY
    assert path.with_suffix('.yaml.bak').read_bytes() == original
    assert client.put('/api/settings/llm', json={'copilot_enabled': True, 'clear_secret': True}).status_code == 200
    assert state.copilot.llm is state.llm and read_yaml(path)['llm']['api_key'] == ''
    assert client.get('/api/settings').json()['llm']['api_key']['configured'] is False
    response = client.put('/api/settings/llm', json={'api_key': MODEL_KEY, 'base_url': '不是接口地址'})
    assert response.status_code == 422 and MODEL_KEY not in response.text


def test_environment_override_not_written(monkeypatch, setup):
    client, _, path, _, _ = setup
    env_key = 'model-from-environment'
    monkeypatch.setenv('VLM_API_KEY', env_key)
    # 用实际启动路径重新加载环境变量覆盖，而不是替换运行时对象。
    from server.app.config import load_settings
    settings = load_settings(path)
    other = path.parent / 'second.yaml'
    payload = read_yaml(path)
    payload['db_path'] = str(path.parent / 'second.sqlite3')
    save_yaml(other, payload)
    app = create_app(settings_path=other, runner_transport=client.app.state.runner.client._transport)
    with TestClient(app, base_url='http://localhost:8000') as fresh:
        assert settings.llm.api_key.get_secret_value() == env_key
        assert fresh.get('/api/settings').json()['llm']['api_key']['environment'] == 'VLM_API_KEY'
        assert fresh.put('/api/settings/llm', json={'clear_secret': True}).status_code == 409
        result = fresh.put('/api/settings/llm', json={'text_model': '文本二', 'api_key': ''})
        assert result.status_code == 200 and env_key not in result.text
        assert read_yaml(other)['llm']['api_key'] == MODEL_KEY


def test_webhook_test_save_and_clear(setup):
    client, _, path, _, events = setup
    original = path.read_bytes()
    result = client.post('/api/settings/webhook/test', json={})
    assert result.json()['ok'] and HOOK not in result.text
    assert events['webhook'][0][0] == HOOK and events['webhook'][0][1]['msgtype'] == 'markdown'
    assert path.read_bytes() == original
    events['webhook_rejected'] = True
    result = client.post('/api/settings/webhook/test', json={})
    assert not result.json()['ok'] and HOOK not in result.text
    assert client.post('/api/settings/webhook/test', json={'url': 'http://127.0.0.1'}).status_code == 422
    assert client.put('/api/settings/webhook', json={'url': '', 'public_url': 'https://platform.example'}).status_code == 200
    assert read_yaml(path)['webhook']['url'] == HOOK
    assert client.app.state.workflow.settings.webhook.public_url == 'https://platform.example'
    assert client.put('/api/settings/webhook', json={'clear_secret': True}).json()['url']['configured'] is False
    assert client.post('/api/settings/webhook/test').json()['ok'] is False


def test_project_save_sync_validation_and_busy_retry(setup, tmp_path):
    client, runner, server_path, runner_path, events = setup
    body = {'name': '项目一', 'target_lang': 'zh-TW', 'trunk_local_root': str(tmp_path / 'trunk'),
        'branch_local_root': str(tmp_path / 'branch'), 'art_export_root': str(tmp_path / 'art'),
        'unity_project_relative_path': 'unity', 'status_paths': ['unity/Translated'],
        'export_modules_json': [{'name': 'UISprite', 'relative_path': 'ui', 'branch_relative_path': 'unity/ui'}]}
    result = client.post('/api/projects', json={**body, 'id': 'demo'})
    assert result.status_code == 201, result.text
    assert result.json()['sync']['qa_workspace_synced'] and result.json()['sync']['runner_synced']
    workspace = read_yaml(server_path)['qa_workspaces']['demo']
    assert workspace['unity_path'] == 'unity' and workspace['status_paths'] == ['unity/Translated']
    assert workspace['module_paths'] == {'UISprite': 'unity/ui'}
    assert client.app.state.workflow.settings.qa_workspaces['demo'].model_dump(mode='json') == workspace
    assert read_yaml(runner_path)['projects']['demo']['unity_project_relative_path'] == 'unity'
    edit = {**body, 'status_paths': ['translation'], 'name': '项目二'}
    with runner.portal.wrap_async_context_manager(runner.app.state.locks.hold(tmp_path)):
        result = client.put('/api/projects/demo', json=edit)
        assert result.json()['sync']['qa_workspace_synced'] and not result.json()['sync']['runner_synced']
        assert 'RUNNER_BUSY' in result.json()['sync']['runner_message']
        assert client.put('/api/settings/runner-tools', json={'max_unity_concurrency': 2}).status_code == 409
    assert client.put('/api/projects/demo', json=edit).json()['sync']['runner_synced']
    assert read_yaml(runner_path)['projects']['demo']['name'] == '项目二'
    assert client.put('/api/projects/demo', json={**edit, 'branch_local_root': 'C:/Windows'}).status_code == 422
    events['offline'] = True
    assert not client.put('/api/projects/demo', json=edit).json()['sync']['runner_synced']
    response = client.put('/api/projects/demo?sync_workspace=false', json=body)
    assert response.json()['project']['name'] == '项目一'
    assert not response.json()['sync']['qa_workspace_synced']


def test_project_detect_discovers_assets_and_uses_ai(fake, tmp_path, monkeypatch):
    trunk = tmp_path / 'f8'
    branch = tmp_path / 'f8th'
    art = tmp_path / 'art_th'
    art.mkdir()
    unity = branch / 'trunk/config/3dclient'
    data_dir = unity / 'Assets/unity-editor-tools/DataAsset'
    data_dir.mkdir(parents=True)
    (trunk / 'trunk/config/3dclient/Assets/_Resource/UI/UISprite').mkdir(parents=True)
    (data_dir / 'SettingWindowData.asset').write_text(
        f"%YAML 1.1\n--- !u!114 &11400000\nMonoBehaviour:\n  ArtExportPath: '{art}'\n"
        f"  Project:\n    Name: f8\n    SvnUrl: svn://svn.example.invalid\n    RootPath: '{tmp_path}'\n"
        f"  MergeProject:\n    Name: f8th\n    SvnUrl: svn://svn.example.invalid\n    RootPath: '{tmp_path}'\n",
        encoding='utf-8',
    )
    (data_dir / 'ExportWindowData.asset').write_text(
        "%YAML 1.1\n--- !u!114 &11400000\nMonoBehaviour:\n  BtnConfig:\n    BtnInfos:\n"
        "    - Name: UISprite\n      FolderRelativePath: trunk\\config\\3dclient\\Assets\\_Resource\\UI\\UISprite\n"
        "      IgnoreFolder: ''\n      ReverseIgnore: 0\n",
        encoding='utf-8',
    )
    (data_dir / 'ImportWindowData.asset').write_text(
        "%YAML 1.1\n--- !u!114 &11400000\nMonoBehaviour:\n  ResExceptionLimit: 4194304\n"
        "  BtnConfig:\n    BtnInfos:\n    - Name: UISprite\n      AutoPacking: 1\n      AutoCreateAtlas: 1\n",
        encoding='utf-8',
    )
    (unity / 'Translated/Scripts').mkdir(parents=True)
    (unity / 'Translated/Scripts/config.json').write_text(
        '{"TranslatePatterns":{"Lua":{"Output":"X:\\\\sample-checkout\\\\trunk\\\\config\\\\3dclient\\\\Translated\\\\3dscripts\\\\lua_source"}}}',
        encoding='utf-8',
    )

    trunk_url = 'svn://svn.example.invalid/f8/trunk/config/3dclient'
    branch_url = 'svn://svn.example.invalid/f8th/trunk/config/3dclient'
    svn_urls = {trunk / 'trunk/config/3dclient': trunk_url, unity: branch_url}
    probes = []

    def probe(exe, directory):
        probes.append(directory)
        return svn_urls.get(directory, '')

    monkeypatch.setattr(project_detect, '_find_svn_exe', lambda: 'svn')
    monkeypatch.setattr(project_detect, '_probe_svn_url', probe)

    app = fake.app()
    with TestClient(app) as client:
        ai_paths = {}

        async def fake_ai(messages, *, secrets):
            return {
                'project_id': 'f8th',
                'name': 'F8 泰国分支',
                'target_lang': 'th-TH',
                'trunk_svn_url': 'svn://svn.example.invalid/ai-guess',
                'summary': '已从 UET 资产与翻译配置解析出泰国分支完整参数。',
                **ai_paths,
            }

        class _DummySdk:
            async def close(self):
                pass

        monkeypatch.setattr(app.state.llm, 'text_sdk', _DummySdk())
        monkeypatch.setattr(app.state.llm, 'chat_json', fake_ai)
        resp = client.post('/api/projects/detect', json={'branch_local_root': str(branch)})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data['ai_analyzed'] is True
        assert data['project_id'] == 'f8th' and data['name'] == 'F8 泰国分支' and data['target_lang'] == 'th-TH'
        assert data['trunk_local_root'] == str(trunk)
        assert data['art_export_root'] == str(art)
        assert data['res_size_limit_bytes'] == 4194304
        assert data['export_modules_json'][0]['name'] == 'UISprite'
        assert data['status_paths'] == ['trunk/config/3dclient/Translated/3dscripts/lua_source']
        assert data['checks'] == {'trunk_ok': True, 'branch_ok': True, 'art_export_ok': True, 'headless_entry_ok': True}
        assert len(data['discovered_files']) == 4
        assert probes == [trunk, trunk / 'trunk/config/3dclient', branch, unity]
        assert data['trunk_svn_url'] == trunk_url and data['branch_svn_url'] == branch_url

        probes.clear()
        manual_url = 'svn://svn.example.invalid/manual-trunk'
        svn_urls[branch] = 'svn://svn.example.invalid/branch-root'
        manual = client.post('/api/projects/detect', json={
            'branch_local_root': str(branch), 'trunk_svn_url': manual_url,
        })
        assert manual.status_code == 200, manual.text
        assert manual.json()['trunk_svn_url'] == manual_url
        assert manual.json()['branch_svn_url'] == svn_urls[branch]
        assert probes == [branch]

        # 主干由 AI 替换，应使用最终的 Unity 相对路径。
        new_trunk = tmp_path / 'new-trunk'
        new_branch = tmp_path / 'new-branch'
        for root in (new_trunk, new_branch):
            (root / 'client/Assets').mkdir(parents=True)
        ai_paths.update(trunk_local_root=str(new_trunk), branch_local_root=str(new_branch),
                        unity_project_relative_path='client')
        new_trunk_url = 'svn://svn.example.invalid/new/trunk/client'
        svn_urls[new_trunk / 'client'] = new_trunk_url

        probes.clear()
        updated = client.post('/api/projects/detect', json={'branch_local_root': str(branch)}).json()
        assert updated['trunk_local_root'] == str(new_trunk)
        assert updated['trunk_svn_url'] == new_trunk_url
        assert probes == [new_trunk, new_trunk / 'client', branch]

        # 使用原分支目录发现工程配置，文件内的服务根地址不能填到分支地址栏。
        svn_urls.clear()
        unfilled = client.post('/api/projects/detect', json={'branch_local_root': str(branch)}).json()
        assert unfilled['checks']['trunk_ok'] and unfilled['checks']['branch_ok']
        assert unfilled['trunk_svn_url'] == unfilled['branch_svn_url'] == ''

        # 从主干发现配置；没有填写分支且配置未提供分支路径时，由 AI 补齐。
        trunk_data_dir = trunk / 'trunk/config/3dclient/Assets/unity-editor-tools/DataAsset'
        trunk_data_dir.mkdir(parents=True)
        (trunk_data_dir / 'SettingWindowData.asset').write_text('MonoBehaviour: {}\n', encoding='utf-8')
        new_branch_url = 'svn://svn.example.invalid/new/branch/client'
        svn_urls[new_branch / 'client'] = new_branch_url
        probes.clear()
        supplemented = client.post('/api/projects/detect', json={'trunk_local_root': str(trunk)}).json()
        assert supplemented['branch_local_root'] == str(new_branch)
        assert supplemented['branch_svn_url'] == new_branch_url
        assert supplemented['checks']['headless_entry_ok']
        assert probes == [trunk, trunk / 'client', new_branch, new_branch / 'client']
