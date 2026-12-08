import json
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from server.app.ai.config_verify import LUA_CONFIG, XLSDATA
from server.app.config import QAWorkspace
from server.app.db.models import MergeModuleRun

from .test_merges import create_merge


def log(rev, *paths):
    return {'rev': rev, 'author': '测试员', 'date': '2026-12-01', 'message': '配置生成',
            'changed_paths': [{'action': 'M', 'path': path} for path in paths]}


def setup_run(client, status='READY_COMMIT'):
    batch = create_merge(client, 'XlsData')
    run_id = batch['modules'][0]['id']
    with client.app.state.db.write() as session:
        run = session.get(MergeModuleRun, run_id)
        run.status = status
        run.merge_result_json = {'conflicts': [], 'changed_files': [], 'mergeinfo_dirs': []}
        run.resolve_result_json = {'ai_analysis': {'existing': True}, 'remaining_conflicts': [],
                                   'commit_scope': {'changed_files': [], 'mergeinfo_dirs': []}}
    base = f"/api/merges/{batch['id']}"
    return base, f'{base}/modules/{run_id}/verify-config'


@pytest.mark.parametrize('empty', [False, True])
def test_optimized_only_passes_without_log_or_model(client, monkeypatch, empty):
    base, url = setup_run(client)
    runner = client.app.state.runner
    optimized = f'{LUA_CONFIG}/config_goods_optimized_tw.lua'
    status = AsyncMock(return_value=[{'path': f'{LUA_CONFIG}-other/config_goods.lua', 'status': 'M'},
        {'path': f'{LUA_CONFIG}/config_goods.lua.r40', 'status': '?'},
        *([] if empty else [{'path': optimized, 'status': 'M'}])])
    no_call = AsyncMock()
    monkeypatch.setattr(runner, 'svn_status', status)
    monkeypatch.setattr(runner, 'svn_log', no_call)
    monkeypatch.setattr(runner, 'run_job', no_call)
    monkeypatch.setattr(client.app.state.llm, 'chat_json', no_call)
    before = client.get(base).json()
    response = client.post(url)
    assert response.status_code == 200, response.text
    report = response.json()
    assert report['status'] == 'PASSED' and report['unexpected_files'] == []
    assert report['optimized_files'] == ([] if empty else [optimized])
    if empty:
        assert '无法确认' in report['summary']
    before['modules'][0]['resolve_result_json']['config_verify'] = report
    assert client.get(base).json() == before
    status.assert_awaited_once_with('f8tw', [LUA_CONFIG])
    no_call.assert_not_called()


def test_missing_versions_use_both_logs_and_workspace_override(fake, monkeypatch, tmp_path):
    config_path = 'custom/lua/config'
    fake.settings.qa_workspaces['f8tw'] = QAWorkspace(art_root=tmp_path, branch_root=tmp_path,
        module_paths={'LuaConfig': config_path})
    calls = []

    def runner(request):
        body = json.loads(request.content)
        assert request.method == 'POST' and 'Idempotency-Key' not in request.headers
        assert body['project_id'] == 'f8tw'
        calls.append(request.url.path)
        if request.url.path == '/api/v1/svn/status':
            assert body['target_paths'] == [config_path]
            return httpx.Response(200, json=[{'path': f'{config_path}/config_goods.lua', 'status': 'M'}])
        assert request.url.path == '/api/v1/svn/log'
        assert body['repo_side'] == 'trunk' and body['verbose'] and body['limit'] == 30
        if body['rel_path'] == LUA_CONFIG:
            return httpx.Response(200, json=[log(50, f'/f8/{LUA_CONFIG}/config_goods.lua'),
                log(57, f'/f8/{LUA_CONFIG}/config_goods.lua')])
        assert body['rel_path'] == XLSDATA
        return httpx.Response(200, json=[log(41, f'/f8/{XLSDATA}/goods.xml.csv'),
            log(42, f'/f8/{XLSDATA}/goods.xml.csv'), log(50, f'/f8/{XLSDATA}/items.csv'),
            log(51, f'/f8/{XLSDATA}/othergoods.csv')])

    monkeypatch.setattr(fake, 'runner', runner)
    with TestClient(fake.app()) as client:
        monkeypatch.setattr(client.app.state.llm, 'chat_json', AsyncMock(return_value={'advice': '先核对渠道工作副本。'}))
        _, url = setup_run(client, 'COMMITTED')
        response = client.post(url)
        assert response.status_code == 200, response.text
        report = response.json()
        assert report['status'] == 'WARNING' and report['config_path'] == config_path
        assert report['unexpected_files'] == [f'{config_path}/config_goods.lua']
        assert [row['rev'] for row in report['suspected_missing_revisions']] == [50, 41]
        assert set(report['suspected_missing_revisions'][0]['matched_files']) == {
            f'/f8/{LUA_CONFIG}/config_goods.lua', f'/f8/{XLSDATA}/items.csv'}
        assert report['model_advice'] == '先核对渠道工作副本。'
        assert calls == ['/api/v1/svn/status', '/api/v1/svn/log', '/api/v1/svn/log']
        assert client.get('/api/ledger?project_id=f8tw').json() == []


def test_status_contract_and_unavailable_logs(client, monkeypatch):
    base, url = setup_run(client)
    status = AsyncMock(return_value=[{}])
    monkeypatch.setattr(client.app.state.runner, 'svn_status', status)
    monkeypatch.setattr(client.app.state.runner, 'svn_log', AsyncMock(side_effect=RuntimeError('SVN 日志不可达')))
    assert client.post(url).status_code == 502
    assert 'config_verify' not in client.get(base).json()['modules'][0]['resolve_result_json']
    status.return_value = [{'path': f'{LUA_CONFIG}/config_goods.lua', 'status': 'M'}]
    response = client.post(url)
    assert response.status_code == 200, response.text
    report = response.json()
    assert report['status'] == 'WARNING' and report['suspected_missing_revisions'] == []
    assert len(report['log_warnings']) == 2 and report['advice']
    assert 'model_advice' not in report
