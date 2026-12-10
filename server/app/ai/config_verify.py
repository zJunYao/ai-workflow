"""核验工作副本的 Lua 配置变动，并用主干日志定位候选修订。"""

import asyncio
import re

from ..clients.runner_client import RunnerFailure
from ..db.models import now
from ..schemas import bounds
from .conflict_analysis import get_model_json, normalized_path, read_log

LUA_CONFIG = 'trunk/src/mobile/3dscripts/lua_source/config'
XLSDATA = 'trunk/config/xlsdata'
OPTIMIZED = re.compile(r'^config_.*_optimized_.*\.lua$', re.I)


def config_names(path, *, lua=False):
    name = normalized_path(path).rsplit('/', 1)[-1].split('.', 1)[0].removeprefix('config_')
    if lua:
        name = name.split('_optimized_', 1)[0]
    return tuple(re.findall(r'[^\W_]+', name))


def related_files(entry, keywords, *, lua=False):
    matches = set()
    for change in entry['changed_paths']:
        path = change['path']
        if lua and not path.casefold().endswith('.lua'):
            continue
        parts = config_names(path, lua=lua)
        if any(any(parts[index:index + len(key)] == key for index in range(len(parts))) for key in keywords):
            matches.add(path)
    return matches


async def verify_xlsdata_config(project_id, *, svn_status, svn_log, llm, clean, secrets,
                                branch_config_path=LUA_CONFIG, trunk_config_path=LUA_CONFIG,
                                xlsdata_path=XLSDATA, version_range=''):
    try:
        rows = await svn_status(project_id, [branch_config_path])
        if not isinstance(rows, list) or any(not isinstance(row, dict)
            or not isinstance(row.get('path'), str) or not isinstance(row.get('status'), str) for row in rows):
            raise ValueError
    except (ValueError, TypeError) as exc:
        raise RunnerFailure('Runner 返回无效的 SVN 状态，未生成核验报告。') from exc

    scope = normalized_path(branch_config_path) + '/'
    blockers = sorted({row['path'] for row in rows if (normalized_path(row['path']).startswith(scope)
                       or normalized_path(row['path']) == scope.rstrip('/'))
                       and (row['status'] in {'C', '!', '~'} or row.get('tree_conflicted')
                            or row.get('properties') == 'conflicted')}, key=normalized_path)
    files = sorted({row['path'] for row in rows if not row.get('is_dir') and row['status'].strip()
                    and normalized_path(row['path']).startswith(scope)
                    and row['path'].casefold().endswith('.lua')}, key=normalized_path)
    optimized, unexpected = [], []
    for path in files:
        bucket = optimized if OPTIMIZED.fullmatch(normalized_path(path).rsplit('/', 1)[-1]) else unexpected
        bucket.append(path)
    report = {'verified_at': now(), 'config_path': branch_config_path,
              'status': 'WARNING' if unexpected else 'PASSED',
              'optimized_files': optimized, 'unexpected_files': unexpected,
               'suspected_missing_revisions': [], 'advice': '', 'log_warnings': [], 'blocking_paths': blockers}
    if blockers:
        report.update(status='BLOCKER', summary=f'Lua 配置目录内有 {len(blockers)} 项 SVN 冲突、缺失或阻挡。',
                      advice='请检查列出的 SVN 工作副本路径，处理后重新核验。')
        return report
    if not unexpected:
        report['summary'] = (f'核验通过：仅发现 {len(optimized)} 个 config_*_optimized_*.lua 文件变动。' if optimized
                             else '未发现待提交的 Lua 配置变动；此次检查无法确认配置是否已重生成。')
        return report

    config_log, xls_log = await asyncio.gather(
        read_log(svn_log, project_id, 'trunk', trunk_config_path, 30, verbose=True),
        read_log(svn_log, project_id, 'trunk', xlsdata_path, 30, verbose=True),
    )
    keywords = {config_names(path, lua=True) for path in unexpected} - {()}
    lua_matches = {row['rev']: matches for row in (config_log or [])[:30]
                   if (matches := related_files(row, keywords, lua=True))}
    selected = [bounds(part) for part in version_range.split(',')] if version_range else []
    revisions = {}
    for row in (xls_log or [])[:30]:
        revision = row['rev']
        if any(start <= revision <= end for start, end in selected):
            continue
        matching = related_files(row, keywords)
        lua_files = lua_matches.get(revision, set())
        if matching or (lua_files and row['changed_paths']):
            if not matching:
                matching = {change['path'] for change in row['changed_paths']}
            revisions[revision] = {'rev': revision, 'author': clean(row['author'], 100),
                'date': clean(row['date'], 40), 'message': clean(row['message'], 500),
                'matched_files': [clean(path, 4096) for path in sorted(matching | lua_files)]}

    candidates = [revisions[rev] for rev in sorted(revisions, reverse=True)]
    report['suspected_missing_revisions'] = candidates
    report['log_warnings'] = [f'未能读取主干 {name} 日志。' for name, rows in
                              [('Lua 配置', config_log), ('XlsData', xls_log)] if rows is None]
    report['summary'] = f'发现 {len(unexpected)} 个非 optimized Lua 变动，需核对生成输入及漏合版本。'
    report['advice'] = ('先排除工作副本已有改动，再比对对应配置表和 SVN 合并记录。'
                        + ('确认漏合后，按修订号从早到晚补合，并重新生成配置后再核验。' if candidates
                           else '近期日志没有给出可确认的候选，请扩大历史范围或检查生成工具版本。'))
    if candidates or lua_matches:
        model = await get_model_json(llm,
            '你是只读配置核验顾问。仅根据给出的证据用中文说明可能原因和人工补合顺序。'
            '不得猜测新版本号，不得声称已执行操作。仅返回 JSON：{"advice":"简明建议"}。',
            {'unexpected_files': [clean(path, 500) for path in unexpected[:30]],
             'lua_matches': [{'rev': rev, 'paths': [clean(path, 300) for path in sorted(paths)[:8]]}
                             for rev, paths in sorted(lua_matches.items(), reverse=True)],
             'xlsdata_candidates': [{**row, 'matched_files': row['matched_files'][:8]} for row in candidates[:10]],
             'log_warnings': report['log_warnings']}, secrets)
        if isinstance(model, dict) and set(model) == {'advice'} and isinstance(model['advice'], str) and model['advice'].strip():
            report['model_advice'] = clean(model['advice'], 1200)
    return report
