import asyncio
from pathlib import Path

from fastapi.testclient import TestClient

import config_files
from runner.app.config import load_config
from runner.app.main import create_app
from runner.app.adapters.unity_batch import ENTRY
from runner.tests.test_runner import AUTH, configuration


def runner_yaml(tmp_path):
    settings = configuration(tmp_path)
    payload = settings.model_dump(mode='json')
    payload['runner']['token'] = AUTH['X-Runner-Token']
    path = tmp_path / 'runner.yaml'
    config_files.save_yaml(path, payload)
    return path


def test_config_auth_checks_merge_and_backup(tmp_path, monkeypatch):
    path = runner_yaml(tmp_path)
    original = path.read_bytes()
    token = 'runner-runtime-secret'
    monkeypatch.setenv('RUNNER_TOKEN', token)
    app = create_app(settings_path=path)
    url = '/api/v1/config'
    with TestClient(app) as client:
        assert client.get(url).status_code == 401
        auth = {'X-Runner-Token': token}
        entry = app.state.config.projects['test'].unity_project / ENTRY
        entry.parent.mkdir(parents=True)
        entry.touch()
        result = client.get(url, headers=auth)
        assert result.status_code == 200
        assert result.headers['Cache-Control'] == 'no-store'
        assert 'token' not in result.json() and token not in result.text
        checks = result.json()['checks']
        assert checks['svn_ok'] and checks['projects']['test']['headless_entry_ok']
        locks = app.state.locks
        result = client.put(url, headers=auth, json={'defaults': {'build_target': 'Android'},
            'max_unity_concurrency': 2, 'projects': {'test': {'name': '更新项目'}}})
        assert result.status_code == 200, result.text
        assert result.json()['defaults']['build_target'] == 'Android'
        assert result.json()['projects']['test']['name'] == '更新项目'
        assert result.json()['projects']['test']['export_modules']
        assert app.state.locks is not locks
        assert path.with_suffix('.yaml.bak').read_bytes() == original
        assert config_files.read_yaml(path)['runner']['token'] == AUTH['X-Runner-Token']
        assert load_config(path).runner.token.get_secret_value() == token
        assert client.get(url, headers=AUTH).status_code == 401


def test_busy_queued_job_and_directory_lock(tmp_path, monkeypatch):
    monkeypatch.delenv('RUNNER_TOKEN', raising=False)
    path = runner_yaml(tmp_path)
    original = path.read_bytes()
    app = create_app(settings_path=path)
    with TestClient(app, headers=AUTH) as client:
        async def queue_job():
            return asyncio.create_task(asyncio.Event().wait())

        task = client.portal.call(queue_job)
        app.state.jobs.tasks.add(task)
        url = '/api/v1/config'
        change = {'defaults': {'build_target': 'iOS'}}
        denied = client.put(url, json=change)
        assert denied.status_code == 409 and denied.json()['error']['code'] == 'RUNNER_BUSY'

        async def stop():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            app.state.jobs.tasks.discard(task)

        client.portal.call(stop)
        with client.portal.wrap_async_context_manager(app.state.locks.hold(tmp_path)):
            denied = client.put(url, json=change)
            assert denied.status_code == 409 and denied.json()['error']['code'] == 'RUNNER_BUSY'
        assert path.read_bytes() == original and not path.with_suffix('.yaml.bak').exists()
        assert client.put(url, json=change).status_code == 200


def test_invalid_paths_and_failed_replace_leave_previous_config(tmp_path, monkeypatch):
    monkeypatch.delenv('RUNNER_TOKEN', raising=False)
    path = runner_yaml(tmp_path)
    original = path.read_bytes()
    app = create_app(settings_path=path)
    url = '/api/v1/config'
    with TestClient(app, headers=AUTH) as client:
        for root in (r'C:\Windows\System32', str(tmp_path / '..' / 'outside')):
            assert client.put(url, json={'projects': {'test': {'branch_local_root': root}}}).status_code in (400, 422)
        rejected = client.put(url, json={'defaults': {'token': '不得回显'}})
        assert rejected.status_code == 422 and '不得回显' not in rejected.text
        replace = config_files.os.replace

        def fail_main(source, target):
            if Path(target) == path:
                raise PermissionError
            replace(source, target)

        monkeypatch.setattr(config_files.os, 'replace', fail_main)
        assert client.put(url, json={'defaults': {'build_target': 'iOS'}}).status_code == 503
        assert path.read_bytes() == original
        assert path.with_suffix('.yaml.bak').read_bytes() == original
        assert client.get(url).json()['defaults']['build_target'] == 'Win64'
