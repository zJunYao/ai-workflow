import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path

from .schemas import RunnerError


class DirectoryLocks:
    def __init__(self, max_unity_concurrency: int):
        self._active: set[Path] = set()
        self._condition = asyncio.Condition()
        self.unity_semaphore = asyncio.Semaphore(max_unity_concurrency)
        self.unity_in_use = 0
        self._waiting = 0

    @property
    def busy(self):
        return bool(self._active or self._waiting or self.unity_in_use)

    @staticmethod
    def key(path: Path) -> str:
        return os.path.normcase(str(path.resolve()))

    def locked(self, path: Path) -> bool:
        path_key = Path(self.key(path))
        return self._overlaps(path_key)

    def _overlaps(self, path: Path) -> bool:
        return any(path.is_relative_to(key) or key.is_relative_to(path) for key in self._active)

    @asynccontextmanager
    async def hold(self, *paths: Path):
        keys = {Path(self.key(path)) for path in paths}
        async with self._condition:
            self._waiting += 1
            try:
                await self._condition.wait_for(lambda: not any(self._overlaps(key) for key in keys))
            finally:
                self._waiting -= 1
            self._active.update(keys)
        try:
            yield
        finally:
            async with self._condition:
                self._active.difference_update(keys)
                self._condition.notify_all()

    @asynccontextmanager
    async def unity(self):
        async with self.unity_semaphore:
            self.unity_in_use += 1
            try:
                yield
            finally:
                self.unity_in_use -= 1


@asynccontextmanager
async def single_instance(data_dir: Path):
    """锁定记录目录，避免多个 worker 分别持有进程内目录锁。"""
    data_dir.mkdir(parents=True, exist_ok=True)
    with (data_dir / 'runner.lock').open('a+b') as lock:
        try:
            if os.name == 'nt':
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RunnerError('RUNNER_ALREADY_ACTIVE', '此数据目录已有 Runner，请使用单 worker。', 503) from exc
        yield
