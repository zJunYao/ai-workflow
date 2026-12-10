import base64
import io
import time

from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select

from server.app.db.models import StageRun


def create(client, versions=None, workflow='ART_ONLY', **extra):
    response = client.post('/api/batches', json={'project_id': 'f8tw', 'workflow_type': workflow,
        'created_by': '测试员', 'version_ranges_json': versions if versions is not None else {'UISprite': '100'}, **extra})
    assert response.status_code == 201, response.text
    return response.json()


def approve(client, batch, **extra):
    return client.post(f"/api/batches/{batch['id']}/approve", json={'card_id': batch['approval_card']['id'],
                       'decided_by': '策划', **extra})


def wait(client, url, status, stage):
    until = time.monotonic() + 10
    while time.monotonic() < until:
        row = client.get(url).json()
        if row['status'] == status and row['current_stage'] == stage:
            return row
        assert status == 'FAILED' or row['status'] != 'FAILED', row
        time.sleep(.04)
    raise AssertionError(row)


def latest(batch, stage):
    return [row for row in batch['stage_runs'] if row['stage_key'] == stage][-1]


def assets(client, url, bucket):
    response = client.get(url + '/assets', params={'bucket': bucket})
    assert response.status_code == 200, response.text
    return response.json()


def test_loop_a_approvals_sse_and_reruns(client, fake):
    batch = create(client, {'UISprite': '100', 'UITexture': '101', 'Texture': '102'}, 'ART_AND_TEXT')
    url = '/api/batches/' + batch['id']
    assert batch['current_stage'] == 'S0' and not fake.calls
    start = approve(client, batch)
    assert start.status_code == 202
    assert approve(client, batch).status_code == 409
    s3 = wait(client, url, 'WAITING_APPROVAL', 'S3')
    log_url = f"{url}/stages/{start.json()['stage_run_id']}/logs"
    log = client.get(log_url)
    assert log.status_code == 200 and 'Runner 执行日志' in log.text and 'event: done' in log.text
    cursor = [line[4:] for line in log.text.splitlines() if line.startswith('id: ')][-1]
    replay = client.get(log_url, headers={'Last-Event-ID': cursor})
    assert 'event: done' in replay.text and 'event: log' not in replay.text
    assert s3['batch_code'] == 'UI100-102'
    assert fake.calls[0][2] == start.json()['stage_run_id']
    assert fake.calls[1][0] == '/api/v1/translate/export' and fake.calls[0][2] != fake.calls[1][2]
    title = next(row for row in assets(client, url, 'NEED_TRANSLATE')['items'] if row['rel_path'] == 'shop/title.png')
    assert fake.calls[0][1]['run_ocr'] is False
    assert title['src_md5'] and title['ocr_text'] == '' and title['ai_text'] == '活动标题'
    assert title['human_decision'] == 'KEEP' and title['human_final_text'] == '活动标题'
    assert title['reviewer'] == 'AI自动初筛' and title['reviewed_at']
    unknown = assets(client, url, 'UNCERTAIN')['items']
    assert {row['ai_category'] for row in unknown} == {'UNCERTAIN', 'EFFECT_NEED_FOLLOWUP'}
    assert next(row for row in unknown if not row['is_effect_risk'])['ai_reason'] == 'VLM解析失败，请人工确认'
    with Image.open(io.BytesIO(base64.b64decode(fake.vlm_requests[0][1].split(',')[1]))) as image:
        assert image.size == (1024, 512)
    title_url = f"{url}/assets/{title['id']}"
    assert client.patch(title_url, json={'reviewer': '策划', 'human_decision': 'KEEP', 'human_final_text': '最终标题',
                                        'highlight_hint': '按钮'}).status_code == 200
    assert client.post(url + '/stages/S2/rerun').status_code == 202
    rerun = wait(client, url, 'WAITING_APPROVAL', 'S3')
    assert latest(rerun, 'S2')['attempt'] == 2 and latest(rerun, 'S1')['attempt'] == 1
    assert len([entry for entry, _ in fake.vlm_requests if entry['path'] == title['rel_path']]) == 1
    assert next(row for row in assets(client, url, 'NEED_TRANSLATE')['items'] if row['id'] == title['id'])['human_final_text'] == '最终标题'
    logo = assets(client, url, 'NO_TEXT_DROP')['items'][0]
    assert logo['human_decision'] == 'DROP' and logo['reviewer'] == 'AI自动初筛'
    assert client.post(url + '/assets/adopt', json={'reviewer': '策划', 'bucket': 'NO_TEXT_DROP'}).json() == {'updated': 0}
    assert approve(client, s3).status_code == 409
    assert approve(client, rerun).status_code == 409
    assert approve(client, rerun, confirm_pending=True).status_code == 202
    s5 = wait(client, url, 'WAITING_EXTERNAL', 'S5')
    packages = [call for call in fake.calls if call[0] == '/api/v1/filter/package']
    assert {payload['module_name'] for _, payload, _ in packages} == {'UISprite', 'UITexture', 'Texture'}
    assert len({key for _, _, key in packages}) == 3
    sprite = next(payload for _, payload, _ in packages if payload['module_name'] == 'UISprite')
    assert {'rel_path': title['rel_path'], 'final_text': '最终标题', 'highlight_hint': '按钮'} in sprite['keep_items']
    assert logo['rel_path'] not in {row['rel_path'] for row in sprite['keep_items']}
    assert latest(s5, 'S5')['output_payload']['packages']['UISprite']['zip_path'].endswith('UISprite.zip')
    assert latest(s5, 'S5')['output_payload']['text']['excel_path'].endswith('game.xlsx')
    assert client.patch(f"{url}/assets/{logo['id']}", json={'reviewer': '策划', 'human_decision': 'KEEP'}).status_code == 409
    assert client.post(url + '/stages/S2/rerun').status_code == 409
    assert client.patch(title_url, json={'reviewer': '策划', 'human_final_text': '再次修改'}).status_code == 200
    assert client.post(url + '/stages/S4/rerun').status_code == 202
    rerun_s5 = wait(client, url, 'WAITING_EXTERNAL', 'S5')
    assert latest(rerun_s5, 'S4')['attempt'] == 2
    sprite = [payload for path, payload, _ in fake.calls if path == '/api/v1/filter/package' and payload['module_name'] == 'UISprite'][-1]
    assert next(row for row in sprite['keep_items'] if row['rel_path'] == title['rel_path'])['final_text'] == '再次修改'


def test_text_only_failure_can_rerun(client, fake):
    fake.fail_next = '/api/v1/translate/export'
    batch = create(client, {}, 'TEXT_ONLY')
    url = '/api/batches/' + batch['id']
    assert approve(client, batch).status_code == 202
    failed = wait(client, url, 'FAILED', 'S1')
    assert 'MOCK_FAILED' in latest(failed, 'S1')['error_message']
    assert client.post(url + '/stages/S1/rerun').status_code == 202
    s3 = wait(client, url, 'WAITING_APPROVAL', 'S3')
    assert latest(s3, 'S1')['attempt'] == 2
    assert approve(client, s3).status_code == 202
    s5 = wait(client, url, 'WAITING_EXTERNAL', 'S5')
    assert latest(s5, 'S5')['output_payload']['packages'] == {}
    assert [path for path, _, _ in fake.calls] == ['/api/v1/translate/export'] * 2


def test_resume_existing_runner_job_after_restart(fake):
    with TestClient(fake.app()) as client:
        batch = create(client)
        url = '/api/batches/' + batch['id']
        assert approve(client, batch).status_code == 202
        previous = wait(client, url, 'WAITING_APPROVAL', 'S3')
        run = latest(previous, 'S1')
        with client.app.state.db.write() as session:
            job_run = session.get(StageRun, run['id'])
            assert job_run.output_payload['runner_jobs']['images']['cursor'] == '10'
            db_batch = job_run.__table__.metadata.tables['release_batches']
            session.execute(db_batch.update().where(db_batch.c.id == batch['id']).values(status='RUNNING', current_stage='S1'))
            job_run.status = 'RUNNING'
    with TestClient(fake.app()) as client:
        resumed = wait(client, url, 'WAITING_APPROVAL', 'S3')
        assert latest(resumed, 'S1')['id'] == run['id']
        assert len(fake.calls) == 1
        with client.app.state.db.read() as session:
            assert len(list(session.scalars(select(StageRun).where(StageRun.stage_key == 'S1')))) == 1
