import os
import shutil
from pathlib import Path
from tempfile import NamedTemporaryFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from zipfile import BadZipFile

from .adapters import image_ops, unity_batch
from .adapters.external_exe import decode_output
from .adapters.svn_cli import SvnCli, conflict_kinds, merge_output_entries
from .config import Project, Settings, allowed_absolute, inside, read_json, write_json
from .job_manager import JobContext, JobManager
from .schemas import ExpectedItem, RunnerError, StatusEntry, revision_ranges


def copy_atomic(source: Path, target: Path):
    with NamedTemporaryFile(dir=target.parent, suffix='.uet-tmp', delete=False) as handle:
        temp = Path(handle.name)
    try:
        shutil.copyfile(source, temp)
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)


def merge_excel(project: Project, excel_path: str, directory: Path) -> dict:
    excel = Path(excel_path)
    if excel.is_absolute():
        excel = allowed_absolute(excel, (project.art_export_root, project.branch_local_root))
    else:
        excel = inside(project.art_export_root, excel_path)
    if excel.suffix.lower() != '.xlsx' or not excel.is_file():
        raise RunnerError('EXCEL_NOT_FOUND', '找不到指定的 .xlsx 文件。', 404)
    target = inside(project.scripts, 'game.json')
    if not target.is_file():
        raise RunnerError('GAME_JSON_NOT_FOUND', '翻译目录中没有 game.json。', 404)
    data = read_json(target)
    if not isinstance(data, dict):
        raise RunnerError('INVALID_GAME_JSON', 'game.json 必须为原文到翻译条目的对象。')
    try:
        book = load_workbook(excel, read_only=True, data_only=False)
    except (OSError, BadZipFile, InvalidFileException, ValueError) as exc:
        raise RunnerError('INVALID_EXCEL', '无法打开回传的翻译 Excel。', 422) from exc
    translations = {}
    try:
        for index, (source, translated) in enumerate(book.active.iter_rows(min_col=1, max_col=2), 1):
            if source.value is None or translated.value is None or not str(translated.value).strip():
                continue
            if index == 1 and str(source.value).strip().casefold() in {'原文', '源文', 'source', 'string'} and str(translated.value).strip().casefold() in {'译文', '翻译', 'translate', 'translation'}:
                continue
            if source.data_type == 'f' or translated.data_type == 'f':
                raise RunnerError('EXCEL_FORMULA_NOT_ALLOWED', f'第 {index} 行包含公式。', 422)
            key, value = (str(cell.value).replace('\r\n', '\n') for cell in (source, translated))
            if key in translations and translations[key] != value:
                raise RunnerError('EXCEL_DUPLICATE_SOURCE', f'第 {index} 行有冲突的重复译文。', 422)
            translations[key] = value
    finally:
        book.close()
    added = updated = unchanged = 0
    for source, translated in translations.items():
        if source not in data:
            data[source] = {'String': source, 'Translate': translated, 'SourceFiles': []}
            added += 1
        elif data[source].get('Translate') != translated:
            data[source]['Translate'] = translated
            updated += 1
        else:
            unchanged += 1
    backup = None
    if added or updated:
        backup = directory / 'game.json.bak'
        shutil.copyfile(target, backup)
        write_json(target, data)
    return {'added': added, 'updated': updated, 'unchanged': unchanged, 'game_json_path': str(target),
            'backup_path': str(backup) if backup else None}


def translation_config(project: Project) -> dict:
    config = inside(project.scripts, 'config.json')
    if not config.is_file():
        raise RunnerError('TRANSLATE_CONFIG_MISSING', '翻译目录中没有 config.json。', 404)
    patterns = read_json(config).get('TranslatePatterns')
    if not isinstance(patterns, dict) or not patterns:
        raise RunnerError('TRANSLATE_CONFIG_INVALID', 'TranslatePatterns 未配置。')
    for pattern in patterns.values():
        source = allowed_absolute(Path(pattern['Source']), (project.trunk_local_root, project.branch_local_root))
        allowed_absolute(Path(pattern['Output']), (project.branch_local_root,))
        for field in ('Include', 'Exclude'):
            for selection in pattern.get(field, []):
                inside(source, selection)
    return patterns


def translate_export(settings: Settings, project: Project, ctx: JobContext) -> dict:
    exe = settings.unity_exe(project)
    unity_batch.preflight(project.unity_project, exe)
    patterns = translation_config(project)
    game_json = inside(project.scripts, 'game.json')
    before = read_json(game_json) if game_json.is_file() else {}
    defaults = settings.runner.defaults
    excel = inside(project.scripts, 'game.xlsx')
    original_time = excel.stat().st_mtime_ns if excel.is_file() else None
    result = unity_batch.run_unity(exe, project.unity_project, project.build_target or defaults.build_target,
                                  ctx.job_id, 'TRANSLATE_EXPORT', {}, ctx.directory, defaults.unity_timeout_seconds, ctx.log)
    if not excel.is_file() or excel.stat().st_mtime_ns == original_time:
        raise RunnerError('TRANSLATE_EXCEL_MISSING', 'Unity 未生成新的 game.xlsx。', 502)
    after = read_json(game_json)
    count = sum(key not in before or set(item.get('SourceFiles', [])) - set(before[key].get('SourceFiles', [])) != set()
                for key, item in after.items())
    return {'excel_path': str(excel), 'exclude': {name: cfg.get('Exclude', []) for name, cfg in patterns.items()},
            'incremental_count': count, 'unity': result}


def branch_module(project: Project, name: str) -> Path:
    module = project.module(name)
    return inside(project.branch_local_root, module.branch_relative_path or module.relative_path)


def relative(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix()


def status_map(svn: SvnCli, root: Path, paths: list[Path]) -> dict:
    result = {}
    for entry in svn.status(paths):
        target = allowed_absolute(Path(entry.path), (root,))
        result[relative(root, target)] = entry
    return result


def merge_target(project: Project, request) -> Path:
    branch = inside(project.branch_local_root, request.branch_rel_path or request.module_rel_path)
    if not branch.is_dir():
        raise RunnerError('MERGE_TARGET_NOT_FOUND', '分支合并目录不存在。', 404)
    return branch


def merge_source(project: Project, request) -> Path:
    trunk = inside(project.trunk_local_root, request.module_rel_path)
    if not trunk.is_dir():
        raise RunnerError('MERGE_TARGET_NOT_FOUND', '主干合并目录不存在。', 404)
    return trunk


def merge_preview(svn: SvnCli, project: Project, request) -> dict:
    trunk, branch = merge_source(project, request), merge_target(project, request)
    ranges = revision_ranges(request.version_range)
    source_url = svn.url(trunk)
    output = svn.merge(source_url, branch, ranges, dry_run=True)
    changes = {}
    conflicts = {}
    for action, path, columns in merge_output_entries(output, branch):
        label = relative(project.branch_local_root, inside(branch, '' if path == '.' else path))
        changes[action, label] = {'action': action, 'path': label}
        for column, kind in zip(columns, ('text', 'property', 'tree')):
            if column == 'C':
                conflicts[label, kind] = {'path': label, 'kind': kind}
    return {'source_url': source_url,
            'target_rel_path': relative(project.branch_local_root, branch),
            'ranges': ranges, 'changes': list(changes.values()), 'conflicts': list(conflicts.values()),
            'has_conflicts': bool(conflicts)}


def conflict_snippet(path: Path) -> tuple[bool, str | None]:
    try:
        if not path.is_file():
            return False, None
        limit = 2 * 1024 * 1024
        with path.open('rb') as stream:
            sample = stream.read(8192)
            if b'\x00' in sample:
                return True, None
            if path.stat().st_size > limit:
                return False, None
            data = sample + stream.read(limit - len(sample) + 1)
    except OSError:
        return False, None
    if len(data) > limit:
        return False, None
    blocks = []
    in_conflict = False
    for line in decode_output(data).splitlines():
        if line.startswith('<<<<<<<'):
            in_conflict = True
        if in_conflict:
            blocks.append(line)
        if line.startswith('>>>>>>>'):
            in_conflict = False
        if len(blocks) == 120:
            break
    return False, '\n'.join(blocks) if blocks else None


def check_merge_status(svn: SvnCli, root: Path, target: Path, allow_dirty: bool) -> None:
    # 忽略未纳入版本控制的本地文件/目录（?，如 .vscode/.git/临时目录），只检查受控改动与冲突。
    entries = [entry for entry in svn.status([target]) if entry.status != '?']
    if (entries and not allow_dirty) or any(entry.status in {'C', '!', '~'} for entry in entries):
        details = [{**entry.model_dump(), 'path': relative(root, Path(entry.path))} for entry in entries]
        preview = '、'.join(f"[{item['status']}] {item['path']}" for item in details[:5])
        more = f' 等共 {len(details)} 项' if len(details) > 5 else ''
        raise RunnerError('DIRTY_WORKING_COPY', f'目标合并工作区存在本地改动或冲突：{preview}{more}。', 409, details)


def merge_status(svn: SvnCli, branch: Path) -> dict[Path, StatusEntry]:
    return {allowed_absolute(Path(entry.path), (branch,)): entry for entry in svn.status([branch])}


def merge_conflicts(entries: dict[Path, StatusEntry], root: Path) -> list[dict]:
    conflicts = []
    for path, entry in entries.items():
        for kind in conflict_kinds(entry):
            binary, snippet = conflict_snippet(path) if kind == 'text' else (False, None)
            conflicts.append({'path': relative(root, path), 'kind': kind, 'tree_conflicted': entry.tree_conflicted,
                              'is_binary': binary, 'conflict_snippet': snippet})
    return conflicts


def merge_result(svn: SvnCli, project: Project, request) -> dict:
    trunk, branch = merge_source(project, request), merge_target(project, request)
    root = project.branch_local_root
    check_merge_status(svn, root, branch, request.allow_dirty_workspace)
    svn.update(branch)
    check_merge_status(svn, root, branch, request.allow_dirty_workspace)
    ranges = revision_ranges(request.version_range)
    source_url = svn.url(trunk)
    svn.merge(source_url, branch, ranges)
    entries = merge_status(svn, branch)
    changed_files = []
    mergeinfo_dirs = []
    for path, entry in entries.items():
        if entry.item == 'unversioned':
            continue
        is_dir = path.is_dir()
        if not path.exists() and entry.item == 'deleted':
            is_dir = any(node.get('kind') == 'dir' for node in svn.info([path]))
        label = relative(root, path)
        if (is_dir and entry.item == 'normal' and entry.properties == 'modified' and not entry.tree_conflicted
                and 'svn:mergeinfo' in svn.changed_properties(path)):
            mergeinfo_dirs.append(label)
        changed_files.append({'path': label, 'status': entry.status, 'item': entry.item,
                              'properties': entry.properties, 'is_dir': is_dir})
    conflicts = merge_conflicts(entries, root)
    return {'source_url': source_url, 'target_rel_path': relative(root, branch), 'merged_ranges': ranges,
            'changed_files': changed_files, 'mergeinfo_dirs': mergeinfo_dirs,
            'conflicts': conflicts, 'has_conflicts': bool(conflicts)}


def merge_abort(svn: SvnCli, project: Project, request) -> dict:
    branch = merge_target(project, request)
    artifacts = set()
    if request.remove_unversioned:
        # 只认 SVN 元数据指明的冲突残留；后缀相同的用户文件不在清单中。
        for path, entry in merge_status(svn, branch).items():
            if not conflict_kinds(entry):
                continue
            for node in svn.info([path]):
                for conflict in node.findall("conflict[@operation='merge']"):
                    for name in ('prev-base-file', 'prev-wc-file', 'cur-base-file', 'prop-file'):
                        value = conflict.findtext(name)
                        if value:
                            artifacts.add(allowed_absolute(Path(value), (branch,)))
    svn.revert_recursive(branch)
    removed = 0
    remaining = merge_status(svn, branch)
    for path in artifacts.intersection(remaining):
        if remaining[path].item == 'unversioned' and allowed_absolute(path, (branch,)).is_file():
            path.unlink()
            del remaining[path]
            removed += 1
    return {'reverted': True, 'removed_unversioned_count': removed,
            'remaining_status': [{**entry.model_dump(), 'path': relative(project.branch_local_root, path)}
                                 for path, entry in remaining.items()]}


def merge_resolve(settings: Settings, project: Project, request, svn: SvnCli, ctx: JobContext) -> dict:
    branch = merge_target(project, request)
    root = project.branch_local_root
    resolutions = {}
    for item in request.resolutions:
        path = allowed_absolute(inside(root, item.path), (branch,))
        if path in resolutions and resolutions[path] != item.accept:
            raise RunnerError('DUPLICATE_RESOLUTION', '同一路径不能指定不同的冲突处理策略。', 422)
        resolutions[path] = item.accept
    before = merge_status(svn, branch)
    attempted = {path: accept for path, accept in resolutions.items()
                 if path in before and conflict_kinds(before[path])}
    for path, accept in attempted.items():
        svn.resolve(path, accept)
    after = merge_status(svn, branch)
    remaining = merge_conflicts(after, root)
    result = {'resolved_count': sum(path not in after or not conflict_kinds(after[path]) for path in attempted),
              'remaining_conflicts': remaining, 'unity_result': None}
    ctx.result = result
    if request.rebuild_atlas and not remaining:
        unity = project.unity_project
        unity_batch.check_lock(unity)
        changed_paths = []
        for path in after.keys() | attempted.keys():
            if not path.is_relative_to(unity / 'Assets') or not path.is_file():
                continue
            if path in after and after[path].item == 'unversioned':
                continue
            asset = path.relative_to(unity)
            if {'UISprite', 'UIAtlas'}.intersection(asset.parts[:-1]):
                changed_paths.append(asset.as_posix())
        if changed_paths:
            defaults = settings.runner.defaults
            result['unity_result'] = unity_batch.run_unity(settings.unity_exe(project), unity,
                request.build_target or project.build_target or defaults.build_target, ctx.job_id,
                'REBUILD_ATLAS_BY_PATHS', {'changed_paths': sorted(changed_paths),
                                            'bundle_ui_atlas': request.bundle_ui_atlas},
                ctx.directory / 'unity', defaults.unity_timeout_seconds, ctx.log)
    return result


def merge_commit(project: Project, request, svn: SvnCli, directory: Path) -> dict:
    unity_batch.check_lock(project.unity_project)
    root = project.branch_local_root
    mergeinfo = list(dict.fromkeys(inside(root, path) for path in request.mergeinfo_dirs))
    paths = list(dict.fromkeys(inside(root, path) for path in request.paths))
    revision = svn.merge_commit(mergeinfo, paths, request.message, directory)
    return {'revision': revision,
            'committed_files': [relative(root, path) for path in paths],
            'committed_mergeinfo_dirs': [relative(root, path) for path in mergeinfo]}


def signature(path: Path):
    if path.is_file():
        return image_ops.file_md5(path)
    return 'directory' if path.is_dir() else None


def import_build(settings: Settings, project: Project, request, svn: SvnCli, ctx: JobContext) -> dict:
    root = project.branch_local_root
    unity_project = project.unity_project
    exe = settings.unity_exe(project)
    if len(set(request.modules)) != len(request.modules):
        raise RunnerError('DUPLICATE_MODULE', '回导模块名单含重复项。')
    modules = {name: branch_module(project, name) for name in request.modules}
    batch = inside(project.art_export_root, request.batch_code)
    if not batch.is_dir():
        raise RunnerError('BATCH_NOT_FOUND', '找不到要回导的批次。', 404)
    unity_batch.preflight(unity_project, exe)
    if request.translate_types:
        unity_batch.check_translate_tool(unity_project, 'TRANSLATE_APPLY')
    patterns = translation_config(project) if request.translate_types else {}
    scopes = {unity_project, *modules.values()}
    for pattern in patterns.values():
        for field in ('Output', 'Source'):
            target = Path(pattern[field])
            if target.is_relative_to(root):
                scopes.add(target if target.is_dir() else target.parent)
    scopes = sorted(path for path in scopes if path.is_dir())
    dirty = status_map(svn, root, scopes)
    if (dirty and not request.allow_dirty_workspace) or any(item.status in {'C', '~', '!'} for item in dirty.values()):
        raise RunnerError('DIRTY_WORKING_COPY', '目标工作区存在本地改动或冲突。', 409,
                          [entry.model_dump() for entry in dirty.values()])
    for target in sorted({unity_project, *modules.values()}):
        if target.is_dir():
            svn.update(target)
    baseline = status_map(svn, root, scopes)
    if (baseline and not request.allow_dirty_workspace) or any(item.status in {'C', '~', '!'} for item in baseline.values()):
        raise RunnerError('DIRTY_WORKING_COPY', '更新后的目标工作区存在改动或冲突。', 409,
                          [entry.model_dump() for entry in baseline.values()])
    if request.translate_types:
        unity_batch.check_translate_tool(unity_project, 'TRANSLATE_APPLY')

    backup = ctx.directory / 'backup'
    backup.mkdir()
    manifest_path = backup / 'manifest.json'
    manifest = {'project_id': request.project_id, 'branch_root': str(root), 'files': {}, 'generated': {},
                'baseline': list(baseline), 'complete': False}
    write_json(manifest_path, manifest)
    result = {'backup_id': ctx.job_id, 'backup_dir': str(backup), 'applied_files': [], 'skipped_over_limit': [],
              'skipped_not_in_branch': [], 'pending_next_batch': [], 'unity': []}
    ctx.result = result
    candidates = []
    for name, destination in modules.items():
        source = inside(batch, name)
        if not source.is_dir():
            raise RunnerError('MODULE_EXPORT_NOT_FOUND', f'批次中没有模块：{name}', 404)
        module_meta = image_ops.module_manifest(batch, name)
        meta = read_json(module_meta) if module_meta.is_file() else None
        if request.mode == 'partial' and meta is None:
            raise RunnerError('SOURCE_MANIFEST_MISSING', '部分回导需要原始导出 MD5 清单。', 409)
        if meta:
            originals = {item['rel_path']: item for item in meta['result']['files']}
            selection = meta.get('keep_paths', list(originals))
        else:
            originals = {}
            selection = [relative(source, path) for path in image_ops.pngs(source)]
        for rel in selection:
            picture = image_ops.png_path(source, rel)
            label = f'{name}/{rel}'
            target = image_ops.png_path(destination, rel)
            original = originals.get(rel)
            if original:
                source_target = image_ops.png_path(destination, original.get('source_rel_path', rel))
                if source_target.is_file():
                    target = source_target
            if not picture.is_file():
                if request.mode == 'partial':
                    result['pending_next_batch'].append(label)
                    continue
                raise RunnerError('IMG_MISSING', f'回传图片缺失：{label}', 409)
            digest = image_ops.file_md5(picture)
            if request.mode == 'partial' and digest == original['md5']:
                result['pending_next_batch'].append(label)
                continue
            if picture.stat().st_size >= project.res_size_limit_bytes:
                result['skipped_over_limit'].append(label)
                continue
            if not target.is_file():
                result['skipped_not_in_branch'].append(label)
                continue
            expected = ExpectedItem(module=name, rel_path=rel, width=original['width'] if original else 1,
                                    height=original['height'] if original else 1, src_md5=digest)
            validation = image_ops.validate_images(batch, [expected], 'strict', project.res_size_limit_bytes)
            issues = [item.model_dump() for item in validation.issues if original or item.code != 'IMG_SIZE_MISMATCH']
            if issues:
                raise RunnerError('RETURNED_IMAGE_INVALID', f'回传图片校验失败：{label}', 409, issues)
            if signature(target) != digest:
                candidates.append((name, picture, target, digest))

    defaults = settings.runner.defaults
    build_target = request.build_target or project.build_target or defaults.build_target
    affected = set()
    try:
        for name, source, target, digest in candidates:
            rel = relative(root, target)
            saved = inside(backup, 'files/' + rel)
            saved.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(target, saved)
            manifest['files'][rel] = {'before': signature(saved), 'after': digest}
            write_json(manifest_path, manifest)
            copy_atomic(source, target)
            result['applied_files'].append(rel)
            affected.add(name)
        atlas_dirs = sorted({relative(unity_project, target.parent) for name, _, target, _ in candidates
                             if request.run_atlas_rebuild and project.module(name).auto_create_atlas
                             and target.parent.is_relative_to(unity_project)})
        packing = {project.module(name).packing_type for name in affected if project.module(name).auto_packing}
        if affected:
            params = {'atlas_sprite_dirs': atlas_dirs, 'bundle_ui_atlas': request.run_bundle and 'UIAtlas' in packing,
                      'bundle_ui_texture': request.run_bundle and 'UITexture' in packing}
            if atlas_dirs or params['bundle_ui_atlas'] or params['bundle_ui_texture']:
                result['unity'].append(unity_batch.run_unity(exe, unity_project, build_target, ctx.job_id,
                    'REBUILD_ATLAS_AND_BUNDLE', params, ctx.directory / 'build', defaults.unity_timeout_seconds, ctx.log))
        if request.translate_types:
            result['unity'].append(unity_batch.run_unity(exe, unity_project, build_target, ctx.job_id,
                'TRANSLATE_APPLY', {'types': request.translate_types}, ctx.directory / 'translate', defaults.unity_timeout_seconds, ctx.log))
    finally:
        changes = status_map(svn, root, scopes)
        generated = {path: {'item': entry.item, 'after': signature(inside(root, path))}
                     for path, entry in changes.items() if path not in baseline and path not in manifest['files']}
        manifest['generated'] = generated
        manifest['complete'] = True
        write_json(manifest_path, manifest)
    return result


def revert_import(manager: JobManager, project: Project, request, svn: SvnCli) -> dict:
    root = project.branch_local_root
    unity_batch.check_lock(project.unity_project)
    if bool(request.backup_id) == bool(request.target_paths):
        raise RunnerError('REVERT_TARGET_REQUIRED', '必须且只能指定 backup_id 或 target_paths。')
    if not request.backup_id:
        restored = []
        for value in dict.fromkeys(request.target_paths):
            path = inside(root, value)
            if path.is_dir():
                raise RunnerError('REVERT_FILE_REQUIRED', '回退必须逐一指定文件。')
            restored.append(path)
        for path in restored:
            svn.revert(path)
        return {'restored': [relative(root, path) for path in restored]}
    backup = manager.root / request.backup_id / 'backup'
    manifest_path = backup / 'manifest.json'
    if not manifest_path.is_file():
        raise RunnerError('BACKUP_NOT_FOUND', '找不到指定的图片回导备份。', 404)
    manifest = read_json(manifest_path)
    if manifest['project_id'] != request.project_id or Path(manifest['branch_root']) != root:
        raise RunnerError('BACKUP_NOT_FOUND', '找不到此项目的图片回导备份。', 404)
    restores = []
    actions = []
    for rel, state in manifest['files'].items():
        target = inside(root, rel)
        current = signature(target)
        if current == state['before']:
            continue
        saved = inside(backup, 'files/' + rel)
        entries = svn.status([target], depth='empty')
        if (current != state['after'] or signature(saved) != state['before'] or not entries
                or any(entry.status in {'C', '~', '!'} for entry in entries)):
            raise RunnerError('REVERT_CONFLICT', f'目标已提交、存在冲突或文件有后续修改：{rel}', 409)
        restores.append((saved, target))
    for rel, state in manifest['generated'].items():
        target = inside(root, rel)
        entries = svn.status([target], depth='empty')
        if not entries:
            continue
        if any(entry.item != state['item'] for entry in entries) or signature(target) != state['after']:
            raise RunnerError('REVERT_CONFLICT', f'生成文件有后续修改：{rel}', 409)
        if state['item'] == 'unversioned' and target.is_dir():
            raise RunnerError('REVERT_CONFLICT', f'请人工核对未纳管目录：{rel}', 409)
        actions.append((target, state['item']))
    for saved, target in restores:
        copy_atomic(saved, target)
    for target, item in sorted(actions, key=lambda pair: len(pair[0].parts), reverse=True):
        if item == 'unversioned':
            target.unlink(missing_ok=True)
        else:
            svn.revert(target)
            if item == 'added' and target.is_file():
                target.unlink()
    return {'backup_id': request.backup_id, 'restored': [relative(root, target) for _, target in restores],
            'reverted': [relative(root, target) for target, _ in actions], 'complete_manifest': manifest['complete']}
