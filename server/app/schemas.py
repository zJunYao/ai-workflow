import re
from pathlib import PureWindowsPath
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator


Name = Annotated[str, Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$')]
Person = Annotated[str, Field(min_length=1, max_length=80, pattern=r'\S')]
Decision = Literal['KEEP', 'DROP', 'PENDING', 'SKIP']
Bucket = Literal['NEED_TRANSLATE', 'NO_TEXT_DROP', 'UNCERTAIN']
TranslateType = Literal['Lua', 'Server', 'LayoutPrefabs', 'Prefabs', 'ManagerTool', 'Center']
VALID_TRANSLATE_TYPES = frozenset({'Lua', 'Server', 'LayoutPrefabs', 'Prefabs', 'ManagerTool', 'Center'})


class Model(BaseModel):
    model_config = ConfigDict(extra='forbid')


def bounds(value: str):
    lower, upper = [], []
    for part in value.split(','):
        match = re.fullmatch(r'\s*([0-9]{1,10})\s*(?:-\s*([0-9]{1,10})\s*)?', part)
        if not match:
            raise ValueError('版本区间应形如 100、100-120 或 100,110-120。')
        start, end = int(match[1]), int(match[2] or match[1])
        if not 1 <= start <= end <= 2147483647:
            raise ValueError('版本号无效或区间倒序。')
        lower.append(start)
        upper.append(end)
    return min(lower), max(upper)


class ExportModule(Model):
    name: Name
    relative_path: str = Field(min_length=1, max_length=4096)
    branch_relative_path: str | None = None
    ignore_folders: list[str] = []
    reverse_ignore: bool = False
    auto_create_atlas: bool = False
    auto_packing: bool = False
    packing_type: Literal['UIAtlas', 'UITexture', 'None'] = 'None'

    @field_validator('relative_path', 'branch_relative_path')
    @classmethod
    def module_path(cls, value):
        if value is not None and (any(part in {'', '.', '..', '.svn', '.git'} for part in value.replace('\\', '/').lower().split('/'))
                                  or re.search(r'[\x00-\x1f<>:"|?*]', value)):
            raise ValueError('模块路径必须为工作副本内相对路径。')
        return value


class ProjectData(Model):
    name: str = Field(min_length=1, max_length=120)
    target_lang: str = Field(min_length=1, max_length=32)
    trunk_svn_url: str = ''
    trunk_local_root: str = ''
    branch_svn_url: str = ''
    branch_local_root: str = ''
    art_export_root: str = ''
    export_modules_json: list[ExportModule] = Field(max_length=30)
    res_size_limit_bytes: int = Field(default=5242880, gt=0, le=5242880)

    @field_validator('export_modules_json')
    @classmethod
    def unique_modules(cls, modules):
        if len({module.name.casefold() for module in modules}) != len(modules):
            raise ValueError('导出模块名不能重复。')
        return modules


class ProjectCreate(ProjectData):
    id: Name


class BatchCreate(Model):
    project_id: Name
    version_ranges_json: dict[Name, Annotated[str, Field(min_length=1, max_length=4096)]] = Field(default_factory=dict, max_length=30)
    workflow_type: Literal['ART_AND_TEXT', 'ART_ONLY', 'TEXT_ONLY'] = 'ART_ONLY'
    created_by: Person
    auto_package: bool = False
    auto_translate: bool = False
    auto_commit_text: bool = False
    translate_types_json: list[TranslateType] = Field(default_factory=list, max_length=6)

    @field_validator('translate_types_json')
    @classmethod
    def unique_translate_types(cls, value):
        if len(set(value)) != len(value) or {'LayoutPrefabs', 'Prefabs'} <= set(value):
            raise ValueError('翻译类型重复。')
        return value

    @model_validator(mode='after')
    def versions(self):
        if bool(self.version_ranges_json) != (self.workflow_type != 'TEXT_ONLY'):
            raise ValueError('含美术的批次至少指定一个模块，纯文本批次不填写图片区间。')
        for revision in self.version_ranges_json.values():
            bounds(revision)
        return self


class Review(Model):
    reviewer: Person
    human_decision: Decision | None = None
    human_final_text: str | None = Field(default=None, max_length=8000)
    highlight_hint: str | None = Field(default=None, max_length=8000)


class BulkReview(Review):
    asset_ids: list[str] = Field(min_length=1, max_length=500)


class Adopt(Model):
    reviewer: Person
    bucket: Literal['NEED_TRANSLATE', 'NO_TEXT_DROP']
    module: Name | None = None
    effects_only: bool = False


class Approve(Model):
    card_id: str
    decided_by: Person
    decision_comment: str = Field(default='', max_length=2000)
    confirm_pending: bool = False


class RuleData(Model):
    project_id: str = Field(pattern=r'^(?:_global|[A-Za-z0-9][A-Za-z0-9_-]{0,63})$')
    rule_type: Literal['IMAGE_ALWAYS_DROP', 'IMAGE_ALWAYS_KEEP', 'TEXT_EXCLUDE', 'QA_WHITELIST']
    match_mode: Literal['glob', 'regex', 'exact'] = 'glob'
    pattern: str = Field(min_length=1, max_length=4096)
    note: str = Field(default='', max_length=2000)
    enabled: bool = True


class RememberRule(Model):
    scope: Literal['project', 'global'] = 'project'
    note: str = Field(default='', max_length=2000)


def relative_file(value: str) -> str:
    value = value.replace('\\', '/')
    if any(not part or part in {'.', '..'} or part.casefold() in {'.svn', '.git'}
           or part.endswith(('.', ' ')) or PureWindowsPath(part).is_reserved()
           or re.search(r'[\x00-\x1f<>:"|?*]', part) for part in value.split('/')):
        raise ValueError('请输入白名单根目录内的相对路径。')
    return value


RelativeFile = Annotated[str, Field(min_length=1, max_length=4096), AfterValidator(relative_file)]


class AITranslateRequest(Model):
    auto_commit_text: bool | None = None
    translate_types: list[TranslateType] | None = Field(default=None, max_length=6)
    retranslate_mode: Literal['untranslated', 'all', 'verbose_only'] = 'untranslated'

    @field_validator('translate_types')
    @classmethod
    def unique_ai_types(cls, value):
        if value is not None and (len(set(value)) != len(value) or {'LayoutPrefabs', 'Prefabs'} <= set(value)):
            raise ValueError('翻译类型重复。')
        return value


class ReturnReady(Model):
    mode: Literal['strict', 'partial'] = 'strict'
    svn_update_first: bool = False
    text_excel_path: RelativeFile | None = None
    mask_lua_path: RelativeFile | None = None
    run_vlm_qa: bool | None = None

    @field_validator('text_excel_path', 'mask_lua_path')
    @classmethod
    def check_filename(cls, value, info):
        expected = 'game.xlsx' if info.field_name == 'text_excel_path' else 'language_mask.lua'
        if value and value.split('/')[-1].casefold() != expected:
            raise ValueError('文件名必须是 ' + expected)
        return value


class BuildOptions(Model):
    build_target: Literal['Win64', 'Android', 'iOS'] | None = None
    run_atlas_rebuild: bool = True
    run_bundle: bool = True
    translate_types: list[TranslateType] = Field(default_factory=list, max_length=6)
    allow_dirty_workspace: bool = False

    @field_validator('translate_types')
    @classmethod
    def unique_types(cls, value):
        if len(set(value)) != len(value) or {'LayoutPrefabs', 'Prefabs'} <= set(value):
            raise ValueError('翻译类型重复。')
        return value


class QADecision(Model):
    card_id: str
    decided_by: Person
    action: Literal['AUTO_FIX_AND_RECHECK', 'REJECT_TO_VENDOR', 'APPROVE_AND_IMPORT', 'APPROVE_COMMIT', 'REVERT_AND_ABORT']
    decision_comment: str = Field(default='', max_length=2000)
    build: BuildOptions | None = None
    paths: list[RelativeFile] = Field(default_factory=list, max_length=10000)
    message: str = Field(default='', max_length=10000)


class WaiveIssue(Model):
    card_id: str
    decided_by: Person
    reason: Annotated[str, Field(min_length=1, max_length=2000, pattern=r'\S')]


Sha256 = Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]
RevisionNumber = Annotated[int, Field(ge=1, le=2147483647)]


class ExternalBuildFile(Model):
    path: RelativeFile
    base_sha256: Sha256
    sha256: Sha256


class ExternalBuildManifest(Model):
    # 验收包还附带构建日志摘要；这里只提取用于仓库核对的结构化证据。
    model_config = ConfigDict(extra='ignore')

    batch_code: str
    project_id: Name
    build_target: Literal['Win64']
    source_png: RelativeFile
    source_svn_revision: RevisionNumber
    source_sha256: Sha256
    files: list[ExternalBuildFile] = Field(min_length=9, max_length=9)


class ExternalDelivery(Model):
    decided_by: Person
    note: Annotated[str, Field(min_length=1, max_length=2000, pattern=r'\S')]
    revision: RevisionNumber
    manifest: ExternalBuildManifest
