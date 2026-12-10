from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect

from server.app.main import create_app
from .test_workflow_loop_a import approve, assets, create, wait


def test_project_crud_svn_health_and_database(client):
    expected = {'projects', 'release_batches', 'stage_runs', 'asset_items', 'qa_issues', 'approval_cards',
                'project_rules', 'ai_skills', 'merge_batches', 'merge_module_runs', 'channel_ledger', 'vlm_triage_cache'}
    engine = client.app.state.db.engine
    assert set(inspect(engine).get_table_names()) == expected
    with engine.connect() as conn:
        assert conn.exec_driver_sql('PRAGMA journal_mode').scalar() == 'wal'
        assert conn.exec_driver_sql('PRAGMA foreign_keys').scalar() == 1
    rows = client.get('/api/projects').json()
    assert {'f8tw', 'f8vn', 'f8th', 'f8b'} <= {row['id'] for row in rows}
    assert '_global' not in {row['id'] for row in rows}
    assert client.get('/api/projects/f8tw/runner-health').json()['online'] is True
    assert client.get('/api/projects/f8vn/runner-health').json()['project'] is None
    assert client.get('/api/projects/f8tw/svn-log?module=UISprite').json()[0]['rev'] == 100
    assert client.get('/api/projects/f8tw/svn-log?module=unknown').status_code == 404
    body = {'name': '测试项目', 'target_lang': 'zh-CN', 'export_modules_json': []}
    assert client.post('/api/projects', json={'id': 'test_api', **body}).status_code == 201
    assert client.post('/api/projects', json={'id': 'test_api', **body}).status_code == 409
    assert client.get('/api/projects/test_api').json()['name'] == '测试项目'
    assert client.put('/api/projects/test_api', json={**body, 'name': '改名'}).json()['project']['name'] == '改名'
    assert client.delete('/api/projects/test_api').status_code == 204
    assert client.get('/api/projects/test_api').status_code == 404
    create(client)
    assert client.delete('/api/projects/f8tw').status_code == 409


def test_approval_review_preview_rules_and_scope(client, fake):
    batch = create(client)
    url = '/api/batches/' + batch['id']
    assert client.get('/api/batches?project_id=f8vn').json() == []
    assert client.post(url + '/approve', json={'card_id': '错卡', 'decided_by': '策划'}).status_code == 409
    assert approve(client, batch).status_code == 202
    review = wait(client, url, 'WAITING_APPROVAL', 'S3')
    item = assets(client, url, 'NO_TEXT_DROP')['items'][0]
    other = create(client, {'UISprite': '101'})
    asset_url = url + '/assets/' + item['id']
    preview = client.get(asset_url + '/preview?thumb=true')
    assert preview.status_code == 200 and preview.content == fake.picture_bytes(item['rel_path'])
    assert preview.headers['content-type'] == 'image/png'
    assert 'X-Runner-Token' not in preview.headers and fake.token.encode() not in preview.content
    assert fake.preview_queries[-1] == {'project_id': 'f8tw', 'batch_code': 'UI100-100', 'module': 'UISprite',
                                        'rel_path': item['rel_path'], 'thumb': 'true'}
    assert client.get(f"/api/batches/{other['id']}/assets/{item['id']}/preview").status_code == 404
    assert client.get(url + '/assets', params={'page': 0}).status_code == 422
    assert client.post(asset_url + '/remember-rule', json={}).status_code == 409
    assert client.post(url + '/assets/review', json={'asset_ids': [item['id'], '其他资产'], 'human_decision': 'DROP', 'reviewer': '策划'}).status_code == 404
    assert client.patch(asset_url, json={'human_decision': 'KEEP', 'reviewer': '策划'}).status_code == 200
    remembered = client.post(asset_url + '/remember-rule', json={'scope': 'project', 'note': '常驻渠道文字'})
    assert remembered.status_code == 201
    rule = remembered.json()
    assert rule['rule_type'] == 'IMAGE_ALWAYS_KEEP' and rule['created_from_card_id'] == review['approval_card']['id']
    data = {'project_id': '_global', 'rule_type': 'IMAGE_ALWAYS_DROP', 'match_mode': 'regex', 'pattern': '('}
    assert client.post('/api/rules', json=data).status_code == 422
    data['pattern'] = 'logo[.]png$'
    global_rule = client.post('/api/rules', json=data)
    assert global_rule.status_code == 201
    assert client.post('/api/rules', json=data).status_code == 409
    assert client.get('/api/rules?project_id=f8tw').json() == [rule]
    rule_url = '/api/rules/' + global_rule.json()['id']
    assert client.put(rule_url, json={**data, 'enabled': False}).json()['enabled'] is False
    assert client.delete(rule_url).status_code == 204


def test_spa_static_and_api_fallback_are_separate(fake, tmp_path: Path):
    dist = tmp_path / 'test_dist'
    (dist / 'assets').mkdir(parents=True)
    (dist / 'index.html').write_text('<title>SPA</title>', encoding='utf-8')
    (dist / 'assets/app.js').write_text('console.log(1)', encoding='utf-8')
    with TestClient(create_app(fake.settings, dist=dist)) as client:
        assert 'SPA' in client.get('/batches/mock/triage').text
        assert 'console.log' in client.get('/assets/app.js').text
        assert client.get('/api/missing').status_code == 404
        assert client.get('/assets/missing').status_code == 404
        assert client.get('/api/health').json() == {'status': 'ok'}
        with pytest.raises(RuntimeError, match='其它 M2 服务实例'):
            with TestClient(create_app(fake.settings)):
                pass


def test_deleted_seed_project_stays_deleted_after_restart(fake):
    with TestClient(fake.app()) as first:
        assert first.delete('/api/projects/f8vn').status_code == 204
    with TestClient(fake.app()) as second:
        assert second.get('/api/projects/f8vn').status_code == 404
        assert second.get('/api/projects/f8tw').status_code == 200
