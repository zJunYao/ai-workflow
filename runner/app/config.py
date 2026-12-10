import json
import os
import re
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from tempfile import NamedTemporaryFile
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator

from config_files import read_yaml

from .schemas import BuildTarget, Model, Name, RunnerError

PROJECT_ROOT = Path(__file__).resolve().parents[2]
UNITY_RELATIVE = 'trunk/config/3dclient'
RESOURCE_LIMIT = 5_242_880


def path_parts(value: str) -> tuple[str, ...]:
    parts = value.replace('\\', '/').split('/')
    for part in parts:
        if (part in ('', '.', '..') or part.casefold() in {'.svn', '.git'}
                or part.endswith(('.', ' ')) or PureWindowsPath(part).is_reserved()
                or re.search(r'[\x00-\x1f<>:"|?*]', part)):
            raise RunnerError('INVALID_PATH', '路径包含不允许的部分。')
    return tuple(parts)


def reject_link(path: Path):
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(metadata.st_mode) or getattr(metadata, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise RunnerError('INVALID_PATH', '路径包含重解析链接。')


def safe_absolute(path: Path) -> Path:
    if not path.is_absolute() or path == Path(path.anchor) or path.drive.startswith('\\\\?') or path.drive.startswith('\\\\.'):
        raise RunnerError('INVALID_PATH', '工作区及工具路径须使用明确的绝对路径。')
    path_parts('/'.join(path.parts[1:]))
    system = Path(os.environ.get('SystemRoot', r'C:\Windows'))
    if path.is_relative_to(system) or (path.drive and path.parts[1].casefold() == 'windows'):
        raise RunnerError('INVALID_PATH', '不能使用系统目录。')
    for part in (*reversed(path.parents), path):
        reject_link(part)
    return path


def inside(root: Path, relative: str = '', *, verified: set[Path] | None = None,
           resolved_root: Path | None = None) -> Path:
    root = resolved_root if resolved_root is not None else root.resolve()
    current = root
    parts = path_parts(relative) if relative else ()
    last = len(parts) - 1
    for idx, part in enumerate(parts):
        current = current / part
        if verified is not None and idx < last and current in verified:
            continue
        reject_link(current)
        resolved = current.resolve()
        if not resolved.is_relative_to(root) or resolved != current:
            raise RunnerError('INVALID_PATH', '路径越出白名单或包含重解析链接。')
        if verified is not None and idx < last:
            verified.add(current)
    return current


def allowed_absolute(value: Path, roots: tuple[Path, ...], *, verified: set[Path] | None = None,
                     resolved_roots: tuple[Path, ...] | None = None) -> Path:
    candidates = resolved_roots if resolved_roots is not None else tuple(root.resolve() for root in roots)
    for root in candidates:
        if value.is_absolute() and value.is_relative_to(root):
            relative = value.relative_to(root)
            return inside(root, '' if relative == Path('.') else relative.as_posix(),
                          verified=verified, resolved_root=root)
    raise RunnerError('INVALID_PATH', '绝对路径不在项目白名单目录内。')


def executable(value: str) -> str | None:
    if Path(value).is_absolute():
        return str(Path(value)) if Path(value).is_file() else None
    return shutil.which(value) if Path(value).parent == Path('.') else None


def write_json(path: Path, value: object) -> None:
    with NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write('\n')
        except BaseException:
            handle.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def read_json(path: Path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


class ExportModule(Model):
    name: Name
    relative_path: str
    branch_relative_path: str | None = None
    ignore_folders: list[str] = Field(default_factory=list)
    reverse_ignore: bool = False
    auto_create_atlas: bool = False
    auto_packing: bool = False
    packing_type: Literal['UIAtlas', 'UITexture', 'None'] = 'None'


class Project(Model):
    name: str
    target_lang: str
    trunk_local_root: Path
    branch_local_root: Path
    art_export_root: Path
    unity_exe: str | None = None
    build_target: BuildTarget | None = None
    unity_project_relative_path: str = UNITY_RELATIVE
    res_size_limit_bytes: int = Field(default=RESOURCE_LIMIT, gt=0, le=RESOURCE_LIMIT)
    export_modules: list[ExportModule]

    @field_validator('trunk_local_root', 'branch_local_root', 'art_export_root')
    @classmethod
    def absolute_root(cls, value: Path) -> Path:
        if not value.is_absolute() or '..' in value.parts:
            raise ValueError('白名单根目录必须为绝对路径')
        return value.resolve()

    @property
    def unity_project(self) -> Path:
        return inside(self.branch_local_root, self.unity_project_relative_path)

    @property
    def scripts(self) -> Path:
        return inside(self.unity_project, 'Translated/Scripts')

    def module(self, name: str) -> ExportModule:
        for module in self.export_modules:
            if module.name == name:
                return module
        raise RunnerError('UNKNOWN_MODULE', f'项目未配置模块：{name}', 404)


class Defaults(Model):
    svn_exe: str = 'svn.exe'
    ite_exe: str
    unity_exe: str
    build_target: BuildTarget = 'Win64'
    svn_timeout_seconds: float = Field(default=300, gt=0)
    ite_timeout_seconds: float = Field(default=3600, gt=0)
    unity_timeout_seconds: float = Field(default=1800, gt=0)


class RunnerSettings(Model):
    host: str = '127.0.0.1'
    port: int = Field(default=8081, ge=1, le=65535)
    token: SecretStr = Field(min_length=1)
    max_unity_concurrency: int = Field(default=1, ge=1)
    data_dir: Path = Path('runner_data')
    defaults: Defaults


class Settings(Model):
    runner: RunnerSettings
    projects: dict[Name, Project]

    def project(self, project_id: str) -> Project:
        if project_id not in self.projects:
            raise RunnerError('UNKNOWN_PROJECT', f'未配置项目：{project_id}', 404)
        return self.projects[project_id]

    def unity_exe(self, project: Project) -> str:
        return project.unity_exe or self.runner.defaults.unity_exe


class ConfigUpdate(Model):
    defaults: dict | None = None
    max_unity_concurrency: int | None = Field(default=None, ge=1)
    projects: dict[Name, dict | None] = Field(default_factory=dict)


class ToolPaths(Model):
    svn_exe: str
    unity_exe: str
    ite_exe: str


def config_path():
    return Path(os.environ.get('RUNNER_CONFIG', PROJECT_ROOT / 'configs/runner.yaml'))


def validate_project_paths(project):
    for root in (project.trunk_local_root, project.branch_local_root, project.art_export_root):
        safe_absolute(root)
    inside(project.branch_local_root, project.unity_project_relative_path)
    names = set()
    for module in project.export_modules:
        inside(project.trunk_local_root, module.relative_path)
        inside(project.branch_local_root, module.branch_relative_path or module.relative_path)
        for folder in module.ignore_folders:
            path_parts(folder)
        if module.name.casefold() in names:
            raise ValueError('导出模块名不能重复。')
        path_parts(module.name)
        names.add(module.name.casefold())


def validate_tool_path(value):
    path = Path(value)
    if path.is_absolute():
        safe_absolute(path)
    elif len(path_parts(value)) != 1:
        raise RunnerError('INVALID_PATH', '工具须使用绝对路径或 PATH 中的可执行文件名。')


def validate_config(payload, token=None) -> Settings:
    runner = dict(payload['runner'])
    if token:
        runner['token'] = token
    # 解析 Project 的绝对路径之前检查重解析点，避免 resolve 隐藏原路径。
    for project in payload.get('projects', {}).values():
        for field in ('trunk_local_root', 'branch_local_root', 'art_export_root'):
            if isinstance(project.get(field), (str, Path)):
                safe_absolute(Path(project[field]))
    settings = Settings.model_validate({**payload, 'runner': runner})
    if settings.runner.token.get_secret_value() == 'change-me-in-prod':
        raise ValueError('请通过 RUNNER_TOKEN 或 runner.yaml 设置实际 Token。')
    if not settings.runner.data_dir.is_absolute():
        settings.runner.data_dir = (PROJECT_ROOT / settings.runner.data_dir).resolve()
    for tool in ('svn_exe', 'unity_exe', 'ite_exe'):
        validate_tool_path(getattr(settings.runner.defaults, tool))
    for project in settings.projects.values():
        if project.unity_exe is not None:
            validate_tool_path(project.unity_exe)
        validate_project_paths(project)
    return settings


def load_config(path: Path | None = None) -> Settings:
    return validate_config(read_yaml(path or config_path()), os.environ.get('RUNNER_TOKEN'))
