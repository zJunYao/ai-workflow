from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import JSON, ForeignKey, UniqueConstraint, false
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def now() -> str:
    return datetime.now(UTC).isoformat(timespec='milliseconds')


def uid() -> str:
    return uuid4().hex


class Base(DeclarativeBase):
    def view(self):
        return {column.key: getattr(self, column.key) for column in self.__table__.columns}


class Project(Base):
    __tablename__ = 'projects'
    id: Mapped[str] = mapped_column(primary_key=True)
    name: Mapped[str]
    target_lang: Mapped[str]
    trunk_svn_url: Mapped[str] = mapped_column(default='')
    trunk_local_root: Mapped[str] = mapped_column(default='')
    branch_svn_url: Mapped[str] = mapped_column(default='')
    branch_local_root: Mapped[str] = mapped_column(default='')
    art_export_root: Mapped[str] = mapped_column(default='')
    export_modules_json: Mapped[list] = mapped_column(JSON)
    res_size_limit_bytes: Mapped[int] = mapped_column(default=5242880)
    created_at: Mapped[str] = mapped_column(default=now)
    updated_at: Mapped[str] = mapped_column(default=now, onupdate=now)


class Batch(Base):
    __tablename__ = 'release_batches'
    __table_args__ = (UniqueConstraint('project_id', 'batch_code'),)
    id: Mapped[str] = mapped_column(primary_key=True, default=uid)
    project_id: Mapped[str] = mapped_column(ForeignKey('projects.id'), index=True)
    batch_code: Mapped[str]
    version_ranges_json: Mapped[dict] = mapped_column(JSON)
    workflow_type: Mapped[str]
    auto_package: Mapped[bool] = mapped_column(default=False, server_default=false())
    auto_translate: Mapped[bool] = mapped_column(default=False, server_default=false())
    auto_commit_text: Mapped[bool] = mapped_column(default=False, server_default=false())
    translate_types_json: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str]
    current_stage: Mapped[str]
    created_by: Mapped[str]
    summary_md: Mapped[str] = mapped_column(default='')
    created_at: Mapped[str] = mapped_column(default=now)
    updated_at: Mapped[str] = mapped_column(default=now, onupdate=now)


class StageRun(Base):
    __tablename__ = 'stage_runs'
    __table_args__ = (UniqueConstraint('batch_id', 'stage_key', 'attempt'),)
    id: Mapped[str] = mapped_column(primary_key=True, default=uid)
    batch_id: Mapped[str] = mapped_column(ForeignKey('release_batches.id'), index=True)
    stage_key: Mapped[str]
    attempt: Mapped[int]
    executor_type: Mapped[str]
    status: Mapped[str]
    input_payload: Mapped[dict] = mapped_column(JSON, default=dict)
    output_payload: Mapped[dict] = mapped_column(JSON, default=dict)
    log_path: Mapped[str] = mapped_column(default='')
    error_message: Mapped[str] = mapped_column(default='')
    started_at: Mapped[str | None]
    finished_at: Mapped[str | None]


class Asset(Base):
    __tablename__ = 'asset_items'
    __table_args__ = (UniqueConstraint('batch_id', 'module_name', 'rel_path'),)
    id: Mapped[str] = mapped_column(primary_key=True, default=uid)
    batch_id: Mapped[str] = mapped_column(ForeignKey('release_batches.id'), index=True)
    module_name: Mapped[str]
    rel_path: Mapped[str]
    source_rel_path: Mapped[str] = mapped_column(default='')
    src_abs_path: Mapped[str] = mapped_column(default='')
    returned_abs_path: Mapped[str | None]
    src_md5: Mapped[str | None]
    width: Mapped[int | None]
    height: Mapped[int | None]
    file_size: Mapped[int | None]
    ocr_text: Mapped[str] = mapped_column(default='')
    ai_text: Mapped[str] = mapped_column(default='')
    ai_category: Mapped[str] = mapped_column(default='UNCERTAIN')
    ai_confidence: Mapped[float] = mapped_column(default=0)
    ai_highlight_hint: Mapped[str] = mapped_column(default='')
    ai_reason: Mapped[str] = mapped_column(default='')
    is_effect_risk: Mapped[bool] = mapped_column(default=False)
    human_decision: Mapped[str] = mapped_column(default='PENDING')
    human_final_text: Mapped[str | None]
    highlight_hint: Mapped[str | None]
    reviewer: Mapped[str | None]
    reviewed_at: Mapped[str | None]
    # M1 筛图可能已删除文件；发出请求前保守标记，以便处理网络超时和部分成功。
    may_be_removed: Mapped[bool] = mapped_column(default=False)


class VLMTriageCache(Base):
    __tablename__ = 'vlm_triage_cache'
    src_md5: Mapped[str] = mapped_column(primary_key=True)
    model_name: Mapped[str] = mapped_column(primary_key=True)
    ai_category: Mapped[str]
    ai_confidence: Mapped[float]
    ai_text: Mapped[str]
    ai_highlight_hint: Mapped[str]
    is_effect_risk: Mapped[bool]
    ai_reason: Mapped[str]
    updated_at: Mapped[str] = mapped_column(default=now)


class QAIssue(Base):
    __tablename__ = 'qa_issues'
    id: Mapped[str] = mapped_column(primary_key=True, default=uid)
    batch_id: Mapped[str] = mapped_column(ForeignKey('release_batches.id'), index=True)
    stage_run_id: Mapped[str] = mapped_column(ForeignKey('stage_runs.id'))
    asset_item_id: Mapped[str | None] = mapped_column(ForeignKey('asset_items.id'))
    severity: Mapped[str]
    rule_code: Mapped[str]
    title: Mapped[str]
    detail: Mapped[str]
    auto_fixable: Mapped[bool] = mapped_column(default=False)
    suggested_fix_json: Mapped[dict | None] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(default='OPEN')


class ApprovalCard(Base):
    __tablename__ = 'approval_cards'
    id: Mapped[str] = mapped_column(primary_key=True, default=uid)
    batch_id: Mapped[str] = mapped_column(ForeignKey('release_batches.id'), index=True)
    stage_run_id: Mapped[str] = mapped_column(ForeignKey('stage_runs.id'), unique=True)
    card_type: Mapped[str]
    assignee_role: Mapped[str]
    title: Mapped[str]
    payload_json: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(default='PENDING')
    decision_action: Mapped[str | None]
    decision_comment: Mapped[str | None]
    decided_by: Mapped[str | None]
    decided_at: Mapped[str | None]


class ProjectRule(Base):
    __tablename__ = 'project_rules'
    __table_args__ = (UniqueConstraint('project_id', 'match_mode', 'pattern'),)
    id: Mapped[str] = mapped_column(primary_key=True, default=uid)
    project_id: Mapped[str] = mapped_column(ForeignKey('projects.id'), index=True)
    rule_type: Mapped[str]
    match_mode: Mapped[str] = mapped_column(default='glob')
    pattern: Mapped[str]
    note: Mapped[str] = mapped_column(default='')
    enabled: Mapped[bool] = mapped_column(default=True)
    created_from_card_id: Mapped[str | None] = mapped_column(ForeignKey('approval_cards.id', ondelete='SET NULL'))
    created_at: Mapped[str] = mapped_column(default=now)


class MergeBatch(Base):
    __tablename__ = 'merge_batches'
    id: Mapped[str] = mapped_column(primary_key=True, default=uid)
    project_id: Mapped[str] = mapped_column(ForeignKey('projects.id'), index=True)
    title: Mapped[str]
    status: Mapped[str] = mapped_column(default='OPEN', index=True)
    created_by: Mapped[str]
    linked_translation_batch_id: Mapped[str | None] = mapped_column(ForeignKey('release_batches.id', ondelete='SET NULL'))
    created_at: Mapped[str] = mapped_column(default=now)
    updated_at: Mapped[str] = mapped_column(default=now, onupdate=now)


class MergeModuleRun(Base):
    __tablename__ = 'merge_module_runs'
    __table_args__ = (UniqueConstraint('merge_batch_id', 'sort_order'),)
    id: Mapped[str] = mapped_column(primary_key=True, default=uid)
    merge_batch_id: Mapped[str] = mapped_column(ForeignKey('merge_batches.id', ondelete='CASCADE'), index=True)
    priority_group: Mapped[str]
    sort_order: Mapped[int]
    module_name: Mapped[str]
    module_rel_path: Mapped[str]
    branch_rel_path: Mapped[str]
    version_range: Mapped[str]
    status: Mapped[str] = mapped_column(default='PENDING', index=True)
    preview_json: Mapped[dict | None] = mapped_column(JSON)
    merge_result_json: Mapped[dict | None] = mapped_column(JSON)
    resolve_result_json: Mapped[dict | None] = mapped_column(JSON)
    commit_rev: Mapped[int | None]
    commit_message: Mapped[str | None]
    rollback_rev: Mapped[int | None] = mapped_column(default=None)
    rolled_back_at: Mapped[str | None] = mapped_column(default=None)
    rolled_back_by: Mapped[str] = mapped_column(default='', server_default='')
    runner_job_id: Mapped[str | None]
    operation_json: Mapped[dict | None] = mapped_column(JSON)
    workspace_owned: Mapped[bool] = mapped_column(default=False)
    log_path: Mapped[str | None]
    error_message: Mapped[str] = mapped_column(default='')
    started_at: Mapped[str | None]
    finished_at: Mapped[str | None]


class ChannelLedger(Base):
    __tablename__ = 'channel_ledger'
    id: Mapped[str] = mapped_column(primary_key=True, default=uid)
    project_id: Mapped[str] = mapped_column(ForeignKey('projects.id'), index=True)
    file_path: Mapped[str]
    category: Mapped[str]
    summary: Mapped[str]
    related_rev: Mapped[int | None]
    source_merge_run_id: Mapped[str | None] = mapped_column(ForeignKey('merge_module_runs.id', ondelete='SET NULL'))
    created_by: Mapped[str]
    created_at: Mapped[str] = mapped_column(default=now)
    updated_at: Mapped[str] = mapped_column(default=now, onupdate=now)


class AISkill(Base):
    __tablename__ = 'ai_skills'
    __table_args__ = (UniqueConstraint('project_id', 'name'),)
    id: Mapped[str] = mapped_column(primary_key=True, default=uid)
    project_id: Mapped[str] = mapped_column(ForeignKey('projects.id'), index=True)
    name: Mapped[str]
    description: Mapped[str]
    trigger_keywords_json: Mapped[list] = mapped_column(JSON)
    repo_side: Mapped[str]
    target_dirs_json: Mapped[list] = mapped_column(JSON)
    retrieval_mode: Mapped[str]
    retrieval_config_json: Mapped[dict] = mapped_column(JSON)
    instructions: Mapped[str]
    allow_plan_card: Mapped[bool] = mapped_column(default=False)
    enabled: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[str] = mapped_column(default=now)
    updated_at: Mapped[str] = mapped_column(default=now, onupdate=now)
