"""基于系统配置的主干/分支映射与 svn mergeinfo，统一规划并检索各场景下的待合并提交。"""

import asyncio
import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from pydantic import Field

from ..clients.runner_client import RunnerFailure
from ..schemas import Model
from ..workflow.merge_catalog import resolve_branch_rel_path

SyncMode = Literal['SYNC_TO_LATEST', 'SYNC_TO_DATE', 'SYNC_TO_REV', 'FEATURE_SEARCH', 'CHECK_STATUS']

_LATEST_HINT = re.compile(r'最新|HEAD|全部未合并|没(?:有)?合并|未合并|同步到主干|追平|合(?:并)?到主干最新', re.I)
_STATUS_HINT = re.compile(r'(?:上次|目前|当前).{0,10}(?:合并到|合到)(?:哪|什么|多少)|落后多少|查看合并进度', re.I)
_CREATE_PLAN_HINT = re.compile(r'创建计划|生成计划|合并计划|并创建|要合并|需要合并|同步过来|合进来|合并到(?:主干|最新|\s*r?\d|\s*\d+月)', re.I)
_INCLUDE_MERGED_HINT = re.compile(r'包括已合并|含已合并|全部历史提交', re.I)
_INCLUDE_EARLIER_SKIPPED_HINT = re.compile(r'更早|全部历史未合|所有历史未合|所有漏合|全部漏合|历史跳过|不按水位', re.I)
_FULL_DATE = re.compile(r'(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?')
_MONTH_DAY = re.compile(r'(\d{1,2})月(\d{1,2})日?')
_RECENT_DAYS = re.compile(r'最近\s*(\d{1,3})\s*天')
_REV_NUM = re.compile(r'(?i)(?<![A-Za-z0-9_])r?([1-9]\d{4,8})(?![A-Za-z0-9_])')


class SyncQueryPlan(Model):
    mode: SyncMode = 'FEATURE_SEARCH'
    only_unmerged: bool = True
    after_last_merged: bool = False
    since_date: str = Field(default='', max_length=20)
    until_date: str = Field(default='', max_length=20)
    min_rev: int | None = Field(default=None, ge=1, le=2_147_483_647)
    max_rev: int | None = Field(default=None, ge=1, le=2_147_483_647)
    author: str = Field(default='', max_length=100)
    modules: list[str] = Field(default_factory=list, max_length=20)
    feature_topic: str = Field(default='', max_length=60)
    create_plan: bool = True


def _valid_date(text: str) -> str:
    value = (text or '').strip()
    if not re.fullmatch(r'20\d{2}-\d{2}-\d{2}', value):
        return ''
    try:
        date.fromisoformat(value)
        return value
    except ValueError:
        return ''


def _parse_dates_from_text(message: str, today: date) -> list[str]:
    found: list[str] = []
    for y, m, d in _FULL_DATE.findall(message):
        candidate = _valid_date(f'{int(y):04d}-{int(m):02d}-{int(d):02d}')
        if candidate:
            found.append(candidate)
    if not found:
        for m, d in _MONTH_DAY.findall(message):
            year = today.year
            candidate = _valid_date(f'{year:04d}-{int(m):02d}-{int(d):02d}')
            if candidate:
                if date.fromisoformat(candidate) > today + timedelta(days=30):
                    candidate = _valid_date(f'{year - 1:04d}-{int(m):02d}-{int(d):02d}')
                if candidate:
                    found.append(candidate)
    return found


def heuristic_sync_plan(message: str, available_modules: list[str], today: date | None = None) -> SyncQueryPlan:
    today = today or datetime.now(timezone(timedelta(hours=8))).date()
    text = (message or '').strip()
    selected_mods = [name for name in available_modules
                     if re.search(rf'(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])', text, re.I)]
    only_unmerged = not bool(_INCLUDE_MERGED_HINT.search(text))
    include_earlier_skipped = bool(_INCLUDE_EARLIER_SKIPPED_HINT.search(text))
    after_wm = not include_earlier_skipped

    dates = _parse_dates_from_text(text, today)
    recent_match = _RECENT_DAYS.search(text)
    revs = [int(v) for v in _REV_NUM.findall(text)]

    if _STATUS_HINT.search(text) and not _CREATE_PLAN_HINT.search(text):
        return SyncQueryPlan(mode='CHECK_STATUS', only_unmerged=True, after_last_merged=True,
                             modules=selected_mods, feature_topic='分支合并进度', create_plan=False)

    if dates:
        if len(dates) >= 2:
            since_d, until_d = min(dates[0], dates[1]), max(dates[0], dates[1])
            topic = f'{since_d} 至 {until_d} 待合并提交'
        elif re.search(r'(?:从|自|之后|以来)', text):
            since_d, until_d = dates[0], ''
            topic = f'{since_d} 以来待合并提交'
        else:
            since_d, until_d = '', dates[0]
            topic = f'截至 {until_d} 待合并提交'
        return SyncQueryPlan(mode='SYNC_TO_DATE', only_unmerged=only_unmerged, after_last_merged=after_wm,
                             since_date=since_d, until_date=until_d, modules=selected_mods,
                             feature_topic=topic, create_plan=True)

    if recent_match:
        days = max(1, min(int(recent_match.group(1)), 365))
        since_d = (today - timedelta(days=days)).isoformat()
        return SyncQueryPlan(mode='SYNC_TO_DATE', only_unmerged=only_unmerged, after_last_merged=after_wm,
                             since_date=since_d, until_date=today.isoformat(), modules=selected_mods,
                             feature_topic=f'最近 {days} 天待合并提交', create_plan=True)

    if revs and re.search(r'合并|同步|追平|未合', text):
        if len(revs) >= 2:
            lo, hi = min(revs[0], revs[1]), max(revs[0], revs[1])
            return SyncQueryPlan(mode='SYNC_TO_REV', only_unmerged=only_unmerged, after_last_merged=False,
                                 min_rev=lo, max_rev=hi, modules=selected_mods,
                                 feature_topic=f'r{lo}-r{hi} 待合并提交', create_plan=True)
        return SyncQueryPlan(mode='SYNC_TO_REV', only_unmerged=only_unmerged, after_last_merged=after_wm,
                             max_rev=revs[0], modules=selected_mods,
                             feature_topic=f'合并至 r{revs[0]}', create_plan=True)

    if _LATEST_HINT.search(text):
        return SyncQueryPlan(mode='SYNC_TO_LATEST', only_unmerged=True, after_last_merged=after_wm,
                             modules=selected_mods, feature_topic='追平主干最新提交', create_plan=True)

    return SyncQueryPlan(mode='FEATURE_SEARCH', only_unmerged=only_unmerged, after_last_merged=False,
                         modules=selected_mods, feature_topic='', create_plan=True)


async def plan_sync_query(llm, message: str, project_meta: dict, available_modules: list[str],
                          *, secrets=(), today: date | None = None) -> SyncQueryPlan:
    today = today or datetime.now(timezone(timedelta(hours=8))).date()
    fallback = heuristic_sync_plan(message, available_modules, today)
    if not llm or not getattr(llm, 'text_sdk', None):
        return fallback

    response = await llm.chat_json([
        {'role': 'system', 'content': (
            '你是海外游戏发行工作台的 SVN 合并查询意图解析器。'
            '重要业务规则：本平台合并方向固定为【主干 → 当前海外分支】。'
            '当用户说“把当前分支合并到主干最新 / 合并到主干xx月xx日 / 把没合并的内容合过来”时，'
            '意思是把【主干上尚未合并到当前分支】的改动同步过来，绝不是把分支合回主干！'
            '请把用户问题解析为严格 JSON 对象，字段：'
            'mode（SYNC_TO_LATEST | SYNC_TO_DATE | SYNC_TO_REV | FEATURE_SEARCH | CHECK_STATUS）、'
            'only_unmerged（布尔，默认 true；仅用户明确要看已合并历史时为 false）、'
            'after_last_merged（布尔：SYNC_TO_LATEST/SYNC_TO_DATE/CHECK_STATUS 为 true；按某功能找历史漏合时为 false）、'
            'since_date（YYYY-MM-DD 或空字符串）、until_date（YYYY-MM-DD 或空字符串，如“合并到12月5日”填该日期）、'
            'min_rev（整数或 null）、max_rev（整数或 null）、author（作者名或空字符串）、'
            'modules（用户明确限定的模块名数组，从 available_modules 中选，未限定则返回 []）、'
            'feature_topic（简短主题，不超过 30 字）、create_plan（布尔：仅纯问进度不建计划时为 false）。'
        )},
        {'role': 'user', 'content': json.dumps({
            'today': today.isoformat(),
            'project': {
                'id': project_meta.get('id', ''),
                'name': project_meta.get('name', ''),
                'target_lang': project_meta.get('target_lang', ''),
                'trunk_svn_url': project_meta.get('trunk_svn_url', ''),
                'branch_svn_url': project_meta.get('branch_svn_url', ''),
            },
            'available_modules': available_modules,
            'query': message[:1500],
        }, ensure_ascii=False)},
    ], secrets=secrets)
    if not isinstance(response, dict):
        return fallback
    try:
        parsed = SyncQueryPlan.model_validate({
            'mode': response.get('mode', fallback.mode),
            'only_unmerged': bool(response.get('only_unmerged', fallback.only_unmerged)),
            'after_last_merged': bool(response.get('after_last_merged', fallback.after_last_merged)),
            'since_date': _valid_date(str(response.get('since_date') or '')),
            'until_date': _valid_date(str(response.get('until_date') or '')),
            'min_rev': response.get('min_rev') if type(response.get('min_rev')) is int else None,
            'max_rev': response.get('max_rev') if type(response.get('max_rev')) is int else None,
            'author': str(response.get('author') or '').strip()[:100],
            'modules': [m for m in (response.get('modules') or []) if isinstance(m, str) and m in available_modules],
            'feature_topic': str(response.get('feature_topic') or '').strip()[:60] or fallback.feature_topic,
            'create_plan': bool(response.get('create_plan', fallback.create_plan)),
        })
        return parsed
    except ValueError:
        return fallback


async def retrieve_unmerged_by_mergeinfo(project_id: str, project_meta: dict, target_dirs: list[str],
                                         plan: SyncQueryPlan, *, mergeinfo_eligible, clean, dir_meta,
                                         limit: int = 100):
    branch_override = {}
    for mod in project_meta.get('export_modules_json') or []:
        if isinstance(mod, dict) and mod.get('relative_path'):
            key = mod['relative_path'].replace('\\', '/').strip('/').casefold()
            if mod.get('branch_relative_path'):
                branch_override[key] = mod['branch_relative_path'].replace('\\', '/').strip('/')

    selected_dirs = []
    for directory in target_dirs:
        mod_name, _, _ = dir_meta(directory)
        if plan.modules and mod_name not in plan.modules:
            continue
        selected_dirs.append(directory)
    selected_dirs = selected_dirs or list(target_dirs)

    semaphore = asyncio.Semaphore(4)

    branch_root_str = project_meta.get('branch_local_root') or ''
    branch_root = Path(branch_root_str) if branch_root_str else None
    ws_overrides = project_meta.get('workspace_module_paths') or None

    async def query_one(directory):
        mod_name, _, _ = dir_meta(directory)
        norm = directory.replace('\\', '/').strip('/').casefold()
        branch_rel = resolve_branch_rel_path(
            mod_name, directory,
            project_branch_path=branch_override.get(norm),
            workspace_overrides=ws_overrides,
            branch_root=branch_root,
        )
        async with semaphore:
            try:
                data = await mergeinfo_eligible(
                    project_id, directory, branch_rel,
                    after_last_merged=plan.after_last_merged,
                    since_date=plan.since_date, until_date=plan.until_date,
                    min_rev=plan.min_rev, max_rev=plan.max_rev,
                    author=plan.author, limit=min(max(limit, 50), 200),
                    include_logs=True,
                )
                if not isinstance(data, dict) or not isinstance(data.get('commits'), list):
                    raise ValueError
                return data
            except RunnerFailure as exc:
                return clean(str(exc), 300)
            except ValueError:
                return 'Runner 返回的 mergeinfo 格式无效，请检查 Runner 版本。'

    results = await asyncio.gather(*(query_one(d) for d in selected_dirs))
    commits, trunk_matches, dir_commits, errors = {}, {}, {}, []
    merge_status = {}

    for directory, res in zip(selected_dirs, results):
        mod_name, _, _ = dir_meta(directory)
        if isinstance(res, str):
            errors.append({'repo_side': 'trunk->branch', 'target_dir': clean(directory, 4096),
                           'mode': 'mergeinfo', 'message': res})
            continue
        merge_status[directory] = {
            'module_name': mod_name,
            'last_merged_rev': res.get('last_merged_rev'),
            'highest_merged_rev': res.get('highest_merged_rev'),
            'watermark_rev': res.get('watermark_rev'),
            'cherry_picked_revs': res.get('cherry_picked_revs') or [],
            'gap_revs_count': res.get('gap_revs_count', 0),
            'earlier_skipped_count': res.get('earlier_skipped_count', 0),
            'total_eligible_count': res.get('total_eligible_count', 0),
            'matched_count': len(res.get('commits', [])),
        }
        bucket = dir_commits.setdefault(directory, {})
        for row in res.get('commits', []):
            rev = row.get('rev')
            if type(rev) is not int:
                continue
            paths = {item['path']: clean(item.get('action', ''), 8) for item in row.get('changed_paths', [])
                     if isinstance(item, dict) and isinstance(item.get('path'), str)}
            clean_paths = {clean(path, 4096): action for path, action in paths.items()}
            entry = commits.setdefault(('trunk', rev), {
                'repo_side': 'trunk', 'rev': rev,
                'author': clean(row.get('author', ''), 100),
                'date': clean(row.get('date', ''), 60),
                'message': clean(row.get('message', ''), 500),
                'changed_paths': {},
            })
            entry['changed_paths'].update(clean_paths)
            dir_entry = bucket.setdefault(('trunk', rev), {
                'repo_side': 'trunk', 'rev': rev,
                'author': entry['author'], 'date': entry['date'],
                'message': entry['message'], 'changed_paths': {},
            })
            dir_entry['changed_paths'].update(clean_paths)
            if paths:
                trunk_matches.setdefault(directory, {}).setdefault(rev, set()).update(paths)

    sorted_commits = sorted(commits.values(), key=lambda row: (-row['rev'], row['repo_side']))
    samples = [{
        **entry,
        'changed_path_count': len(entry['changed_paths']),
        'changed_paths': [{'path': p, 'action': entry['changed_paths'][p]} for p in sorted(entry['changed_paths'])[:20]],
    } for entry in sorted_commits[:30]]

    commits_by_dir = {}
    for directory in selected_dirs:
        rows_for_dir = sorted(dir_commits.get(directory, {}).values(), key=lambda row: (-row['rev'], row['repo_side']))
        commits_by_dir[directory] = [{
            'repo_side': entry['repo_side'], 'rev': entry['rev'], 'author': entry['author'],
            'date': entry['date'], 'message': entry['message'],
            'changed_path_count': len(entry['changed_paths']),
            'changed_paths': [{'path': p, 'action': entry['changed_paths'][p]} for p in sorted(entry['changed_paths'])[:10]],
        } for entry in rows_for_dir]

    result = {
        'svn_commit_count': len(commits),
        'file_count': 0,
        'scan_targets': [],
        'errors': errors,
        'successful_queries': len(selected_dirs) - len(errors),
        'commits': samples,
        'commits_by_dir': commits_by_dir,
        'files': [],
        'merge_status': merge_status,
    }
    return result, trunk_matches
