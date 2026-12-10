from typing import Annotated, Literal

from pydantic import AfterValidator, Field, model_validator

from ..schemas import Model, Name, Person, RelativeFile, RevisionNumber, bounds


def valid_range(value):
    bounds(value)
    return value.strip()


RunId = Annotated[str, Field(pattern=r'^[a-f0-9]{32}$')]
VersionRange = Annotated[str, Field(max_length=4096), AfterValidator(valid_range)]
Category = Literal['CONFIG', 'LUA', 'PREFAB', 'ART', 'OTHER']
Summary = Annotated[str, Field(min_length=1, max_length=2000, pattern=r'\S')]
ConfidenceThreshold = Annotated[float, Field(ge=0.5, le=1.0)]


class ModulePlan(Model):
    module_name: str = Field(min_length=1, max_length=80)
    version_range: VersionRange


class MergeCreate(Model):
    project_id: Name
    title: str = Field(min_length=1, max_length=160, pattern=r'\S')
    created_by: Person
    modules: list[ModulePlan] = Field(min_length=1, max_length=20)
    auto_run: bool = False
    auto_commit: bool = False
    confidence_threshold: ConfidenceThreshold = 0.80


class Execute(Model):
    allow_dirty_workspace: bool = False
    auto_resolve: bool = False
    auto_commit: bool = False
    confidence_threshold: ConfidenceThreshold = 0.80


class Resolution(Model):
    path: RelativeFile
    accept: Literal['mine-full', 'theirs-full', 'ai-merge', 'working', 'mine-conflict', 'theirs-conflict']
    merged_content: str | None = Field(default=None, max_length=4_000_000)
    save_to_ledger: bool = False
    ledger_summary: Summary | None = None
    ledger_category: Category | None = None

    @model_validator(mode='after')
    def validate_ledger(self):
        if self.save_to_ledger and (self.accept not in {'mine-full', 'ai-merge'} or not self.ledger_summary):
            raise ValueError('仅在保留分支或 AI 融合并填写原因时可写入渠道定制台账。')
        return self


class Resolve(Model):
    resolutions: list[Resolution] = Field(max_length=100000)
    continue_auto: bool = True
    rebuild_atlas: bool = False
    bundle_ui_atlas: bool = False
    build_target: Literal['Win64', 'Android', 'iOS'] | None = None
    decided_by: Person


class Commit(Model):
    mergeinfo_dirs: list[RelativeFile] = Field(max_length=100000)
    paths: list[RelativeFile] = Field(max_length=100000)
    message: str = Field(min_length=1, max_length=10000, pattern=r'\S')
    decided_by: Person
    auto_next: bool = False
    auto_next_commit: bool = False

    @model_validator(mode='after')
    def require_targets(self):
        if not (self.paths or self.mergeinfo_dirs):
            raise ValueError('至少审批一个文件或 svn:mergeinfo 目录。')
        return self


class Abort(Model):
    remove_unversioned: bool = True


class Rollback(Model):
    decided_by: Person
    reason: str = Field(default='人工审核后回退本次合并', max_length=500)


class Translation(Model):
    created_by: Person


class LedgerData(Model):
    project_id: Name
    file_path: RelativeFile
    category: Category
    summary: Summary
    related_rev: RevisionNumber | None = None
    created_by: Person
