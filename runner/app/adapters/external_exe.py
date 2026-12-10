import codecs
import contextlib
import os
import queue
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from ..config import executable
from ..schemas import RunnerError

Log = Callable[[str], None]


def decode_output(raw: bytes) -> str:
    try:
        return raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        return raw.decode('gbk', errors='replace')


def stop_tree(process: subprocess.Popen) -> None:
    if os.name == 'nt':
        taskkill = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/taskkill.exe'
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run([str(taskkill), '/PID', str(process.pid), '/T', '/F'],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
                           creationflags=subprocess.CREATE_NO_WINDOW)
    else:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
    if process.poll() is None:
        process.kill()
    process.wait(timeout=10)


def run_process(exe: str, args: list[str], timeout: float, log: Log, *, tool: str,
                cwd: Path | None = None, log_file: Path | None = None,
                check: bool = True, echo_output: bool = True,
                env: Mapping[str, str] | None = None,
                idle_timeout: float | None = None) -> tuple[int, str, str]:
    command = executable(exe)
    if not command:
        raise RunnerError(f'{tool}_UNAVAILABLE', f'找不到 {tool} 可执行文件。', 503)
    log(f'[{tool}] 启动：{args[0] if args else command}')
    try:
        process = subprocess.Popen([command, *args], cwd=cwd, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False, env=env,
                                   **({'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt'
                                      else {'start_new_session': True}))
    except OSError as exc:
        raise RunnerError(f'{tool}_START_FAILED', str(exc), 503) from exc

    messages: queue.Queue[tuple[int, bytes | None]] = queue.Queue(maxsize=256)
    buffers: list[list[bytes]] = [[], []]
    ended = 0
    stopping = threading.Event()

    def enqueue(message):
        while not stopping.is_set():
            try:
                messages.put(message, timeout=0.2)
                return
            except queue.Full:
                continue

    def read_pipe(index, pipe):
        with pipe:
            try:
                for line in iter(pipe.readline, b''):
                    enqueue((index, line))
                    if stopping.is_set():
                        break
            finally:
                enqueue((index, None))

    for index, pipe in enumerate((process.stdout, process.stderr)):
        threading.Thread(target=read_pipe, args=(index, pipe), daemon=True).start()

    now_mono = time.monotonic()
    deadline = now_mono + timeout
    last_activity = now_mono
    offset = 0
    decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
    remainder = ''

    def tail(final: bool = False):
        nonlocal offset, remainder
        if log_file is None or not log_file.is_file():
            return
        with log_file.open('rb') as handle:
            handle.seek(offset)
            chunk = handle.read()
            offset = handle.tell()
        text = remainder + decoder.decode(chunk, final=final)
        lines = text.split('\n')
        remainder = lines.pop() if not final else ''
        for line in lines:
            if line.strip():
                log(f'[Unity.log] {line.rstrip()}')

    try:
        while ended < 2 or process.poll() is None:
            now_mono = time.monotonic()
            remaining = deadline - now_mono
            if remaining <= 0:
                raise RunnerError(f'{tool}_TIMEOUT', f'{tool} 超时（{timeout:g} 秒）。', 504)
            if idle_timeout is not None:
                idle_remaining = idle_timeout - (now_mono - last_activity)
                if idle_remaining <= 0:
                    raise RunnerError(f'{tool}_TIMEOUT', f'{tool} 连续 {idle_timeout:g} 秒无输出，疑似卡死。', 504)
                wait_slice = min(remaining, idle_remaining, 0.2)
            else:
                wait_slice = min(remaining, 0.2)
            try:
                index, line = messages.get(timeout=wait_slice)
            except queue.Empty:
                tail()
                continue
            if line is None:
                ended += 1
            else:
                last_activity = time.monotonic()
                buffers[index].append(line)
                if echo_output or index == 1:
                    log(f'[{tool}] {decode_output(line).rstrip()}')
            if messages.empty():
                tail()
        tail(final=True)
    except BaseException:
        stop_tree(process)
        tail(final=True)
        raise
    finally:
        stopping.set()
    stdout, stderr = (decode_output(b''.join(lines)) for lines in buffers)
    if check and process.returncode:
        raw_out = (stderr or stdout).strip()
        err_lines = [line.strip() for line in raw_out.splitlines() if line.strip()][:3]
        detail_msg = ' | '.join(err_lines)[:360]
        suffix = f'（{detail_msg}）' if detail_msg else ''
        raise RunnerError(f'{tool}_FAILED', f'{tool} 退出码：{process.returncode}{suffix}。',
                          502, {'output': raw_out[-4000:]})
    log(f'[{tool}] 退出码：{process.returncode}')
    return process.returncode, stdout, stderr


def extract_text(exe: str, source: Path, output: Path, timeout: float, log: Log, *,
                 idle_timeout: float | None = None) -> None:
    run_process(exe, ['--source-directory', str(source), '--output-file', str(output)], timeout, log,
                tool='ITE', cwd=Path(executable(exe)).parent if executable(exe) else None,
                idle_timeout=idle_timeout)
    if not output.is_file():
        raise RunnerError('ITE_OUTPUT_MISSING', 'ImageTextExtractor 未生成 Excel。', 502)
