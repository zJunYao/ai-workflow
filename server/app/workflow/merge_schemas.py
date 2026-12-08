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


class ModulePlan(Model):
    module_name: str = Field(min_length=1, max_length=80)
    version_range: VersionRange


class MergeCreate(Model):
    project_id: Name
    title: str = Field(min_length=1, max_length=160, pattern=r'\S')
    created_by: Person
    modules: list[ModulePlan] = Field(min_length=1, max_length=20)
    auto_run: bool = False


class Execute(Model):
    allow_dirty_workspace: bool = False
    auto_resolve: bool = False


class Resolution(Model):
    path: RelativeFile
    accept: Literal['mine-full', 'theirs-full', 'working', 'mine-conflict', 'theirs-conflict']
    save_to_ledger: bool = False
    ledger_summary: Summary | None = None
    ledger_category: Category | None = None

    @model_validator(mode='after')
    def validate_ledger(self):
        if self.save_to_ledger and (self.accept != 'mine-full' or not self.ledger_summary):
            raise ValueError('仅在保留分支并填写原因时可写入渠道定制台账。')
        return self


class Resolve(Model):
    resolutions: list[Resolution] = Field(max_length=10000)
    rebuild_atlas: bool = False
    bundle_ui_atlas: bool = False
    build_target: Literal['Win64', 'Android', 'iOS'] | None = None
    decided_by: Person


class Commit(Model):
    mergeinfo_dirs: list[RelativeFile] = Field(max_length=10000)
    paths: list[RelativeFile] = Field(max_length=10000)
    message: str = Field(min_length=1, max_length=10000, pattern=r'\S')
    decided_by: Person
    auto_next: bool = False

    @model_validator(mode='after')
    def require_targets(self):
        if not (self.paths or self.mergeinfo_dirs):
            raise ValueError('至少审批一个文件或 svn:mergeinfo 目录。')
        return self


class Abort(Model):
    remove_unversioned: bool = True


class Translation(Model):
    created_by: Person


class LedgerData(Model):
    project_id: Name
    file_path: RelativeFile
    category: Category
    summary: Summary
    related_rev: RevisionNumber | None = None
    created_by: Person
