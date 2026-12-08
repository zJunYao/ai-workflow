import asyncio
import json
import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .config import read_json, write_json
from .schemas import Accepted, ErrorInfo, JobStatus, JobView, RunnerError

logger = logging.getLogger(__name__)
TERMINAL = {JobStatus.SUCCEEDED, JobStatus.FAILED}


def timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


class JobContext:
    def __init__(self, job_id: str, directory: Path):
        self.job_id = job_id
        self.directory = directory
        self.result: dict | None = None
        self.changed = asyncio.Event()
        self._loop = asyncio.get_running_loop()
        self._write_lock = threading.Lock()

    def log(self, message: str) -> None:
        with self._write_lock, (self.directory / 'run.log').open('a', encoding='utf-8', newline='\n') as handle:
            for line in str(message).splitlines() or ['']:
                handle.write(f'{timestamp()} {line}\n')
        self._loop.call_soon_threadsafe(self.changed.set)


class JobManager:
    def __init__(self, data_dir: Path):
        self.root = data_dir / 'jobs'
        self.root.mkdir(parents=True, exist_ok=True)
        self.active: dict[str, JobContext] = {}
        self.tasks: set[asyncio.Task] = set()
        self.keys: dict[tuple[str, str, str], tuple[str, str]] = {}

    def _save(self, job: JobView, key: str | None, fingerprint: str) -> None:
        payload = job.model_dump(mode='json')
        payload.update(idempotency_key=key, fingerprint=fingerprint)
        write_json(self.root / job.job_id / 'meta.json', payload)

    @staticmethod
    def _view(payload: dict) -> JobView:
        return JobView.model_validate({k: v for k, v in payload.items() if k in JobView.model_fields})

    def recover(self) -> None:
        for path in self.root.glob('*/meta.json'):
            try:
                payload = read_json(path)
                view = self._view(payload)
                if path.parent.name != view.job_id:
                    continue
                key = payload.get('idempotency_key')
                fingerprint = payload.get('fingerprint', '')
                if key:
                    self.keys[view.project_id, view.operation, key] = (view.job_id, fingerprint)
                if view.status not in TERMINAL:
                    view.status = JobStatus.FAILED
                    view.finished_at = timestamp()
                    if view.started_at:
                        elapsed = datetime.fromisoformat(view.finished_at) - datetime.fromisoformat(view.started_at)
                        view.duration_ms = max(0, round(elapsed.total_seconds() * 1000))
                    view.error = ErrorInfo(code='RUNNER_RESTARTED', message='Runner 重启中断了任务，请核实工作区后重试。')
                    if (path.parent / 'backup/manifest.json').is_file():
                        view.result = {'backup_id': view.job_id}
                    self._save(view, key, fingerprint)
            except (OSError, ValueError):
                logger.exception('无法恢复任务记录：%s', path)

    def get(self, job_id: str) -> JobView:
        try:
            return self._view(read_json(self.root / job_id / 'meta.json'))
        except FileNotFoundError as exc:
            raise RunnerError('JOB_NOT_FOUND', '找不到此任务。', 404) from exc

    def replay(self, project: str, operation: str, fingerprint: str, key: str | None) -> Accepted | None:
        index = (project, operation, key) if key else None
        if index and index in self.keys:
            job_id, previous = self.keys[index]
            if previous != fingerprint:
                raise RunnerError('IDEMPOTENCY_CONFLICT', '此幂等键已用于另一组参数。', 409)
            return Accepted(job_id=job_id, status=self.get(job_id).status)
        return None

    def submit(self, project: str, operation: str, fingerprint: str, key: str | None, work) -> Accepted:
        replay = self.replay(project, operation, fingerprint, key)
        if replay is not None:
            return replay
        index = (project, operation, key) if key else None
        view = JobView(job_id=uuid4().hex, project_id=project, operation=operation, created_at=timestamp())
        context = JobContext(view.job_id, self.root / view.job_id)
        context.directory.mkdir()
        (context.directory / 'run.log').touch()
        self._save(view, key, fingerprint)
        if index:
            self.keys[index] = (view.job_id, fingerprint)
        self.active[view.job_id] = context
        task = asyncio.create_task(self._run(view, context, key, fingerprint, work))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return Accepted(job_id=view.job_id)

    async def _run(self, view, context, key, fingerprint, work):
        start = time.monotonic()
        try:
            view.status = JobStatus.RUNNING
            view.started_at = timestamp()
            self._save(view, key, fingerprint)
            context.log(f'{view.operation} 开始')
            view.result = await work(context)
            view.status = JobStatus.SUCCEEDED
            context.log('任务完成')
        except Exception as exc:
            view.result = context.result
            view.status = JobStatus.FAILED
            if isinstance(exc, RunnerError):
                view.error = exc.info
            else:
                logger.exception('任务异常：%s', view.job_id)
                view.error = ErrorInfo(code='INTERNAL_ERROR', message=str(exc))
            context.log(f'{view.error.code}：{view.error.message}')
        finally:
            view.finished_at = timestamp()
            view.duration_ms = round((time.monotonic() - start) * 1000)
            try:
                self._save(view, key, fingerprint)
            finally:
                self.active.pop(view.job_id, None)
                context.changed.set()

    async def shutdown(self) -> None:
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)

    async def stream(self, job_id: str, offset: int):
        context = self.active.get(job_id)
        path = self.root / job_id / 'run.log'
        if offset > path.stat().st_size:
            offset = 0
        while True:
            if context:
                context.changed.clear()
            view = self.get(job_id)
            # 不跨 yield 保持文件打开，便于 Windows 上并行追加。
            with path.open('rb') as handle:
                handle.seek(offset)
                data = handle.read(64 * 1024)
                if data and not data.endswith(b'\n'):
                    data += handle.readline()
            lines = data.splitlines(keepends=True)
            for line in lines:
                if not line.endswith(b'\n') and view.status not in TERMINAL:
                    break
                offset += len(line)
                yield {'event': 'log', 'id': str(offset), 'data': line.decode('utf-8', errors='replace').rstrip('\r\n')}
            if lines and lines[-1].endswith(b'\n'):
                continue
            if view.status in TERMINAL:
                yield {'event': 'done', 'data': json.dumps({'job_id': job_id, 'status': view.status.value})}
                return
            if context:
                try:
                    await asyncio.wait_for(context.changed.wait(), timeout=1)
                except asyncio.TimeoutError:
                    pass
            else:
                await asyncio.sleep(0.25)
