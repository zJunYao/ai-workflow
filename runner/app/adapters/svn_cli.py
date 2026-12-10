import hashlib
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote, unquote

from .external_exe import Log, run_process
from ..schemas import ChangedPath, LogEntry, RunnerError, StatusEntry


@dataclass(frozen=True)
class DiffEntry:
    path: str
    item: str
    kind: str


def parse_log(output: str) -> list[LogEntry]:
    entries = []
    for node in ET.fromstring(output).findall('logentry'):
        entry = LogEntry(rev=int(node.attrib['revision']), author=node.findtext('author') or '',
                         date=node.findtext('date') or '', message=node.findtext('msg') or '')
        if node.find('paths') is not None:
            entry.changed_paths = [ChangedPath(action=path.get('action', ''), path=path.text)
                                   for path in node.findall('paths/path') if path.text]
        entries.append(entry)
    return entries


def parse_diff(output: str) -> list[DiffEntry]:
    return [DiffEntry(node.text or '', node.attrib['item'], node.attrib['kind'])
            for node in ET.fromstring(output).findall('./paths/path')]


STATUS_CODES = {'added': 'A', 'modified': 'M', 'deleted': 'D', 'unversioned': '?',
                'missing': '!', 'conflicted': 'C', 'replaced': 'R', 'obstructed': '~', 'incomplete': '!'}


def parse_status(output: str) -> list[StatusEntry]:
    entries = []
    for node in ET.fromstring(output).findall('.//entry'):
        status = node.find('wc-status')
        if status is None:
            continue
        item = status.attrib['item']
        props = status.get('props', 'none')
        tree = status.get('tree-conflicted') == 'true'
        code = 'C' if tree or props == 'conflicted' else STATUS_CODES.get(item)
        if code is None and props == 'modified':
            code = 'M'
        if code:
            entries.append(StatusEntry(path=node.attrib['path'], status=code, item=item,
                                       properties=props, tree_conflicted=tree))
    return entries


def merge_output_entries(output: str, root: Path) -> list[tuple[str, str, str]]:
    """解析 svn merge 的三列状态输出，不依赖本地化的说明文字。"""
    result = []
    for line in output.splitlines():
        match = re.fullmatch(r'([ ADUGRC_E]{3})[ \t]+(.+)', line)
        if not match or not any(char not in ' ' for char in match[1]):
            continue
        code = match[1].replace('_', ' ')
        path = Path(match[2])
        if not path.is_absolute():
            path = root / path
        if not path.is_relative_to(root):
            continue
        action = 'C' if 'C' in code else next((value for value in code if value != ' '), None)
        if action:
            result.append((action, path.relative_to(root).as_posix(), code))
    return result


def conflict_kinds(entry: StatusEntry) -> list[str]:
    kinds = []
    if entry.item == 'conflicted':
        kinds.append('text')
    if entry.properties == 'conflicted':
        kinds.append('property')
    if entry.tree_conflicted:
        kinds.append('tree')
    return kinds


def peg(path: Path | str) -> str:
    # SVN 把最后一个 @ 后的部分当成 peg revision。
    return str(path) + ('@' if '@' in str(path) else '')


class SvnCli:
    def __init__(self, executable: str, timeout: float, log: Log = lambda _: None):
        self.executable = executable
        self.timeout = timeout
        self.logger = log

    @staticmethod
    def _auth_args(existing: tuple[str, ...] | list[str] = ()) -> list[str]:
        extra: list[str] = []
        user = os.environ.get('SVN_USERNAME', '').strip()
        pwd = os.environ.get('SVN_PASSWORD', '')
        config_dir = os.environ.get('SVN_CONFIG_DIR', '').strip()
        if user:
            extra.extend(['--username', user])
            if pwd:
                extra.extend(['--password', pwd])
            if '--no-auth-cache' not in existing:
                extra.append('--no-auth-cache')
        if config_dir and '--config-dir' not in existing:
            extra.extend(['--config-dir', config_dir])
        return extra

    def call(self, command: str, *args: str, xml: bool = False, cwd: Path | None = None) -> str:
        auth = self._auth_args(args)
        _, out, _ = run_process(self.executable, [command, '--non-interactive', '--trust-server-cert', *auth, *args],
                                self.timeout, self.logger, tool='SVN', echo_output=not xml, cwd=cwd)
        return out

    def url(self, path: Path) -> str:
        output = self.call('info', '--show-item', 'url', '--', peg(path)).strip()
        if not output:
            raise RunnerError('SVN_SOURCE_UNKNOWN', '无法确定主干模块的 SVN 地址。', 409)
        return output.splitlines()[-1].strip()

    @staticmethod
    def revision_args(ranges: list[tuple[int, int]]) -> list[str]:
        args = []
        for start, end in ranges:
            if start == end:
                args.extend(['-c', str(start)])
            else:
                args.extend(['-r', f'{start - 1}:{end}'])
        return args

    def merge(self, source_url: str, target: Path, ranges: list[tuple[int, int]], *, dry_run=False) -> str:
        # 预演不能 update；精准提交后工作副本可能处于混合版本。
        args = ['--dry-run', '--allow-mixed-revisions'] if dry_run else []
        # 某些 SVN 客户端不会正确剥离合并目标的 peg 后缀；用目标目录下的 . 避免歧义。
        command_args = [*args, '--accept', 'postpone', *self.revision_args(ranges),
                         '--', f'{source_url}@HEAD', '.']
        return self._merge(target, command_args)

    def reverse_merge(self, target: Path, revision: int) -> str:
        source_url = self.url(target)
        return self._merge(target, ['--accept', 'postpone', '-c', f'-{revision}', '--', f'{source_url}@HEAD', '.'])

    def _merge(self, target: Path, command_args: list[str]) -> str:
        auth = self._auth_args(command_args)
        code, stdout, stderr = run_process(self.executable,
                                            ['merge', '--non-interactive', '--trust-server-cert', *auth, *command_args],
                                            self.timeout, self.logger, tool='SVN', cwd=target, check=False)
        output = stdout + stderr
        if code and 'Summary of conflicts:' not in output and 'E155015' not in output:
            raise RunnerError('SVN_FAILED', f'SVN 退出码：{code}。', 502, {'output': output[-4000:]})
        return output

    def resolve(self, path: Path, accept: str) -> None:
        self.call('resolve', '--depth', 'empty', '--accept', accept, '--', peg(path))

    def delete(self, path: Path) -> None:
        self.call('delete', '--force', '--', peg(path))

    def add(self, path: Path) -> None:
        self.call('add', '--force', '--', peg(path))

    def resolve_tree_conflict(self, path: Path, accept: str) -> None:
        tc = None
        for entry in self.info([path]):
            node = entry.find('tree-conflict')
            if node is not None:
                tc = node
                break
        # SVN 命令行对树冲突仅允许 --accept working；先解除树冲突标记，再按主干/分支意图落盘。
        self.resolve(path, 'working')
        if accept != 'theirs-full' or tc is None:
            return
        action = tc.get('action', '')
        if action == 'delete':
            if path.exists():
                self.delete(path)
            return
        right = tc.find("version[@side='source-right']")
        if right is not None and right.get('kind') == 'file':
            repos_url = (right.get('repos-url') or '').rstrip('/')
            rel_path = (right.get('path-in-repos') or '').lstrip('/')
            revision = right.get('revision') or ''
            if repos_url and rel_path and revision:
                path.parent.mkdir(parents=True, exist_ok=True)
                source = f'{repos_url}/{quote(rel_path)}@{revision}'
                self.call('export', '--force', '-q', '--ignore-externals', '--ignore-keywords',
                          '-r', revision, '--', source, str(path))
                st = self.status([path], depth='empty')
                if st and st[0].item == 'unversioned':
                    self.add(path)

    @staticmethod
    def _chunk_paths(paths: list[Path], *, max_chars: int = 16000) -> list[list[Path]]:
        chunks: list[list[Path]] = []
        current: list[Path] = []
        used = 0
        for path in paths:
            cost = len(peg(path)) + 4
            if current and used + cost > max_chars:
                chunks.append(current)
                current, used = [], 0
            current.append(path)
            used += cost
        if current:
            chunks.append(current)
        return chunks

    def info(self, paths: list[Path]) -> list[ET.Element]:
        entries: list[ET.Element] = []
        for chunk in self._chunk_paths(paths):
            entries.extend(ET.fromstring(self.call('info', '--xml', '--depth', 'empty', '--',
                                                   *map(peg, chunk), xml=True)).findall('entry'))
        return entries

    def changed_properties(self, path: Path) -> set[str]:
        def properties(*args):
            output = self.call('proplist', '--verbose', '--xml', '--depth', 'empty', *args, '--', peg(path), xml=True)
            return {node.attrib['name']: (node.get('encoding'), node.text) for node in
                    ET.fromstring(output).findall('./target/property')}

        base, working = properties('-r', 'BASE'), properties()
        return {name for name in base.keys() | working.keys() if base.get(name) != working.get(name)}

    def has_binary_mime_type(self, path: Path) -> bool:
        output = self.call('proplist', '--verbose', '--xml', '--depth', 'empty', '--', peg(path), xml=True)
        node = ET.fromstring(output).find("./target/property[@name='svn:mime-type']")
        if node is None:
            return False
        mime = (node.text or '').partition(';')[0].strip().lower()
        return bool(node.get('encoding') or (mime and not mime.startswith('text/')
                    and mime not in {'image/x-xbitmap', 'image/x-xpixmap'}))

    def revert_recursive(self, path: Path) -> None:
        self.call('revert', '-R', '--', peg(path))

    def log_range(self, path: Path, first_rev: int, last_rev: int, limit: int, *, verbose: bool = True) -> list[LogEntry]:
        args = ['-v', '--stop-on-copy'] if verbose else []
        scope = None
        if verbose:
            info = ET.fromstring(self.call('info', '--xml', '--', peg(path), xml=True))
            relative_url = info.findtext('./entry/relative-url', '')
            if not relative_url.startswith('^/'):
                raise RunnerError('SVN_SCOPE_UNKNOWN', '无法确定检索目录在 SVN 仓库中的位置。', 409)
            scope = unquote(relative_url[1:]).rstrip('/')
        entries = parse_log(self.call('log', '--xml', *args, '-r', f'{last_rev}:{first_rev}', '-l', str(limit),
                                      '--', peg(path), xml=True))
        if not verbose or scope is None:
            return entries
        return [
            entry.model_copy(update={'changed_paths': [
                item for item in entry.changed_paths if item.path == scope or item.path.startswith(scope + '/')
            ]}) for entry in entries
        ]

    def mergeinfo_revs(self, source_url: str, target: Path, *, kind: str = 'eligible') -> list[int]:
        if kind not in {'merged', 'eligible'}:
            raise ValueError('kind must be merged or eligible')
        output = self.call('mergeinfo', '--show-revs', kind, '--', f'{source_url}@HEAD', peg(target), xml=True)
        revs = []
        for line in output.splitlines():
            match = re.fullmatch(r'r(\d+)', line.strip())
            if match:
                revs.append(int(match.group(1)))
        return sorted(set(revs))

    def log(self, path: Path, limit: int, *, verbose=False, path_filter='', keyword='') -> list[LogEntry]:
        include_paths = verbose or bool(keyword)
        args = []
        if include_paths:
            args = ['-v', '--stop-on-copy', '--no-auth-cache']
            info = ET.fromstring(self.call('info', '--xml', '--no-auth-cache', '--', peg(path), xml=True))
            relative_url = info.findtext('./entry/relative-url', '')
            if not relative_url.startswith('^/'):
                raise RunnerError('SVN_SCOPE_UNKNOWN', '无法确定检索目录在 SVN 仓库中的位置。', 409)
            scope = unquote(relative_url[1:]).rstrip('/')
        entries = parse_log(self.call('log', '--xml', *args, '-r', 'HEAD:1', '-l', str(limit), '--', peg(path), xml=True))
        if not include_paths:
            return entries
        pattern, term = path_filter.casefold(), keyword.casefold()
        results = []
        for entry in entries:
            # 同一次提交可能包含其它目录，只展示白名单查询目标下的变动路径。
            changed = [item for item in entry.changed_paths if item.path == scope or item.path.startswith(scope + '/')]
            if term and term not in entry.message.casefold() and not any(term in item.path.casefold() for item in changed):
                continue
            if verbose and pattern:
                changed = [item for item in changed if fnmatchcase(item.path.casefold(), pattern)]
                if not changed:
                    continue
            results.append(entry.model_copy(update={'changed_paths': changed}) if verbose else
                           LogEntry(rev=entry.rev, author=entry.author, date=entry.date, message=entry.message))
        return results

    def revision_files(self, unity_root: Path, paths: list[str], revision: int) -> list[dict]:
        info = ET.fromstring(self.call('info', '--xml', '--', peg(unity_root), xml=True)).find('entry')
        url = info.findtext('url') if info is not None else None
        if not url:
            raise RunnerError('SVN_BRANCH_UNKNOWN', '无法确定项目的 SVN 分支地址。', 409)
        result = []
        with TemporaryDirectory() as directory:
            target = Path(directory) / 'file'
            for path in paths:
                source = f'{url.rstrip("/")}/{quote(path)}@HEAD'
                history = ET.fromstring(self.call('info', '--xml', '-r', str(revision), '--', source, xml=True))
                entry = history.find('entry')
                head = ET.fromstring(self.call('info', '--xml', '-r', 'HEAD', '--', source, xml=True)).find('entry')
                if any(item is None or item.get('kind') != 'file' or
                       item.find('commit') is None or item.find('commit').get('revision') != str(revision)
                       for item in (entry, head)):
                    raise RunnerError('SVN_REVISION_MISMATCH', f'该文件在指定修订中未变更，或已被后续修订替换：{path}', 409)
                self.call('export', '-q', '--ignore-externals', '--ignore-keywords', '-r', str(revision), '--', source, str(target))
                with target.open('rb') as stream:
                    result.append({'path': path, 'sha256': hashlib.file_digest(stream, 'sha256').hexdigest()})
                target.unlink()
        return result

    def revisions(self, path: Path, first: int, last: int) -> list[int]:
        return [entry.rev for entry in parse_log(self.call('log', '-q', '--xml', '-r', f'{last}:{first}',
                                                            '--', peg(path), xml=True))]

    def diff(self, path: Path, revision: int) -> list[DiffEntry]:
        return parse_diff(self.call('diff', '--summarize', '--xml', '-c', str(revision), '--', peg(path), xml=True))

    def status(self, paths: list[Path], *, depth: str = 'infinity') -> list[StatusEntry]:
        if not paths:
            return []
        merged: dict[str, StatusEntry] = {}
        for chunk in self._chunk_paths(paths):
            output = self.call('status', '--xml', '--ignore-externals', '--depth', depth, '--',
                               *[peg(path) for path in chunk], xml=True)
            for entry in parse_status(output):
                merged[entry.path] = entry
        return list(merged.values())

    def update(self, path: Path, revision: int | None = None) -> str:
        args = ['-r', str(revision)] if revision is not None else []
        return self.call('update', '--ignore-externals', '--accept', 'postpone', *args, '--', peg(path))

    def revert(self, path: Path) -> None:
        self.call('revert', '--depth', 'empty', '--', peg(path))

    def commit(self, paths: list[Path], message: str, directory: Path) -> int | None:
        for path in paths:
            if path.is_dir():
                raise RunnerError('COMMIT_FILE_REQUIRED', '提交必须显式列出文件，不接受目录。')
        entries = self.status(paths, depth='empty')
        if any(entry.status not in {'A', 'M', 'D', 'R'} for entry in entries):
            raise RunnerError('COMMIT_PATH_NOT_READY', '提交清单含有未 add、缺失或冲突的路径。', 409,
                              [entry.model_dump() for entry in entries])
        if not entries:
            return None
        return self.commit_targets({Path(entry.path): 'file' for entry in entries}, message, directory)

    def commit_targets(self, kinds: dict[Path, str], message: str, directory: Path) -> int | None:
        with TemporaryDirectory(dir=directory) as temp:
            targets = Path(temp) / 'targets.txt'
            log_message = Path(temp) / 'message.txt'
            target_text = '\n'.join(map(peg, kinds)) + '\n'
            targets.write_text(target_text, encoding='utf-8')
            selected = targets
            expected = {Path(os.path.normpath(path)): kind for path, kind in kinds.items()}

            def matches(path):
                try:
                    info = self.call('info', '--xml', '--depth', 'empty', '--targets', str(path), xml=True)
                except RunnerError as exc:
                    if exc.info.code != 'SVN_FAILED':
                        raise
                    return False
                actual = {Path(os.path.normpath(node.attrib['path'])): node.get('kind')
                          for node in ET.fromstring(info).findall('entry')}
                if actual.keys() != expected.keys():
                    return False
                if any(actual[path] != 'file' for path, kind in expected.items() if kind == 'file'):
                    raise RunnerError('COMMIT_FILE_REQUIRED', '提交必须显式列出文件，不接受目录。')
                return actual == expected

            if not matches(targets):
                if os.name == 'nt' and not target_text.isascii():
                    # SVN 1.14 的 --encoding 只作用于提交说明，--targets 按系统代码页读取。
                    selected = Path(temp) / 'targets-native.txt'
                    try:
                        selected.write_bytes(target_text.encode('mbcs'))
                    except UnicodeEncodeError as exc:
                        raise RunnerError('SVN_TARGET_ENCODING', 'SVN 无法按系统代码页读取选定文件名。', 422) from exc
                if selected == targets or not matches(selected):
                    raise RunnerError('SVN_TARGET_ENCODING', 'SVN 读取的文件清单与审批清单不一致。', 409)
            log_message.write_text(message, encoding='utf-8')
            output = self.call('commit', '--depth', 'empty', '--encoding', 'UTF-8',
                               '--targets', str(selected), '-F', str(log_message))
        match = re.search(r'(?im)^(?:Committed revision |(?:提交|已提交)版本\s*|提交后的版本为\s*)(\d+)', output)
        return int(match[1]) if match else None

    def merge_commit(self, mergeinfo_dirs: list[Path], paths: list[Path], message: str, directory: Path) -> int | None:
        """只提交审批目录（mergeinfo 属性目录及合并新增/删除/替换的目录）和审批文件；目录均以 --depth empty 提交。"""
        entries = {Path(entry.path): entry for entry in self.status([*mergeinfo_dirs, *paths], depth='empty')}
        for path in mergeinfo_dirs:
            entry = entries.get(path)
            if not entry or entry.tree_conflicted:
                raise RunnerError('MERGEINFO_NOT_READY', '合并记录目录存在冲突或未纳管状态。', 409)
            if entry.status in {'A', 'D', 'R'}:
                if entry.status != 'D' and not path.is_dir():
                    raise RunnerError('MERGEINFO_DIR_REQUIRED', 'mergeinfo_dirs 必须全部为目录。', 409)
                if entry.status == 'D' and not any(node.get('kind') == 'dir' for node in self.info([path])):
                    raise RunnerError('MERGEINFO_DIR_REQUIRED', 'mergeinfo_dirs 必须全部为目录。', 409)
                continue
            if not path.is_dir():
                raise RunnerError('MERGEINFO_DIR_REQUIRED', 'mergeinfo_dirs 必须全部为现有目录。', 409)
            changed_props = self.changed_properties(path)
            if (entry.item != 'normal' or entry.properties != 'modified' or entry.status != 'M'
                    or not changed_props or not changed_props <= {'svn:mergeinfo', 'svn:ignore', 'svn:global-ignores'}):
                raise RunnerError('MERGEINFO_NOT_READY', '合并记录目录必须只有未冲突的 svn:mergeinfo / svn:ignore 属性修改。', 409)
        for path in paths:
            if path.is_dir():
                raise RunnerError('COMMIT_FILE_REQUIRED', '提交文件清单不能包含目录。', 409)
            entry = entries.get(path)
            if not entry or entry.status not in {'A', 'M', 'D', 'R'}:
                raise RunnerError('COMMIT_PATH_NOT_READY', '提交清单含有未 add、缺失、冲突或未修改的路径。', 409)
        kinds = dict.fromkeys(mergeinfo_dirs, 'dir') | dict.fromkeys(paths, 'file')
        return self.commit_targets(kinds, message, directory)
