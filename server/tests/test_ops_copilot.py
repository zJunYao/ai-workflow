import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from server.app.ai.llm_client import intranet_address
from server.app.config import LLMSettings, QAWorkspace
from server.app.db.models import Asset, Base, Batch, Project, ProjectRule, QAIssue, StageRun, now
from server.app.main import ROOT, create_app

from .fake_services import FakeServices, png


class CopilotServices(FakeServices):
    def __init__(self, path):
        super().__init__(path)
        self.settings.llm = LLMSettings(base_url='http://vlm.test/v1')
        self.requests = []
        self.model_requests = []
        self.answer = None

    def runner(self, request):
        self.requests.append((request.method, request.url.path, json.loads(request.content)))
        assert request.headers['X-Runner-Token'] == self.token
        assert request.url.path == '/api/v1/svn/log'
        return httpx.Response(200, json=[{'rev': 90}, {'rev': 105, 'message': f'token: {self.token}'}])

    def vlm(self, request):
        assert request.url.path == '/v1/chat/completions'
        self.model_requests.append(json.loads(request.content))
        assert self.token not in request.content.decode()
        message = {'role': 'assistant', 'content': None, 'tool_calls': self.answer} if isinstance(self.answer, list) else {
            'role': 'assistant', 'content': json.dumps(self.answer, ensure_ascii=False),
        }
        return httpx.Response(200, json={'id': 'mock', 'object': 'chat.completion', 'model': 'mock', 'created': 1,
            'choices': [{'index': 0, 'finish_reason': 'stop', 'message': message}]})


@pytest.fixture
def services(tmp_path):
    return CopilotServices(tmp_path / 'test.sqlite3')


def post(client, action, **body):
    return client.post(f'/api/copilot/{action}', json={'project_id': 'f8tw', **body})


def batch(client, revision='100'):
    response = client.post('/api/batches', json={'project_id': 'f8tw', 'created_by': '测试',
        'version_ranges_json': {'UISprite': revision}})
    assert response.status_code == 201
    return response.json()['id']


def snapshot(app):
    with app.state.db.read() as session:
        return {table.name: session.execute(select(table).order_by(*table.primary_key.columns)).all()
                for table in Base.metadata.sorted_tables}


def test_deterministic_plan_with_and_without_history(services):
    app = services.app()
    with TestClient(app) as client:
        first = post(client, 'plan', prompt='导出主干最新 UI 图准备发翻译').json()
        assert first['degraded'] is True
        assert first['modules'][0]['version_range'] == '105-105'
        batch(client, '88,99-100')
        cancelled = batch(client, '200')
        with app.state.db.write() as session:
            session.get(Batch, cancelled).status = 'CANCELLED'
        before = snapshot(app)
        suggested = post(client, 'plan', prompt='导出主干最新 UI 图准备发翻译').json()
        assert all(row['version_range'] == '101-105' for row in suggested['modules'])
        selected = post(client, 'plan', prompt='只导 UISprite 的图片，指定版本 419554').json()
        assert {row['name']: row['version_range'] for row in selected['modules']}['UISprite'] == '419554'
        assert all(not row['version_range'] for row in selected['modules'] if row['name'] != 'UISprite')
        assert post(client, 'plan', prompt='仅导出文本').json()['workflow_type'] == 'TEXT_ONLY'
        assert services.token not in json.dumps(selected)
        assert not services.model_requests and snapshot(app) == before
    assert services.requests
    for method, path, data in services.requests:
        assert (method, path, data['repo_side'], data['limit']) == ('POST', '/api/v1/svn/log', 'trunk', 10)


def test_chat_auto_routes_art_and_text_without_creating_batch(services):
    app = services.app()
    with TestClient(app) as client:
        batch(client, '100')
        assert client.post('/api/batches', json={'project_id': 'f8tw', 'created_by': '测试',
            'workflow_type': 'TEXT_ONLY', 'version_ranges_json': {}}).status_code == 201
        before = snapshot(app)
        art = post(client, 'chat', message='导出主干最新 UI 图准备发翻译').json()
        assert art['action_cards'][0]['card_type'] == 'CREATE_BATCH_PLAN'
        assert art['action_cards'][0]['workflow_type'] == 'ART_ONLY'
        assert art['action_cards'][0]['modules'][0]['version_range'] == '101-105'

        services.requests.clear()
        for message in ('导出增量文本 (game.xlsx)', '导文案', '导出增量文本', '帮我导图'):
            card = post(client, 'chat', message=message).json()['action_cards'][0]
            assert card['card_type'] == 'CREATE_BATCH_PLAN'
            if message == '帮我导图':
                assert card['workflow_type'] == 'ART_ONLY'
            else:
                assert card['workflow_type'] == 'TEXT_ONLY'
                assert card['modules'] == []
                assert 'TranslateTool' in card['reasoning']
                assert 'versions.json' in card['reasoning']
                assert not services.requests
        assert post(client, 'chat', message='怎么导出文本？').json()['action_cards'] == []
        report = post(client, 'chat', message='生成本周周报').json()
        assert report['reply_md'].startswith('# ')
        assert {'name': 'generate_weekly_report'} in report['tools_used']
        assert report['action_cards'] == []
        assert snapshot(app) == before


def test_chat_model_can_only_propose_a_valid_workflow(services):
    services.settings.llm.text_model = 'mock-text'
    app = services.app()
    with TestClient(app) as client:
        before = snapshot(app)
        services.answer = [{'id': 'test', 'type': 'function', 'function': {
            'name': 'propose_batch_plan', 'arguments': '{"workflow_type":"TEXT_ONLY"}'}}]
        planned = post(client, 'chat', message='请把这次要本地化的内容打个包').json()
        assert planned['action_cards'][0]['workflow_type'] == 'TEXT_ONLY'
        assert planned['action_cards'][0]['degraded'] is False
        assert [tool['function']['name'] for tool in services.model_requests[-1]['tools']] == ['propose_batch_plan']
        services.answer[0]['function']['arguments'] = '{"workflow_type":"TEXT_ONLY","project_id":"other"}'
        assert post(client, 'chat', message='请把这次要本地化的内容打个包').json()['action_cards'] == []
        services.answer[0]['function'] = {'name': 'create_batch', 'arguments': '{}'}
        assert post(client, 'chat', message='请把这次要本地化的内容打个包').json()['action_cards'] == []
        assert snapshot(app) == before and not services.requests


def test_model_plan_with_safe_fallback(services):
    services.settings.llm.text_model = 'mock-text'
    services.answer = {'workflow_type': 'ART_AND_TEXT', 'modules': {'UISprite': '93-95'}, 'reasoning': '按指定修订导出'}
    with TestClient(services.app()) as client:
        card = post(client, 'plan', prompt=f'图文一起，只导 UISprite 的 r93-r95。{services.token}').json()
        assert card['degraded'] is False and card['workflow_type'] == 'ART_AND_TEXT'
        assert card['modules'][0]['version_range'] == '93-95'
        assert services.model_requests[-1]['model'] == 'mock-text'
        services.answer['modules']['UISprite'] = '99-999999'
        assert post(client, 'plan', prompt='导出最新').json()['degraded'] is True


def test_context_failure_rules_and_proposals_do_not_write(services):
    services.settings.llm.vlm_model = 'shared-model'
    app = services.app()
    with TestClient(app) as client:
        batch_id = batch(client)
        with app.state.db.write() as session:
            row = session.get(Batch, batch_id)
            row.current_stage, row.status = 'S8', 'FAILED'
            failed = StageRun(batch_id=batch_id, stage_key='S8', attempt=1, status='FAILED', executor_type='RUNNER',
                              finished_at=now(), error_message=f'工作区已有改动，请检查。token: {services.token}')
            qa = StageRun(batch_id=batch_id, stage_key='S6', attempt=1, status='SUCCEEDED', executor_type='AI_AGENT')
            session.add_all([failed, qa, ProjectRule(project_id='f8tw', rule_type='IMAGE_ALWAYS_KEEP', pattern='**/title.png')])
            session.flush()
            session.add(QAIssue(batch_id=batch_id, stage_run_id=qa.id, severity='BLOCKER', rule_code='TEST', title='质检项', detail='缺少回传文件'))
            run_id = failed.id
        for i in range(85):
            app.state.workflow.log(run_id, f'日志 {i:02d}')
        app.state.workflow.log(run_id, f'Runner 报告 {services.token}')
        services.answer = {'reply_md': '当前报错来自工作区预检。', 'rule_draft': {'project_id': 'f8tw',
            'rule_type': 'IMAGE_ALWAYS_KEEP', 'match_mode': 'exact', 'pattern': 'shop/title.png'}}
        before = snapshot(app)
        response = post(client, 'chat', message='分析当前报错，生成规则草稿', batch_id=batch_id, stage_key='S0',
                        history=[{'role': 'user', 'content': '分析失败原因'}])
        assert response.status_code == 200 and services.token not in response.text
        assert response.json()['action_cards'][0]['card_type'] == 'SAVE_RULE_DRAFT'
        assert '工作区预检' in response.json()['reply_md']
        payload = services.model_requests[-1]
        assert payload['model'] == 'shared-model'
        data = json.loads(payload['messages'][-1]['content'])['snapshot']
        assert data['active_rules'][0]['pattern'] == '**/title.png'
        assert data['context']['qa_issues']['counts'][0]['count'] == 1
        failure = data['context']['logs'][1]
        assert failure['stage'] == 'S8' and len(failure['lines']) == 80 and failure['lines'][0] == '日志 06'
        services.answer['rule_draft']['project_id'] = '_global'
        assert post(client, 'chat', message='保存规则', batch_id=batch_id).json()['action_cards'] == []
        services.answer = None
        assert '干净工作副本' in post(client, 'chat', message='分析当前报错', batch_id=batch_id).json()['reply_md']
        assert snapshot(app) == before and not services.requests


def test_atlas_api_and_tool_allowlist(services, tmp_path):
    settings = services.settings
    settings.llm.text_model = 'mock-text'
    project = settings.projects[0]
    trunk, branch = tmp_path / 'base', tmp_path / 'target'
    project.trunk_local_root, project.branch_local_root = str(trunk), str(branch)
    settings.qa_workspaces['f8tw'] = QAWorkspace(art_root=tmp_path / 'art', branch_root=branch,
        module_paths={'UISprite': 'Assets/UISprite'})
    sprites = next(row for row in project.export_modules_json if row.name == 'UISprite')
    for root, path in [(trunk, sprites.relative_path), (branch, settings.qa_workspaces['f8tw'].module_paths['UISprite'])]:
        for name in ('main_ui', 'mainui'):
            atlas = root / path.replace('\\', '/') / name
            atlas.mkdir(parents=True)
            (atlas / 'picture.png').write_bytes(png(32, 64))

    app = services.app()
    with TestClient(app) as client:
        before = snapshot(app)
        result = post(client, 'atlas-diagnose', atlas_name='main_ui')
        assert result.status_code == 200 and result.json()['branch_total_area'] == 2048
        assert post(client, 'atlas-diagnose', atlas_name='../main_ui').status_code == 422
        assert post(client, 'atlas-diagnose', atlas_name='missing').status_code == 404
        assert post(client, 'chat', message='图集 main_ui 炸了').json()['action_cards'][0]['card_type'] == 'ATLAS_DIAGNOSIS'
        services.answer = [{'id': 'test', 'type': 'function', 'function': {
            'name': 'atlas_diagnose_overflow', 'arguments': '{"atlas_name":"mainui"}'}}]
        inferred = post(client, 'chat', message='请帮我判断 mainui 这个图集为何炸了')
        assert inferred.json()['action_cards'][0]['atlas_name'] == 'mainui'
        unmentioned = post(client, 'chat', message='图集炸了，帮我找到原因')
        assert unmentioned.json()['action_cards'] == []
        assert '请输入' in unmentioned.json()['reply_md']
        services.answer = [{'id': 'test', 'type': 'function', 'function': {'name': 'svn_commit', 'arguments': '{}'}}]
        denied = post(client, 'chat', message='图集炸了，帮我找到原因')
        assert denied.json()['action_cards'] == []
        assert '请输入' in denied.json()['reply_md']
        assert [row['function']['name'] for row in services.model_requests[-1]['tools']] == ['atlas_diagnose_overflow']
        assert snapshot(app) == before and not services.requests

        batch_id = batch(client)
        with app.state.db.write() as session:
            row = session.get(Batch, batch_id)
            row.current_stage, row.status = 'S8', 'FAILED'
            run = StageRun(batch_id=batch_id, stage_key='S8', attempt=1, status='FAILED', executor_type='RUNNER',
                           finished_at=now(), error_message='构建失败：Assets/UI/UISprite/main_ui 无法装箱')
            session.add(run)
        before = snapshot(app)
        automatic = post(client, 'chat', message='分析当前报错', batch_id=batch_id)
        assert automatic.json()['action_cards'][0]['atlas_name'] == 'main_ui'
        assert '无法装箱' in automatic.json()['reply_md']
        assert snapshot(app) == before and not services.requests


def test_weekly_report_window_and_frontend_hosting(services):
    app = create_app(services.settings, dist=ROOT / 'frontend/dist')
    with TestClient(app) as client:
        batch_id = batch(client)
        older = (datetime.now(UTC) - timedelta(days=8)).isoformat()
        with app.state.db.write() as session:
            session.add(Project(id='other', name='另一项目', target_lang='zh-TW', export_modules_json=[]))
            session.flush()
            session.add_all([Batch(project_id='other', batch_code='OTHER', version_ranges_json={}, workflow_type='TEXT_ONLY',
                status='COMPLETED', current_stage='S10', created_by='测试'), Batch(project_id='f8tw', batch_code='OLDER',
                version_ranges_json={}, workflow_type='TEXT_ONLY', status='COMPLETED', current_stage='S10',
                created_by='测试', created_at=older, updated_at=older)])
            row = session.get(Batch, batch_id)
            row.status, row.current_stage = 'COMPLETED', 'S10'
            qa = StageRun(batch_id=batch_id, stage_key='S6', status='SUCCEEDED', attempt=1, executor_type='AI_AGENT', finished_at=now())
            session.add_all([qa, StageRun(batch_id=batch_id, stage_key='S10', status='SUCCEEDED', attempt=1,
                          executor_type='RUNNER', finished_at=now(), output_payload={'revision': 106}),
                Asset(batch_id=batch_id, module_name='UISprite', rel_path='keep.png', human_decision='KEEP'),
                Asset(batch_id=batch_id, module_name='UISprite', rel_path='drop.png', human_decision='DROP')])
            session.flush()
            session.add(QAIssue(batch_id=batch_id, stage_run_id=qa.id, severity='BLOCKER', rule_code='MASK',
                                title='词表', detail='已修复', status='AUTO_FIXED'))
        before = snapshot(app)
        result = post(client, 'weekly-report').json()
        assert result['totals'] == {'batches': 1, 'completed': 1, 'exported': 2, 'kept': 1,
                                    'blockers': 1, 'auto_fixed': 1, 'revisions': [106]}
        assert 'r106' in result['report_md'] and 'OLDER' not in result['report_md'] and 'OTHER' not in result['report_md']
        assert snapshot(app) == before
        assert post(client, 'chat', message='好', history=[{'role': 'assistant', 'content': '好'}] * 9).status_code == 422
        assert post(client, 'chat', message='问' * 2001).status_code == 422
        if (ROOT / 'frontend/dist/index.html').exists():
            page = client.get(f'/batches/{batch_id}/qa')
            assert page.status_code == 200
            asset = page.text.split('src="/assets/', 1)[1].split('"', 1)[0]
            assert client.get(f'/assets/{asset}').status_code == 200


def test_model_transport_rejects_public_ip_before_connection():
    assert intranet_address('127.0.0.1') == '127.0.0.1'
    with pytest.raises(ValueError):
        intranet_address('8.8.8.8')
