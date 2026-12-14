import asyncio
import hashlib
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook
from PIL import Image

from runner.app.adapters import unity_batch
from runner.app.adapters.svn_cli import SvnCli
from runner.app.config import Settings, read_json, write_json
from runner.app.lock import DirectoryLocks
from runner.app.main import create_app
from runner.app.schemas import RunnerError

AUTH = {'X-Runner-Token': 'local-test-only'}
UNITY_REL = 'trunk/config/3dclient'
SPRITES = f'{UNITY_REL}/Assets/_Resource/UI/UISprite'


def configuration(tmp_path, svn_exe=sys.executable):
    return Settings.model_validate({'runner': {'token': AUTH['X-Runner-Token'], 'data_dir': tmp_path / 'data',
        'defaults': {'svn_exe': svn_exe, 'unity_exe': sys.executable, 'ite_exe': sys.executable}},
        'projects': {'test': {'name': '测试','target_lang': 'zh-TW', 'trunk_local_root': tmp_path / 'trunk-copy',
            'branch_local_root': tmp_path / 'branch-copy', 'art_export_root': tmp_path / 'art',
            'export_modules': [{'name': 'UISprite', 'relative_path': SPRITES, 'auto_create_atlas': True,
                                'auto_packing': True, 'packing_type': 'UIAtlas'}]}}})


def job(client, response, status='SUCCEEDED'):
    assert response.status_code == 202, response.text
    job_id = response.json()['job_id']
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        result = client.get(f'/api/v1/jobs/{job_id}').json()
        if result['status'] in ('FAILED', 'SUCCEEDED'):
            assert result['status'] == status, result
            return result
        time.sleep(0.02)
    pytest.fail(f'任务未按时结束：{job_id}')


def test_health_auth_path_and_docs(tmp_path):
    with TestClient(create_app(configuration(tmp_path))) as client:
        assert client.get('/health').json()['status'] == 'ok'
        assert client.get('/docs').text.count('跳至接口文档') == 1
        assert client.get('/api/v1/jobs/' + '0' * 32).status_code == 401
        assert '/api/v1/jobs/{job_id}/logs' in client.get('/openapi.json').json()['paths']
        response = client.get('/api/v1/files/preview', headers=AUTH, params={
            'project_id': 'test', 'batch_code': 'UI1-2', 'module': 'UISprite', 'rel_path': r'..\外部.png'})
        assert response.status_code == 400 and response.json()['error']['code'] == 'INVALID_PATH'


def test_read_only_scan_metadata_and_allowlist(tmp_path):
    settings = configuration(tmp_path)
    project = settings.project('test')
    root = project.trunk_local_root / 'art'
    root.mkdir(parents=True)
    picture = root / 'HD.PNG'
    Image.new('RGB', (13, 7)).save(picture)
    (root / 'sample.jpg').write_bytes(b'sample')
    (root / 'ignored.txt').write_bytes(b'ignored')
    for folder in ('.git', '.svn'):
        (root / folder).mkdir()
        (root / folder / 'hidden.png').write_bytes(b'hidden')
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'outside.png').write_bytes(b'outside')
    linked = False
    if sys.platform == 'win32':
        result = subprocess.run(['cmd', '/c', 'mklink', '/J', str(root / 'linked'), str(outside)], capture_output=True)
        linked = result.returncode == 0
    else:
        (root / 'linked').symlink_to(outside, target_is_directory=True)
        linked = True

    body = {'project_id': 'test', 'repo_side': 'trunk', 'rel_path': 'art', 'pattern': '*.png,*.jpg',
            'max_results': 1, 'inspect_image_size': True}
    with TestClient(create_app(settings)) as client:
        assert client.post('/api/v1/files/scan', json=body).status_code == 401
        response = client.post('/api/v1/files/scan', headers=AUTH, json=body)
        assert response.status_code == 200, response.text
        data = response.json()
        assert data['root_rel_path'] == 'art' and data['total_matched'] == 2 and data['truncated']
        assert len(data['files']) == 1
        item = data['files'][0]
        assert (item['rel_path'], item['size_bytes'], item['width'], item['height']) == ('HD.PNG', picture.stat().st_size, 13, 7)
        assert item['mtime'].endswith('+00:00')
        paths = ['../outside', str(outside), 'art/.svn', 'art/.git', 'art/../art']
        if linked:
            paths.append('art/linked')
        for path in paths:
            rejected = client.post('/api/v1/files/scan', headers=AUTH, json={**body, 'rel_path': path})
            assert rejected.status_code == 400 and rejected.json()['error']['code'] == 'INVALID_PATH', path
        assert client.post('/api/v1/files/scan', headers=AUTH, json={**body, 'repo_side': 'branch'}).status_code == 404


def test_merge_excel_backups_and_job_restart(tmp_path):
    settings = configuration(tmp_path)
    project = settings.project('test')
    project.art_export_root.mkdir()
    project.scripts.mkdir(parents=True)
    game = project.scripts / 'game.json'
    original = {'原文': {'String': '原文', 'Translate': '旧', 'SourceFiles': ['$Lua$/文件.lua']}}
    write_json(game, original)
    excel = project.art_export_root / '回传.xlsx'
    workbook = Workbook()
    for row in [('原文', '译文'), ('原文', '新'), ('新原文', '新译文')]:
        workbook.active.append(row)
    workbook.save(excel)
    workbook.close()
    body = {'project_id': 'test', 'excel_path': '回传.xlsx'}
    with TestClient(create_app(settings), headers=AUTH) as client:
        headers = {'Idempotency-Key': 'sample-key'}
        response = client.post('/api/v1/translate/merge-excel', json=body, headers=headers)
        result = job(client, response)
        job_id = result['job_id']
        assert result['result']['added'] == result['result']['updated'] == 1
        assert read_json(Path(result['result']['backup_path'])) == original
        assert read_json(game)['原文']['SourceFiles'] == ['$Lua$/文件.lua']
        assert client.post('/api/v1/translate/merge-excel', json=body, headers=headers).json()['job_id'] == job_id
        assert client.post('/api/v1/translate/merge-excel', json={**body, 'excel_path': '其他.xlsx'}, headers=headers).status_code == 409
        sse = client.get(f'/api/v1/jobs/{job_id}/logs')
        assert 'event: log' in sse.text and 'event: done' in sse.text
        last_id = [line.split(': ')[1] for line in sse.text.splitlines() if line.startswith('id: ')][-1]
        replay = client.get(f'/api/v1/jobs/{job_id}/logs', headers={'Last-Event-ID': last_id})
        assert 'event: log' not in replay.text and 'event: done' in replay.text
    with TestClient(create_app(settings), headers=AUTH) as client:
        assert client.get(f'/api/v1/jobs/{job_id}').json()['status'] == 'SUCCEEDED'
        assert client.post('/api/v1/translate/merge-excel', json=body, headers=headers).json()['job_id'] == job_id


def test_directory_and_unity_locks(tmp_path):
    async def run():
        locks = DirectoryLocks(1)
        async with locks.hold(tmp_path), locks.unity():
            assert locks.locked(tmp_path / 'nested') and locks.unity_in_use == 1
            entered = asyncio.Event()

            async def nested():
                async with locks.hold(tmp_path / 'nested'):
                    entered.set()

            task = asyncio.create_task(nested())
            await asyncio.sleep(0)
            assert not entered.is_set()
        await task
        assert entered.is_set() and not locks.locked(tmp_path)
    asyncio.run(run())


SVN, SVNADMIN = shutil.which('svn'), shutil.which('svnadmin')


@pytest.mark.skipif(not SVN or not SVNADMIN, reason='需要本机 svn 和 svnadmin')
def test_local_svn_export_filter_validate_import_revert_and_commit(tmp_path, monkeypatch):
    settings = configuration(tmp_path, SVN)
    project = settings.project('test')
    repository = tmp_path / 'repo'
    subprocess.run([SVNADMIN, 'create', str(repository)], check=True)

    def svn(command, *args):
        return subprocess.run([SVN, command, '--non-interactive', '--trust-server-cert', *map(str, args)],
                              check=True, capture_output=True)

    trunk = project.trunk_local_root
    branch = project.branch_local_root
    svn('checkout', repository.as_uri(), trunk)
    root = trunk / SPRITES / '图集'
    root.mkdir(parents=True)
    picture = root / '图 @ 1.png'
    deleted = root / '将删除.png'
    drop = root / '移除.png'
    for path in (picture, deleted, drop):
        Image.new('RGB', (8, 8), 'red').save(path)
    entry = trunk / UNITY_REL / unity_batch.ENTRY
    entry.parent.mkdir(parents=True)
    entry.write_text('// 测试入口占位', encoding='utf-8')
    svn('add', trunk / 'trunk')
    svn('commit', trunk, '-m', '初始图片')
    svn('checkout', repository.as_uri(), branch)
    svn('delete', deleted)
    Image.new('RGB', (8, 8), 'blue').save(picture)
    outside = trunk / 'trunk' / '外部图.png'
    Image.new('RGB', (8, 8), 'red').save(outside)
    svn('add', outside)
    svn('commit', trunk, '-m', '修改图片')

    def build(exe, unity, target, job_id, action, params, directory, timeout, log):
        assert target == 'Android' and action == 'REBUILD_ATLAS_AND_BUNDLE'
        assert params['atlas_sprite_dirs'] == ['Assets/_Resource/UI/UISprite/图集']
        assert params['bundle_ui_atlas']
        (unity / 'generated.txt').write_text('构建产物', encoding='utf-8')
        log('Unity 模拟运行：图集已构建')
        return {'job_id': job_id, 'success': True}

    monkeypatch.setattr(unity_batch, 'run_unity', build)
    with TestClient(create_app(settings), headers=AUTH) as client:
        def post(url, **payload):
            return client.post('/api/v1/' + url, json={'project_id': 'test', **payload})

        logs = post('svn/log', repo_side='trunk', rel_path=SPRITES, limit=500).json()
        assert [entry['rev'] for entry in logs] == [2, 1]
        assert set(logs[0]) == {'rev', 'author', 'date', 'message'}
        detailed = post('svn/log', repo_side='trunk', rel_path=SPRITES, verbose=True,
                        path_filter='* @ 1.PNG', keyword='修改').json()
        assert [entry['rev'] for entry in detailed] == [2]
        assert detailed[0]['changed_paths'] == [{'action': 'M', 'path': f'/{SPRITES}/图集/图 @ 1.png'}]
        assert post('svn/log', repo_side='trunk', rel_path=SPRITES, keyword='外部图').json() == []
        keyword_only = post('svn/log', repo_side='trunk', rel_path=SPRITES, keyword='将删除.PNG').json()
        assert [entry['rev'] for entry in keyword_only] == [2, 1]
        assert 'changed_paths' not in keyword_only[0]
        assert post('svn/log', repo_side='trunk', rel_path=SPRITES, verbose=True, limit=201).status_code == 422
        evidence_path = picture.relative_to(trunk / UNITY_REL).as_posix()
        verified = post('svn/revision-files', revision=2, paths=[evidence_path])
        assert verified.status_code == 200
        assert verified.json() == [{'path': evidence_path, 'sha256': hashlib.sha256(picture.read_bytes()).hexdigest()}]
        assert post('svn/revision-files', revision=1, paths=[evidence_path]).status_code == 409
        assert post('svn/revision-files', revision=2, paths=['../图.png']).status_code == 400
        export_request = {'modules': [{'name': 'UISprite', 'version_range': '1-2'}]}
        exported = job(client, post('export/images', **export_request))['result']
        batch_code = exported['batch_code']
        assert batch_code == 'UI1-2'
        assert read_json(Path(exported['version_path'])) == {'VersionDic': {'UISprite': '1-2'}}
        files = exported['modules'][0]['files']
        assert {entry['rel_path'] for entry in files} == {'图集/图 @ 1.png', '图集/移除.png'}
        retained = next(entry for entry in files if '@' in entry['rel_path'])
        rel = retained['rel_path']
        filtered = job(client, post('filter/package', batch_code=batch_code, module_name='UISprite',
                                    keep_items=[{'rel_path': rel}], generate_zip=True))['result']
        assert filtered['removed'] == 1 and Path(filtered['zip_path']).is_file()
        batch = Path(exported['batch_path'])
        art = batch / 'UISprite' / rel
        Image.new('RGB', (8, 8), 'green').save(art)
        Path(exported['version_path']).unlink()  # 模拟清单已落盘、兼容版索引尚未写入。
        assert job(client, post('export/images', **export_request))['result'] == exported
        assert read_json(Path(exported['version_path'])) == {'VersionDic': {'UISprite': '1-2'}}
        preview = client.get('/api/v1/files/preview', params={'project_id': 'test', 'batch_code': batch_code,
                            'module': 'UISprite', 'rel_path': rel, 'thumb': True})
        assert preview.headers['content-type'] == 'image/png'
        expected = {'module': 'UISprite', 'rel_path': rel, 'width': 8, 'height': 8, 'src_md5': retained['md5']}
        result = post('validate/returned-images', batch_code=batch_code, mode='partial', expected_items=[expected]).json()
        assert result['valid'] and result['checked'] == 1
        fixture = job(client, post('import/apply-and-build', batch_code=batch_code, mode='partial',
                                  modules=['UISprite'], build_target='Android'))['result']
        branch_image = branch / SPRITES / rel
        assert fixture['applied_files'] == [f'{SPRITES}/{rel}']
        assert branch_image.read_bytes() == art.read_bytes()
        assert {'M', '?'} == {entry['status'] for entry in post('svn/status', target_paths=[UNITY_REL]).json()}
        job(client, post('import/revert', backup_id=fixture['backup_id']))
        assert post('svn/status', target_paths=[UNITY_REL]).json() == []
        assert branch_image.read_bytes() == picture.read_bytes()

        Image.new('RGB', (8, 8), 'white').save(branch_image)
        other = branch / SPRITES / '图集/移除.png'
        Image.new('RGB', (8, 8), 'black').save(other)
        originals = (branch_image.read_bytes(), other.read_bytes())
        dirty_request = {'batch_code': batch_code, 'mode': 'partial', 'modules': ['UISprite'],
                         'build_target': 'Android'}
        blocked = job(client, post('import/apply-and-build', **dirty_request), 'FAILED')
        assert blocked['error']['code'] == 'DIRTY_WORKING_COPY'
        dirty_import = job(client, post('import/apply-and-build', **dirty_request, allow_dirty_workspace=True))['result']
        job(client, post('import/revert', backup_id=dirty_import['backup_id']))
        assert (branch_image.read_bytes(), other.read_bytes()) == originals
        job(client, post('svn/commit', paths=[f'{SPRITES}/{rel}'], message='只提交选中的图片'))
        assert [row['path'] for row in post('svn/status', target_paths=[UNITY_REL]).json()] == [f'{SPRITES}/图集/移除.png']

        deleted_dir = branch / SPRITES / '图集'
        svn('delete', '--force', deleted_dir)
        rejected = job(client, post('svn/commit', paths=[f'{SPRITES}/图集'], message='不能提交目录'), 'FAILED')
        assert rejected['error']['code'] == 'COMMIT_FILE_REQUIRED'


def test_unity_preflight_error_codes(tmp_path, monkeypatch):
    with pytest.raises(RunnerError) as missing:
        unity_batch.preflight(tmp_path, sys.executable)
    assert missing.value.info.code == 'UNITY_ASSETS_MISSING'

    (tmp_path / 'Assets').mkdir()
    unity_batch.preflight(tmp_path, sys.executable)
    monkeypatch.setattr(unity_batch, 'TEMPLATE', tmp_path / 'missing.cs')
    with pytest.raises(RunnerError) as missing_template:
        unity_batch.preflight(tmp_path, sys.executable)
    assert missing_template.value.info.code == 'HEADLESS_ENTRY_MISSING'

    lock = tmp_path / 'Temp/UnityLockfile'
    lock.parent.mkdir()
    lock.touch()
    with pytest.raises(RunnerError) as occupied:
        unity_batch.preflight(tmp_path, sys.executable)
    assert occupied.value.info.code == 'UNITY_PROJECT_IN_USE'


@pytest.mark.parametrize('failure, lock_entry', [
    (None, False), ('UNITY_FAILED', False), ('UNITY_TIMEOUT', False),
    (None, True), ('UNITY_FAILED', True), ('UNITY_TIMEOUT', True),
])
def test_unity_cleans_injected_entry(tmp_path, monkeypatch, failure, lock_entry):
    assets = tmp_path / 'Assets'
    assets.mkdir()
    entry = tmp_path / unity_batch.ENTRY
    entry_meta = entry.with_suffix('.cs.meta')
    created_dirs = [entry.parent, entry.parent.parent, entry.parent.parent.parent]
    logs = []

    if lock_entry:
        unlink = Path.unlink

        def locked_unlink(path, *args, **kwargs):
            if path == entry:
                raise PermissionError('模拟 Unity 仍占用入口')
            return unlink(path, *args, **kwargs)

        monkeypatch.setattr(Path, 'unlink', locked_unlink)

    def fake_run(exe, args, timeout, log, **kwargs):
        assert entry.read_bytes() == unity_batch.TEMPLATE.read_bytes()
        entry_meta.touch()
        for directory in created_dirs:
            directory.with_suffix('.meta').touch()
        if failure == 'UNITY_TIMEOUT':
            raise RunnerError(failure, '模拟 Unity 超时', 504)
        output = Path(args[args.index('-uetResult') + 1])
        write_json(output, {'job_id': 'a' * 32, 'success': failure is None, 'duration_ms': 1,
                            'artifacts': [], 'warnings': [], 'error': failure})
        return (0 if failure is None else 1), '', ''

    monkeypatch.setattr(unity_batch, 'run_process', fake_run)
    run_args = (sys.executable, tmp_path, 'Win64', 'a' * 32,
                'REBUILD_ATLAS_AND_BUNDLE', {}, tmp_path / 'job', 30, logs.append)
    expected_error = failure or ('HEADLESS_ENTRY_CLEANUP_FAILED' if lock_entry else None)
    if expected_error is None:
        assert unity_batch.run_unity(*run_args)['success']
    else:
        with pytest.raises(RunnerError) as error:
            unity_batch.run_unity(*run_args)
        assert error.value.info.code == expected_error
        if expected_error == 'UNITY_FAILED':
            assert error.value.info.details['error'] == 'UNITY_FAILED'
    if lock_entry:
        assert entry.is_file() and not entry_meta.exists()
        assert any(str(entry) in message and '清理失败' in message for message in logs)
    else:
        assert list(assets.iterdir()) == []


def test_partial_headless_entry_write_is_cleaned_up(tmp_path, monkeypatch):
    assets = tmp_path / 'Assets'
    assets.mkdir()
    entry = tmp_path / unity_batch.ENTRY
    open_file = Path.open

    class InterruptedWrite:
        def __enter__(self):
            self.file = open_file(entry, 'xb')
            return self

        def write(self, data):
            self.file.write(data[:10])
            raise OSError('模拟写入中断')

        def __exit__(self, *args):
            self.file.close()

    def open_partial(path, mode='r', *args, **kwargs):
        if path == entry and mode == 'xb':
            return InterruptedWrite()
        return open_file(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', open_partial)
    with pytest.raises(OSError, match='模拟写入中断'):
        with unity_batch.injected_headless_entry(tmp_path):
            pytest.fail('未写完整的入口不能执行')
    assert list(assets.iterdir()) == []


@pytest.mark.parametrize('action, route, options, legacy_code, guarded_code', [
    ('TRANSLATE_EXPORT', 'translate/export', {},
     'SaveTranslateVersions(versions);\nTortoiseSvnCommit(paths, comment);',
     'SaveTranslateVersions(versions);\nif (!Application.isBatchMode)\n    TortoiseSvnCommit(paths, comment);'),
    ('TRANSLATE_APPLY', 'import/apply-and-build', {'batch_code': 'UI1-2', 'modules': ['UISprite'], 'translate_types': ['Lua']},
     'if (IsAutoSvnCommit())\n{\n    SvnCommitAllChanges(commitPaths, comment);\n}\n'
     'else\n{\n    TortoiseSvnCommit(commitPaths, comment);\n}',
     'if (IsAutoSvnCommit())\n{\n    SvnCommitAllChanges(commitPaths, comment);\n}\n'
     'else if (!Application.isBatchMode)\n{\n    TortoiseSvnCommit(commitPaths, comment);\n}'),
])
def test_legacy_translation_stops_before_unity_or_svn(tmp_path, monkeypatch, action, route, options,
                                                     legacy_code, guarded_code):
    settings = configuration(tmp_path)
    project = settings.projects['test']
    source = project.unity_project / 'Assets/Editor/TranslateTool/TranslateTool.cs'
    source.parent.mkdir(parents=True)
    source.write_text(legacy_code, encoding='utf-8')
    project.scripts.mkdir(parents=True)
    write_json(project.scripts / 'config.json', {'TranslatePatterns': {
        'Lua': {'Source': str(project.branch_local_root), 'Output': str(project.scripts)},
    }})
    (project.art_export_root / 'UI1-2').mkdir(parents=True)
    monkeypatch.setattr(unity_batch, 'run_process', lambda *args, **kwargs: pytest.fail('不应启动 Unity'))
    with TestClient(create_app(settings), headers=AUTH) as client:
        result = job(client, client.post(f'/api/v1/{route}', json={'project_id': 'test', **options}), 'FAILED')
        assert result['error']['code'] == 'TRANSLATE_TOOL_BATCH_UNSUPPORTED'

    source.write_text(guarded_code, encoding='utf-8')
    unity_batch.check_translate_tool(project.unity_project, action)

    method = '\nstatic void TortoiseSvnCommit(List<string> paths, string comment)\n{\n'
    svn_update = '    SvnUpdate(paths[0]);\n}\n'
    guarded_method = method + '    if (Application.isBatchMode)\n    {\n        return;\n    }\n' + svn_update
    protected_source = legacy_code + guarded_method
    for code in (protected_source, f'#if UNITY_EDITOR\n{protected_source}#endif\n'):
        source.write_text(code, encoding='utf-8')
        unity_batch.check_translate_tool(project.unity_project, action)

    # 注释里的假保护不会被误判为已保护，而是进入运行时临时注入路径；重复定义则直接拦截。
    source.write_text(legacy_code + method + svn_update + f'/*{guarded_method}*/\n', encoding='utf-8')
    patch_path, patch_offset = unity_batch._inspect_translate_tool(project.unity_project, action)
    assert patch_path == source and patch_offset is not None

    source.write_text(legacy_code + method + svn_update + f'\n#if false\n{guarded_method}#endif\n', encoding='utf-8')
    with pytest.raises(RunnerError) as error:
        unity_batch.check_translate_tool(project.unity_project, action)
    assert error.value.info.code == 'TRANSLATE_TOOL_BATCH_UNSUPPORTED'

    # 即使只有一个声明，也不能采纳未启用或无法确认的条件分支中的保护。
    for inactive in (
        f'{legacy_code}\n#if false\n{guarded_method}#endif\n',
        f'{legacy_code}\n#if CUSTOM_SYMBOL\n#if UNITY_EDITOR\n{guarded_method}#endif\n#endif\n',
        f'{legacy_code}\n#if UNITY_EDITOR\n#else\n{guarded_method}#endif\n',
        f'#undef UNITY_EDITOR\n{legacy_code}\n#if UNITY_EDITOR\n{guarded_method}#endif\n',
    ):
        source.write_text(inactive, encoding='utf-8')
        with pytest.raises(RunnerError) as error:
            unity_batch.check_translate_tool(project.unity_project, action)
        assert error.value.info.code == 'TRANSLATE_TOOL_BATCH_UNSUPPORTED'


def test_import_rechecks_translation_after_update_before_copying_images(tmp_path, monkeypatch):
    settings = configuration(tmp_path)
    project = settings.projects['test']
    tool = project.unity_project / 'Assets/Editor/TranslateTool/TranslateTool.cs'
    tool.parent.mkdir(parents=True)
    tool.write_text('if (!Application.isBatchMode)\n    TortoiseSvnCommit(commitPaths, comment);', encoding='utf-8')
    project.scripts.mkdir(parents=True)
    write_json(project.scripts / 'config.json', {'TranslatePatterns': {
        'Lua': {'Source': str(project.branch_local_root), 'Output': str(project.scripts)},
    }})
    target = project.branch_local_root / SPRITES / 'icon.png'
    incoming = project.art_export_root / 'UI1-2/UISprite/icon.png'
    for path, color in ((target, 'red'), (incoming, 'blue')):
        path.parent.mkdir(parents=True)
        Image.new('RGB', (8, 8), color).save(path)
    original = target.read_bytes()

    def update(self, path):
        if path == project.unity_project:
            tool.write_text('if (IsAutoSvnCommit())\n{\n    SvnCommitAllChanges(commitPaths, comment);\n}\n'
                            'else\n{\n    TortoiseSvnCommit(commitPaths, comment);\n}', encoding='utf-8')

    monkeypatch.setattr(SvnCli, 'update', update)
    monkeypatch.setattr(SvnCli, 'status', lambda self, paths: [])
    with TestClient(create_app(settings), headers=AUTH) as client:
        response = client.post('/api/v1/import/apply-and-build', json={
            'project_id': 'test', 'batch_code': 'UI1-2', 'modules': ['UISprite'], 'translate_types': ['Lua'],
            'run_atlas_rebuild': False, 'run_bundle': False,
        })
        result = job(client, response, 'FAILED')
    assert result['error']['code'] == 'TRANSLATE_TOOL_BATCH_UNSUPPORTED'
    assert target.read_bytes() == original
    assert not (settings.runner.data_dir / 'jobs' / response.json()['job_id'] / 'backup').exists()


def test_injection_preserves_existing_directory_and_metadata(tmp_path):
    entry = tmp_path / unity_batch.ENTRY
    entry.parent.mkdir(parents=True)
    entry_meta = entry.with_suffix('.cs.meta')
    entry_meta.write_bytes(b'original script meta')
    folder_meta = entry.parent.with_suffix('.meta')
    folder_meta.write_bytes(b'original folder meta')

    with unity_batch.injected_headless_entry(tmp_path):
        assert entry.is_file()

    assert not entry.exists()
    assert entry_meta.read_bytes() == b'original script meta'
    assert folder_meta.read_bytes() == b'original folder meta'
    assert entry.parent.is_dir()


def test_unity_deduplicates_windows_child_environment(tmp_path, monkeypatch):
    inherited = {'Path': r'C:\Windows', 'PATH': r'D:\Tools;C:\Windows', 'SystemRoot': r'C:\Windows'}
    monkeypatch.setattr(unity_batch, 'os', SimpleNamespace(name='nt', environ=inherited))
    entry = tmp_path / unity_batch.ENTRY
    entry.parent.mkdir(parents=True)
    entry.write_bytes(b'original script')
    meta = entry.with_suffix('.cs.meta')
    meta.write_bytes(b'original meta')

    def fake_run(exe, args, timeout, log, *, env, **kwargs):
        assert env == {'PATH': r'D:\Tools;C:\Windows', 'SYSTEMROOT': r'C:\Windows'}
        assert 'Path' in inherited and 'PATH' in inherited
        assert entry.read_bytes() == b'original script'
        output = Path(args[args.index('-uetResult') + 1])
        write_json(output, {'job_id': 'a' * 32, 'success': True, 'duration_ms': 1,
                            'artifacts': [], 'warnings': [], 'error': None})
        return 0, '', ''

    monkeypatch.setattr(unity_batch, 'run_process', fake_run)
    result = unity_batch.run_unity(sys.executable, tmp_path, 'Win64', 'a' * 32,
                                  'REBUILD_ATLAS_AND_BUNDLE', {}, tmp_path / 'job', 30, lambda _: None)
    assert result['success']
    assert entry.read_bytes() == b'original script'
    assert meta.read_bytes() == b'original meta'


def test_translate_apply_endpoint_runs_unity_without_image_modules(tmp_path, monkeypatch):
    settings = configuration(tmp_path)
    project = settings.projects['test']
    source = project.unity_project / 'Assets/Editor/TranslateTool/TranslateTool.cs'
    source.parent.mkdir(parents=True)
    source.write_text('if (!Application.isBatchMode) TortoiseSvnCommit(paths, comment);', encoding='utf-8')
    project.scripts.mkdir(parents=True)
    write_json(project.scripts / 'config.json', {'TranslatePatterns': {
        'Lua': {'Source': str(project.branch_local_root), 'Output': str(project.scripts)},
        'Server': {'Source': str(project.branch_local_root), 'Output': str(project.scripts)},
    }})
    calls = []

    def fake_unity(exe, unity_project, target, job_id, action, params, work_dir, timeout, log):
        calls.append((action, params))
        return {'job_id': job_id, 'success': True, 'duration_ms': 5, 'artifacts': [], 'warnings': [], 'error': None}

    monkeypatch.setattr(unity_batch, 'run_unity', fake_unity)
    monkeypatch.setattr('runner.app.workflows.status_map', lambda *args, **kwargs: {})
    updated = []
    monkeypatch.setattr('runner.app.adapters.svn_cli.SvnCli.update', lambda self, path: updated.append(path))
    with TestClient(create_app(settings), headers=AUTH) as client:
        result = job(client, client.post('/api/v1/translate/apply', json={
            'project_id': 'test', 'translate_types': ['Lua', 'Server'], 'allow_dirty_workspace': True,
        }))
    assert result['result']['translate_types'] == ['Lua', 'Server']
    assert calls == [('TRANSLATE_APPLY', {'types': ['Lua', 'Server']})]
    assert updated == [project.scripts]


@pytest.mark.parametrize('fail_unity', [False, True])
def test_guarded_translate_tool_temporarily_patches_and_restores_exact_bytes(tmp_path, monkeypatch, fail_unity):
    project = tmp_path / 'unity'
    (project / 'Assets').mkdir(parents=True)
    source = project / unity_batch.TRANSLATE_TOOL
    source.parent.mkdir(parents=True)
    original_text = (
        'using UnityEngine;\r\n'
        + ('// padding line for CRLF offset check\r\n' * 40)
        + 'public class TranslateTool {\r\n'
        '    public static void ExportGameStrings() {\r\n'
        '        SaveTranslateVersions(versions);\r\n'
        '        TortoiseSvnCommit(paths, "导出");\r\n'
        '    }\r\n'
        '    static void TortoiseSvnCommit(List<string> paths, string comment)\r\n'
        '    {\r\n'
        '        SvnUpdate(paths[0]);\r\n'
        '    }\r\n'
        '}\r\n'
    )
    original_bytes = b'\xef\xbb\xbf' + original_text.encode('utf-8')
    source.write_bytes(original_bytes)
    seen_during_run = []

    def fake_run(exe, args, timeout, log, **kwargs):
        seen_during_run.append(source.read_bytes().decode('utf-8-sig'))
        if fail_unity:
            raise RunnerError('UNITY_TIMEOUT', '模拟超时', 504)
        output = Path(args[args.index('-uetResult') + 1])
        write_json(output, {'job_id': 'b' * 32, 'success': True, 'duration_ms': 1,
                            'artifacts': [], 'warnings': [], 'error': None})
        return 0, '', ''

    monkeypatch.setattr(unity_batch, 'run_process', fake_run)
    logs = []
    if fail_unity:
        with pytest.raises(RunnerError) as exc:
            unity_batch.run_unity(sys.executable, project, 'Win64', 'b' * 32,
                                  'TRANSLATE_EXPORT', {}, tmp_path / 'job', 30, logs.append)
        assert exc.value.info.code == 'UNITY_TIMEOUT'
    else:
        res = unity_batch.run_unity(sys.executable, project, 'Win64', 'b' * 32,
                                    'TRANSLATE_EXPORT', {}, tmp_path / 'job', 30, logs.append)
        assert res['success']

    assert len(seen_during_run) == 1
    assert '{\r\n        if (Application.isBatchMode) { return; }\r\n        SvnUpdate(paths[0]);' in seen_during_run[0]
    assert source.read_bytes() == original_bytes
    assert any('临时注入 batchmode 保护' in line for line in logs)
    assert any('已还原 TranslateTool.cs' in line for line in logs)
