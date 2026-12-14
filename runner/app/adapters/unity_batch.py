import errno
import logging
import os
import re
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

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


TRANSLATE_TOOL = 'Assets/Editor/TranslateTool/TranslateTool.cs'
_TORTOISE_METHOD = re.compile(
    r'^[ \t]*(?:private\s+|public\s+|internal\s+)?static\s+void\s+TortoiseSvnCommit\s*'
    r'\(\s*List\s*<\s*string\s*>\s*\w+\s*,\s*string\s+\w+\s*\)\s*\{',
    re.MULTILINE,
)
_BATCH_GUARD = re.compile(
    r'^[ \t]*(?:private\s+|public\s+|internal\s+)?static\s+void\s+TortoiseSvnCommit\s*'
    r'\(\s*List\s*<\s*string\s*>\s*\w+\s*,\s*string\s+\w+\s*\)\s*\{\s*'
    r'if\s*\(\s*Application\.isBatchMode\s*\)\s*(?:return\s*;|\{\s*return\s*;\s*\})',
    re.MULTILINE,
)


def _strip_cs_comments_and_strings(code: str) -> str:
    # 注释和字符串中的示例不能作为批处理保护；逐字符替换为空格，保留换行与原始偏移量。
    return re.sub(
        r'//[^\n]*|/\*[\s\S]*?\*/|@\$?"(?:""|[^"])*"|"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'',
        lambda token: re.sub(r'[^\n]', ' ', token.group()), code,
    )


def _in_editor_scope(stripped_code: str, offset: int) -> bool:
    directives = re.findall(r'^[^\S\n]*#[^\S\n]*(if|elif|else|endif|undef)\b([^\n]*)',
                            stripped_code[:offset], re.MULTILINE)
    editor_branches = []
    for directive, condition in directives:
        if directive == 'undef':
            if condition.strip() == 'UNITY_EDITOR':
                return False
        elif directive == 'if':
            editor_branches.append(condition.strip() == 'UNITY_EDITOR')
        elif not editor_branches:
            return False
        elif directive == 'endif':
            editor_branches.pop()
        else:
            editor_branches[-1] = False
    return all(editor_branches)


def _inspect_translate_tool(project: Path, action: str) -> tuple[Path | None, int | None]:
    """检查 TranslateTool.cs 批处理保护状态。
    返回 (None, None) 表示无需临时注入；返回 (path, insert_offset) 表示需在运行时临时注入并还原；
    无法确认安全跳过交互式 SVN 弹窗时抛出 TRANSLATE_TOOL_BATCH_UNSUPPORTED。
    """
    source = inside(project, TRANSLATE_TOOL)
    if not source.is_file():
        return None, None
    # 使用原始字节解码（不做 \r\n -> \n 换行归一化），确保返回的字符偏移量与运行时注入完全一致。
    code = source.read_bytes().decode('utf-8-sig', errors='replace')
    if action == 'TRANSLATE_EXPORT':
        legacy = r'^[ \t]*SaveTranslateVersions\(versions\);\s*TortoiseSvnCommit\('
    else:
        legacy = (r'^[ \t]*if \(IsAutoSvnCommit\(\)\)\s*\{\s*SvnCommitAllChanges\(commitPaths,[^\n]*\n'
                  r'\s*\}\s*else\s*\{\s*TortoiseSvnCommit\(commitPaths,')
    if not re.search(legacy, code, re.MULTILINE):
        return None, None

    stripped = _strip_cs_comments_and_strings(code)
    if len(re.findall(r'\bvoid\s+TortoiseSvnCommit\s*\(', stripped)) == 1:
        guard = _BATCH_GUARD.search(stripped)
        if guard and _in_editor_scope(stripped, guard.start()):
            return None, None
        method = _TORTOISE_METHOD.search(stripped)
        if method and _in_editor_scope(stripped, method.start()):
            return source, method.end()
    raise RunnerError('TRANSLATE_TOOL_BATCH_UNSUPPORTED',
                      '当前 TranslateTool 的文本批处理无法确认会跳过交互式 SVN 提交。请检查分支工具的批处理保护。', 409)


def check_translate_tool(project: Path, action: str) -> None:
    _inspect_translate_tool(project, action)


def _write_bytes_atomic(path: Path, data: bytes) -> None:
    with NamedTemporaryFile(dir=path.parent, suffix='.uet-tmp', delete=False) as handle:
        temp = Path(handle.name)
        handle.write(data)
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def guarded_translate_tool(project: Path, action: str, log: Log = logger.warning):
    if action not in ('TRANSLATE_EXPORT', 'TRANSLATE_APPLY'):
        yield
        return
    source, insert_offset = _inspect_translate_tool(project, action)
    if source is None or insert_offset is None:
        yield
        return
    original_bytes = source.read_bytes()
    has_bom = original_bytes.startswith(b'\xef\xbb\xbf')
    code = original_bytes.decode('utf-8-sig')
    eol = '\r\n' if '\r\n' in code else '\n'
    patched = code[:insert_offset] + f'{eol}        if (Application.isBatchMode) {{ return; }}' + code[insert_offset:]
    patched_bytes = patched.encode('utf-8-sig' if has_bom else 'utf-8')
    completed = False
    try:
        _write_bytes_atomic(source, patched_bytes)
        log('[UNITY] 已为 TranslateTool.cs 临时注入 batchmode 保护，执行完毕后将自动还原。')
        yield
        completed = True
    finally:
        try:
            _write_bytes_atomic(source, original_bytes)
            log('[UNITY] 已还原 TranslateTool.cs 原始内容。')
        except OSError as exc:
            message = f'TranslateTool.cs 自动还原失败，请手动执行 svn revert：{exc}'
            try:
                log(f'[UNITY] {message}')
            except Exception:
                logger.warning('%s', message)
            if completed:
                raise RunnerError('TRANSLATE_TOOL_RESTORE_FAILED', message, 500) from exc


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
    with injected_headless_entry(project, log), guarded_translate_tool(project, action, log):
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
