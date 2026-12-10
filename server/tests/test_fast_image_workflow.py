import base64
import io
import json
import sqlite3

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select

from server.app.ai.contact_sheet import build_contact_sheet
from server.app.ai.llm_client import parse_grid_result
from server.app.db.models import VLMTriageCache
from server.app.db.session import Database
from .fake_services import png
from .test_workflow_loop_a import approve, assets, create, latest, wait


def test_contact_sheet_keeps_png_size_alpha_and_numbering():
    wide = png(256, 128, (30, 60, 90, 255))
    blank = png(64, 64, (0, 0, 0, 0))
    with Image.open(io.BytesIO(build_contact_sheet([wide] + [blank] * 15))) as sheet:
        assert sheet.format == 'PNG' and sheet.size == (1044, 1156)
        assert sheet.getpixel((7, 98)) == (30, 60, 90)
        assert sheet.getpixel((6, 98)) != (30, 60, 90)
        assert sheet.getpixel((264, 32)) != sheet.getpixel((280, 32))
        assert any(sheet.getpixel((x, y)) == (255, 255, 255) for x in range(116, 144) for y in range(4, 32))


@pytest.mark.parametrize('content', [
    '非 JSON', '{}', '{"suspect_indices":[]}', '{"suspect_indices":[],"note":0}',
    '{"suspect_indices":[2,2],"note":""}', '{"suspect_indices":[3],"note":""}',
    '{"suspect_indices":[0],"note":""}', '{"suspect_indices":[true],"note":""}',
    '{"suspect_indices":[1.0],"note":""}', '{"suspect_indices":["1"],"note":""}',
    '{"suspect_indices":[],"note":"","extra":0}', '{"suspect_indices":[1],"suspect_indices":[],"note":""}',
])
def test_grid_parser_rejects_invalid_output(content):
    with pytest.raises(ValueError):
        parse_grid_result(content, 2)


@pytest.mark.parametrize('grid_reply', ['valid', 'invalid', 'timeout'])
def test_grid_refines_suspicious_icons_and_falls_back_conservatively(fake, grid_reply):
    fake.image_size = (256, 128)
    fake.image = png(*fake.image_size)
    fake.pictures = lambda module: (['item_icon_common_tex_f2/logo.png', 'item_icon_common_tex_f2/title.png']
                                    if module == 'UISprite' else ['effect/logo.png'])
    fake.settings.llm.reasoning_effort = 'high'
    fake.settings.llm.max_vlm_concurrency = 16
    grid_calls = []
    original = fake.vlm

    def vlm(request):
        body = json.loads(request.content)
        assert 'reasoning_effort' not in body
        user = body['messages'][-1]['content']
        if not user[0]['text'].startswith('共 '):
            return original(request)
        grid_calls.append(user[0]['text'])
        assert '编号 1–2' in user[0]['text']
        with Image.open(io.BytesIO(base64.b64decode(user[1]['image_url']['url'].split(',')[1]))) as image:
            assert image.size == (1044, 1156)
        if grid_reply == 'timeout':
            raise httpx.ReadTimeout('模拟超时', request=request)
        content = json.dumps({'suspect_indices': [2] if grid_reply == 'valid' else [False], 'note': '疑似汉字'})
        return httpx.Response(200, json={'choices': [{'finish_reason': 'stop', 'message': {'content': content}}]})

    fake.vlm = vlm
    with TestClient(fake.app()) as client:
        batch = create(client, {'UISprite': '100', 'Texture': '101'})
        url = f"/api/batches/{batch['id']}"
        assert approve(client, batch).status_code == 202
        reviewed = wait(client, url, 'WAITING_APPROVAL', 'S3')
        assert len(grid_calls) == 1
        assert len(fake.preview_queries) == 3
        stats = latest(reviewed, 'S2')['output_payload']
        good_grid = grid_reply == 'valid'
        assert stats['grid_fallbacks'] == (0 if good_grid else 1)
        assert stats['single_images'] == (2 if good_grid else 3)
        assert any(request['path'].startswith('item_icon_') and request['path'].endswith('title.png')
                   for request, _ in fake.vlm_requests)
        title = assets(client, url, 'NEED_TRANSLATE')['items'][0]
        assert title['human_final_text'] == '活动标题' and title['highlight_hint'] == '标题'
        logo = assets(client, url, 'NO_TEXT_DROP')['items'][0]
        assert logo['human_decision'] == 'DROP' and logo['ai_text'] == ''
        if good_grid:
            assert logo['ai_confidence'] == .95 and logo['ai_reason'] == 'VLM 网格粗筛确认无文字'
        effect = assets(client, url, 'UNCERTAIN')['items'][0]
        assert effect['ai_category'] == 'EFFECT_NEED_FOLLOWUP' and effect['human_decision'] == 'PENDING'
        assert effect['is_effect_risk']
        log = client.get(f"{url}/stages/{latest(reviewed, 'S2')['id']}/logs").text
        assert '路径规则命中' in log and '缓存命中' in log and '单图' in log


def test_cross_batch_cache_is_scoped_to_model_and_yields_to_rules(fake):
    fake.pictures = lambda module: ['shop/title.png', 'shop/logo.png']

    def run(client, revision):
        batch = create(client, {'UISprite': str(revision)})
        url = f"/api/batches/{batch['id']}"
        assert approve(client, batch).is_success
        return url, latest(wait(client, url, 'WAITING_APPROVAL', 'S3'), 'S2')['output_payload']

    with TestClient(fake.app()) as client:
        _, cold = run(client, 100)
        assert cold['single_images'] == 2
        _, warm = run(client, 101)
        assert warm['cache_hits'] == 2 and warm['single_images'] == 0
        assert len(fake.vlm_requests) == len(fake.preview_queries) == 2
        assert client.post('/api/rules', json={'project_id': 'f8tw', 'rule_type': 'IMAGE_ALWAYS_DROP',
            'match_mode': 'exact', 'pattern': 'shop/title.png'}).is_success
        url, ruled = run(client, 102)
        assert ruled['rule_hits'] == ruled['cache_hits'] == 1
        assert {row['rel_path'] for row in assets(client, url, 'NO_TEXT_DROP')['items']} == {'shop/logo.png', 'shop/title.png'}
        with client.app.state.db.read() as session:
            entries = list(session.scalars(select(VLMTriageCache)))
            assert len(entries) == 2 and all(row.updated_at for row in entries)
            assert {row.ai_text for row in entries} == {'活动标题', ''}
    fake.settings.llm.vlm_model = 'another-model'
    with TestClient(fake.app()) as client:
        _, fresh = run(client, 103)
        assert fresh['cache_hits'] == 0 and fresh['single_images'] == 1


def test_offline_ocr_retains_manual_gate_and_is_not_cached(fake):
    fake.settings.llm.vlm_enabled = False
    with TestClient(fake.app()) as client:
        batch = create(client)
        url = f"/api/batches/{batch['id']}"
        assert batch['auto_package'] is False
        assert approve(client, batch).is_success
        review = wait(client, url, 'WAITING_APPROVAL', 'S3')
        assert latest(review, 'S3')['status'] == 'WAITING_HUMAN'
        assert fake.calls[0][1]['run_ocr'] is True
        assert not fake.vlm_requests and not fake.preview_queries
        title = assets(client, url, 'NEED_TRANSLATE')['items'][0]
        assert title['human_final_text'] == title['ocr_text'] == 'OCR 活动'
        with client.app.state.db.read() as session:
            assert list(session.scalars(select(VLMTriageCache))) == []


def test_auto_package_keeps_uncertain_and_effect_images(client, fake):
    batch = create(client, {'UISprite': '100', 'Texture': '101'}, auto_package=True)
    url = f"/api/batches/{batch['id']}"
    assert approve(client, batch).is_success
    delivered = wait(client, url, 'WAITING_EXTERNAL', 'S5')
    assert delivered['auto_package'] and delivered['approval_card'] is None
    s3 = latest(delivered, 'S3')
    assert s3['status'] == 'SUCCEEDED'
    assert s3['output_payload']['pending_kept'] == 2 and s3['output_payload']['dropped'] == 1
    card = next(card for card in delivered['approval_cards'] if card['stage_run_id'] == s3['id'])
    assert card['status'] == 'APPROVED' and card['decided_by'] == 'AI自动初筛'
    assert ('UISprite', 'shop/logo.png') in fake.removed
    assert len(fake.removed) == 1
    output = latest(delivered, 'S5')['output_payload']
    assert output['batch_path'].endswith('UI100-101')
    assert output['packages']['UISprite']['zip_path'].endswith('UISprite.zip')


@pytest.mark.parametrize('workflow', ['ART_ONLY', 'ART_AND_TEXT'])
def test_auto_package_with_no_kept_images(client, fake, workflow):
    fake.pictures = lambda module: ['shop/logo.png']
    batch = create(client, workflow=workflow, auto_package=True)
    url = f"/api/batches/{batch['id']}"
    assert approve(client, batch).is_success
    if workflow == 'ART_ONLY':
        state = wait(client, url, 'COMPLETED', 'S3')
        assert '无待翻译图片' in state['summary_md']
        assert not any(stage['stage_key'] == 'S4' for stage in state['stage_runs'])
    else:
        state = wait(client, url, 'WAITING_EXTERNAL', 'S5')
        assert '无待翻译图片' in latest(state, 'S3')['output_payload']['message']
        assert latest(state, 'S5')['output_payload']['text']['excel_path'].endswith('game.xlsx')
        assert latest(state, 'S5')['output_payload']['packages'] == {}
        assert client.post(url + '/return-ready', json={}).status_code == 422
    assert not any(path == '/api/v1/filter/package' for path, _, _ in fake.calls)


def test_database_migrates_existing_batch_table(tmp_path):
    path = tmp_path / 'legacy.sqlite3'
    db = Database(path)
    db.engine.dispose()
    with sqlite3.connect(path) as connection:
        connection.execute('ALTER TABLE release_batches DROP COLUMN auto_package')
        connection.execute('DROP TABLE vlm_triage_cache')
    migrated = Database(path)
    with migrated.engine.connect() as connection:
        columns = {row[1]: row for row in connection.exec_driver_sql('PRAGMA table_info(release_batches)')}
        assert columns['auto_package'][3:5] == (1, '0')
        cache = {row[1]: row for row in connection.exec_driver_sql('PRAGMA table_info(vlm_triage_cache)')}
        assert (cache['src_md5'][5], cache['model_name'][5]) == (1, 2)
    migrated.engine.dispose()
