"""通过真实 HTTP 自测 Runner；仅在显式指定时写入验收工作区。"""

import argparse
import json
import os
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', default='http://127.0.0.1:8081', help='Runner 基础地址')
    parser.add_argument('--project', help='隔离验收项目 ID')
    parser.add_argument('--module', default='UISprite')
    parser.add_argument('--version', help='执行导出和筛图的 SVN 范围；保留全部导出图片')
    parser.add_argument('--build-batch', help='严格回导指定批次并真实启动 Unity；仅用于隔离工作副本')
    parser.add_argument('--status-path', default='', help='构建后检查的分支相对路径；可传 Unity 工程目录')
    parser.add_argument('--timeout', type=float, default=1900, help='单个请求超时（秒）')
    args = parser.parse_args()
    if (args.version or args.build_batch) and not args.project:
        parser.error('写入类验收必须指定 --project。')
    token = os.environ.get('RUNNER_TOKEN')
    api = '/api/v1/'

    def request(path, body=None, *, authenticated=True):
        headers = {'Content-Type': 'application/json'}
        if authenticated and token:
            headers['X-Runner-Token'] = token
        data = json.dumps(body).encode() if body is not None else None
        return urlopen(Request(args.url.rstrip('/') + path, data=data, headers=headers), timeout=args.timeout)

    def read(path, body=None, expected=200):
        with request(path, body) as response:
            if response.status != expected:
                raise RuntimeError(f'{path} 应返回 {expected}，实得 {response.status}')
            return json.load(response)

    def post(path, status=200, **body):
        return read(api + path, {'project_id': args.project, **body}, status)

    def job(path, **body):
        accepted = post(path, 202, **body)
        endpoint = api + 'jobs/' + accepted['job_id']
        done = False
        with request(endpoint + '/logs') as stream:
            if stream.headers.get_content_type() != 'text/event-stream':
                raise RuntimeError('任务日志没有以 SSE 返回。')
            event = ''
            for raw in stream:
                line = raw.decode('utf-8').rstrip('\r\n')
                if line.startswith('event: '):
                    event = line[7:]
                elif line.startswith('data: ') and event == 'log':
                    print(line[6:], flush=True)
                elif not line and event == 'done':
                    done = True
                    break
        state = read(endpoint)
        if not done or state['status'] != 'SUCCEEDED':
            raise RuntimeError(json.dumps(state, ensure_ascii=False))
        return state['result']

    print('健康检查：', json.dumps(read('/health'), ensure_ascii=False), flush=True)
    with request('/docs') as docs:
        if 'UET Runner'.encode() not in docs.read():
            raise RuntimeError('Swagger 页面加载失败。')
    read('/openapi.json')
    try:
        request(api + 'jobs/' + '0' * 32, authenticated=False).close()
    except HTTPError as exc:
        if exc.code != 401:
            raise
    else:
        raise RuntimeError('未鉴权请求应返回 401。')
    if args.project and not token:
        parser.error('请为验收进程设置 RUNNER_TOKEN。')

    if args.version:
        exported = job('export/images', modules=[{'name': args.module, 'version_range': args.version}])
        files = exported['modules'][0]['files']
        if not files:
            raise RuntimeError('指定 SVN 范围没有导出图片。')
        batch = exported['batch_code']
        packaged = job('filter/package', batch_code=batch, module_name=args.module, generate_zip=True,
                       keep_items=[{'rel_path': picture['rel_path']} for picture in files])
        expected = [{**{field: picture[field] for field in ('rel_path', 'width', 'height')},
                     'module': args.module, 'src_md5': picture['md5']} for picture in files]
        checked = post('validate/returned-images', batch_code=batch, mode='strict', expected_items=expected)
        if not checked['valid'] or checked['checked'] != len(expected):
            raise RuntimeError(json.dumps(checked, ensure_ascii=False))
        print('筛图产物：', json.dumps(packaged, ensure_ascii=False), flush=True)

    if args.build_batch:
        result = job('import/apply-and-build', batch_code=args.build_batch, mode='strict', modules=[args.module])
        if not result['applied_files'] or not any(item['success'] for item in result['unity']):
            raise RuntimeError('回导没有触发真实 Unity 构建；请先准备有像素变更的回传图片。')
        status = post('svn/status', target_paths=[args.status_path] if args.status_path else result['applied_files'])
        if not set(result['applied_files']).issubset({item['path'] for item in status}):
            raise RuntimeError('回导改动没有保留在 SVN 工作副本中。')
        print('回导结果：', json.dumps(result, ensure_ascii=False), flush=True)
        print('工作副本变更：', json.dumps(status, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    try:
        main()
    except HTTPError as error:
        raise SystemExit(f'HTTP {error.code}：{error.read().decode("utf-8", "replace")}') from error
