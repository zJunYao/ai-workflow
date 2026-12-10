import hashlib
import io
import os
import shutil
import stat
import warnings
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

from openpyxl import Workbook, load_workbook
from PIL import Image

from .external_exe import Log, extract_text
from .svn_cli import SvnCli
from ..config import Project, inside, read_json, safe_absolute, write_json
from ..schemas import (ExpectedItem, ExportRequest, FilterRequest, RunnerError, ScanRequest, ScanResult, ScannedFile,
                       ValidationIssue, ValidationResult, revision_ranges)


def file_md5(path: Path) -> str:
    digest = hashlib.md5(usedforsecurity=False)
    with path.open('rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def png_size(path: Path) -> tuple[int, int]:
    with warnings.catch_warnings():
        warnings.simplefilter('error', Image.DecompressionBombWarning)
        with Image.open(path, formats=['PNG']) as picture:
            size = picture.size
            picture.verify()
        with Image.open(path, formats=['PNG']) as picture:
            picture.load()
    return size


def png_path(root: Path, value: str) -> Path:
    path = inside(root, value)
    if path.suffix.lower() != '.png':
        raise RunnerError('INVALID_IMAGE_PATH', '图片路径必须以 .png 结尾。')
    return path


def walk_files(root: Path):
    for directory, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted(name for name in dirs if name.casefold() not in {'.svn', '.git'})
        for name in dirs + sorted(files):
            path = Path(directory) / name
            checked = inside(root, path.relative_to(root).as_posix())
            if name in files and checked.is_file():
                yield checked


def pngs(root: Path):
    return (path for path in walk_files(root) if path.suffix.lower() == '.png')


def scan_files(root: Path, body: ScanRequest) -> ScanResult:
    root = safe_absolute(root).resolve()
    target = inside(root, body.rel_path)
    if not target.is_dir():
        raise RunnerError('SCAN_DIRECTORY_NOT_FOUND', '找不到要扫描的目录。', 404)
    patterns = [part.strip().replace('\\', '/').casefold() for part in body.pattern.split(',') if part.strip()]
    if not patterns:
        raise RunnerError('INVALID_PATTERN', '请至少填写一个文件通配符。', 422)

    pending = [target]
    files = []
    total = 0
    while pending:
        directory = pending.pop()
        try:
            directory = inside(safe_absolute(root), '' if directory == root else directory.relative_to(root).as_posix())
            with os.scandir(directory) as entries:
                for entry in sorted(entries, key=lambda item: (item.name.casefold(), item.name)):
                    if entry.name.casefold() in {'.svn', '.git'}:
                        continue
                    try:
                        metadata = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if stat.S_ISLNK(metadata.st_mode) or getattr(metadata, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                        continue
                    path = directory / entry.name
                    if stat.S_ISDIR(metadata.st_mode):
                        pending.append(path)
                        continue
                    relative = path.relative_to(target).as_posix()
                    if not stat.S_ISREG(metadata.st_mode) or not any(
                        fnmatchcase(relative.casefold() if '/' in pattern else entry.name.casefold(), pattern)
                        for pattern in patterns
                    ):
                        continue
                    total += 1
                    if len(files) >= body.max_results:
                        continue
                    width = height = None
                    if body.inspect_image_size and path.suffix.casefold() == '.png':
                        try:
                            with warnings.catch_warnings():
                                warnings.simplefilter('error', Image.DecompressionBombWarning)
                                with Image.open(inside(safe_absolute(root), path.relative_to(root).as_posix()), formats=['PNG']) as image:
                                    width, height = image.size
                        except (RunnerError, OSError, ValueError, SyntaxError, Image.DecompressionBombError, Image.DecompressionBombWarning):
                            pass
                    files.append(ScannedFile(rel_path=relative, size_bytes=metadata.st_size,
                        mtime=datetime.fromtimestamp(metadata.st_mtime, UTC).isoformat(), width=width, height=height))
        except (OSError, RunnerError) as exc:
            raise RunnerError('SCAN_DIRECTORY_UNREADABLE', '扫描期间目录不可访问或已发生变化。', 409) from exc
    return ScanResult(root_rel_path=body.rel_path.replace('\\', '/'), total_matched=total,
                      truncated=total > len(files), files=files)


def include_image(rel_path: str, ignored: list[str], reverse: bool) -> bool:
    path = PurePosixPath(rel_path.replace('\\', '/'))
    hit = any(folder.casefold() in {part.casefold() for part in path.parent.parts}
              for folder in ignored if folder)
    return path.suffix.lower() == '.png' and (hit if reverse else not hit)


def thumb_png(path: Path) -> bytes:
    png_size(path)
    with Image.open(path, formats=['PNG']) as picture:
        picture.thumbnail((384, 384))
        buffer = io.BytesIO()
        picture.save(buffer, format='PNG')
        return buffer.getvalue()


def validate_images(batch: Path, expected: list[ExpectedItem], mode: str, limit: int) -> ValidationResult:
    issues = []
    pending = []
    checked = 0
    seen = set()
    for item in expected:
        path = png_path(inside(batch, item.module), item.rel_path)
        if path in seen:
            raise RunnerError('DUPLICATE_IMAGE', f'重复的图片：{item.module}/{item.rel_path}')
        seen.add(path)

        def add(code: str, message: str):
            issues.append(ValidationIssue(module=item.module, rel_path=item.rel_path, code=code, message=message))

        if not path.is_file():
            if mode == 'partial' and not path.exists():
                pending.append(item)
            else:
                add('IMG_MISSING', '未找到回传图片。')
            continue
        size = path.stat().st_size
        if mode == 'partial' and file_md5(path) == item.src_md5.lower():
            pending.append(item)
            continue
        checked += 1
        if size >= limit:
            add('IMG_OVER_SIZE_LIMIT', f'文件大小 {size} 字节，必须小于 {limit} 字节。')
        try:
            dimensions = png_size(path)
        except (OSError, SyntaxError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning):
            add('IMG_FORMAT_INVALID', '图片不是有效的 PNG 或无法解码。')
        else:
            if dimensions != (item.width, item.height):
                add('IMG_SIZE_MISMATCH', f'实际尺寸 {dimensions[0]}×{dimensions[1]}，预期 {item.width}×{item.height}。')
    return ValidationResult(valid=not issues, checked=checked, issues=issues, pending_next_batch=pending)


def module_manifest(batch: Path, module: str) -> Path:
    return inside(batch, f'.runner/{module}.json')


def change_candidates(svn: SvnCli, source: Path, ranges: list[tuple[int, int]], log: Log) -> list[Path]:
    revisions = {revision for start, end in ranges for revision in svn.revisions(source, start, end)}
    candidates: dict[Path, None] = {}
    for revision in sorted(revisions):
        log(f'整理 r{revision} 的变更')
        changes = svn.diff(source, revision)
        for change in sorted(changes, key=lambda item: item.item != 'deleted'):
            relative = Path(change.path).relative_to(source)
            path = inside(source, '' if relative == Path('.') else relative.as_posix())
            if change.item == 'deleted':
                for previous in list(candidates):
                    if previous == path or (change.kind == 'dir' and previous.is_relative_to(path)):
                        candidates.pop(previous)
            elif change.kind == 'file' and change.item in {'added', 'modified', 'replaced'}:
                candidates[path] = None
    return sorted(path for path in candidates if path.is_file())


def ocr_text(picture: Path) -> str:
    from .external_exe import decode_output
    sidecar = picture.with_name(picture.name + '.ocr.txt')
    return decode_output(sidecar.read_bytes()).strip() if sidecar.is_file() else ''


def workbook_text(path: Path) -> dict[str, str]:
    book = load_workbook(path, read_only=True, data_only=True)
    try:
        sheet = book['sheet1'] if 'sheet1' in book.sheetnames else book.active
        return {str(row[1]).replace('\\', '/').casefold(): str(row[2])
                for row in sheet.iter_rows(min_col=1, max_col=3, values_only=True)
                if row[1] and row[2] is not None and str(row[1]).lower().endswith('.png')}
    finally:
        book.close()


def export_images(project: Project, request: ExportRequest, svn: SvnCli,
                  ite: str, ite_timeout: float, log: Log) -> dict:
    ranges = {item.name: revision_ranges(item.version_range) for item in request.modules}
    if len(ranges) != len(request.modules):
        raise RunnerError('DUPLICATE_MODULE', '导出模块名单含重复项。')
    modules = [project.module(item.name) for item in request.modules]
    batch_code = f'UI{min(r[0][0] for r in ranges.values())}-{max(r[-1][1] for r in ranges.values())}'
    batch = inside(project.art_export_root, batch_code)
    batch.mkdir(parents=True, exist_ok=True)
    version_path = inside(batch, 'version.json')
    version = read_json(version_path) if version_path.exists() else {'VersionDic': {}}
    results = []
    with TemporaryDirectory(prefix='.runner-export-', dir=batch) as staging:
        stage = Path(staging)
        for module, requested in zip(modules, request.modules):
            manifest_path = module_manifest(batch, module.name)
            previous = read_json(manifest_path) if manifest_path.is_file() else None
            if previous and previous['ranges'] == [list(pair) for pair in ranges[module.name]]:
                if not request.run_ocr or previous['run_ocr']:
                    if module.name not in version['VersionDic']:
                        version['VersionDic'][module.name] = previous.get('version_range', requested.version_range)
                        write_json(version_path, version)
                    results.append(previous['result'])
                    continue
                if previous.get('keep_paths') is not None:
                    raise RunnerError('BATCH_ALREADY_FILTERED', '模块已筛图，不能重新执行 OCR。', 409)
            elif previous:
                raise RunnerError('BATCH_REVISION_CONFLICT', '同批次模块已使用其他版本范围。', 409)

            source = inside(project.trunk_local_root, module.relative_path)
            if svn.status([source]):
                raise RunnerError('DIRTY_WORKING_COPY', f'主干模块 {module.name} 存在本地修改。', 409)
            svn.update(source, ranges[module.name][-1][1])
            if svn.status([source]):
                raise RunnerError('DIRTY_WORKING_COPY', f'更新后主干模块 {module.name} 存在本地修改或冲突。', 409)
            stage_module = inside(stage, module.name)
            stage_module.mkdir()
            exported = {}
            for path in change_candidates(svn, source, ranges[module.name], log):
                if not include_image(path.relative_to(source).as_posix(), module.ignore_folders, module.reverse_ignore):
                    continue
                # 旧版 UET 只读取模块/直属父目录/文件名。
                relative = f'{path.parent.name}/{path.name}'
                key = relative.casefold()
                if key in exported:
                    raise RunnerError('EXPORT_PATH_COLLISION', f'{module.name}/{relative} 出现同名文件。', 409)
                target = png_path(stage_module, relative)
                target.parent.mkdir(exist_ok=True)
                shutil.copyfile(path, target)
                exported[key] = (relative, target, path.relative_to(source).as_posix())
            excel = inside(stage, module.name + '.xlsx')
            drafts = {}
            if request.run_ocr and exported:
                effective_timeout = max(ite_timeout, min(10800.0, len(exported) * 2.5 + 300.0))
                idle_timeout = min(effective_timeout, 300.0)
                log(f'{module.name} 开始本地 OCR（共 {len(exported)} 张 PNG，总超时 {effective_timeout:g} 秒 / 无输出超时 {idle_timeout:g} 秒）')
                extract_text(ite, stage_module, excel, effective_timeout, log, idle_timeout=idle_timeout)
                drafts = workbook_text(excel)
            files = []
            destination = inside(batch, module.name)
            for key, (relative, staged, original) in exported.items():
                width, height = png_size(staged)
                digest = file_md5(staged)
                target = png_path(destination, relative)
                if target.exists() and (not target.is_file() or file_md5(target) != digest):
                    raise RunnerError('EXPORT_FILE_ALREADY_CHANGED', f'拒绝覆盖已修改的图片：{relative}', 409)
                files.append({'rel_path': relative, 'source_rel_path': original, 'width': width,
                              'height': height, 'size_bytes': staged.stat().st_size, 'md5': digest,
                              'ocr_text': (ocr_text(staged) or drafts.get(key, '')) if request.run_ocr else ''})
            final_excel = inside(batch, module.name + '.xlsx') if excel.is_file() else None
            if final_excel and final_excel.exists():
                raise RunnerError('EXPORT_FILE_ALREADY_CHANGED', f'拒绝覆盖现有 Excel：{final_excel.name}', 409)
            result = {'name': module.name, 'files': files, 'excel_path': str(final_excel) if final_excel else None}
            destination.mkdir(exist_ok=True)
            for relative, staged, _ in exported.values():
                target = png_path(destination, relative)
                target.parent.mkdir(exist_ok=True)
                if not target.exists():
                    os.replace(staged, target)
            if final_excel:
                os.replace(excel, final_excel)
            manifest_path.parent.mkdir(exist_ok=True)
            write_json(manifest_path, {'ranges': ranges[module.name], 'version_range': requested.version_range,
                                       'run_ocr': request.run_ocr, 'result': result})
            version['VersionDic'][module.name] = requested.version_range
            write_json(version_path, version)
            results.append(result)
            log(f'{module.name} 已导出 {len(files)} 张 PNG')
    return {'batch_code': batch_code, 'batch_path': str(batch), 'version_path': str(version_path), 'modules': results}


def filter_package(batch: Path, request: FilterRequest, log: Log) -> dict:
    module = request.module_name
    root = inside(batch, module)
    if not root.is_dir():
        raise RunnerError('MODULE_EXPORT_NOT_FOUND', '批次中没有此导出模块。', 404)
    keep = {}
    for item in request.keep_items:
        path = png_path(root, item.rel_path)
        if path in keep:
            raise RunnerError('DUPLICATE_IMAGE', f'重复的保留项：{item.rel_path}')
        if not path.is_file():
            raise RunnerError('KEEP_IMAGE_NOT_FOUND', f'找不到要保留的图片：{item.rel_path}', 404)
        keep[path] = item
    remove = [path for path in pngs(root) if path not in keep]
    excel = inside(batch, module + '.xlsx')
    archive = inside(batch, module + '.zip')
    manifest_path = module_manifest(batch, module)
    manifest = read_json(manifest_path) if manifest_path.is_file() else None
    with TemporaryDirectory(prefix='.runner-package-', dir=batch) as staging:
        stage = Path(staging)
        book = Workbook()
        sheet = book.active
        sheet.title = 'sheet1'
        for index, (path, item) in enumerate(keep.items(), 1):
            values = (index, str(path.relative_to(root)).replace('/', '\\'), item.final_text, item.highlight_hint)
            for column, value in enumerate(values, 1):
                cell = sheet.cell(index, column, value)
                if isinstance(value, str):
                    cell.data_type = 's'
        draft = stage / excel.name
        book.save(draft)
        book.close()
        if request.generate_zip:
            with ZipFile(stage / archive.name, 'w', compression=ZIP_DEFLATED) as package:
                for path in keep:
                    package.write(path, f'{module}/{path.relative_to(root).as_posix()}')
                package.write(draft, excel.name)
        for path in remove:
            path.unlink()
            for parent in path.parents:
                if parent == root or any(parent.iterdir()):
                    break
                parent.rmdir()
        os.replace(draft, excel)
        if request.generate_zip:
            os.replace(stage / archive.name, archive)
        if manifest is not None:
            manifest['keep_paths'] = [path.relative_to(root).as_posix() for path in keep]
            write_json(manifest_path, manifest)
    log(f'{module} 保留 {len(keep)} 张图片，移除 {len(remove)} 张')
    return {'kept': len(keep), 'removed': len(remove), 'excel_path': str(excel),
            'zip_path': str(archive) if request.generate_zip else None}
