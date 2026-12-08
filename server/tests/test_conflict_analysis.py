import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from server.app.ai.conflict_analysis import analyze_merge_conflicts
from server.app.ai.llm_client import redact_text
from server.app.db.models import ChannelLedger, MergeModuleRun, ProjectRule

from .test_merges import create_merge


def conflict(file, **fields):
    return {'path': f'branch/module/{file}', 'kind': 'text', **fields}


def analyze(client, module, entries, *, svn_log=None, llm=None):
    view = {'module_name': module, 'module_rel_path': 'trunk/module', 'branch_rel_path': 'branch/module',
            'version_range': '40,42-43', 'target_lang': 'zh-TW', 'merge_result_json': {'conflicts': entries}}
    secrets = ('a-test-secret',)
    return asyncio.run(analyze_merge_conflicts('f8tw', view, read_session=client.app.state.db.read,
        svn_log=svn_log or AsyncMock(return_value=[]), llm=llm,
        clean=lambda value, limit: redact_text(value, secrets)[:limit], secrets=secrets))


def log(rev, message):
    return {'rev': rev, 'author': '测试员', 'date': '2026-12-01', 'message': message}


@pytest.mark.parametrize('module', ['UISprite', 'UIAtlas'])
def test_atlas_hard_rule(client, module):
    svn_log = AsyncMock()
    llm = AsyncMock()
    report = analyze(client, module, [conflict('logo.png', is_binary=True)], svn_log=svn_log, llm=llm)
    item, = report['items']
    assert report['suggest_rebuild_atlas'] and not report['degraded']
    assert (item['recommended'], item['confidence']) == ('theirs-full', .95)
    svn_log.assert_not_called()
    llm.chat_json.assert_not_called()


def test_ledger_path_boundary_project_isolation_and_new_trunk_feature(client):
    with client.app.state.db.write() as session:
        for project, path, summary in [
            ('f8tw', 'branch/module', '所在目录的定制'),
            ('f8tw', 'BRANCH\\MODULE\\goods.lua', '礼包定制'),
            ('f8tw', 'branch/module/good', '同名前缀不应命中'),
            ('f8vn', 'branch/module/goods.lua', '其他项目不应命中'),
        ]:
            session.add(ChannelLedger(project_id=project, file_path=path, summary=summary, category='CONFIG',
                                      created_by='测试员', related_rev=38, created_at='2026-11-10'))
    entries = [conflict('goods.lua'), conflict('goods.lua', kind='property')]
    svn_log = AsyncMock(return_value=[log(41, '新增不在合并区间内的功能')])
    result, = analyze(client, 'Lua', entries, svn_log=svn_log)['items']
    assert result['recommended'] == 'mine-full' and result['confidence'] == .90
    assert not result['suggest_save_ledger']
    assert [hit['summary'] for hit in result['ledger_hits']] == ['礼包定制', '所在目录的定制']
    assert all(value in result['reason'] for value in ('2026-11-10', 'r38', '礼包定制'))
    svn_log.assert_awaited_once_with('f8tw', 'trunk', 'trunk/module/goods.lua', 5)
    svn_log.return_value = [log(42, '新增礼包功能')]
    result, = analyze(client, 'Lua', entries, svn_log=svn_log)['items']
    assert result['recommended'] == 'manual' and 'r42' in result['reason']


def test_prefab_threshold_binary_and_non_text_conflict(client):
    report = analyze(client, 'UIPrefab', [conflict('large.prefab', conflict_snippet='<<<<<<<\n' * 5),
        conflict('small.prefab', conflict_snippet='<<<<<<<\n' * 4), conflict('binary.prefab', is_binary=True),
        conflict('tree.prefab', kind='tree')])
    large, small, binary, tree = report['items']
    assert large['recommended'] == 'theirs-full' and large['verify_in_game_required']
    assert small['recommended'] == 'manual' and not small['verify_in_game_required']
    assert binary['recommended'] == 'manual' and binary['confidence'] == .80
    assert tree['recommended'] == 'manual'


def test_model_degradation_includes_recent_logs(client):
    svn_log = AsyncMock(side_effect=[RuntimeError('主干日志不可达'), [log(39, '分支改动')]])
    report = analyze(client, 'XlsData', [conflict('goods.csv')], svn_log=svn_log)
    item, = report['items']
    assert report['degraded'] and item['recommended'] == 'manual'
    assert '主干日志未能读取' in item['reason'] and 'r39 分支改动' in item['reason']


@pytest.mark.parametrize('override', [{}, {'path': 'other.lua'}, {'confidence': '0.95'}, {'resolve': True}])
def test_model_context_redaction_and_strict_output(client, override):
    with client.app.state.db.write() as session:
        session.add(ProjectRule(project_id='f8tw', rule_type='TERM', match_mode='EXACT',
                                pattern='礼物', note='保留术语', enabled=True))
    llm = AsyncMock()

    async def chat(messages, *, secrets):
        evidence = json.loads(messages[-1]['content'])
        assert secrets == ('a-test-secret',)
        assert 'a-test-secret' not in messages[-1]['content']
        assert len(evidence['conflict_snippet']) == 4000
        assert evidence['target_lang'] == 'zh-TW' and evidence['project_rules'][0]['note'] == '保留术语'
        return {'items': [{'path': evidence['path'], 'recommended': 'mine-full', 'confidence': .95,
                           'reason': '建议保留分支 a-test-secret', 'suggest_save_ledger': True, **override}]}

    llm.chat_json.side_effect = chat
    report = analyze(client, 'Lua', [conflict('goods.lua', conflict_snippet='token=a-test-secret\n' + 'x' * 5000)], llm=llm)
    item, = report['items']
    llm.chat_json.assert_awaited_once()
    assert 'a-test-secret' not in item['reason']
    assert item['recommended'] == ('manual' if override else 'mine-full')
    assert item['suggest_save_ledger'] == (not override)


def test_analyze_api_only_caches_current_conflicts(client, monkeypatch):
    batch = create_merge(client, 'UISprite')
    batch_id, run_id = batch['id'], batch['modules'][0]['id']
    base = f'/api/merges/{batch_id}'
    url = f'{base}/modules/{run_id}/analyze-conflicts'
    assert client.post(url).status_code == 409
    runner = client.app.state.runner
    no_job = AsyncMock()
    monkeypatch.setattr(runner, 'run_job', no_job)
    with client.app.state.db.write() as session:
        row = session.get(MergeModuleRun, run_id)
        path = f'{row.branch_rel_path}/logo.png'
        row.status, row.workspace_owned = 'CONFLICT_REVIEW', True
        row.merge_result_json = {'conflicts': [{'path': path, 'kind': 'text'}]}
        row.resolve_result_json = {'config_verify': {'existing': True}}
    before = client.get(base).json()['modules'][0]
    response = client.post(url)
    assert response.status_code == 200, response.text
    assert [item['path'] for item in response.json()['items']] == [path]
    current = client.get(base).json()['modules'][0]
    assert current.pop('resolve_result_json') == {'config_verify': {'existing': True}, 'ai_analysis': response.json()}
    before.pop('resolve_result_json')
    assert current == before
    assert client.get('/api/ledger?project_id=f8tw').json() == []
    no_job.assert_not_called()

    async def changed_state(*args, **kwargs):
        with client.app.state.db.write() as session:
            row = session.get(MergeModuleRun, run_id)
            row.status, row.resolve_result_json = 'READY_COMMIT', {'remaining_conflicts': []}
        return response.json()

    monkeypatch.setattr('server.app.api.merges.analyze_merge_conflicts', changed_state)
    assert client.post(url).status_code == 409
    assert client.get(base).json()['modules'][0]['resolve_result_json'] == {'remaining_conflicts': []}
