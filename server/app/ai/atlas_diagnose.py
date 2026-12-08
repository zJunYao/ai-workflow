import re
import stat
import warnings
from pathlib import Path

from PIL import Image

from ..schemas import relative_file


def validate_atlas_name(value: str) -> str:
    if not re.fullmatch(r'[\w][\w .-]{0,127}', value) or value != value.strip():
        raise ValueError('图集名只能是 UISprite 下的一级目录名。')
    return relative_file(value)


def is_link(path):
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def scan_atlas(root: Path, atlas_name: str):
    atlas = root / atlas_name
    try:
        if is_link(atlas) or not atlas.is_dir():
            raise ValueError('图集目录无效或为链接。')
    except FileNotFoundError:
        return {}, [], False

    files, skipped = {}, []
    directories = [atlas]
    while directories:
        for path in directories.pop().iterdir():
            relative = path.relative_to(atlas).as_posix()
            try:
                if path.name.casefold() in {'.svn', '.git'} or is_link(path):
                    continue
                if path.is_dir():
                    directories.append(path)
                elif path.suffix.lower() == '.png' and path.is_file():
                    with warnings.catch_warnings():
                        warnings.simplefilter('error', Image.DecompressionBombWarning)
                        with Image.open(path, formats=['PNG']) as image:
                            width, height = image.size
                    files[relative] = {'rel_path': relative, 'width': width, 'height': height, 'area': width * height}
            except (OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning):
                skipped.append(relative)
    return files, sorted(skipped), True


def diagnose_atlas_overflow(trunk_sprite_root: Path, branch_sprite_root: Path,
                            atlas_name: str, max_atlas_size: int = 1024) -> dict:
    atlas_name = validate_atlas_name(atlas_name)
    if not 1 <= max_atlas_size <= 16384:
        raise ValueError('图集最大边长必须在 1–16384 之间。')
    trunk, trunk_skipped, trunk_exists = scan_atlas(trunk_sprite_root, atlas_name)
    branch, branch_skipped, branch_exists = scan_atlas(branch_sprite_root, atlas_name)
    if not trunk_exists and not branch_exists:
        raise FileNotFoundError('主干与分支都没有这个图集目录。')
    trunk_area = sum(row['area'] for row in trunk.values())
    branch_area = sum(row['area'] for row in branch.values())
    max_area = max_atlas_size ** 2
    changed = []
    for name in sorted(trunk.keys() & branch.keys()):
        before, after = trunk[name], branch[name]
        if after['width'] > before['width'] or after['height'] > before['height']:
            changed.append({**after, 'trunk_width': before['width'], 'trunk_height': before['height'],
                            'trunk_area': before['area']})
    candidates = sorted(branch.values(), key=lambda row: (-row['area'], row['rel_path']))[:5]
    return {
        'atlas_name': atlas_name, 'max_atlas_size': max_atlas_size, 'max_atlas_area': max_area,
        'trunk_exists': trunk_exists, 'branch_exists': branch_exists,
        'trunk_count': len(trunk), 'branch_count': len(branch),
        'trunk_total_area': trunk_area, 'branch_total_area': branch_area,
        'trunk_area_ratio': trunk_area / max_area, 'branch_area_ratio': branch_area / max_area,
        'branch_only_files': sorted(branch.keys() - trunk.keys() - set(trunk_skipped)),
        'size_changed_files': changed,
        'top_move_candidates': [{**row, 'ratio': row['area'] / max_area} for row in candidates],
        'skipped': {'trunk': trunk_skipped, 'branch': branch_skipped},
        'recommended_steps': [
            '先在分支的测试工作副本迁出候选大图到其他图集，重新打包并检查引用。',
            '验证通过后，在主干实施同样的替换与引用调整。',
            '将主干的相关修改合并到分支，再次构建并验证图集与界面。',
        ],
    }
