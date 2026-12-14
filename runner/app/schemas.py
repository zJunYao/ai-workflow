from enum import Enum
from typing import Annotated, Any, Literal
import re

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator


class RunnerError(Exception):
    def __init__(self, code: str, message: str, status: int = 400, details: Any = None):
        super().__init__(message)
        self.status = status
        self.info = ErrorInfo(code=code, message=message, details=details)


def revision_ranges(value: str) -> list[tuple[int, int]]:
    ranges = []
    for part in value.split(','):
        match = re.fullmatch(r'\s*([0-9]{1,10})\s*(?:-\s*([0-9]{1,10})\s*)?', part)
        if not match:
            raise ValueError('版本范围必须形如 1,3-5')
        start = int(match[1])
        end = int(match[2] or match[1])
        if not 1 <= start <= end <= 2_147_483_647:
            raise ValueError('版本号必须为正整数，且区间不能倒序')
        ranges.append((start, end))
    merged: list[tuple[int, int]] = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def valid_range(value: str) -> str:
    revision_ranges(value)
    return value


def valid_batch(value: str) -> str:
    match = re.fullmatch(r'UI([1-9][0-9]{0,9})-([1-9][0-9]{0,9})', value)
    if not match or int(match[1]) > int(match[2]):
        raise ValueError('批次编号必须形如 UI120-125，且区间不能倒序')
    return value


Name = Annotated[str, Field(pattern=r'^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$')]
Id = Annotated[str, Field(pattern=r'^[a-f0-9]{32}$')]
Batch = Annotated[str, AfterValidator(valid_batch)]
RelPath = Annotated[str, Field(min_length=1, max_length=4096)]
Mode = Literal['strict', 'partial']
BuildTarget = Literal['Win64', 'Android', 'iOS']
TranslateType = Literal['Lua', 'Server', 'LayoutPrefabs', 'Prefabs', 'ManagerTool', 'Center']


class Model(BaseModel):
    model_config = ConfigDict(extra='forbid')


class ErrorInfo(Model):
    code: str
    message: str
    details: Any = None


class ErrorResponse(Model):
    error: ErrorInfo


class ProjectRequest(Model):
    project_id: Name


class BatchRequest(ProjectRequest):
    batch_code: Batch


class LogRequest(ProjectRequest):
    repo_side: Literal['trunk', 'branch']
    rel_path: str = ''
    limit: int = Field(default=20, ge=1, le=500)
    verbose: bool = False
    path_filter: str = Field(default='', max_length=256)
    keyword: str = Field(default='', max_length=256)

    @model_validator(mode='after')
    def detailed_limit(self):
        if (self.verbose or self.path_filter or self.keyword) and self.limit > 200:
            raise ValueError('详细日志检索最多查询 200 条提交。')
        return self


class ChangedPath(Model):
    action: str
    path: str


class LogEntry(Model):
    rev: int
    author: str
    date: str
    message: str
    changed_paths: list[ChangedPath] = Field(default_factory=list)


class ScanRequest(ProjectRequest):
    repo_side: Literal['trunk', 'branch']
    rel_path: str = Field(default='', max_length=4096)
    pattern: str = Field(default='*.png', min_length=1, max_length=512)
    max_results: int = Field(default=200, ge=1, le=500)
    inspect_image_size: bool = False


class ScannedFile(Model):
    rel_path: str
    size_bytes: int
    mtime: str
    width: int | None = None
    height: int | None = None


class ScanResult(Model):
    root_rel_path: str
    total_matched: int
    truncated: bool
    files: list[ScannedFile]


class RevisionFilesRequest(ProjectRequest):
    revision: int = Field(ge=1, le=2147483647)
    paths: list[RelPath] = Field(min_length=1, max_length=100)


class RevisionFile(Model):
    path: str
    sha256: str


class ModuleRange(Model):
    name: Name
    version_range: Annotated[str, Field(max_length=4096), AfterValidator(valid_range)]


class ExportRequest(ProjectRequest):
    modules: list[ModuleRange] = Field(min_length=1)
    run_ocr: bool = False


class MergeExcelRequest(ProjectRequest):
    excel_path: RelPath


class TranslateApplyRequest(ProjectRequest):
    translate_types: list[TranslateType] = Field(min_length=1)
    build_target: BuildTarget | None = None
    allow_dirty_workspace: bool = False


class KeepItem(Model):
    rel_path: RelPath
    final_text: str = ''
    highlight_hint: str = ''


class FilterRequest(BatchRequest):
    module_name: Name
    keep_items: list[KeepItem]
    generate_zip: bool = False


class ExpectedItem(Model):
    module: Name
    rel_path: RelPath
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    src_md5: str = Field(pattern=r'^[0-9a-fA-F]{32}$')


class ValidateRequest(BatchRequest):
    mode: Mode = 'strict'
    svn_update_first: bool = False
    expected_items: list[ExpectedItem]


class ValidationIssue(Model):
    module: Name
    rel_path: RelPath
    code: str
    message: str


class ValidationResult(Model):
    valid: bool
    checked: int
    issues: list[ValidationIssue]
    pending_next_batch: list[ExpectedItem]


class ImportRequest(BatchRequest):
    mode: Mode = 'strict'
    build_target: BuildTarget | None = None
    modules: list[Name] = Field(min_length=1)
    run_atlas_rebuild: bool = True
    run_bundle: bool = True
    translate_types: list[TranslateType] = Field(default_factory=list)
    allow_dirty_workspace: bool = False


class RevertRequest(ProjectRequest):
    backup_id: Id | None = None
    target_paths: list[RelPath] = Field(default_factory=list)


class StatusRequest(ProjectRequest):
    target_paths: list[RelPath] = Field(min_length=1)


class StatusEntry(Model):
    path: str
    status: str
    item: str
    properties: str
    tree_conflicted: bool = False


class CommitRequest(ProjectRequest):
    paths: list[RelPath] = Field(min_length=1)
    message: str = Field(min_length=1, max_length=10000)


class MergeTargetRequest(ProjectRequest):
    module_rel_path: RelPath = Field(description='相对主干根目录的模块路径。')
    branch_rel_path: RelPath | None = Field(default=None, description='相对分支根目录的目标路径；缺省时使用 module_rel_path。')


class MergePreviewRequest(MergeTargetRequest):
    version_range: Annotated[str, Field(max_length=4096, description='闭区间修订号；例如 100,110-120。'),
                             AfterValidator(valid_range)]


class MergeinfoEligibleRequest(MergeTargetRequest):
    after_last_merged: bool = Field(default=True, description='仅保留高于分支已合并最高修订号的未合并提交。')
    since_date: str = Field(default='', max_length=20, description='可选起始日期 YYYY-MM-DD（含）。')
    until_date: str = Field(default='', max_length=20, description='可选截止日期 YYYY-MM-DD（含）。')
    min_rev: int | None = Field(default=None, ge=1, le=2_147_483_647)
    max_rev: int | None = Field(default=None, ge=1, le=2_147_483_647)
    author: str = Field(default='', max_length=100)
    limit: int = Field(default=100, ge=1, le=200)
    include_logs: bool = True


class MergeRequest(MergePreviewRequest):
    allow_dirty_workspace: bool = Field(default=False, description='允许已有本地改动；已有冲突仍会拦截。')


ConflictKind = Literal['text', 'property', 'tree']


class PreviewConflict(Model):
    path: str
    kind: ConflictKind


class MergePreviewResult(Model):
    source_url: str
    target_rel_path: str
    ranges: list[tuple[int, int]]
    changes: list[ChangedPath]
    conflicts: list[PreviewConflict]
    has_conflicts: bool


class ConflictResolution(Model):
    path: RelPath = Field(description='相对分支根目录的冲突路径，必须位于目标模块内。')
    accept: Literal['mine-full', 'theirs-full', 'working', 'mine-conflict', 'theirs-conflict']
    merged_content: str | None = Field(default=None, max_length=4_000_000,
                                       description='可选：AI 融合后的完整文本内容，仅当 accept=working 时写入后解除文本冲突。')


class ResolveRequest(MergeTargetRequest):
    resolutions: list[ConflictResolution] = Field(description='已经审批的处理策略；为空时只检查剩余冲突及按需重建。')
    rebuild_atlas: bool = Field(default=False, description='模块内无剩余冲突后重建受影响的图集。')
    bundle_ui_atlas: bool = Field(default=False, description='重建时同时打包 UIAtlas。')
    build_target: BuildTarget | None = None


class MergeAbortRequest(MergeTargetRequest):
    remove_unversioned: bool = Field(default=True, description='清理明确由合并或冲突产生的未纳管残留。')


class MergeReverseRequest(MergeTargetRequest):
    revision: int = Field(ge=1, le=2_147_483_647)
    message: str = Field(min_length=1, max_length=10000, pattern=r'\S')
    allow_dirty_workspace: bool = False


class MergeCommitRequest(ProjectRequest):
    mergeinfo_dirs: list[RelPath] = Field(description='相对分支根目录、仅有 svn:mergeinfo 属性变更的审批目录。')
    paths: list[RelPath] = Field(description='相对分支根目录、逐一明确审批的文件。')
    message: str = Field(min_length=1, max_length=10000)
    strict_scope: RelPath | None = Field(default=None, description='自动提交专用：模块内所有受控改动必须与提交清单完全一致。')

    @model_validator(mode='after')
    def require_targets(self):
        if not (self.mergeinfo_dirs or self.paths):
            raise ValueError('至少需要审批一个合并记录目录或文件。')
        return self


class JobStatus(str, Enum):
    PENDING = 'PENDING'
    RUNNING = 'RUNNING'
    SUCCEEDED = 'SUCCEEDED'
    FAILED = 'FAILED'


class Accepted(Model):
    job_id: Id
    status: JobStatus = JobStatus.PENDING


class JobView(Accepted):
    project_id: Name
    operation: str
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    duration_ms: int | None = None
    result: dict[str, Any] | None = None
    error: ErrorInfo | None = None


class UnityResult(Model):
    job_id: Id
    success: bool
    duration_ms: int = Field(ge=0)
    artifacts: list[str]
    warnings: list[str]
    error: str | None


class ProjectHealth(Model):
    trunk_locked: bool
    branch_locked: bool
    art_export_locked: bool
    unity_available: bool
    unity_project_in_use: bool


class Health(Model):
    status: Literal['ok', 'degraded']
    svn_available: bool
    unity_available: bool
    ite_available: bool
    unity_in_use: int
    max_unity_concurrency: int
    projects: dict[str, ProjectHealth]
