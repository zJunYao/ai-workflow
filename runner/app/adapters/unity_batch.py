import errno
import logging
import os
import re
from contextlib import contextmanager
from pathlib import Path

from pydantic import ValidationError

from .external_exe import Log, run_process
from ..config import executable, inside, read_json, write_json
from ..schemas import RunnerError, UnityResult

ENTRY = 'Assets/unity-editor-tools/Editor/Headless/UETHeadlessEntry.cs'
TEMPLATE = Path(__file__).resolve().parents[2] / 'unity_bridge' / 'UETHeadlessEntry.cs'
logger = logging.getLogger(__name__)


def check_lock(project: Path) -> None:
    if inside(project, 'Temp/UnityLockfile').exists():
        raise RunnerError('UNITY_PROJECT_IN_USE', '目标 Unity 工程正在使用，请先关闭编辑器。', 409)


def preflight(project: Path, exe: str) -> None:
    check_lock(project)
    if not inside(project, 'Assets').is_dir():
        raise RunnerError('UNITY_ASSETS_MISSING', '目标 Unity 工程缺少 Assets 目录，请检查工程相对路径。', 409)
    if not TEMPLATE.is_file():
        raise RunnerError('HEADLESS_ENTRY_MISSING', 'Runner 缺少 UETHeadlessEntry.cs 模板，请检查部署文件。', 409)
    if not executable(exe):
        raise RunnerError('UNITY_UNAVAILABLE', '找不到配置中的 Unity.exe。', 503)


def check_translate_tool(project: Path, action: str) -> None:
    source = inside(project, 'Assets/Editor/TranslateTool/TranslateTool.cs')
    if not source.is_file():
        return
    # 只匹配旧版文本导出和回导中的两个直接提交点，不推断其他 C# 调用是否合法。
    code = source.read_text(encoding='utf-8-sig', errors='replace')
    if action == 'TRANSLATE_EXPORT':
        legacy = r'^[ \t]*SaveTranslateVersions\(versions\);\s*TortoiseSvnCommit\('
    else:
        legacy = (r'^[ \t]*if \(IsAutoSvnCommit\(\)\)\s*\{\s*SvnCommitAllChanges\(commitPaths,[^\n]*\n'
                  r'\s*\}\s*else\s*\{\s*TortoiseSvnCommit\(commitPaths,')
    if not re.search(legacy, code, re.MULTILINE):
        return

    # 注释和字符串中的示例不能作为批处理保护；保留换行以便识别预处理指令。
    code = re.sub(
        r'//[^\n]*|/\*[\s\S]*?\*/|@\$?"(?:""|[^"])*"|"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'',
        lambda token: re.sub(r'[^\n]', ' ', token.group()), code,
    )
    # 只接受唯一且确定在 Editor 中编译的提交方法，批处理判断须是第一条语句。
    batch_guard = (r'^[ \t]*(?:private\s+)?static\s+void\s+TortoiseSvnCommit\s*'
                   r'\(\s*List\s*<\s*string\s*>\s*\w+\s*,\s*string\s+\w+\s*\)\s*\{\s*'
                   r'if\s*\(\s*Application\.isBatchMode\s*\)\s*(?:return\s*;|\{\s*return\s*;\s*\})')
    guard = re.search(batch_guard, code, re.MULTILINE)
    if guard and len(re.findall(r'\bvoid\s+TortoiseSvnCommit\s*\(', code)) == 1:
        directives = re.findall(r'^[^\S\n]*#[^\S\n]*(if|elif|else|endif|undef)\b([^\n]*)',
                                code[:guard.start()], re.MULTILINE)
        editor_branches = []
        for directive, condition in directives:
            if directive == 'undef':
                if condition.strip() == 'UNITY_EDITOR':
                    break
            elif directive == 'if':
                editor_branches.append(condition.strip() == 'UNITY_EDITOR')
            elif not editor_branches:
                break
            elif directive == 'endif':
                editor_branches.pop()
            else:
                editor_branches[-1] = False
        else:
            if all(editor_branches):
                return
    raise RunnerError('TRANSLATE_TOOL_BATCH_UNSUPPORTED',
                      '当前 TranslateTool 的文本批处理无法确认会跳过交互式 SVN 提交。请检查分支工具的批处理保护。', 409)


@contextmanager
def injected_headless_entry(project: Path, log: Log = logger.warning):
    entry = inside(project, ENTRY)
    if entry.is_file():
        yield
        return

    entry_meta = inside(project, f'{ENTRY}.meta')
    had_entry_meta = entry_meta.exists()
    template = TEMPLATE.read_bytes()
    assets = inside(project, 'Assets')
    parent = entry.parent
    missing_dirs = []
    while parent != assets and not parent.is_dir():
        missing_dirs.append(parent)
        parent = parent.parent

    created_dirs = []
    injected = False
    completed = False
    cleanup_errors = []

    def remove_file(path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            cleanup_errors.append(f'{path}：{exc}')

    try:
        for directory in reversed(missing_dirs):
            meta = directory.with_suffix('.meta')
            had_meta = meta.exists()
            directory.mkdir()
            created_dirs.append((directory, None if had_meta else meta))
        with entry.open('xb') as handle:
            injected = True
            handle.write(template)
        yield
        completed = True
    finally:
        if injected:
            remove_file(entry)
            if not had_entry_meta:
                remove_file(entry_meta)
        for directory, meta in reversed(created_dirs):
            # 保留其他进程或 Unity 写入的无关文件，只清理本次新建的空目录。
            try:
                directory.rmdir()
            except FileNotFoundError:
                pass
            except OSError as exc:
                if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                    cleanup_errors.append(f'{directory}：{exc}')
                continue
            if meta is not None:
                remove_file(meta)
        if cleanup_errors:
            message = '临时 Unity 入口清理失败，请检查文件是否仍被占用。'
            try:
                log(f'[UNITY] {message} {"；".join(cleanup_errors)}')
            except Exception:
                logger.warning('%s %s', message, '；'.join(cleanup_errors))
            if completed:
                raise RunnerError('HEADLESS_ENTRY_CLEANUP_FAILED', message, 500, cleanup_errors)


def run_unity(exe: str, project: Path, target: str, job_id: str, action: str, params: dict,
              directory: Path, timeout: float, log: Log) -> dict:
    preflight(project, exe)
    if action in ('TRANSLATE_EXPORT', 'TRANSLATE_APPLY'):
        check_translate_tool(project, action)
    directory.mkdir(parents=True, exist_ok=True)
    job_input = directory / 'job_input.json'
    job_output = directory / 'job_output.json'
    unity_log = directory / 'unity.log'
    job_output.unlink(missing_ok=True)
    write_json(job_input, {'job_id': job_id, 'action': action, 'params': params})
    # 显式构造 Windows 子进程环境，避免 Unity Bee 继承 Path/PATH 等大小写重复键。
    env = {name.upper(): value for name, value in os.environ.items()} if os.name == 'nt' else None
    with injected_headless_entry(project, log):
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
