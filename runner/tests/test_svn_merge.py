import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from runner.app.adapters import unity_batch
from runner.app.adapters.external_exe import decode_output
from runner.app.adapters.svn_cli import peg
from runner.app.config import Settings
from runner.app.main import create_app


SVN, SVNADMIN = shutil.which('svn'), shutil.which('svnadmin')
pytestmark = pytest.mark.skipif(not SVN or not SVNADMIN, reason='需要本机 svn 和 svnadmin')
AUTH = {'X-Runner-Token': 'local-merge-test'}
MODULE = 'Assets/_Resource/UI/UISprite/图集 @主干'
TARGET = 'Assets/_Resource/UI/UISprite/图集 @分支'
MAIN = '图 @ 1.txt'


class Repository:
    def __init__(self, root):
        repository = root / 'repo'
        subprocess.run([SVNADMIN, 'create', str(repository)], check=True, capture_output=True)
        self.url = repository.as_uri()
        self.settings = Settings.model_validate({
            'runner': {'token': AUTH['X-Runner-Token'], 'data_dir': root / 'data',
                       'defaults': {'svn_exe': SVN, 'unity_exe': sys.executable, 'ite_exe': sys.executable}},
            'projects': {'test': {'name': '合并测试', 'target_lang': 'zh-TW', 'trunk_local_root': root / 'trunk-wc',
                                  'branch_local_root': root / 'branch-wc', 'art_export_root': root / 'art',
                                  'unity_project_relative_path': '', 'export_modules': []}},
        })
        project = self.settings.project('test')
        self.trunk = project.trunk_local_root / MODULE
        self.branch = project.branch_local_root / TARGET
        self.svn('mkdir', self.url + '/trunk', self.url + '/branch', '-m', '创建主干与分支')
        self.svn('checkout', self.url + '/trunk', project.trunk_local_root)
        self.trunk.mkdir(parents=True)
        for name in (MAIN, '另一个.txt', '删除.txt', '跳过.txt'):
            self.write(self.trunk / name, '原始行\n')
        self.svn('add', project.trunk_local_root / 'Assets')
        self.svn('propset', 'svn:mime-type', 'text/plain', '--',
                 *(peg(self.trunk / name) for name in (MAIN, '另一个.txt', '删除.txt', '跳过.txt')))
        self.svn('propset', 'test:purpose', '保留', peg(self.trunk))
        self.commit(project.trunk_local_root, '主干初始文件')
        self.svn('checkout', self.url + '/branch', project.branch_local_root)
        self.svn('copy', peg(self.trunk), peg(self.branch), '--parents')
        self.commit(project.branch_local_root, '从主干复制分支模块')

    @staticmethod
    def svn(command, *args):
        result = subprocess.run([SVN, command, '--non-interactive', '--trust-server-cert', *map(str, args)],
                                capture_output=True, timeout=30)
        assert result.returncode == 0, decode_output(result.stderr)
        return decode_output(result.stdout)

    @staticmethod
    def write(path, value):
        path.write_bytes(value.encode('utf-8'))

    def head(self):
        return int(self.svn('info', '--show-item', 'revision', self.url).strip())

    def commit(self, path, message):
        self.svn('commit', '-m', message, '--', peg(path))
        return self.head()

    def status(self):
        return ET.fromstring(self.svn('status', '--xml', '--', peg(self.branch))).findall('.//entry')

    def update(self):
        self.svn('update', '--ignore-externals', '--accept', 'postpone', '--', peg(self.branch))


@pytest.fixture
def repo(tmp_path):
    return Repository(tmp_path)


def post(client, operation, *, key=None, **fields):
    headers = {'Idempotency-Key': key} if key else {}
    return client.post('/api/v1/svn/' + operation, headers=headers, json={'project_id': 'test', **fields})


def wait_job(client, response, expected='SUCCEEDED'):
    assert response.status_code == 202, response.text
    job_id = response.json()['job_id']
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        view = client.get(f'/api/v1/jobs/{job_id}').json()
        if view['status'] in {'SUCCEEDED', 'FAILED'}:
            assert view['status'] == expected, view
            return view
        time.sleep(0.02)
    pytest.fail(f'任务未按时结束：{job_id}')


def scope(**fields):
    return {'module_rel_path': MODULE, 'branch_rel_path': TARGET, **fields}


@pytest.mark.parametrize('later_conflict', [False, True])
def test_reverse_merge_preserves_conflicts_or_commits_exactly(repo, later_conflict):
    repo.write(repo.trunk / MAIN, '主干合并行\n')
    repo.write(repo.trunk / '新增.txt', '新增\n')
    repo.svn('add', '--', peg(repo.trunk / '新增.txt'))
    repo.svn('delete', '--', peg(repo.trunk / '删除.txt'))
    trunk_rev = repo.commit(repo.trunk, '主干修改、增加与删除')
    with TestClient(create_app(repo.settings), headers=AUTH) as client:
        merged = wait_job(client, post(client, 'merge', **scope(version_range=str(trunk_rev))))['result']
        paths = [item['path'] for item in merged['changed_files'] if not item['is_dir']]
        revision = wait_job(client, post(client, 'merge-commit', paths=paths,
                                        mergeinfo_dirs=merged['mergeinfo_dirs'], message='合并提交'))['result']['revision']
        request = scope(revision=revision, message='撤销合并')
        if later_conflict:
            repo.write(repo.branch / MAIN, '后续修改同一行\n')
            head = repo.commit(repo.branch, '后续修改')
        else:
            head = revision
            unaffected = repo.branch / '另一个.txt'
            repo.write(unaffected, '已有本地改动\n')
            rejected = post(client, 'merge-reverse', **request)
            assert rejected.status_code == 409 and rejected.json()['error']['code'] == 'DIRTY_WORKING_COPY'
            # mergeinfo 与模块内改动重叠，显式允许脏工作区也不能连带提交。
            rejected = wait_job(client, post(client, 'merge-reverse', **request, allow_dirty_workspace=True), 'FAILED')
            assert rejected['error']['code'] == 'DIRTY_WORKING_COPY'
            repo.svn('revert', '--', peg(unaffected))
            repo.write(repo.branch / '未跟踪.txt', '保留\n')

        task = wait_job(client, post(client, 'merge-reverse', key='reverse-once', **request))
        result = task['result']
        assert post(client, 'merge-reverse', key='reverse-once', **request).json()['job_id'] == task['job_id']
        assert post(client, 'merge-reverse', key='reverse-once', **{**request, 'revision': trunk_rev}).status_code == 409
        if later_conflict:
            assert not result['rolled_back'] and result['has_conflicts'] and result['rollback_revision'] is None
            assert any(c['path'] == f'{TARGET}/{MAIN}' and c['kind'] == 'text' for c in result['conflicts'])
            assert '<<<<<<<' in (repo.branch / MAIN).read_text(encoding='utf-8')
            assert repo.head() == head
        else:
            assert result['rolled_back'] and not result['has_conflicts'] and result['rollback_revision'] == head + 1
            assert (repo.branch / MAIN).read_text(encoding='utf-8') == '原始行\n'
            assert (repo.branch / '删除.txt').read_text(encoding='utf-8') == '原始行\n'
            assert not (repo.branch / '新增.txt').exists()
            assert (repo.branch / '未跟踪.txt').read_text(encoding='utf-8') == '保留\n'
            log = ET.fromstring(repo.svn('log', '-v', '--xml', '-r', str(head + 1), repo.url))
            assert {node.text for node in log.findall('.//paths/path')} == {f'/branch/{p}' for p in [TARGET, *paths]}


@pytest.mark.parametrize('manually_undone', [False, True])
def test_reverse_merge_without_changes(repo, manually_undone):
    if manually_undone:
        repo.write(repo.branch / MAIN, '分支改动\n')
        revision = repo.commit(repo.branch, '分支修改')
        repo.write(repo.branch / MAIN, '原始行\n')
        head = repo.commit(repo.branch, '人工撤销分支改动')
    else:
        repo.write(repo.trunk / MAIN, '只有主干变更\n')
        head = revision = repo.commit(repo.trunk, '仅更新主干')
    with TestClient(create_app(repo.settings), headers=AUTH) as client:
        result = wait_job(client, post(client, 'merge-reverse', **scope(revision=revision, message='无分支变更')))['result']
        assert result == {'rolled_back': True, 'has_conflicts': False, 'conflicts': [], 'rollback_revision': None,
                          'already_clean': True, 'changed_files': []}
        assert repo.head() == head


def test_preview_and_precise_merge_commit(repo):
    repo.write(repo.trunk / MAIN, '主干修改\n')
    first = repo.commit(repo.trunk, '更新中文 @ 文件')
    repo.write(repo.trunk / '跳过.txt', '不在合并范围内\n')
    repo.commit(repo.trunk, '跳过这个修订')
    repo.write(repo.trunk / '新增 @ 图片.txt', '新增文件\n')
    repo.svn('add', '--', peg(repo.trunk / '新增 @ 图片.txt'))
    repo.svn('delete', '--', peg(repo.trunk / '删除.txt'))
    start = repo.commit(repo.trunk, '新增和删除')
    repo.write(repo.trunk / '新增 @ 图片.txt', '合并区间最后一次修改\n')
    end = repo.commit(repo.trunk, '修改新增文件')
    repo.update()
    request = scope(version_range=f'{first},{start}-{end}')
    with TestClient(create_app(repo.settings), headers=AUTH) as client:
        preview = post(client, 'merge-preview', **request)
        assert preview.status_code == 200, preview.text
        assert preview.json()['ranges'] == [[first, first], [start, end]]
        assert preview.json()['target_rel_path'] == TARGET
        assert not preview.json()['has_conflicts']
        assert {(entry['action'], entry['path']) for entry in preview.json()['changes']} == {
            ('U', f'{TARGET}/{MAIN}'), ('A', f'{TARGET}/新增 @ 图片.txt'), ('D', f'{TARGET}/删除.txt')}
        assert repo.status() == []
        assert (repo.branch / MAIN).read_text(encoding='utf-8') == '原始行\n'
        assert not (repo.branch / '新增 @ 图片.txt').exists()

        task = wait_job(client, post(client, 'merge', key='merge-once', **request))
        result = task['result']
        assert result['mergeinfo_dirs'] == [TARGET] and not result['has_conflicts']
        assert result['merged_ranges'] == [[first, first], [start, end]]
        assert {entry['path']: (entry['status'], entry['is_dir']) for entry in result['changed_files']} == {
            TARGET: ('M', True), f'{TARGET}/{MAIN}': ('M', False), f'{TARGET}/新增 @ 图片.txt': ('A', False),
            f'{TARGET}/删除.txt': ('D', False)}
        assert repo.head() == end
        assert post(client, 'merge', key='merge-once', **request).json()['job_id'] == task['job_id']
        assert post(client, 'merge', key='merge-once', **scope(version_range=str(first))).status_code == 409
        assert (repo.branch / '跳过.txt').read_text(encoding='utf-8') == '原始行\n'

        # 同目录无关修改必须保留在本地，不能由目录参数连带提交。
        repo.write(repo.branch / '另一个.txt', '未审批的本地改动\n')
        paths = [f'{TARGET}/{MAIN}', f'{TARGET}/新增 @ 图片.txt', f'{TARGET}/删除.txt']
        approval = {'mergeinfo_dirs': [TARGET], 'paths': paths, 'message': '[合并] 仅提交审批项'}
        receipt = wait_job(client, post(client, 'merge-commit', key='commit-once', **approval))
        assert receipt['result'] == {'revision': end + 1, 'committed_files': paths, 'committed_mergeinfo_dirs': [TARGET]}
        assert post(client, 'merge-commit', key='commit-once', **approval).json()['job_id'] == receipt['job_id']
        assert repo.head() == end + 1
        log = ET.fromstring(repo.svn('log', '-v', '--xml', '-r', str(end + 1), repo.url))
        assert {node.text for node in log.findall('.//paths/path')} == {f'/branch/{p}' for p in [TARGET, *paths]}
        mergeinfo = repo.svn('propget', 'svn:mergeinfo', '-r', 'HEAD', '--', peg(repo.branch))
        assert mergeinfo.strip() == f'/trunk/{MODULE}:{first},{start}-{end}'
        assert [Path(entry.attrib['path']).name for entry in repo.status()] == ['另一个.txt']
        replay = post(client, 'merge-preview', **request)
        assert replay.status_code == 200, replay.text
        assert replay.json()['changes'] == replay.json()['conflicts'] == []


def test_conflict_resolve_both_strategies_and_rebuild(repo, monkeypatch):
    for name in (MAIN, '另一个.txt'):
        repo.write(repo.branch / name, '分支内容\n')
    repo.commit(repo.branch, '制造分支修改')
    for name in (MAIN, '另一个.txt'):
        repo.write(repo.trunk / name, '主干内容\n')
    rev = repo.commit(repo.trunk, '制造主干冲突')
    repo.update()

    def rebuild(exe, unity, target, job_id, action, params, directory, timeout, log):
        assert target == 'Android' and action == 'REBUILD_ATLAS_BY_PATHS'
        assert params == {'changed_paths': sorted([f'{TARGET}/{MAIN}', f'{TARGET}/另一个.txt']), 'bundle_ui_atlas': True}
        assert repo.head() == rev
        return {'success': True}

    monkeypatch.setattr(unity_batch, 'run_unity', rebuild)
    with TestClient(create_app(repo.settings), headers=AUTH) as client:
        request = scope(version_range=str(rev))
        preview = post(client, 'merge-preview', **request)
        assert preview.status_code == 200, preview.text
        assert {item['kind'] for item in preview.json()['conflicts']} == {'text'}
        assert len(preview.json()['conflicts']) == 2 and repo.status() == []
        result = wait_job(client, post(client, 'merge', **request))['result']
        assert result['has_conflicts'] and len(result['conflicts']) == 2
        for item in result['conflicts']:
            assert item['kind'] == 'text' and not item['is_binary']
            assert item['conflict_snippet'].startswith('<<<<<<<')
            assert '主干内容' in item['conflict_snippet'] and '分支内容' in item['conflict_snippet']
        assert repo.head() == rev
        first = {'path': f'{TARGET}/{MAIN}', 'accept': 'theirs-full'}
        rejected = wait_job(client, post(client, 'resolve', **scope(resolutions=[first, {
            'path': '其他模块/文件.txt', 'accept': 'working'}])), 'FAILED')
        assert rejected['error']['code'] == 'INVALID_PATH'
        assert '<<<<<<<' in (repo.branch / MAIN).read_text(encoding='utf-8')
        partial = wait_job(client, post(client, 'resolve', **scope(resolutions=[first], rebuild_atlas=True)))['result']
        assert partial['resolved_count'] == 1 and partial['unity_result'] is None
        assert [item['path'] for item in partial['remaining_conflicts']] == [f'{TARGET}/另一个.txt']
        ready = wait_job(client, post(client, 'resolve', **scope(resolutions=[{
            'path': f'{TARGET}/另一个.txt', 'accept': 'mine-full'}], rebuild_atlas=True, bundle_ui_atlas=True,
            build_target='Android')))['result']
        assert ready == {'resolved_count': 1, 'remaining_conflicts': [], 'unity_result': {'success': True}}
        assert (repo.branch / MAIN).read_text(encoding='utf-8') == '主干内容\n'
        assert (repo.branch / '另一个.txt').read_text(encoding='utf-8') == '分支内容\n'
        assert repo.head() == rev
        receipt = wait_job(client, post(client, 'merge-commit', mergeinfo_dirs=[TARGET], paths=[f'{TARGET}/{MAIN}'],
                                        message='提交冲突处理后的合并'))['result']
        assert receipt['revision'] == rev + 1 and repo.status() == []


def test_binary_mime_conflict_refuses_fused_text(repo):
    repo.svn('propset', 'svn:mime-type', 'application/octet-stream', peg(repo.branch / MAIN))
    repo.write(repo.branch / MAIN, '没有空字符的分支二进制数据\n')
    repo.commit(repo.branch, '修改分支文件并标记为二进制')
    repo.svn('propset', 'svn:mime-type', 'application/octet-stream', peg(repo.trunk / MAIN))
    repo.write(repo.trunk / MAIN, '没有空字符的主干二进制数据\n')
    rev = repo.commit(repo.trunk, '修改主干文件并标记为二进制')
    with TestClient(create_app(repo.settings), headers=AUTH) as client:
        result = wait_job(client, post(client, 'merge', **scope(version_range=str(rev))))['result']
        item, = result['conflicts']
        assert item['kind'] == 'text' and item['is_binary'] and item['conflict_snippet'] is None
        before = (repo.branch / MAIN).read_bytes()
        path = item['path']
        rejected = wait_job(client, post(client, 'resolve', **scope(resolutions=[{
            'path': path, 'accept': 'working', 'merged_content': '不能覆盖二进制文件',
        }])), 'FAILED')
        assert rejected['error']['code'] == 'INVALID_MERGED_CONTENT'
        assert (repo.branch / MAIN).read_bytes() == before and repo.head() == rev
        resolved = wait_job(client, post(client, 'resolve', **scope(resolutions=[{
            'path': path, 'accept': 'theirs-full',
        }])))['result']
        assert resolved['remaining_conflicts'] == []
        assert (repo.branch / MAIN).read_bytes() == (repo.trunk / MAIN).read_bytes()


def test_dirty_working_copy_and_abort(repo):
    repo.write(repo.branch / MAIN, '分支内容\n')
    repo.commit(repo.branch, '制造分支修改')
    repo.write(repo.trunk / MAIN, '主干内容\n')
    repo.write(repo.trunk / '新文件.txt', '撤销新增\n')
    repo.svn('add', '--', peg(repo.trunk / '新文件.txt'))
    rev = repo.commit(repo.trunk, '合并后撤销')
    repo.update()
    request = scope(version_range=str(rev))
    with TestClient(create_app(repo.settings), headers=AUTH) as client:
        dirty = repo.branch / '另一个.txt'
        repo.write(dirty, '工作副本有未提交改动\n')
        rejected = post(client, 'merge', **request)
        assert rejected.status_code == 409 and rejected.json()['error']['code'] == 'DIRTY_WORKING_COPY'
        assert dirty.read_text(encoding='utf-8') == '工作副本有未提交改动\n'
        repo.svn('revert', '--', peg(dirty))
        result = wait_job(client, post(client, 'merge', **request))['result']
        assert result['has_conflicts'] and (repo.branch / '新文件.txt').is_file()
        assert any(path.name.startswith(f'{MAIN}.merge-') for path in repo.branch.iterdir())
        # 恰好同后缀的无关文件不能被清理。
        unrelated = repo.branch / '自己的工作.working'
        repo.write(unrelated, '要保留\n')
        aborted = wait_job(client, post(client, 'merge-abort', **scope()))['result']
        assert aborted['reverted']
        assert {(entry['path'], entry['status']) for entry in aborted['remaining_status']} == {
            (f'{TARGET}/{unrelated.name}', '?')}
        assert unrelated.read_text(encoding='utf-8') == '要保留\n'
        unrelated.unlink()
        assert repo.status() == [] and repo.head() == rev
        assert not (repo.branch / '新文件.txt').exists()
        assert (repo.branch / MAIN).read_text(encoding='utf-8') == '分支内容\n'


def test_merge_commit_rejects_unapproved_properties_and_unversioned_file(repo):
    repo.write(repo.trunk / MAIN, '本次更改\n')
    rev = repo.commit(repo.trunk, '可合并版本')
    with TestClient(create_app(repo.settings), headers=AUTH) as client:
        wait_job(client, post(client, 'merge', **scope(version_range=str(rev))))
        repo.svn('propset', 'test:purpose', '没有审批的属性改动', '--', peg(repo.branch))
        approval = {'mergeinfo_dirs': [TARGET], 'paths': [f'{TARGET}/{MAIN}'], 'message': '审批提交'}
        blocked = wait_job(client, post(client, 'merge-commit', **approval), 'FAILED')
        assert blocked['error']['code'] == 'MERGEINFO_NOT_READY'
        repo.svn('propset', 'test:purpose', '保留', '--', peg(repo.branch))
        repo.write(repo.branch / '未纳管.txt', '不会被提交\n')
        approval['paths'].append(f'{TARGET}/未纳管.txt')
        blocked = wait_job(client, post(client, 'merge-commit', **approval), 'FAILED')
        assert blocked['error']['code'] == 'COMMIT_PATH_NOT_READY' and repo.head() == rev
