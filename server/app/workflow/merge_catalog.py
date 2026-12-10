"""P2-M2 版本合并模块目录，路径与 MergeWindowData.asset 对齐。"""

from pathlib import Path

CATALOG = [
    {'priority_group': 'P1-A', 'sort_order': 10, 'module_name': 'UISprite', 'module_rel_path': 'trunk/config/3dclient/Assets/_Resource/UI/UISprite', 'supports_atlas_rebuild': True},
    {'priority_group': 'P1-A', 'sort_order': 20, 'module_name': 'UITexture', 'module_rel_path': 'trunk/config/3dclient/Assets/_Resource/UI/UITexture', 'supports_atlas_rebuild': False},
    {'priority_group': 'P1-A', 'sort_order': 30, 'module_name': 'UIAtlas', 'module_rel_path': 'trunk/config/3dclient/Assets/_Resource/UI/UIAtlas', 'supports_atlas_rebuild': True},
    {'priority_group': 'P1-A', 'sort_order': 40, 'module_name': 'UIPrefab', 'module_rel_path': 'trunk/config/3dclient/Assets/_Resource/UI/UIPrefab', 'supports_atlas_rebuild': False},
    {'priority_group': 'P1-A', 'sort_order': 50, 'module_name': 'DynamicFont', 'module_rel_path': 'trunk/config/3dclient/Assets/_Resource/UI/DynamicFont', 'supports_atlas_rebuild': False},
    {'priority_group': 'P1-A', 'sort_order': 60, 'module_name': 'StaticFont', 'module_rel_path': 'trunk/config/3dclient/Assets/_Resource/UI/StaticFont', 'supports_atlas_rebuild': False},
    {'priority_group': 'P1-A', 'sort_order': 70, 'module_name': 'UIFont', 'module_rel_path': 'trunk/config/3dclient/Assets/_Resource/UI/UIFont', 'supports_atlas_rebuild': False},
    {'priority_group': 'P1-B', 'sort_order': 80, 'module_name': 'Components', 'module_rel_path': 'trunk/config/3dclient/Assets/_Resource/components', 'supports_atlas_rebuild': False},
    {'priority_group': 'P1-B', 'sort_order': 90, 'module_name': 'Map', 'module_rel_path': 'trunk/config/3dclient/Assets/_Resource/map', 'supports_atlas_rebuild': False},
    {'priority_group': 'P1-B', 'sort_order': 100, 'module_name': 'Shader', 'module_rel_path': 'trunk/config/3dclient/Assets/_Resource/Shader', 'supports_atlas_rebuild': False},
    {'priority_group': 'P1-B', 'sort_order': 110, 'module_name': 'Sound', 'module_rel_path': 'trunk/config/3dclient/Assets/_Resource/sound', 'supports_atlas_rebuild': False},
    {'priority_group': 'P1-B', 'sort_order': 120, 'module_name': 'Client', 'module_rel_path': 'trunk/config/3dclient', 'supports_atlas_rebuild': False},
    {'priority_group': 'P1-B', 'sort_order': 130, 'module_name': 'Mobileclient', 'module_rel_path': 'trunk/src/mobileclient', 'supports_atlas_rebuild': False},
    {'priority_group': 'P1-B', 'sort_order': 140, 'module_name': 'Lua', 'module_rel_path': 'trunk/src/mobile/3dscripts/lua_source', 'supports_atlas_rebuild': False},
    {'priority_group': 'P1-B', 'sort_order': 150, 'module_name': '美术工程', 'module_rel_path': 'editor/x3d_project', 'supports_atlas_rebuild': False},
    {'priority_group': 'P2', 'sort_order': 160, 'module_name': 'XlsData', 'module_rel_path': 'trunk/config/xlsdata', 'supports_atlas_rebuild': False},
    {'priority_group': 'P2', 'sort_order': 170, 'module_name': '后台配置', 'module_rel_path': 'trunk/config/server', 'supports_atlas_rebuild': False},
    {'priority_group': 'P2', 'sort_order': 180, 'module_name': '后台脚本', 'module_rel_path': 'trunk/src/server/server', 'supports_atlas_rebuild': False},
    {'priority_group': 'P3', 'sort_order': 190, 'module_name': 'WebTool', 'module_rel_path': 'trunk/src/webtool', 'supports_atlas_rebuild': False},
    {'priority_group': 'P3', 'sort_order': 200, 'module_name': 'Tools', 'module_rel_path': 'trunk/src/tools', 'supports_atlas_rebuild': False},
]
CATALOG_BY_NAME = {row['module_name']: row for row in CATALOG}

def catalog_view():
    return [dict(row) for row in CATALOG]


def resolve_branch_rel_path(
    module_name: str,
    module_path: str,
    *,
    project_branch_path: str | None = None,
    workspace_overrides: dict[str, str] | None = None,
    branch_root: Path | None = None,
) -> str:
    """解析模块在分支工作副本中的目标相对路径（兼容部分海外分支 editor 缺少 x3d_project 层级的情况）。"""
    if project_branch_path and project_branch_path.strip():
        return project_branch_path.replace('\\', '/').strip('/')
    if workspace_overrides and workspace_overrides.get(module_name):
        return workspace_overrides[module_name].replace('\\', '/').strip('/')
    norm = module_path.replace('\\', '/').strip('/')
    if branch_root is not None:
        try:
            if not (branch_root / norm).is_dir():
                lower = norm.lower()
                if lower == 'editor/x3d_project' and (branch_root / 'editor').is_dir():
                    return 'editor'
                if lower.startswith('editor/x3d_project/'):
                    candidate = 'editor/' + norm[len('editor/x3d_project/'):]
                    if (branch_root / candidate).is_dir():
                        return candidate
        except OSError:
            pass
    return norm
