import asyncio
import re
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, field_validator

from ..clients.runner_client import RunnerFailure
from ..schemas import Model, RelativeFile


_QUERY_PATTERNS = (
    re.compile(r'(?:查找|找|搜|搜索|查询|查|看看)(?:一下|下|一查)?\s*([A-Za-z0-9_\-\u4e00-\u9fff]{1,40}?)(?:图集|图片|资源|功能|模块|界面|系统)?(?:相关)?(?:的)?(?:提交|改动|变更|修改|记录|版本)'),
    re.compile(r'(?:关于|有关)\s*([A-Za-z0-9_\-\u4e00-\u9fff]{1,40}?)(?:图集|图片|资源|功能|模块)?(?:的)?(?:提交|改动|变更|记录)'),
)
_GENERIC_TERMS = {'最近', '最新', '所有', '全部', '一下', '什么', '哪些', '图片', '图集', '代码', '资源', '功能', '提交', '改动', '变更'}


def extract_query_keyword(message: str) -> str:
    text = (message or '').strip()
    if not text:
        return ''
    for pattern in _QUERY_PATTERNS:
        match = pattern.search(text)
        if match:
            candidate = match.group(1).strip(' "\'“”‘’《》【】()（）')
            if candidate and candidate not in _GENERIC_TERMS:
                return candidate
    # 回退：提取英文/数字代号（如 HD、super_welfare、VIP）
    for token in re.findall(r'[A-Za-z][A-Za-z0-9_-]{1,30}', text):
        if token.lower() not in {'svn', 'git', 'ui', 'png', 'lua', 'ai', 'f8tw', 'f8vn', 'f8th', 'f8b'}:
            return token
    return ''


SkillName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Keyword = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]


class RetrievalConfig(Model):
    limit: int = Field(default=50, ge=1, le=200)
    path_filter: str = Field(default='', max_length=256)
    keyword: str = Field(default='', max_length=256)
    file_pattern: str = Field(default='*.png', min_length=1, max_length=512)
    max_results: int = Field(default=200, ge=1, le=500)
    inspect_image_size: bool = False

    @field_validator('file_pattern')
    @classmethod
    def nonempty_pattern(cls, value):
        if not any(part.strip() for part in value.split(',')):
            raise ValueError('请至少填写一个文件通配符。')
        return value


class SkillData(Model):
    project_id: str = Field(pattern=r'^(?:_global|[A-Za-z0-9][A-Za-z0-9_-]{0,63})$')
    name: SkillName
    description: str = Field(default='', max_length=1000)
    trigger_keywords_json: list[Keyword] = Field(default_factory=list, max_length=30)
    repo_side: Literal['trunk', 'branch', 'both'] = 'trunk'
    target_dirs_json: list[RelativeFile] = Field(min_length=1, max_length=20)
    retrieval_mode: Literal['svn_log_verbose', 'dir_scan', 'both'] = 'svn_log_verbose'
    retrieval_config_json: RetrievalConfig = Field(default_factory=RetrievalConfig)
    instructions: str = Field(default='', max_length=4000)
    allow_plan_card: bool = False
    enabled: bool = True

    @field_validator('target_dirs_json')
    @classmethod
    def unique_directories(cls, values):
        if len({value.casefold() for value in values}) != len(values):
            raise ValueError('目标目录不能重复。')
        return values


async def retrieve_skill(project_id, skill, *, svn_log, scan_files, clean, query_keyword=''):
    config = RetrievalConfig.model_validate(skill['retrieval_config_json'])
    effective_keyword = config.keyword or (query_keyword if not config.path_filter else '')
    sides = ('trunk', 'branch') if skill['repo_side'] == 'both' else (skill['repo_side'],)
    modes = ('svn_log_verbose', 'dir_scan') if skill['retrieval_mode'] == 'both' else (skill['retrieval_mode'],)
    semaphore = asyncio.Semaphore(4)

    async def retrieve(side, directory, mode):
        async with semaphore:
            try:
                if mode == 'svn_log_verbose':
                    rows = await svn_log(project_id, side, directory, config.limit, verbose=True,
                                         path_filter=config.path_filter, keyword=effective_keyword)
                    if not isinstance(rows, list) or any(not isinstance(row, dict)
                            or type(row.get('rev')) is not int or not 1 <= row['rev'] <= 2_147_483_647
                            or not isinstance(row.get('changed_paths'), list) for row in rows):
                        raise ValueError
                    return rows
                data = await scan_files(project_id, side, directory, config.file_pattern,
                                        config.max_results, config.inspect_image_size)
                if not isinstance(data, dict) or not isinstance(data.get('files'), list) or type(data.get('total_matched')) is not int:
                    raise ValueError
                return data
            except RunnerFailure as exc:
                return clean(str(exc), 300)
            except ValueError:
                return 'Runner 返回数据格式不符，请检查 Runner 版本。'

    targets = [(side, directory, mode) for side in sides for directory in skill['target_dirs_json'] for mode in modes]
    results = await asyncio.gather(*(retrieve(*target) for target in targets))
    commits, files, errors, trunk_matches, dir_commits = {}, {}, [], {}, {}
    scan_targets = []
    for (side, directory, mode), result in zip(targets, results):
        context = {'repo_side': side, 'target_dir': clean(directory, 4096)}
        if isinstance(result, str):
            errors.append({**context, 'mode': mode, 'message': result})
        elif mode == 'svn_log_verbose':
            bucket = dir_commits.setdefault(directory, {})
            for row in result:
                rev = row['rev']
                paths = {item['path']: clean(item.get('action', ''), 8) for item in row['changed_paths']
                         if isinstance(item, dict) and isinstance(item.get('path'), str)}
                clean_paths = {clean(path, 4096): action for path, action in paths.items()}
                entry = commits.setdefault((side, rev), {'repo_side': side, 'rev': rev,
                    'author': clean(row.get('author', ''), 100), 'date': clean(row.get('date', ''), 60),
                    'message': clean(row.get('message', ''), 500), 'changed_paths': {}})
                entry['changed_paths'].update(clean_paths)
                dir_entry = bucket.setdefault((side, rev), {'repo_side': side, 'rev': rev,
                    'author': entry['author'], 'date': entry['date'], 'message': entry['message'], 'changed_paths': {}})
                dir_entry['changed_paths'].update(clean_paths)
                if side == 'trunk' and paths:
                    trunk_matches.setdefault(directory, {}).setdefault(rev, set()).update(paths)
        else:
            scan_targets.append({**context, 'total_matched': result['total_matched'], 'truncated': bool(result.get('truncated'))})
            for row in result['files']:
                if not isinstance(row, dict) or not isinstance(row.get('rel_path'), str):
                    continue
                rel_path = f"{directory}/{row['rel_path']}"
                files.setdefault((side, rel_path.casefold()), {'repo_side': side, 'rel_path': clean(rel_path, 4096),
                    'mtime': clean(row.get('mtime', ''), 60),
                    **{key: row[key] if type(row.get(key)) is int else None for key in ('size_bytes', 'width', 'height')}})

    # 重叠目录的总数按各扫描目标计；可见文件样例去重。
    summaries = {'svn_commit_count': len(commits), 'file_count': sum(row['total_matched'] for row in scan_targets),
                 'scan_targets': scan_targets, 'errors': errors, 'successful_queries': len(targets) - len(errors)}
    sorted_commits = sorted(commits.values(), key=lambda row: (-row['rev'], row['repo_side']))
    samples = []
    for entry in sorted_commits[:30]:
        changed = entry['changed_paths']
        samples.append({**entry, 'changed_path_count': len(changed), 'changed_paths': [
            {'path': path, 'action': changed[path]} for path in sorted(changed)[:20]]})
    commits_by_dir = {}
    for directory in skill['target_dirs_json']:
        rows_for_dir = sorted(dir_commits.get(directory, {}).values(), key=lambda row: (-row['rev'], row['repo_side']))
        commits_by_dir[directory] = [{
            'repo_side': entry['repo_side'], 'rev': entry['rev'], 'author': entry['author'],
            'date': entry['date'], 'message': entry['message'],
            'changed_path_count': len(entry['changed_paths']),
            'changed_paths': [{'path': path, 'action': entry['changed_paths'][path]} for path in sorted(entry['changed_paths'])[:10]],
        } for entry in rows_for_dir]
    return {**summaries, 'commits': samples, 'commits_by_dir': commits_by_dir, 'files': list(files.values())[:50]}, trunk_matches
