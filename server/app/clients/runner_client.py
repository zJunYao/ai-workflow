import asyncio
import re

import httpx


class RunnerFailure(Exception):
    def __init__(self, message, status=502, *, result=None, terminal=False, code=None):
        super().__init__(message)
        self.status = status
        self.result = result
        self.terminal = terminal
        self.code = code


class RunnerClient:
    def __init__(self, settings, client):
        self.settings = settings
        self.client = client
        self.base = str(settings.base_url).rstrip('/')
        self.headers = {'X-Runner-Token': settings.token.get_secret_value()}

    def redact(self, message):
        secret = self.headers['X-Runner-Token']
        return str(message).replace(secret, '[已隐藏]') if secret else str(message)

    def check(self, response):
        if response.is_success:
            return
        message, code = '', None
        try:
            error = response.json()['error']
            message = self.redact(f"：{error['code']} · {error['message']}")
            code = error['code']
        except (KeyError, ValueError, TypeError):
            pass
        raise RunnerFailure(f'Runner 返回 HTTP {response.status_code}{message}',
                             response.status_code if response.status_code in (404, 409, 422) else 502, code=code)

    async def request(self, method, path, *, key=None, **kwargs):
        headers = {**self.headers, **({'Idempotency-Key': key} if key else {})}
        try:
            response = await self.client.request(method, self.base + path, headers=headers, **kwargs)
        except httpx.RequestError as exc:
            raise RunnerFailure('无法连接 Runner 或请求超时。') from exc
        self.check(response)
        return response

    async def health(self, *, timeout=5):
        return (await self.request('GET', '/health', timeout=timeout)).json()

    async def config(self, update=None):
        response = await self.request('GET' if update is None else 'PUT', '/api/v1/config',
                                      timeout=5, **({} if update is None else {'json': update}))
        try:
            data = response.json()
            return {key: data[key] for key in ('defaults', 'max_unity_concurrency', 'projects', 'checks')}
        except (ValueError, KeyError, TypeError) as exc:
            raise RunnerFailure('Runner 返回无效的设置数据。') from exc

    async def check_tools(self, paths):
        response = await self.request('POST', '/api/v1/config/check-tools', json=paths, timeout=5)
        try:
            data = response.json()
            return {key: data[key] is True for key in ('svn_ok', 'ite_ok', 'unity_ok')}
        except (ValueError, KeyError, TypeError) as exc:
            raise RunnerFailure('Runner 返回无效的工具检测结果。') from exc

    async def svn_log(self, project_id, repo_side, rel_path, limit, *, verbose=False, path_filter='', keyword=''):
        payload = {
            'project_id': project_id, 'repo_side': repo_side, 'rel_path': rel_path, 'limit': limit,
        }
        if verbose or path_filter or keyword:
            payload.update(verbose=verbose, path_filter=path_filter, keyword=keyword)
        return (await self.request('POST', '/api/v1/svn/log', json=payload)).json()

    async def scan_files(self, project_id, repo_side, rel_path, pattern, max_results, inspect_image_size):
        return (await self.request('POST', '/api/v1/files/scan', json={
            'project_id': project_id, 'repo_side': repo_side, 'rel_path': rel_path,
            'pattern': pattern, 'max_results': max_results, 'inspect_image_size': inspect_image_size,
        })).json()

    async def validate_returned_images(self, project_id, batch_code, mode, svn_update_first, expected_items):
        return (await self.request('POST', '/api/v1/validate/returned-images', json={
            'project_id': project_id, 'batch_code': batch_code, 'mode': mode,
            'svn_update_first': svn_update_first, 'expected_items': expected_items,
        })).json()

    async def svn_status(self, project_id, target_paths):
        return (await self.request('POST', '/api/v1/svn/status', json={
            'project_id': project_id, 'target_paths': target_paths,
        }, timeout=180)).json()

    async def merge_preview(self, project_id, module_rel_path, branch_rel_path, version_range):
        return (await self.request('POST', '/api/v1/svn/merge-preview', json={
            'project_id': project_id, 'module_rel_path': module_rel_path,
            'branch_rel_path': branch_rel_path, 'version_range': version_range,
        }, timeout=self.settings.timeout_seconds)).json()

    async def mergeinfo_eligible(self, project_id, module_rel_path, branch_rel_path=None, *,
                                 after_last_merged=True, since_date='', until_date='',
                                 min_rev=None, max_rev=None, author='', limit=100, include_logs=True):
        payload = {
            'project_id': project_id, 'module_rel_path': module_rel_path,
            'branch_rel_path': branch_rel_path, 'after_last_merged': after_last_merged,
            'since_date': since_date, 'until_date': until_date,
            'min_rev': min_rev, 'max_rev': max_rev, 'author': author,
            'limit': limit, 'include_logs': include_logs,
        }
        return (await self.request('POST', '/api/v1/svn/mergeinfo-eligible', json=payload, timeout=90)).json()

    async def svn_revision_files(self, project_id, revision, paths):
        return (await self.request('POST', '/api/v1/svn/revision-files', json={
            'project_id': project_id, 'revision': revision, 'paths': paths,
        }, timeout=90)).json()

    async def preview(self, project_id, batch_code, module, rel_path, thumb):
        params = {
            'project_id': project_id, 'batch_code': batch_code, 'module': module,
            'rel_path': rel_path, 'thumb': str(thumb).lower(),
        }
        data = bytearray()
        try:
            async with self.client.stream('GET', self.base + '/api/v1/files/preview',
                                          headers=self.headers, params=params) as response:
                if not response.is_success:
                    await response.aread()
                    self.check(response)
                async for chunk in response.aiter_bytes(65536):
                    data.extend(chunk)
                    if len(data) > 32 * 1024**2:
                        raise RunnerFailure('Runner 返回的 PNG 过大。')
        except httpx.RequestError as exc:
            raise RunnerFailure('无法连接 Runner 或请求超时。') from exc
        if not data.startswith(b'\x89PNG\r\n\x1a\n'):
            raise RunnerFailure('Runner 未返回有效大小的 PNG。')
        return bytes(data)

    async def logs(self, job_id, last_event='0'):
        headers = {**self.headers, 'Last-Event-ID': last_event}
        async with self.client.stream('GET', f'{self.base}/api/v1/jobs/{job_id}/logs', headers=headers,
                                      timeout=httpx.Timeout(35, connect=5)) as response:
            if not response.is_success or 'text/event-stream' not in response.headers.get('content-type', ''):
                raise RunnerFailure('Runner 日志流不可用。')
            event = {}
            async for line in response.aiter_lines():
                if not line:
                    if event:
                        yield event
                    event = {}
                elif line.startswith(('event:', 'id:', 'data:')):
                    name, _, value = line.partition(':')
                    value = value.removeprefix(' ')
                    event[name] = event[name] + '\n' + value if name == 'data' and name in event else value

    async def run_job(self, operation, payload, *, key, job_id, on_job, cursor, log):
        if operation not in {'export/images', 'translate/export', 'translate/apply', 'filter/package',
                             'translate/merge-excel', 'import/apply-and-build', 'import/revert', 'svn/commit',
                             'svn/merge', 'svn/resolve', 'svn/merge-abort', 'svn/merge-commit', 'svn/merge-reverse'}:
            raise ValueError('不支持的 Runner 操作。')
        async with asyncio.timeout(self.settings.timeout_seconds):
            if not job_id:
                for attempt in range(3):
                    try:
                        accepted = await self.request('POST', '/api/v1/' + operation, key=key, json=payload)
                        if accepted.status_code != 202:
                            raise RunnerFailure('Runner 未接受后台任务。')
                        job_id = accepted.json()['job_id']
                        if not re.fullmatch(r'[0-9a-f]{32}', job_id):
                            raise RunnerFailure('Runner 返回的任务 ID 无效。')
                        on_job(job_id)
                        break
                    except RunnerFailure as exc:
                        if not isinstance(exc.__cause__, httpx.RequestError) or attempt == 2:
                            raise
                        await asyncio.sleep(.5 * (attempt + 1))
            while True:
                try:
                    async for event in self.logs(job_id, cursor):
                        if event.get('event') == 'log' and event.get('id', '').isdigit():
                            cursor = event['id']
                            log(self.redact(event.get('data', '')), cursor)
                        if event.get('event') == 'done':
                            break
                except (httpx.RequestError, RunnerFailure):
                    pass
                result = (await self.request('GET', '/api/v1/jobs/' + job_id)).json()
                if result['status'] == 'SUCCEEDED':
                    return result['result']
                if result['status'] == 'FAILED':
                    error = result.get('error') or {}
                    raise RunnerFailure(self.redact(f"Runner 任务失败：{error.get('code', '')} {error.get('message', '')}"),
                                        result=result.get('result'), terminal=True, code=error.get('code'))
                await asyncio.sleep(1)
