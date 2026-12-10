"""在本机终端同时运行 Web 和 Runner。"""

import asyncio
import os
import secrets
import signal
import socket
from contextlib import ExitStack, nullcontext
from pathlib import Path

import uvicorn
from pydantic import SecretStr

from runner.app.config import config_path as runner_config_path, load_config
from runner.app.main import create_app as create_runner
from server.app.config import config_path as server_config_path, load_settings
from server.app.main import create_app as create_web


ROOT = Path(__file__).resolve().parent
HOST = '127.0.0.1'
WEB_PORT = 8000
RUNNER_PORT = 8081


class LocalServer(uvicorn.Server):
    def capture_signals(self):
        # 两个监听服务由同一个入口统一处理退出信号。
        return nullcontext()


def load_apps():
    if not (ROOT / 'frontend/dist/index.html').is_file():
        raise RuntimeError('请先运行 npm.cmd --prefix frontend run build。')
    previous_token = os.environ.get('RUNNER_TOKEN')
    os.environ['RUNNER_TOKEN'] = previous_token or secrets.token_urlsafe(32)
    try:
        runner = load_config()
    finally:
        if previous_token is None:
            os.environ.pop('RUNNER_TOKEN', None)
        else:
            os.environ['RUNNER_TOKEN'] = previous_token

    web = load_settings()
    web.runner.token = SecretStr(runner.runner.token.get_secret_value())
    runner_url = web.runner.base_url
    if (runner.runner.host, runner.runner.port) != (HOST, RUNNER_PORT) or (
        runner_url.scheme, runner_url.host, runner_url.port, runner_url.path
    ) != ('http', HOST, RUNNER_PORT, '/'):
        raise RuntimeError('本机入口要求 Runner 地址为 http://127.0.0.1:8081。')
    return create_web(web, settings_path=server_config_path()), create_runner(runner, settings_path=runner_config_path())


async def serve(web, runner):
    with ExitStack() as stack:
        servers = []
        for app, port in ((runner, RUNNER_PORT), (web, WEB_PORT)):
            listener = stack.enter_context(socket.socket())
            if os.name == 'nt':
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                listener.bind((HOST, port))
            except OSError as exc:
                raise RuntimeError(f'端口 {port} 无法监听，请先关闭占用该端口的服务。') from exc
            listener.listen()
            server = LocalServer(uvicorn.Config(app, host=HOST, port=port, log_config=None, access_log=False))
            servers.append((server, listener))

        def request_stop(*_):
            for server, _ in servers:
                server.should_exit = True

        for name in ('SIGINT', 'SIGTERM', 'SIGBREAK'):
            if signum := getattr(signal, name, None):
                stack.callback(signal.signal, signum, signal.signal(signum, request_stop))

        tasks = [asyncio.create_task(server.serve(sockets=[listener])) for server, listener in servers]
        try:
            while not any(task.done() for task in tasks):
                if all(server.started for server, _ in servers):
                    print(f'UET 工作流平台已启动： http://{HOST}:{WEB_PORT}/', flush=True)
                    break
                await asyncio.sleep(0.1)
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            already_stopping = all(server.should_exit for server, _ in servers)
            request_stop()
            await asyncio.gather(*tasks)
        if not already_stopping:
            raise RuntimeError('Web 或 Runner 异常退出，请检查终端日志。')


def _load_env_file(path: Path):
    if not path.is_file():
        return
    for raw in path.read_text(encoding='utf-8-sig', errors='replace').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _normalize_windows_env():
    _load_env_file(ROOT / '.env.local')
    # 清理可能由终端注入的代理变量，避免干扰内网 SVN 与大模型连接。
    for key in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy'):
        os.environ.pop(key, None)
    if os.name == 'nt':
        # 确保 svn.exe 能正常读取当前 Windows 用户的 %APPDATA%\Subversion\auth 缓存凭据。
        profile = str(Path.home())
        real_appdata = Path(profile) / 'AppData' / 'Roaming'
        cur_appdata = Path(os.environ['APPDATA']) if os.environ.get('APPDATA') else None
        if not cur_appdata or not (cur_appdata / 'Subversion' / 'auth').is_dir():
            if (real_appdata / 'Subversion' / 'auth').is_dir():
                os.environ['USERPROFILE'] = profile
                os.environ['APPDATA'] = str(real_appdata)


if __name__ == '__main__':
    # 保留 Uvicorn 的启动异常，方便在终端定位问题。
    import logging

    _normalize_windows_env()
    logging.basicConfig(level=logging.INFO, format='%(levelname)s: %(message)s')
    asyncio.run(serve(*load_apps()))
