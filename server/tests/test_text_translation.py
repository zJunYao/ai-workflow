import asyncio
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from runner.app import schemas as runner_contract
from server.app.ai.text_translator import (
    GlossaryIndex,
    extract_untranslated_and_glossary,
    translate_incremental_texts,
    write_incremental_excel,
)
from server.app.config import QAWorkspace
from .fake_services import FakeServices
from .test_workflow_loop_a import approve, latest, wait


class FakeTextLLM:
    def __init__(self, handler):
        self.text_sdk = object()
        self.max_vlm_concurrency = 2
        self.calls = []
        self._handler = handler

    async def chat_json(self, messages, *, secrets=(), wait_for_model=False):
        self.calls.append(messages)
        return self._handler(messages, len(self.calls))


def test_extract_untranslated_and_glossary(tmp_path):
    game_json = tmp_path / 'game.json'
    game_json.write_text(
        json.dumps({
            '确定': {'String': '确定', 'Translate': 'ตกลง', 'SourceFiles': ['ui.lua']},
            '烈火剑': {'String': '烈火剑', 'Translate': 'ดาบเพลิง', 'SourceFiles': ['item.lua']},
            '仅在JSON中未译': {'String': '仅在JSON中未译', 'Translate': '', 'SourceFiles': ['cfg.lua']},
        }, ensure_ascii=False),
        encoding='utf-8',
    )

    game_xlsx = tmp_path / 'game.xlsx'
    book = Workbook()
    sheet = book.active
    sheet.title = 'Content'
    sheet.append(['确定', 'ตกลง'])
    sheet.append(['获得烈火剑 x%d', None])
    sheet.append(['<t:CC04>活动开启</t:CC04>', '   '])
    sheet.append(['获得烈火剑 x%d', ''])  # 重复空行应去重
    book.save(game_xlsx)
    book.close()

    untranslated, glossary, source_files = extract_untranslated_and_glossary(game_xlsx, game_json)
    assert untranslated == ['获得烈火剑 x%d', '<t:CC04>活动开启</t:CC04>', '仅在JSON中未译']
    assert glossary['确定'] == 'ตกลง'
    assert glossary['烈火剑'] == 'ดาบเพลิง'
    assert source_files['仅在JSON中未译'] == ['cfg.lua']

    hits = GlossaryIndex(glossary).match(['恭喜获得烈火剑，点击确定领取'])
    assert hits == [('烈火剑', 'ดาบเพลิง'), ('确定', 'ตกลง')]


def test_translate_incremental_texts_glossary_retry_and_priority(tmp_path):
    sources = [
        '点击确定领取烈火剑',
        '倒计时 %s 秒',
        '<color=#ff0000>限时特惠</color>',
        '=测试公式防注入',
    ]
    glossary = {'确定': 'ตกลง', '烈火剑': 'ดาบเพลิง'}

    def handler(messages, call_no):
        user_msg = messages[-1]['content']
        if call_no == 1:
            # 确认术语表已注入初译提示词
            assert '烈火剑 => ดาบเพลิง' in user_msg
            return {
                'items': [
                    {'id': 0, 'translation': 'กด ตกลง เพื่อรับ ดาบเพลิง'},
                    {'id': 1, 'translation': 'นับถอยหลัง วินาที'},  # 故意漏掉 %s，触发重试
                    {'id': 2, 'translation': '<color=#ff0000>โปรพิเศษ'},  # 缺少闭合标签，触发重试
                    {'id': 3, 'translation': '=ทดสอบสูตร'},
                ]
            }
        # 重试调用：修复 id=1，故意保留 id=2 损坏以验证 P0 FAILED 拦截
        assert '占位符不一致' in user_msg
        return {
            'items': [
                {'id': 1, 'translation': 'นับถอยหลัง %s วินาที'},
                {'id': 2, 'translation': '<color=#ff0000>โปรพิเศษ'},
            ]
        }

    llm = FakeTextLLM(handler)
    result = asyncio.run(translate_incremental_texts(llm, sources, 'th-TH', glossary))
    assert result['total'] == 4
    assert result['translated'] == 3
    assert result['failed'] == 1
    assert result['retried_count'] == 2
    assert result['priority_counts'] == {'P0': 1, 'P1': 1, 'P2': 2}

    by_id = {item['id']: item for item in result['items']}
    assert by_id[0]['priority'] == 'P2' and by_id[0]['status'] == 'OK'
    assert by_id[1]['priority'] == 'P1' and by_id[1]['status'] == 'OK' and by_id[1]['retried'] is True
    assert by_id[2]['priority'] == 'P0' and by_id[2]['status'] == 'FAILED'
    assert by_id[3]['status'] == 'OK'

    out_xlsx = tmp_path / 'out' / 'game.xlsx'
    written = write_incremental_excel(out_xlsx, result['items'])
    assert written == 3  # 失败的 id=2 不得写入 Excel

    wb = load_workbook(out_xlsx, data_only=False)
    rows = [(r[0].value, r[1].value, r[0].data_type, r[1].data_type) for r in wb.active.iter_rows(min_col=1, max_col=2)]
    wb.close()
    assert len(rows) == 3
    assert not any(src == '<color=#ff0000>限时特惠</color>' for src, *_ in rows)
    formula_row = [r for r in rows if r[0] == '=测试公式防注入'][0]
    assert formula_row[2] == 's' and formula_row[3] == 's'


def test_translate_auto_compression_retry_and_safe_fallback():
    sources = [
        '金阙圣龙',
        '获得金币 %d 个',
        '确定',
    ]

    def handler(messages, call_no):
        sys_msg = messages[0]['content']
        if call_no == 1:
            assert '第一步【直译保语义】' in sys_msg and '第二步【UI 精简压缩】' in sys_msg
            return {
                'items': [
                    {'id': 0, 'translation': 'มังกรศักดิ์สิทธิ์แห่งตำหนักทอง'},  # 3.62x 超长 -> 应触发精简
                    {'id': 1, 'translation': 'คุณจะได้รับเหรียญทองจำนวนมากถึง %d เหรียญ'},  # 偏长 -> 应触发精简
                    {'id': 2, 'translation': 'ตกลง'},  # 短且精炼 -> 不触发精简
                ]
            }
        assert '二次精简压缩' in sys_msg
        return {
            'items': [
                {'id': 0, 'translation': 'มังกรทองศักดิ์สิทธิ์'},  # 合法且显著更短 -> 采纳
                {'id': 1, 'translation': 'รับทอง เหรียญ'},  # 漏掉 %d 破红线 -> 必须安全回退原译文
            ]
        }

    llm = FakeTextLLM(handler)
    result = asyncio.run(translate_incremental_texts(llm, sources, 'th-TH', {}))
    assert len(llm.calls) == 2
    assert result['compressed_count'] == 1
    by_id = {item['id']: item for item in result['items']}
    assert by_id[0]['translation'] == 'มังกรทองศักดิ์สิทธิ์'
    assert by_id[0]['compressed'] is True
    assert '经二次精简压缩' in by_id[0]['reasons']
    # id=1 压缩破红线，安全保留原译文
    assert by_id[1]['translation'] == 'คุณจะได้รับเหรียญทองจำนวนมากถึง %d เหรียญ'
    assert by_id[1]['compressed'] is False
    # id=2 本身精简，未触发压缩
    assert by_id[2]['translation'] == 'ตกลง' and by_id[2]['compressed'] is False


class AutoTextServices(FakeServices):
    contracts = {
        'svn/status': runner_contract.StatusRequest,
        'translate/merge-excel': runner_contract.MergeExcelRequest,
        'translate/apply': runner_contract.TranslateApplyRequest,
        'svn/commit': runner_contract.CommitRequest,
    }

    def __init__(self, path: Path):
        super().__init__(path)
        self.settings.llm.copilot_enabled = True
        self.settings.llm.text_model = 'fake-text-model'
        self.workspace = QAWorkspace(
            art_root=path.parent / 'art',
            branch_root=path.parent / 'branch',
            unity_path='unity',
            status_paths=['output/lua', 'output/server'],
            module_paths={},
        )
        self.settings.qa_workspaces = {'f8th': self.workspace}
        self.workspace.art_root.mkdir(parents=True, exist_ok=True)
        self.game_rel = 'unity/Translated/Scripts/game.json'
        self.versions_rel = 'unity/Translated/Scripts/versions.json'
        self.excel_rel = 'unity/Translated/Scripts/game.xlsx'
        self.changes: dict[str, str] = {}
        self.calls: list[tuple[str, dict]] = []
        self.export_rows: list[tuple[str, str | None]] = [('确定', 'ตกลง'), ('新增活动 %d 天', None)]
        self.llm_reply_mode = 'ok'

    def write_branch(self, rel: str, data: bytes):
        target = self.workspace.branch_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def _write_exported_files(self):
        game_data = {
            src: {'String': src, 'Translate': dst or '', 'SourceFiles': ['activity.lua']}
            for src, dst in self.export_rows
        }
        self.write_branch(self.game_rel, json.dumps(game_data, ensure_ascii=False).encode('utf-8'))
        self.write_branch(self.versions_rel, json.dumps({'Lua': 421846}).encode('utf-8'))
        wb = Workbook()
        wb.active.title = 'Content'
        for src, dst in self.export_rows:
            wb.active.append([src, dst])
        excel_file = self.workspace.branch_root / self.excel_rel
        excel_file.parent.mkdir(parents=True, exist_ok=True)
        wb.save(excel_file)
        wb.close()
        # 模拟真实 TRANSLATE_EXPORT：导出后 game.json 和 versions.json 在分支中处于 M 状态
        self.changes[self.game_rel] = 'M'
        self.changes[self.versions_rel] = 'M'

    def runner(self, request):
        operation = request.url.path.removeprefix('/api/v1/')
        if operation == 'translate/export':
            self._write_exported_files()
            key = request.headers['Idempotency-Key']
            job_id = f'{len(self.jobs) + 1:032x}'
            self.keys[key] = job_id
            self.jobs[job_id] = {
                'status': 'SUCCEEDED',
                'result': {'excel_path': str(self.workspace.branch_root / self.excel_rel), 'incremental_count': len(self.export_rows)},
            }
            return httpx.Response(202, json={'job_id': job_id, 'status': 'QUEUED'})
        if operation not in self.contracts:
            return super().runner(request)
        body = self.contracts[operation].model_validate_json(request.content)
        self.calls.append((operation, body.model_dump()))
        if operation == 'svn/status':
            return httpx.Response(200, json=[
                {'path': path, 'status': code, 'item': 'modified' if code == 'M' else 'added',
                 'properties': 'none', 'tree_conflicted': False}
                for path, code in self.changes.items()
                if any(path == prefix or path.startswith(prefix + '/') for prefix in body.target_paths)
            ])
        key = request.headers['Idempotency-Key']
        if key in self.keys:
            return httpx.Response(202, json={'job_id': self.keys[key], 'status': 'QUEUED'})
        job_id = f'{len(self.jobs) + 1:032x}'
        self.keys[key] = job_id
        if operation == 'translate/merge-excel':
            target = self.workspace.branch_root / self.game_rel
            data = json.loads(target.read_text(encoding='utf-8'))
            wb = load_workbook(self.workspace.art_root / body.excel_path, read_only=True, data_only=True)
            updated = 0
            for src_cell, dst_cell in wb.active.iter_rows(min_col=1, max_col=2):
                if src_cell.value and dst_cell.value:
                    data[str(src_cell.value)] = {'String': str(src_cell.value), 'Translate': str(dst_cell.value), 'SourceFiles': ['activity.lua']}
                    updated += 1
            wb.close()
            target.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
            self.changes[self.game_rel] = 'M'
            result = {'added': 0, 'updated': updated, 'unchanged': 0, 'game_json_path': str(target), 'backup_path': 'bak'}
        elif operation == 'translate/apply':
            self.write_branch('output/lua/lang_th.lua', b'-- translated lua')
            self.changes['output/lua/lang_th.lua'] = 'M'
            result = {'translate_types': body.translate_types, 'unity': [{'action': 'TRANSLATE_APPLY', 'success': True}]}
        elif operation == 'svn/commit':
            for committed in body.paths:
                self.changes.pop(committed, None)
            self._next_rev = getattr(self, '_next_rev', 421900)
            rev = self._next_rev
            self._next_rev += 1
            result = {'revision': rev, 'paths': list(body.paths)}
        else:
            raise AssertionError(operation)
        self.jobs[job_id] = {'status': 'SUCCEEDED', 'result': result}
        return httpx.Response(202, json={'job_id': job_id, 'status': 'QUEUED'})

    def vlm(self, request):
        body = json.loads(request.content)
        if self.llm_reply_mode == 'broken':
            content = json.dumps({'items': [{'id': 0, 'translation': 'กิจกรรมใหม่ วัน'}]}, ensure_ascii=False)
        else:
            content = json.dumps({'items': [{'id': 0, 'translation': 'กิจกรรมใหม่ %d วัน'}]}, ensure_ascii=False)
        return httpx.Response(200, json={'choices': [{'message': {'content': content}}]})


@pytest.fixture
def auto_text_env(tmp_path):
    services = AutoTextServices(tmp_path / 'auto_text.sqlite3')
    with TestClient(services.app()) as client:
        yield client, services


def test_auto_text_only_pipeline_end_to_end_with_apply_and_commit(auto_text_env):
    client, services = auto_text_env
    created = client.post('/api/batches', json={
        'project_id': 'f8th',
        'version_ranges_json': {},
        'workflow_type': 'TEXT_ONLY',
        'created_by': 'Yao',
        'auto_translate': True,
        'auto_commit_text': True,
        'translate_types_json': ['Lua', 'Server'],
    })
    assert created.status_code == 201, created.text
    batch = created.json()
    url = f"/api/batches/{batch['id']}"
    assert approve(client, batch).status_code == 202

    done = wait(client, url, 'COMPLETED', 'S10')
    s2 = latest(done, 'S2')
    tr = s2['output_payload']['text_translation']
    assert tr['total'] == 1 and tr['translated'] == 1 and tr['failed'] == 0
    assert tr['excel_rel_path'] == f"{batch['batch_code']}/game.xlsx"

    ops = [op for op, _ in services.calls]
    assert 'translate/merge-excel' in ops
    assert 'translate/apply' in ops
    assert 'svn/commit' in ops

    commit_payloads = [payload for op, payload in services.calls if op == 'svn/commit']
    assert len(commit_payloads) == 2
    assert set(commit_payloads[0]['paths']) == {
        'unity/Translated/Scripts/game.json',
        'unity/Translated/Scripts/versions.json',
    }
    assert '[Scripts]' in commit_payloads[0]['message']
    assert commit_payloads[1]['paths'] == ['output/lua/lang_th.lua']
    assert '[Lua]' in commit_payloads[1]['message']
    assert 'Scripts: r421900' in done['summary_md'] and 'Lua: r421901' in done['summary_md']


def test_auto_text_only_zero_new_completes_without_commit(auto_text_env):
    client, services = auto_text_env
    services.export_rows = [('确定', 'ตกลง'), ('取消', 'ยกเลิก')]
    created = client.post('/api/batches', json={
        'project_id': 'f8th',
        'version_ranges_json': {},
        'workflow_type': 'TEXT_ONLY',
        'created_by': 'Yao',
        'auto_translate': True,
        'auto_commit_text': True,
    }).json()
    url = f"/api/batches/{created['id']}"
    assert approve(client, created).status_code == 202
    done = wait(client, url, 'COMPLETED', 'S3')
    assert '0' in done['summary_md']
    assert not any(op == 'svn/commit' for op, _ in services.calls)


def test_auto_text_only_pauses_when_translation_fails_redline(auto_text_env):
    client, services = auto_text_env
    services.llm_reply_mode = 'broken'
    created = client.post('/api/batches', json={
        'project_id': 'f8th',
        'version_ranges_json': {},
        'workflow_type': 'TEXT_ONLY',
        'created_by': 'Yao',
        'auto_translate': True,
        'auto_commit_text': True,
    }).json()
    url = f"/api/batches/{created['id']}"
    assert approve(client, created).status_code == 202
    # 唯一一条文本占位符损坏且重试仍失败 -> 0 条成功 -> 安全停在 S5，绝不提交
    stopped = wait(client, url, 'WAITING_EXTERNAL', 'S5')
    tr = latest(stopped, 'S2')['output_payload']['text_translation']
    assert tr['failed'] == 1 and tr['translated'] == 0 and tr['excel_rel_path'] is None
    assert not any(op == 'svn/commit' for op, _ in services.calls)


def test_on_demand_ai_translate_from_existing_text_batch(auto_text_env):
    client, services = auto_text_env
    created = client.post('/api/batches', json={
        'project_id': 'f8th',
        'version_ranges_json': {},
        'workflow_type': 'TEXT_ONLY',
        'created_by': 'Yao',
        'auto_translate': False,
    }).json()
    url = f"/api/batches/{created['id']}"
    assert approve(client, created).status_code == 202
    wait(client, url, 'WAITING_APPROVAL', 'S3')

    # 在旧批次上点击一键 AI 自动翻译（关闭自动提交 -> 停在 S7 待人工核对）
    trigger = client.post(url + '/ai-translate', json={'auto_commit_text': False})
    assert trigger.status_code == 202, trigger.text
    at_s7 = wait(client, url, 'WAITING_APPROVAL', 'S7')
    tr = latest(at_s7, 'S2')['output_payload']['text_translation']
    assert tr['translated'] == 1 and tr['failed'] == 0
    assert not any(op == 'svn/commit' for op, _ in services.calls)


def test_retranslate_completed_batch_all_and_verbose_only(auto_text_env):
    client, services = auto_text_env
    created = client.post('/api/batches', json={
        'project_id': 'f8th',
        'version_ranges_json': {},
        'workflow_type': 'TEXT_ONLY',
        'created_by': 'Yao',
        'auto_translate': True,
        'auto_commit_text': True,
        'translate_types_json': ['Lua'],
    }).json()
    url = f"/api/batches/{created['id']}"
    assert approve(client, created).status_code == 202
    wait(client, url, 'COMPLETED', 'S10')

    # 已完成的批次可直接一键整批重翻（排除自身旧译文干扰并重新覆盖写入 game.json 与提交）
    re_res = client.post(url + '/ai-translate', json={'retranslate_mode': 'all', 'auto_commit_text': False})
    assert re_res.status_code == 202, re_res.text
    assert re_res.json()['count'] == 1
    at_s7 = wait(client, url, 'WAITING_APPROVAL', 'S7')
    s2 = latest(at_s7, 'S2')
    assert s2['attempt'] == 2
    assert s2['output_payload']['text_translation']['translated'] == 1

    # 译文长度未超标时，仅重翻偏长条目应友好提示 409
    verbose_res = client.post(url + '/ai-translate', json={'retranslate_mode': 'verbose_only', 'auto_commit_text': False})
    assert verbose_res.status_code == 409
    assert '精简宽度' in verbose_res.json()['detail']
