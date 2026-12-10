import io
import json
from hashlib import md5

import httpx
import yaml
from PIL import Image

from server.app.config import ROOT, LLMSettings, RunnerSettings, Settings
from server.app.main import create_app
from server.app.workflow.merge_catalog import CATALOG_BY_NAME


def png(width=1200, height=600, color=(0, 90, 80, 190)):
    stream = io.BytesIO()
    Image.new('RGBA', (width, height), color).save(stream, format='PNG')
    return stream.getvalue()


class FakeServices:
    token = 'mock-runner-token-for-tests'

    def __init__(self, path):
        data = yaml.safe_load((ROOT / 'configs/server.example.yaml').read_text(encoding='utf-8'))
        # 测试项目独立于部署示例；使用模拟工作副本和平台目录，不读取本机部署配置。
        modules = [{**module, 'relative_path': CATALOG_BY_NAME[module['name']]['module_rel_path']
                    if module['name'] != 'Texture' else 'editor/x3d_project/Texture'}
                   for module in data['projects'][0]['export_modules_json']]
        data['projects'] = [dict(id=project, name=project, target_lang=language,
            trunk_local_root=str(path.parent / 'trunk'), branch_local_root=str(path.parent / project),
            art_export_root=str(path.parent / 'art' / project), export_modules_json=modules)
            for project, language in [('f8tw', 'zh-TW'), ('f8vn', 'vi-VN'), ('f8th', 'th-TH'), ('f8b', 'en')]]
        self.settings = Settings.model_validate(data)
        self.settings.db_path = path
        self.settings.runner = RunnerSettings(base_url='http://runner.test', token=self.token, timeout_seconds=20)
        self.settings.llm = LLMSettings(vlm_enabled=True, base_url='http://vlm.test/v1', vlm_model='mock')
        self.image = png()
        self.image_size = (1200, 600)
        self.other_images = {}
        self.jobs = {}
        self.keys = {}
        self.calls = []
        self.preview_queries = []
        self.vlm_requests = []
        self.removed = set()
        self.fail_next = None

    def app(self):
        return create_app(self.settings, runner_transport=httpx.MockTransport(self.runner),
                          llm_transport=httpx.MockTransport(self.vlm))

    @staticmethod
    def pictures(module):
        return {'UISprite': ['shop/title.png', 'shop/logo.png', 'shop/unknown.png'],
                 'UITexture': ['offer/banner.png'], 'Texture': ['vfx/shine.png']}[module]

    def picture_bytes(self, path):
        if path == 'shop/title.png':
            return self.image
        if path not in self.other_images:
            shade = len(self.other_images) + 1
            self.other_images[path] = png(*self.image_size, color=(shade, 90, 80, 190))
        return self.other_images[path]

    def runner(self, request):
        path = request.url.path
        if path == '/health':
            return httpx.Response(200, json={'status': 'ok', 'projects': {'f8tw': {
                'trunk_locked': False, 'branch_locked': False, 'art_export_locked': False}}})
        assert request.headers['X-Runner-Token'] == self.token
        if path == '/api/v1/svn/log':
            assert set(json.loads(request.content)) == {'project_id', 'repo_side', 'rel_path', 'limit'}
            return httpx.Response(200, json=[{'rev': 100, 'author': '测试', 'date': '2026-12-03', 'message': '更新图片'}])
        if path == '/api/v1/files/preview':
            params = dict(request.url.params)
            self.preview_queries.append(params)
            assert set(params) == {'project_id', 'batch_code', 'module', 'rel_path', 'thumb'}
            if (params['module'], params['rel_path']) in self.removed:
                return httpx.Response(404, json={'error': {'code': 'NOT_FOUND', 'message': '图片不存在'}})
            return httpx.Response(200, content=self.picture_bytes(params['rel_path']),
                                  headers={'Content-Type': 'image/png', 'X-Runner-Token': self.token})
        if path.startswith('/api/v1/jobs/'):
            job_id = path.split('/')[4]
            if path.endswith('/logs'):
                cursor = int(request.headers['Last-Event-ID'])
                events = f'id: 10\r\nevent: log\r\ndata: Runner 执行日志\r\n\r\n' if cursor < 10 else ''
                return httpx.Response(200, text=events + 'event: done\r\ndata: {}\r\n\r\n',
                                      headers={'Content-Type': 'text/event-stream'})
            return httpx.Response(200, json=self.jobs[job_id])
        assert request.method == 'POST'
        data = json.loads(request.content)
        key = request.headers['Idempotency-Key']
        if key in self.keys:
            return httpx.Response(202, json={'job_id': self.keys[key], 'status': 'QUEUED'})
        job_id = f'{len(self.jobs) + 1:032x}'
        self.keys[key] = job_id
        self.calls.append((path, data, key))
        if self.fail_next == path:
            self.fail_next = None
            self.jobs[job_id] = {'status': 'FAILED', 'error': {'code': 'MOCK_FAILED', 'message': '模拟任务失败'}}
            return httpx.Response(202, json={'job_id': job_id, 'status': 'QUEUED'})
        if path == '/api/v1/export/images':
            assert set(data) == {'project_id', 'run_ocr', 'modules'} and isinstance(data['run_ocr'], bool)
            versions = [int(entry['version_range']) for entry in data['modules']]
            batch = f'UI{min(versions)}-{max(versions)}'
            root = 'D:/mock/' + batch
            result = {'batch_code': batch, 'batch_path': root, 'version_path': root + '/version.json', 'modules': []}
            for module in data['modules']:
                assert set(module) == {'name', 'version_range'}
                name = module['name']
                files = []
                for path in self.pictures(name):
                    image = self.picture_bytes(path)
                    files.append({'rel_path': path, 'source_rel_path': f'source/{path}',
                                  'width': self.image_size[0], 'height': self.image_size[1],
                                  'size_bytes': len(image), 'md5': md5(image, usedforsecurity=False).hexdigest(),
                                  'ocr_text': 'OCR 活动' if data['run_ocr'] and path.endswith(('title.png', 'banner.png')) else ''})
                result['modules'].append({'name': name, 'excel_path': f'{root}/{name}.xlsx' if data['run_ocr'] else None, 'files': files})
        elif path == '/api/v1/translate/export':
            assert set(data) == {'project_id'}
            result = {'excel_path': 'D:/mock/game.xlsx', 'exclude': {}}
        else:
            assert path == '/api/v1/filter/package'
            assert set(data) == {'project_id', 'batch_code', 'module_name', 'keep_items', 'generate_zip'}
            assert data['generate_zip'] is True
            name = data['module_name']
            keep = set()
            for item in data['keep_items']:
                assert set(item) == {'rel_path', 'final_text', 'highlight_hint'}
                assert (name, item['rel_path']) not in self.removed
                keep.add(item['rel_path'])
            self.removed.update((name, path) for path in self.pictures(name) if path not in keep)
            root = f"D:/mock/{data['batch_code']}/{name}"
            result = {'excel_path': root + '.xlsx', 'zip_path': root + '.zip'}
        self.jobs[job_id] = {'status': 'SUCCEEDED', 'result': result}
        return httpx.Response(202, json={'job_id': job_id, 'status': 'QUEUED'})

    def vlm(self, request):
        assert request.url.path == '/v1/chat/completions'
        body = json.loads(request.content)
        user = body['messages'][-1]['content']
        info = json.loads(user[0]['text'])
        self.vlm_requests.append((info, user[1]['image_url']['url']))
        path = info['path']
        if path.endswith('unknown.png'):
            content = '非 JSON'
        else:
            logo = path.endswith('logo.png')
            content = json.dumps({'has_text': not logo, 'corrected_text': '' if logo else '活动标题',
                'category': 'NO_TEXT_DROP' if logo else 'NEED_TRANSLATE', 'confidence': .98,
                'highlight_hint': '标题', 'is_effect_risk': False, 'reason': '模拟分类'})
        response = {'id': 'mock', 'object': 'chat.completion', 'model': 'mock', 'created': 1,
                    'choices': [{'index': 0, 'finish_reason': 'stop', 'message': {'role': 'assistant', 'content': content}}]}
        return httpx.Response(200, json=response)
