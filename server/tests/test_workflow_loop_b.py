import base64
import hashlib
import io
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook
from PIL import Image

from runner.app import schemas as runner_contract
from server.app.config import QAWorkspace
from server.app.db.models import QAIssue
from .fake_services import FakeServices
from .test_workflow_loop_a import approve, create, latest, wait


class ReturnServices(FakeServices):
    contracts = {
        'validate/returned-images': runner_contract.ValidateRequest, 'svn/status': runner_contract.StatusRequest,
        'translate/merge-excel': runner_contract.MergeExcelRequest, 'import/apply-and-build': runner_contract.ImportRequest,
        'import/revert': runner_contract.RevertRequest, 'svn/commit': runner_contract.CommitRequest,
        'svn/revision-files': runner_contract.RevisionFilesRequest,
    }

    def __init__(self, path):
        super().__init__(path)
        self.workspace = QAWorkspace(art_root=path.parent / 'art', branch_root=path.parent / 'branch',
            unity_path='unity', module_paths={'UISprite': 'unity/ui', 'Texture': 'effect'})
        self.settings.qa_workspaces = {'f8tw': self.workspace}
        self.workspace.art_root.mkdir()
        self.path = 'unity/ui/按钮.png'
        self.game = 'unity/Translated/Scripts/game.json'
        self.write_branch(self.path, b'before')
        self.write_branch(self.game, b'{}')
        self.changes = {}
        self.validation = []
        self.return_calls = []
        self.pending = set()
        self.image_issues = []
        self.qa_images = []
        self.returned_before = b'before'
        self.apply_failure = False
        self.project_locked = False
        self.revision_files = {}

    def write_branch(self, path, content):
        target = self.workspace.branch_root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    def write_return(self, code, modules):
        for module in modules:
            for relative in self.pictures(module):
                if (module, relative) in self.removed or (module, relative) in self.pending:
                    continue
                path = self.workspace.art_root / code / module / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(self.picture_bytes(relative))

    def write_excel(self, rows):
        book = Workbook()
        for row in rows:
            book.active.append(row)
        book.save(self.workspace.art_root / 'game.xlsx')
        book.close()

    def runner(self, request):
        operation = request.url.path.removeprefix('/api/v1/')
        if operation not in self.contracts:
            return super().runner(request)
        assert request.headers['X-Runner-Token'] == self.token
        assert request.method == 'POST'
        body = self.contracts[operation].model_validate_json(request.content)
        self.return_calls.append((operation, body.model_dump()))
        if operation == 'validate/returned-images':
            pending = [row.model_dump() for row in body.expected_items if (row.module, row.rel_path) in self.pending]
            self.validation.append(body)
            return httpx.Response(200, json={'valid': not self.image_issues, 'checked': len(body.expected_items) - len(pending),
                                            'issues': self.image_issues, 'pending_next_batch': pending})
        if operation == 'svn/status':
            return httpx.Response(200, json=[{'path': path, 'status': code, 'item': 'modified' if code == 'M' else 'unversioned',
                'properties': 'none', 'tree_conflicted': False} for path, code in self.changes.items()
                if any(path == prefix or path.startswith(prefix + '/') for prefix in body.target_paths)])
        if operation == 'svn/revision-files':
            files = self.revision_files.get(body.revision, {})
            return httpx.Response(200, json=[{'path': path, 'sha256': files[path]} for path in body.paths if path in files])
        key = request.headers['Idempotency-Key']
        if key in self.keys:
            return httpx.Response(202, json={'job_id': self.keys[key]})
        job = f'{len(self.jobs) + 1:032x}'
        self.keys[key] = job
        if operation == 'translate/merge-excel':
            assert body.excel_path == 'game.xlsx'
            self.write_branch(self.game, b'{"translated":true}')
            self.changes[self.game] = 'M'
            result = {'game_json_path': str(self.workspace.branch_root / self.game), 'backup_path': 'mock/game.json.bak'}
        elif operation == 'import/apply-and-build':
            self.returned_before = (self.workspace.branch_root / self.path).read_bytes()
            self.write_branch(self.path, b'returned')
            self.changes[self.path] = 'M'
            self.write_branch('unity/untracked.txt', b'untracked')
            self.changes['unity/untracked.txt'] = '?'
            result = {'backup_id': job, 'applied_files': [self.path], 'skipped_over_limit': [],
                      'skipped_not_in_branch': ['UISprite/lost.png'], 'unity': [], 'pending_next_batch': []}
            if self.apply_failure:
                self.jobs[job] = {'status': 'FAILED', 'result': result, 'error': {'code': 'BUILD_FAILED', 'message': 'mock'}}
                return httpx.Response(202, json={'job_id': job})
        elif operation == 'import/revert':
            if body.backup_id:
                assert self.jobs[body.backup_id]['result']['backup_id'] == body.backup_id
                if self.project_locked:
                    self.jobs[job] = {'status': 'FAILED', 'result': None, 'error': {
                        'code': 'UNITY_PROJECT_IN_USE', 'message': '目标 Unity 工程正在使用'}}
                    return httpx.Response(202, json={'job_id': job})
                self.write_branch(self.path, self.returned_before)
                self.changes.pop(self.path)
                (self.workspace.branch_root / 'unity/untracked.txt').unlink()
                self.changes.pop('unity/untracked.txt')
            else:
                assert body.target_paths == [self.game]
                self.write_branch(self.game, b'{}')
                self.changes.pop(self.game)
            result = {'restored': body.target_paths}
        else:
            assert operation == 'svn/commit' and body.message
            for path in body.paths:
                assert self.changes.pop(path) == 'M'
            result = {'paths': body.paths, 'revision': 123}
        self.jobs[job] = {'status': 'SUCCEEDED', 'result': result}
        return httpx.Response(202, json={'job_id': job})

    def vlm(self, request):
        body = json.loads(request.content)
        parts = body['messages'][-1]['content']
        if not parts[0]['text'].startswith('目标语言：'):
            return super().vlm(request)
        self.qa_images.append(parts[-1]['image_url']['url'])
        content = json.dumps({'residual_han': '含汉字', 'clipping': '边缘裁切', 'overlap': ''})
        return httpx.Response(200, json={'choices': [{'message': {'content': content}}]})


@pytest.fixture
def loop_b(tmp_path):
    fake = ReturnServices(tmp_path / 'workflow.sqlite3')
    with TestClient(fake.app()) as client:
        yield client, fake


def at_s5(client, fake, *, versions=None, workflow='ART_AND_TEXT'):
    versions = {'UISprite': '100'} if versions is None else versions
    batch = create(client, versions, workflow)
    url = f"/api/batches/{batch['id']}"
    assert approve(client, batch).status_code == 202
    review = wait(client, url, 'WAITING_APPROVAL', 'S3')
    assert client.post(url + '/assets/adopt', json={'reviewer': '策划', 'bucket': 'NO_TEXT_DROP'}).is_success
    assert approve(client, review, confirm_pending=True).status_code == 202
    batch = wait(client, url, 'WAITING_EXTERNAL', 'S5')
    fake.write_return(batch['batch_code'], versions)
    return url


def decide(client, url, action, **options):
    state = client.get(url + '/qa').json()
    return client.post(url + '/qa/decision', json={'card_id': state['approval_card']['id'], 'decided_by': '研发',
                                                  'action': action, **options})


def test_full_mock_delivery_with_text_visual_and_effect_qa(loop_b):
    client, fake = loop_b
    fake.pending = {('UISprite', 'shop/unknown.png')}
    url = at_s5(client, fake, versions={'UISprite': '100', 'Texture': '101'})
    fake.write_excel([('原文', '译文'), ('确定 %s', '確定 %s')])
    mask = fake.workspace.art_root / 'language_mask.lua'
    mask.write_bytes(b'Language.Mask = {\n"vip*free",\n}\n')
    assert client.post(url + '/return-ready', json={'mode': 'partial', 'text_excel_path': 'game.xlsx',
                                                   'mask_lua_path': mask.name}).status_code == 202
    first = wait(client, url, 'WAITING_APPROVAL', 'S7')
    state = client.get(url + '/qa').json()
    assert {(item['severity'], item['rule_code']) for item in state['issues']} == {
        ('BLOCKER', 'LUA_MASK_UNESCAPED_PATTERN'), ('WARNING', 'VLM_TEXT_CLIPPED'), ('INFO', 'EFFECT_NEEDS_VFX_TEAM')}
    assert [item['rel_path'] for item in state['pending_next_batch']] == ['shop/unknown.png']
    assert {item.rel_path for item in fake.validation[0].expected_items} == {'shop/title.png', 'shop/unknown.png', 'vfx/shine.png'}
    with Image.open(io.BytesIO(base64.b64decode(fake.qa_images[0].split(',')[1]))) as image:
        assert image.size == (1024, 512)
    assert decide(client, url, 'APPROVE_AND_IMPORT').status_code == 409
    assert decide(client, url, 'AUTO_FIX_AND_RECHECK').status_code == 202
    second = wait(client, url, 'WAITING_APPROVAL', 'S7')
    assert latest(second, 'S6')['attempt'] == 2 and b'%*' in mask.read_bytes()
    source_id = latest(first, 'S6')['id']
    with client.app.state.db.read() as session:
        assert session.query(QAIssue).filter_by(stage_run_id=source_id, severity='BLOCKER').one().status == 'AUTO_FIXED'
    assert (fake.settings.db_path.parent / 'backups' / latest(second, 'S6')['id'] / mask.name).is_file()
    state = client.get(url + '/qa').json()
    assertion = {'card_id': state['approval_card']['id'], 'decided_by': '研发', 'reason': '复核可接受'}
    warning = next(item for item in state['issues'] if item['severity'] == 'WARNING')
    assert client.post(f"{url}/qa/issues/{warning['id']}/waive", json=assertion).json()['status'] == 'WAIVED'
    assert decide(client, url, 'APPROVE_AND_IMPORT', build={'build_target': 'Win64'}).status_code == 202
    wait(client, url, 'WAITING_APPROVAL', 'S9')
    card = client.get(url + '/qa').json()['approval_card']['payload_json']
    assert {item['path'] for item in card['files'] if item['commit_allowed']} == {fake.path, fake.game}
    assert card['skipped_not_in_branch'] == ['UISprite/lost.png']
    assert decide(client, url, 'APPROVE_COMMIT', paths=['unity/untracked.txt'], message='交付').status_code == 409
    assert decide(client, url, 'APPROVE_COMMIT', paths=[fake.path, fake.game], message='交付').status_code == 202
    batch = wait(client, url, 'COMPLETED', 'S10')
    assert 'r123' in batch['summary_md'] and '待下批回传：1 张' in batch['summary_md']
    assert client.post(url + '/stages/S4/rerun').status_code == 409


def test_image_blocker_rejects_and_returns_to_s5(loop_b):
    client, fake = loop_b
    url = at_s5(client, fake, workflow='ART_ONLY')
    fake.image_issues = [{'module': 'UISprite', 'rel_path': 'shop/title.png', 'code': 'IMG_SIZE_MISMATCH', 'message': '错误尺寸'}]
    assert client.post(url + '/return-ready', json={'svn_update_first': True, 'run_vlm_qa': False}).status_code == 202
    wait(client, url, 'WAITING_APPROVAL', 'S7')
    state = client.get(url + '/qa').json()
    issue = state['issues'][0]
    assert issue['severity'] == 'BLOCKER' and issue['asset_item_id']
    assert fake.validation[0].mode == 'strict' and fake.validation[0].svn_update_first and not fake.qa_images
    assert client.post(f"{url}/qa/issues/{issue['id']}/waive", json={'card_id': state['approval_card']['id'],
                       'decided_by': '研发', 'reason': '测试'}).status_code == 409
    assert decide(client, url, 'REJECT_TO_VENDOR', decision_comment='请调整尺寸').status_code == 202
    s5 = wait(client, url, 'WAITING_EXTERNAL', 'S5')
    assert '请调整尺寸' in latest(s5, 'S5')['output_payload']['rejection_list']
    assert not any(name == 'import/apply-and-build' for name, _ in fake.return_calls)


@pytest.mark.parametrize('apply_failure', [False, True])
@pytest.mark.parametrize('project_locked', [False, True])
def test_restore_image_and_merged_text_with_runner_backup(loop_b, apply_failure, project_locked):
    client, fake = loop_b
    fake.apply_failure = apply_failure
    fake.project_locked = project_locked
    url = at_s5(client, fake)
    fake.write_excel([('确定', '確定')])
    fake.write_branch('unity/pre_existing.txt', b'mine')
    fake.changes['unity/pre_existing.txt'] = 'M'
    assert client.post(url + '/return-ready', json={'text_excel_path': 'game.xlsx', 'run_vlm_qa': False}).status_code == 202
    wait(client, url, 'WAITING_APPROVAL', 'S7')
    assert decide(client, url, 'APPROVE_AND_IMPORT', build={'allow_dirty_workspace': True}).status_code == 202
    if apply_failure:
        wait(client, url, 'FAILED', 'S8')
        assert client.post(url + '/qa/recover-import').status_code == 202
    else:
        wait(client, url, 'WAITING_APPROVAL', 'S9')
        assert decide(client, url, 'APPROVE_COMMIT', paths=['unity/pre_existing.txt'], message='测试').status_code == 409
        assert decide(client, url, 'REVERT_AND_ABORT').status_code == 202
    if project_locked:
        failed = latest(wait(client, url, 'FAILED', 'S9'), 'S9')
        assert 'UNITY_PROJECT_IN_USE' in failed['error_message']
        assert failed['output_payload']['terminal_failure'] is True
        assert client.get(url + '/qa').json()['run']['input_payload']['rollback'] is True
        assert client.post(url + '/qa/resume').status_code == 409
        fake.project_locked = False
        assert client.post(url + '/qa/recover-import').status_code == 202
    batch = wait(client, url, 'WAITING_APPROVAL', 'S7')
    restored = latest(batch, 'S9')
    assert restored['output_payload']['baseline_restored']
    if project_locked:
        assert restored['attempt'] == failed['attempt'] + 1
        assert restored['input_payload'] == failed['input_payload']
        assert restored['output_payload']['runner_jobs']['revert-import']['job_id'] != (
            failed['output_payload']['runner_jobs']['revert-import']['job_id'])
    assert (fake.workspace.branch_root / fake.path).read_bytes() == b'before'
    assert (fake.workspace.branch_root / fake.game).read_bytes() == b'{}'
    assert fake.changes == {'unity/pre_existing.txt': 'M'}


def test_text_only_merges_without_image_import(loop_b):
    client, fake = loop_b
    url = at_s5(client, fake, versions={}, workflow='TEXT_ONLY')
    assert client.post(url + '/return-ready', json={'text_excel_path': '../game.xlsx'}).status_code == 422
    assert client.post(url + '/return-ready', json={}).status_code == 422
    fake.write_excel([('确定', '確定')])
    assert client.post(url + '/return-ready', json={'text_excel_path': 'game.xlsx'}).status_code == 202
    wait(client, url, 'WAITING_APPROVAL', 'S7')
    assert decide(client, url, 'APPROVE_AND_IMPORT', build={'translate_types': ['Lua']}).status_code == 409
    assert decide(client, url, 'APPROVE_AND_IMPORT').status_code == 202
    wait(client, url, 'WAITING_APPROVAL', 'S9')
    assert decide(client, url, 'APPROVE_COMMIT', paths=[fake.game], message='文本交付').status_code == 202
    wait(client, url, 'COMPLETED', 'S10')
    assert not fake.validation and not any(name == 'import/apply-and-build' for name, _ in fake.return_calls)


def test_commit_preflight_blocks_changes_made_after_review(loop_b):
    client, fake = loop_b
    url = at_s5(client, fake, workflow='ART_ONLY')
    assert client.post(url + '/return-ready', json={'run_vlm_qa': False}).status_code == 202
    wait(client, url, 'WAITING_APPROVAL', 'S7')
    assert decide(client, url, 'APPROVE_AND_IMPORT').status_code == 202
    wait(client, url, 'WAITING_APPROVAL', 'S9')
    fake.write_branch(fake.path, b'edited after review')
    assert decide(client, url, 'APPROVE_COMMIT', paths=[fake.path], message='测试').status_code == 202
    failed = wait(client, url, 'FAILED', 'S10')
    assert '审批后发生变化' in latest(failed, 'S10')['error_message']
    assert not any(name == 'svn/commit' for name, _ in fake.return_calls)


def test_external_delivery_checks_committed_hashes_and_keeps_failed_runs(loop_b):
    client, fake = loop_b
    fake.apply_failure = True
    fake.project_locked = True
    fake.workspace.module_paths['UISprite'] = 'unity/Assets/_Resource/UI/UISprite'
    fake.pictures = lambda module: ['shop/title.png']
    url = at_s5(client, fake, workflow='ART_ONLY')
    assert client.post(url + '/return-ready', json={'run_vlm_qa': False}).status_code == 202
    wait(client, url, 'WAITING_APPROVAL', 'S7')
    assert decide(client, url, 'APPROVE_AND_IMPORT').status_code == 202
    s8 = latest(wait(client, url, 'FAILED', 'S8'), 'S8')
    assert client.post(url + '/qa/recover-import').status_code == 202
    s9 = latest(wait(client, url, 'FAILED', 'S9'), 'S9')
    state = client.get(url + '/qa').json()
    assert state['external_delivery_available']
    path = 'Assets/_Resource/UI/UISprite/shop/title.png'
    source = hashlib.sha256(fake.image).hexdigest()
    atlas = 'Assets/_Resource/UI/UIAtlas/shop_f2'
    bundles = 'StreamingAssets/assetbundle/windows/ugui/uiatlas/'
    outputs = [*(atlas + suffix for suffix in ('.asset', '.png', '.png.meta', '.txt')),
               *(bundles + name for name in ('shop_f2', 'shop_f2.manifest', 'uiatlas', 'uiatlas.manifest')),
               'StreamingAssets/misc/windows/bundle_info.json']
    body = {'decided_by': '研发', 'note': '隔离验收通过', 'revision': 301, 'manifest': {
        'project_id': 'f8tw', 'batch_code': state['batch_code'], 'build_target': 'Win64',
        'source_png': path, 'source_svn_revision': 300, 'source_sha256': source,
        'files': [{'path': item, 'sha256': 'b' * 64, 'base_sha256': 'a' * 64} for item in outputs],
    }}
    fake.revision_files[300] = {path: source}
    endpoint = url + '/qa/external-delivery'
    assert client.post(endpoint, json=body).status_code == 409
    fake.revision_files[301] = dict.fromkeys(outputs, 'b' * 64)
    fake.changes['unity/' + outputs[0]] = 'M'
    assert client.post(endpoint, json=body).status_code == 409
    del fake.changes['unity/' + outputs[0]]
    assert client.post(endpoint, json=body).status_code == 201
    batch = wait(client, url, 'COMPLETED', 'S10')
    assert latest(batch, 'S8') == s8
    assert latest(batch, 'S9') == s9
    closed = latest(batch, 'S10')
    assert closed['executor_type'] == 'HUMAN'
    assert closed['output_payload']['method'] == 'EXTERNAL_DELIVERY'
    assert closed['output_payload']['revision'] == 301
    assert client.post(endpoint, json=body).status_code == 409
    assert not any(name == 'svn/commit' for name, _ in fake.return_calls)
