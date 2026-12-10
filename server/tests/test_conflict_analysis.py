import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from server.app.ai.conflict_analysis import analyze_merge_conflicts
from server.app.ai.llm_client import redact_text
from server.app.db.models import ChannelLedger, MergeModuleRun, ProjectRule
from server.app.workflow.conflict_review import rate_conflict_review_priority

from .test_merges import create_merge


def conflict(file, **fields):
    return {'path': f'branch/module/{file}', 'kind': 'text', **fields}


def analyze(client, module, entries, *, svn_log=None, llm=None, branch_root=None):
    view = {'module_name': module, 'module_rel_path': 'trunk/module', 'branch_rel_path': 'branch/module',
            'version_range': '40,42-43', 'target_lang': 'zh-TW', 'merge_result_json': {'conflicts': entries}}
    secrets = ('a-test-secret',)
    return asyncio.run(analyze_merge_conflicts('f8tw', view, read_session=client.app.state.db.read,
        svn_log=svn_log or AsyncMock(return_value=[]), llm=llm, branch_root=branch_root,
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


def test_prefab_threshold_binary_and_non_text_conflict(client, tmp_path):
    path = tmp_path / 'branch/module/small.prefab'
    path.parent.mkdir(parents=True)
    path.write_text('%YAML 1.1\n<<<<<<< .working\n  local: 1\n=======\n  incoming: 2\n>>>>>>> .merge-right\n',
                    encoding='utf-8', newline='\r\n')
    llm = AsyncMock()

    async def chat(messages, *, secrets):
        assert '只有完全无法理解文件内容时才可选 manual' in messages[0]['content']
        evidence = json.loads(messages[-1]['content'])
        assert len(evidence['conflict_blocks']) == 1
        return {'items': [{'path': evidence['path'], 'recommended': 'ai-merge', 'confidence': .75,
                           'reason': '保留两侧属性', 'suggest_save_ledger': False,
                           'merged_blocks': [{'index': 0, 'resolved_code': '  local: 1\n  incoming: 2'}]}]}

    llm.chat_json.side_effect = chat
    report = analyze(client, 'UIPrefab', [conflict('large.prefab', conflict_snippet='<<<<<<<\n' * 5),
        conflict('small.prefab', conflict_snippet='<<<<<<<\n'), conflict('binary.prefab', is_binary=True),
        conflict('tree.prefab', kind='tree')], llm=llm, branch_root=tmp_path)
    large, small, binary, tree = report['items']
    assert large['recommended'] == 'theirs-full' and large['verify_in_game_required']
    assert small['recommended'] == 'ai-merge' and not small['verify_in_game_required']
    assert small['merged_content'] == '%YAML 1.1\r\n  local: 1\r\n  incoming: 2\r\n'
    assert binary['recommended'] == 'manual' and binary['confidence'] == .80
    assert tree['recommended'] == 'manual'
    llm.chat_json.assert_awaited_once()


@pytest.mark.parametrize(('module', 'file', 'meta', 'advice', 'accept', 'threshold', 'priority'), [
    ('UISprite', 'icon.png', {}, {'confidence': .70}, 'theirs-full', .80, 'P0'),
    ('UISprite', 'icon.png', {}, {'degraded': True}, 'theirs-full', .80, 'P0'),
    ('UITexture', 'icon.png', {}, {'rule_source': 'auto_fallback', 'confidence': .50}, 'theirs-full', .10, 'P0'),
    ('Lua', 'module.lua', {}, {}, 'ai-merge', .80, 'P0'),
    ('UIPrefab', 'panel.prefab', {}, {'verify_in_game_required': True}, 'theirs-full', .80, 'P0'),
    ('UIAtlas', 'icon.png', {'kind': 'tree'}, {}, 'theirs-full', .80, 'P0'),
    ('UIAtlas', 'icon.png', {'tree_conflicted': True}, {}, 'theirs-full', .80, 'P0'),
    ('XlsData', 'data.csv', {}, {}, 'theirs-full', .80, 'P0'),
    ('后台配置', 'data.ini', {}, {}, 'theirs-full', .80, 'P0'),
    ('后台脚本', 'script.sh', {}, {}, 'theirs-full', .80, 'P0'),
    * [('Tools', f'data.{ext}', {}, {}, 'mine-full', .80, 'P0') for ext in ('XLSX', 'xlsm', 'json', 'xml')],
    ('UISprite', 'icon.png', {}, {}, 'mine-full', .80, 'P1'),
    ('UISprite', 'icon.png', {}, {'rule_source': 'vlm'}, 'theirs-full', .80, 'P1'),
    ('Lua', 'notice.txt', {}, {}, 'theirs-full', .80, 'P1'),
    ('Client', 'command.cs', {}, {}, 'theirs-full', .80, 'P1'),
    ('UIPrefab', 'panel.prefab', {}, {}, 'theirs-full', .80, 'P2'),
    ('UISprite', 'icon.png', {}, {'confidence': .89}, 'theirs-full', .80, 'P2'),
    ('UISprite', 'icon.png', {}, {'confidence': .90}, 'theirs-full', .90, 'P3'),
    ('UIAtlas', 'icon.png', {}, {'confidence': .90}, 'theirs-full', .91, 'P0'),
])
def test_conflict_review_priority_rating(module, file, meta, advice, accept, threshold, priority):
    advice = {'confidence': .95, 'rule_source': 'llm', **advice}
    result = rate_conflict_review_priority(module, 'branch\\module\\' + file, meta, advice, accept, threshold)
    assert result['review_priority'] == priority and result['priority_label'] and result['priority_reasons']
    assert result['confidence'] == advice['confidence'] and result['rule_source'] == advice['rule_source']
    assert result['verify_in_game_required'] == advice.get('verify_in_game_required', False)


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


@pytest.mark.parametrize('strategy', ['theirs-full', 'mine-full', 'manual', 'ai-merge'])
def test_vlm_image_conflict_analysis_compares_mine_and_theirs(client, tmp_path, strategy):
    from PIL import Image
    from server.app.ai.conflict_analysis import analyze_merge_conflicts, find_conflict_image_sides

    rel_dir = 'trunk/config/3dclient/Assets/_Resource/UI/UITexture'
    rel_file = f'{rel_dir}/common_red_tex_f2/rimg_special_bg.png'
    mine = tmp_path / rel_file
    mine.parent.mkdir(parents=True, exist_ok=True)
    Image.new('RGBA', (64, 32), (200, 40, 40, 255)).save(mine, format='PNG')
    theirs = mine.with_name(mine.name + '.merge-right.r416418')
    Image.new('RGBA', (128, 64), (40, 200, 40, 255)).save(theirs, format='PNG')

    sides = find_conflict_image_sides(mine)
    assert sides['mine'] == mine and sides['theirs'] == theirs

    llm = AsyncMock()

    async def vision(instruction, user_parts, *, secrets=()):
        assert '禁止返回 manual 或 ai-merge' in instruction
        assert '需在后续导图阶段重翻' in instruction and '0.50~0.75' in instruction
        images = [p['image_url']['url'] for p in user_parts if p.get('type') == 'image_url']
        assert len(images) == 2 and all(url.startswith('data:image/png;base64,') for url in images)
        meta = json.loads(user_parts[0]['text'])
        assert meta['mine_image']['width'] == 64 and meta['theirs_image']['width'] == 128
        return {'items': [{'path': rel_file, 'recommended': strategy, 'confidence': .72,
                            'reason': '两张图均为无字背景底纹，主干新图分辨率更高，建议采用主干。',
                           'suggest_save_ledger': strategy == 'mine-full'}]}

    llm.chat_vision_json.side_effect = vision
    run_view = {
        'module_name': 'UITexture', 'module_rel_path': rel_dir, 'branch_rel_path': rel_dir,
        'version_range': '416418', 'target_lang': 'th-TH',
        'merge_result_json': {'conflicts': [{'path': rel_file, 'kind': 'text', 'is_binary': True}]},
        'resolve_result_json': None,
    }
    report = asyncio.run(analyze_merge_conflicts(
        'f8tw', run_view, read_session=client.app.state.db.read,
        svn_log=AsyncMock(return_value=[]), llm=llm,
        clean=lambda text, limit: text[:limit], secrets=(), branch_root=tmp_path,
    ))
    item, = report['items']
    llm.chat_vision_json.assert_awaited_once()
    assert item['recommended'] == ('manual' if strategy == 'ai-merge' else strategy)
    assert item['rule_source'] == ('binary' if strategy == 'ai-merge' else 'vlm')
    assert item['confidence'] == (.80 if strategy == 'ai-merge' else .72)
    assert item['suggest_save_ledger'] == (strategy == 'mine-full')
    assert item['degraded'] == (strategy in {'manual', 'ai-merge'})


def test_revision_counter_txt_fast_rule_skips_llm(client):
    from server.app.workflow.conflict_review import rate_conflict_review_priority

    llm = AsyncMock()
    snippet = '<<<<<<< .working\n421851||||||| .merge-left.r416419\n415440=======\n416417>>>>>>> .merge-right.r416420'
    report = analyze(client, 'UITexture', [conflict('last_png_quant_revision.txt', conflict_snippet=snippet)], llm=llm)
    item, = report['items']
    llm.chat_json.assert_not_awaited()
    assert item['recommended'] == 'mine-full'
    assert item['rule_source'] == 'revision_counter'
    assert item['confidence'] == .96
    rating = rate_conflict_review_priority('UITexture', item['path'], {}, item, 'mine-full')
    assert rating['review_priority'] == 'P2'

    snippet2 = '<<<<<<< .working\n415000\n=======\n422000\n>>>>>>> .merge-right.r422000'
    report2 = analyze(client, 'UITexture', [conflict('last_png_quant_revision.txt', conflict_snippet=snippet2)], llm=llm)
    assert report2['items'][0]['recommended'] == 'theirs-full'
    llm.chat_json.assert_not_awaited()
