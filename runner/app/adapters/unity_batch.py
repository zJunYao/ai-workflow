import os
from pathlib import Path

from pydantic import ValidationError

from .external_exe import Log, run_process
from ..config import executable, inside, read_json, write_json
from ..schemas import RunnerError, UnityResult

ENTRY = 'Assets/unity-editor-tools/Editor/Headless/UETHeadlessEntry.cs'


def check_lock(project: Path) -> None:
    if inside(project, 'Temp/UnityLockfile').exists():
        raise RunnerError('UNITY_PROJECT_IN_USE', '目标 Unity 工程正在使用，请先关闭编辑器。', 409)


def preflight(project: Path, exe: str) -> None:
    check_lock(project)
    if not inside(project, ENTRY).is_file():
        raise RunnerError('HEADLESS_ENTRY_MISSING', '请先将 UETHeadlessEntry.cs 从主干合并到目标分支。', 409)
    if not executable(exe):
        raise RunnerError('UNITY_UNAVAILABLE', '找不到配置中的 Unity.exe。', 503)


def run_unity(exe: str, project: Path, target: str, job_id: str, action: str, params: dict,
              directory: Path, timeout: float, log: Log) -> dict:
    preflight(project, exe)
    directory.mkdir(parents=True, exist_ok=True)
    job_input = directory / 'job_input.json'
    job_output = directory / 'job_output.json'
    unity_log = directory / 'unity.log'
    job_output.unlink(missing_ok=True)
    write_json(job_input, {'job_id': job_id, 'action': action, 'params': params})
    # 显式构造 Windows 子进程环境，避免 Unity Bee 继承 Path/PATH 等大小写重复键。
    env = {name.upper(): value for name, value in os.environ.items()} if os.name == 'nt' else None
    code, _, _ = run_process(exe, ['-batchmode', '-nographics', '-quit', '-buildTarget', target,
                                   '-projectPath', str(project), '-executeMethod', 'UET.Headless.UETHeadlessEntry.Run',
                                   '-uetJob', str(job_input), '-uetResult', str(job_output), '-logFile', str(unity_log)],
                              timeout, log, tool='UNITY', cwd=project, log_file=unity_log, check=False, env=env)
    if not job_output.is_file():
        raise RunnerError('UNITY_RESULT_MISSING', f'Unity 未写入结果（退出码 {code}），请查看日志。', 502)
    try:
        result = UnityResult.model_validate(read_json(job_output))
    except (ValueError, OSError, ValidationError) as exc:
        raise RunnerError('UNITY_RESULT_INVALID', 'Unity 结果 JSON 格式错误。', 502) from exc
    if result.job_id != job_id:
        raise RunnerError('UNITY_RESULT_INVALID', 'Unity 结果的 job_id 与当前任务不一致。', 502)
    if code != 0 or not result.success or result.error is not None:
        raise RunnerError('UNITY_FAILED', f'Unity 批处理失败（退出码 {code}）。', 502, result.model_dump())
    return result.model_dump()
