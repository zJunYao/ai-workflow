export interface ExportModule {
  name: string; relative_path: string; branch_relative_path?: string | null;
  ignore_folders?: string[]; reverse_ignore?: boolean; auto_create_atlas?: boolean;
  auto_packing?: boolean; packing_type?: 'UIAtlas' | 'UITexture' | 'None';
}
export interface ProjectData {
  name: string; target_lang: string; trunk_svn_url: string; branch_svn_url: string;
  trunk_local_root: string; branch_local_root: string; art_export_root: string;
  export_modules_json: ExportModule[]; res_size_limit_bytes: number;
}
export type Project = ProjectData & { id: string };
export type ProjectSettings = ProjectData & { unity_project_relative_path: string; status_paths: string[] };
export interface ProjectDetectResult {
  project_id: string; name: string; target_lang: string; res_size_limit_bytes: number;
  trunk_local_root: string; branch_local_root: string; art_export_root: string;
  unity_project_relative_path: string; trunk_svn_url: string; branch_svn_url: string;
  export_modules_json: ExportModule[]; status_paths: string[];
  checks: { trunk_ok: boolean; branch_ok: boolean; art_export_ok: boolean; headless_entry_ok: boolean };
  discovered_files: string[]; ai_analyzed: boolean; ai_summary: string;
  notes: string[];
}
export interface ProjectSave { project: Project; sync: { qa_workspace_synced: boolean; runner_synced: boolean; runner_message: string } }
export interface SecretState { configured: boolean; masked: string; environment: string | null }
export type ReasoningEffort = '' | 'none' | 'minimal' | 'low' | 'medium' | 'high';
export interface LLMFields {
  vlm_enabled: boolean; copilot_enabled: boolean; base_url: string; vlm_model: string; text_model: string;
  reasoning_effort: ReasoningEffort; max_vlm_concurrency: number; timeout_seconds: number;
}
export interface ModelListResult { ok: boolean; models: string[]; error: string }
export interface WebhookFields { provider: 'wecom' | 'dingtalk' | 'feishu'; public_url: string }
export type ToolPath = 'svn_exe' | 'ite_exe' | 'unity_exe';
export type ToolChecks = Record<'svn_ok' | 'ite_ok' | 'unity_ok', boolean>;
export type RunnerDefaults = Record<ToolPath, string> & { build_target: NonNullable<BuildOptions['build_target']> };
export type ProjectChecks = Record<'trunk_ok' | 'branch_ok' | 'art_export_ok' | 'headless_entry_ok', boolean>;
export interface RunnerConfig {
  defaults: RunnerDefaults; max_unity_concurrency: number;
  projects: Record<string, Pick<ProjectSettings, 'trunk_local_root' | 'branch_local_root' | 'art_export_root' | 'unity_project_relative_path'>>;
  checks: ToolChecks & { projects: Record<string, ProjectChecks> };
}
export interface SystemSettings {
  llm: LLMFields & { api_key: SecretState }; webhook: WebhookFields & { url: SecretState };
  runner: { base_url: string; token: SecretState }; runner_online: boolean; runner_message: string;
  runner_config: RunnerConfig | null;
  qa_workspaces: Record<string, { art_root: string; branch_root: string; unity_path: string; status_paths: string[]; module_paths: Record<string, string> }>;
}
export interface ConnectionTest { ok: boolean; error: string; status_code?: number | null; model?: string; latency_ms?: number; reply_preview?: string }
export type Stage = 'S0' | 'S1' | 'S2' | 'S3' | 'S4' | 'S5' | 'S6' | 'S7' | 'S8' | 'S9' | 'S10';
export type Workflow = 'ART_AND_TEXT' | 'ART_ONLY' | 'TEXT_ONLY';
export type Bucket = 'UNCERTAIN' | 'NEED_TRANSLATE' | 'NO_TEXT_DROP';
export type Decision = 'KEEP' | 'DROP' | 'PENDING' | 'SKIP';
export type TranslateType = (typeof translateTypes)[number];
export interface TextTranslationItem {
  id: number; source: string; translation: string; status: 'OK' | 'FAILED'; retried: boolean; compressed?: boolean;
  priority: 'P0' | 'P1' | 'P2'; priority_label: string;
  qa_issues: { rule_code: string; severity: string; title: string }[];
  reasons: string[];
}
export interface TextTranslationSummary {
  total: number; translated: number; failed: number; retried_count: number; compressed_count?: number; glossary_size: number;
  priority_counts: Record<'P0' | 'P1' | 'P2', number>;
  items: TextTranslationItem[]; excel_rel_path: string | null; target_lang?: string;
}
export interface Plan {
  project_id: string; version_ranges_json: Record<string, string>; workflow_type: Workflow; created_by: string;
  auto_package?: boolean; auto_translate?: boolean; auto_commit_text?: boolean; translate_types_json?: TranslateType[];
}
export interface Batch extends Plan { id: string; batch_code: string; status: string; current_stage: Stage; created_at: string; updated_at?: string; summary_md: string }
export interface Run {
  id: string; stage_key: Stage; attempt: number; status: string; executor_type: string;
  started_at: string | null; finished_at: string | null; error_message: string; output_payload: Record<string, unknown>;
  log_path: string;
}
export interface Card { id: string; title: string; status: string }
export type CreatedBatch = Batch & { approval_card: Card };
export interface BatchDetail extends Batch { stage_runs: Run[]; approval_card: Card | null }
export interface Asset {
  id: string; rel_path: string; module_name: string; width: number; height: number;
  ocr_text: string; ai_text: string; ai_category: Bucket | 'EFFECT_NEED_FOLLOWUP';
  ai_confidence: number; ai_reason: string; ai_highlight_hint: string; is_effect_risk: boolean;
  human_decision: Decision; human_final_text: string | null; highlight_hint: string | null; may_be_removed: boolean;
}
export interface Assets { items: Asset[]; counts: Partial<Record<Bucket, number>>; pending: number; total: number; modules: string[] }
export interface Review { reviewer: string; human_decision?: Decision; human_final_text?: string; highlight_hint?: string }
export interface RuleData {
  project_id: string; rule_type: 'IMAGE_ALWAYS_KEEP' | 'IMAGE_ALWAYS_DROP' | 'TEXT_EXCLUDE' | 'QA_WHITELIST';
  match_mode: 'glob' | 'regex' | 'exact'; pattern: string; note: string; enabled: boolean;
}
export type Rule = RuleData & { id: string };
export interface SkillData {
  project_id: string; name: string; description: string; trigger_keywords_json: string[];
  repo_side: 'trunk' | 'branch' | 'both'; target_dirs_json: string[];
  retrieval_mode: 'svn_log_verbose' | 'dir_scan' | 'both';
  retrieval_config_json: { limit: number; path_filter: string; keyword: string; file_pattern: string; max_results: number; inspect_image_size: boolean };
  instructions: string; allow_plan_card: boolean; enabled: boolean;
}
export type Skill = SkillData & { id: string; created_at: string; updated_at: string };
export interface SkillTest {
  svn_commit_count: number; file_count: number; successful_queries: number;
  commits: (Revision & { repo_side: string; changed_path_count: number; changed_paths: { action: string; path: string }[] })[];
  files: { repo_side: string; rel_path: string; size_bytes: number | null; mtime: string; width: number | null; height: number | null }[];
  errors: { repo_side: string; target_dir: string; mode: string; message: string }[];
}
export interface Health { online: boolean; status: string; project: { trunk_locked: boolean; branch_locked: boolean; art_export_locked: boolean } | null }
export interface Revision { rev: number; author: string; message: string; date: string }
export interface ReturnOptions {
  mode: 'strict' | 'partial'; svn_update_first: boolean; text_excel_path: string | null;
  mask_lua_path: string | null; run_vlm_qa: boolean | null;
}
export const translateTypes = ['Lua', 'Server', 'LayoutPrefabs', 'Prefabs', 'ManagerTool', 'Center'] as const;
export interface BuildOptions {
  build_target: 'Win64' | 'Android' | 'iOS' | null; run_atlas_rebuild: boolean;
  run_bundle: boolean; translate_types: (typeof translateTypes)[number][]; allow_dirty_workspace: boolean;
}
export interface QAIssue {
  id: string; severity: 'BLOCKER' | 'WARNING' | 'INFO'; rule_code: string; title: string; detail: string;
  status: string; asset_item_id: string | null; auto_fixable: boolean;
  suggested_fix_json: { line: number; before: string; after: string } | null;
}
export interface CommitScope {
  backup_id?: string | null; files?: { path: string; status: string; commit_allowed: boolean }[];
  message?: string; skipped_not_in_branch?: string[]; skipped_over_limit?: string[];
}
export interface QAState extends Batch {
  approval_card: (Card & { payload_json: CommitScope }) | null;
  run: (Run & { input_payload: { rollback?: boolean } }) | null; issues: QAIssue[];
  pending_next_batch: { module: string; rel_path: string }[]; checked: number; has_modules: boolean;
  workspace_configured: boolean; vlm_enabled: boolean; issue_list: string; rejection_list: string | null;
  external_delivery_available?: boolean;
}
export type QAAction = 'AUTO_FIX_AND_RECHECK' | 'REJECT_TO_VENDOR' | 'APPROVE_AND_IMPORT' | 'APPROVE_COMMIT' | 'REVERT_AND_ABORT';

export interface PlanCard {
  card_type: 'CREATE_BATCH_PLAN'; project_id: string; workflow_type: Workflow; reasoning: string; degraded: boolean;
  modules: { name: string; version_range: string; latest_rev: number | null; recent_logs: Revision[]; log_unavailable: boolean }[];
}
export interface AtlasImage { rel_path: string; width: number; height: number; area: number }
export interface AtlasCard {
  card_type: 'ATLAS_DIAGNOSIS'; project_id: string; atlas_name: string; max_atlas_size: number; max_atlas_area: number;
  trunk_exists: boolean; branch_exists: boolean; trunk_count: number; branch_count: number;
  trunk_total_area: number; branch_total_area: number; trunk_area_ratio: number; branch_area_ratio: number;
  branch_only_files: string[]; size_changed_files: (AtlasImage & { trunk_width: number; trunk_height: number })[];
  top_move_candidates: (AtlasImage & { ratio: number })[]; recommended_steps: string[];
  skipped: { trunk: string[]; branch: string[] };
}
export type PriorityGroup = 'P1-A' | 'P1-B' | 'P2' | 'P3';
export interface MergeModule {
  module_name: string; module_rel_path: string; priority_group: PriorityGroup;
  sort_order: number; supports_atlas_rebuild: boolean;
}
export interface MergePlanCard {
  card_type: 'CREATE_MERGE_PLAN'; project_id: string; title: string; reasoning: string;
  modules: (MergeModule & { version_range: string })[];
}
export interface MergeCreate {
  project_id: string; title: string; created_by: string; modules: { module_name: string; version_range: string }[];
  auto_run?: boolean;
  auto_commit?: boolean; confidence_threshold?: number;
}
export interface MergeRollback { decided_by: string; reason?: string }
export interface MergeConflict {
  path: string; kind: 'text' | 'property' | 'tree'; tree_conflicted?: boolean;
  is_binary?: boolean; conflict_snippet?: string | null;
}
export interface MergeScope {
  mergeinfo_dirs: string[];
  changed_files: { path: string; status: string; item: string; properties: string; is_dir: boolean }[];
}
export interface ConflictAdvice {
  path: string; recommended: 'theirs-full' | 'mine-full' | 'ai-merge' | 'manual'; confidence: number;
  reason: string; rule_source: string; suggest_save_ledger: boolean; verify_in_game_required: boolean;
  merged_preview?: string;
  ledger_hits: { id: string; file_path: string; summary: string; created_at: string; related_rev: number | null }[];
}
export interface ConflictAnalysis {
  analyzed_at: string; degraded: boolean; summary: string; suggest_rebuild_atlas: boolean; items: ConflictAdvice[];
}
export interface ConfigVerification {
  verified_at: string; config_path: string; status: 'PASSED' | 'WARNING' | 'BLOCKER'; summary: string;
  blocking_paths?: string[];
  optimized_files: string[]; unexpected_files: string[]; advice: string; model_advice?: string; log_warnings: string[];
  suspected_missing_revisions: { rev: number; author: string; date: string; message: string; matched_files: string[] }[];
}
export type ReviewPriority = 'P0' | 'P1' | 'P2' | 'P3';
export interface AutoResolution {
  path: string; accept: 'ai-merge' | 'mine-full' | 'theirs-full';
  review_priority?: ReviewPriority; priority_label?: string; priority_reasons?: string[];
  confidence?: number | null; rule_source?: string; verify_in_game_required?: boolean; pass_no?: number; reason?: string;
  degraded?: boolean;
}
export interface MergeRun {
  id: string; module_name: string; module_rel_path: string; branch_rel_path: string; priority_group: PriorityGroup;
  version_range: string; status: string; commit_rev: number | null; error_message: string;
  rollback_rev: number | null; rolled_back_at: string | null; rolled_back_by: string;
  runner_job_id: string | null; started_at: string | null; finished_at: string | null; log_path: string | null;
  active_operation: string | null; recovery_required: boolean; workspace_owned: boolean;
  can_retry_atlas: boolean;
  review_priority_counts: Record<ReviewPriority, number>;
  preview_json: { source_url: string; target_rel_path: string; ranges: [number, number][];
    changes: { path: string; action: string }[]; conflicts: MergeConflict[]; has_conflicts: boolean } | null;
  merge_result_json: (MergeScope & { source_url: string; target_rel_path: string; merged_ranges: [number, number][];
    conflicts: MergeConflict[]; has_conflicts: boolean; more_revisions_pending?: boolean; incomplete?: boolean }) | null;
  resolve_result_json: { resolved_count?: number; remaining_conflicts?: MergeConflict[]; commit_scope?: MergeScope; committed_scope?: MergeScope;
    ai_analysis?: ConflictAnalysis; config_verify?: ConfigVerification;
    rollback_conflicts?: MergeConflict[]; merge_passes?: number;
    auto_resolved?: boolean; auto_resolutions?: AutoResolution[];
    auto_mode?: { auto_resolve: boolean; auto_commit: boolean; confidence_threshold: number };
    unity_result?: { job_id: string; success: boolean; duration_ms: number; artifacts: string[]; warnings: string[]; error: string | null } | null;
    atlas_retry?: { bundle_ui_atlas: boolean; build_target: 'Win64' | 'Android' | 'iOS' | null } } | null;
}
export interface MergeBatch {
  id: string; project_id: string; title: string; status: string; created_by: string; created_at: string; updated_at: string;
  module_count: number; committed_count: number; linked_translation_batch_id: string | null;
}
export type MergeDetail = MergeBatch & { modules: MergeRun[]; translation_ranges: Record<string, string> };
export const ledgerCategories = { CONFIG: '配置', LUA: 'Lua', PREFAB: '预制件', ART: '美术', OTHER: '其他' };
export type LedgerCategory = keyof typeof ledgerCategories;
export interface LedgerData {
  project_id: string; file_path: string; category: LedgerCategory; summary: string; related_rev: number | null; created_by: string;
}
export type LedgerEntry = LedgerData & { id: string; updated_at: string; source_merge_run_id: string | null };
export interface MergeFilePreview {
  path: string; status: string | null; exists: boolean; size_bytes: number;
  kind: 'image' | 'code' | 'table' | 'binary';
  width?: number | null; height?: number | null;
  conflict_sides?: {
    mine?: { exists: boolean; size_bytes: number; width?: number | null; height?: number | null };
    theirs?: { exists: boolean; size_bytes: number; width?: number | null; height?: number | null };
  } | null;
  diff_text?: string; file_preview?: string;
  diff_revision?: number | null;
  sheets?: { name: string; rows: string[][] }[];
  conflict_kind: string | null; conflict_snippet: string | null;
  ai_advice: ConflictAdvice | null; auto_resolution: AutoResolution | null;
}
export interface MergeResolution {
  path: string; accept: 'mine-full' | 'theirs-full' | 'ai-merge'; save_to_ledger?: boolean; ledger_summary?: string; ledger_category?: LedgerCategory;
}
export interface CommitSummaryItem {
  repo_side: string; rev: number; author: string; date: string; message: string;
  changed_path_count: number; changed_paths: { path: string; action: string }[];
}
export interface CommitSummarySection {
  module_name: string; priority_group: string; target_dir: string; last_merged_rev?: number | null;
  commit_count: number; version_range: string; commits: CommitSummaryItem[];
}
export interface CommitSummaryCard {
  card_type: 'COMMIT_SUMMARY_BOARD'; project_id: string; skill_name: string; keyword: string;
  ai_filtered?: boolean; candidate_commits?: number; total_commits: number; sections: CommitSummarySection[];
}
export type CopilotCard = CommitSummaryCard | PlanCard | MergePlanCard | AtlasCard | { card_type: 'SAVE_RULE_DRAFT'; rule: RuleData };
export interface ChatLine { role: 'user' | 'assistant'; content: string }
export interface ChatReply { reply_md: string; tools_used: { name: string; skill_name?: string }[]; action_cards: CopilotCard[] }
type ChatRequest = { project_id: string; message: string; skill_id?: string; batch_id?: string; stage_key?: Stage; history: ChatLine[] };
type ChatEvent = { type: 'progress' | 'error'; message: string } | { type: 'reply'; reply: ChatReply };

async function fetchApi(path: string, method: string, body?: unknown, signal?: AbortSignal) {
  return fetch(`/api${path}`, { method, signal, ...(body === undefined ? {} : {
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  }) });
}

async function checkResponse(response: Response) {
  if (!response.ok) {
    const detail = (await response.json().catch(() => ({}))).detail;
    const validation = Array.isArray(detail) ? detail.map((item) => `${item.loc?.slice(1).join('.') ?? ''}：${item.msg}`).join('；') : '';
    throw new Error(typeof detail === 'string' ? detail : validation || `请求失败（HTTP ${response.status}）`);
  }
}

async function request<T>(path: string, method = 'GET', body?: unknown, signal?: AbortSignal): Promise<T> {
  const response = await fetchApi(path, method, body, signal);
  await checkResponse(response);
  return response.status === 204 ? undefined as T : response.json();
}

async function copilotChat(body: ChatRequest, signal: AbortSignal, onProgress: (message: string) => void): Promise<ChatReply> {
  const response = await fetchApi('/copilot/chat/stream', 'POST', body, signal);
  // 升级后端之前，旧版服务仍可使用原对话接口。
  if (response.status === 404 || response.status === 405) return request<ChatReply>('/copilot/chat', 'POST', body, signal);
  await checkResponse(response);
  if (!response.body) throw new Error('当前浏览器无法接收对话进度。');
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let pending = '';
  try {
    while (true) {
      const { value, done } = await reader.read();
      pending += done ? decoder.decode() + '\n' : decoder.decode(value, { stream: true });
      const lines = pending.split('\n');
      pending = lines.pop() ?? '';
      for (const line of lines) {
        if (!line.trim()) continue;
        const event: ChatEvent = JSON.parse(line);
        if (event.type === 'reply') return event.reply;
        if (event.type === 'error') throw new Error(event.message);
        if (event.type === 'progress') onProgress(event.message);
      }
      if (done) throw new Error('对话连接在返回结果前断开，请重试。');
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

const batch = (id: string) => `/batches/${id}`;
const mergeBatch = (id: string) => `/merges/${id}`;
const mergeRun = (batchId: string, runId: string) => `${mergeBatch(batchId)}/modules/${runId}`;
const query = (values: Record<string, string | number | boolean>) => new URLSearchParams(
  Object.entries(values).map(([key, value]) => [key, String(value)]),
).toString();

export const api = {
  projects: () => request<Project[]>('/projects'),
  project: (id: string) => request<Project>(`/projects/${id}`),
  createProject: (id: string, body: ProjectSettings) => request<ProjectSave>('/projects', 'POST', { ...body, id }),
  saveProject: (id: string, body: ProjectSettings) => request<ProjectSave>(`/projects/${id}`, 'PUT', body),
  detectProject: (body: { project_id: string; name: string; target_lang: string; res_size_limit_bytes: number;
    trunk_local_root: string; branch_local_root: string;
    art_export_root: string; unity_project_relative_path: string; trunk_svn_url: string; branch_svn_url: string;
    export_modules_json: ExportModule[]; status_paths: string[] }) => request<ProjectDetectResult>('/projects/detect', 'POST', body),
  deleteProject: (id: string) => request<void>(`/projects/${id}`, 'DELETE'),
  settings: () => request<SystemSettings>('/settings'),
  saveTools: (defaults: RunnerDefaults, max_unity_concurrency: number) =>
    request<RunnerConfig>('/settings/runner-tools', 'PUT', { defaults, max_unity_concurrency }),
  checkTools: (paths: Record<ToolPath, string>) => request<ToolChecks>('/settings/runner-tools/check', 'POST', paths),
  saveLLM: (body: LLMFields & { api_key: string; clear_secret: boolean }) =>
    request<SystemSettings['llm']>('/settings/llm', 'PUT', body),
  listLLMModels: (body: LLMFields & { api_key: string; clear_secret: boolean }) =>
    request<ModelListResult>('/settings/llm/models', 'POST', body),
  testLLM: (body: LLMFields & { api_key: string; clear_secret: boolean }) =>
    request<ConnectionTest>('/settings/llm/test', 'POST', body),
  saveWebhook: (body: WebhookFields & { url: string; clear_secret: boolean }) =>
    request<SystemSettings['webhook']>('/settings/webhook', 'PUT', body),
  testWebhook: (body: WebhookFields & { url: string; clear_secret: boolean }) =>
    request<ConnectionTest>('/settings/webhook/test', 'POST', body),
  health: (id: string) => request<Health>(`/projects/${id}/runner-health`),
  svn: (id: string, module: string) => request<Revision[]>(`/projects/${id}/svn-log?${query({ module })}`),
  mergeCatalog: () => request<MergeModule[]>('/merges/catalog'),
  mergeSvnLog: (project_id: string, name: string) =>
    request<Revision[]>(`/merges/catalog/${encodeURIComponent(name)}/svn-log?${query({ project_id })}`),
  createMerge: (body: MergeCreate) => request<MergeDetail>('/merges', 'POST', body),
  merges: (project_id: string, offset: number, limit: number) => request<MergeBatch[]>(`/merges?${query({ project_id, offset, limit })}`),
  merge: (id: string) => request<MergeDetail>(mergeBatch(id)),
  mergePreview: (id: string, run: string) => request<MergeRun>(`${mergeRun(id, run)}/preview`, 'POST'),
  mergeExecute: (id: string, run: string, allow_dirty_workspace: boolean, auto_resolve = false,
    auto_commit = false, confidence_threshold = 0.80) =>
    request(`${mergeRun(id, run)}/execute`, 'POST', { allow_dirty_workspace, auto_resolve, auto_commit, confidence_threshold }),
  mergeResolve: (id: string, run: string, body: { resolutions: MergeResolution[]; decided_by: string;
    continue_auto?: boolean; rebuild_atlas: boolean; bundle_ui_atlas: boolean; build_target: BuildOptions['build_target'] }) =>
    request(`${mergeRun(id, run)}/resolve`, 'POST', body),
  analyzeMergeConflicts: (id: string, run: string) => request<ConflictAnalysis>(`${mergeRun(id, run)}/analyze-conflicts`, 'POST'),
  verifyMergeConfig: (id: string, run: string) => request<ConfigVerification>(`${mergeRun(id, run)}/verify-config`, 'POST'),
  mergeCommit: (id: string, run: string, body: { mergeinfo_dirs: string[]; paths: string[]; message: string; decided_by: string; auto_next?: boolean; auto_next_commit?: boolean }) =>
    request(`${mergeRun(id, run)}/commit`, 'POST', body),
  mergeAbort: (id: string, run: string) => request(`${mergeRun(id, run)}/abort`, 'POST', { remove_unversioned: true }),
  mergeModuleRollback: (id: string, run: string, body: MergeRollback) =>
    request<{ run_id: string; status: string }>(`${mergeRun(id, run)}/rollback`, 'POST', body),
  mergeBatchRollback: (id: string, body: MergeRollback) =>
    request<{ run_id: string; status: string }>(`${mergeBatch(id)}/rollback`, 'POST', body),
  mergeResume: (id: string, run: string) => request(`${mergeRun(id, run)}/resume`, 'POST'),
  mergeContinue: (id: string, run: string) => request(`${mergeRun(id, run)}/continue`, 'POST'),
  mergeLogs: (id: string, run: string) => `/api${mergeRun(id, run)}/logs`,
  mergeFilePreview: (id: string, run: string, path: string) =>
    request<MergeFilePreview>(`${mergeRun(id, run)}/file-preview?${query({ path })}`),
  mergeFilePreviewImageUrl: (id: string, run: string, path: string, side: 'current' | 'mine' | 'theirs' = 'current') =>
    `/api${mergeRun(id, run)}/file-preview?${query({ path, raw: true, side })}`,
  mergeTranslation: (id: string, created_by: string) => request<{ id: string }>(`${mergeBatch(id)}/translation`, 'POST', { created_by }),
  ledger: (project_id: string, category: LedgerCategory | '', q: string, offset: number, limit: number) =>
    request<LedgerEntry[]>(`/ledger?${query({ project_id, ...(category ? { category } : {}), q, offset, limit })}`),
  saveLedger: (body: LedgerData, id?: string) => id ? request<LedgerEntry>(`/ledger/${id}`, 'PUT', body) : request<LedgerEntry>('/ledger', 'POST', body),
  deleteLedger: (id: string) => request<void>(`/ledger/${id}`, 'DELETE'),
  batches: (project: string, offset: number, limit = 20) => request<Batch[]>(`/batches?${query({ project_id: project, offset, limit })}`),
  createBatch: (body: Plan) => request<CreatedBatch>('/batches', 'POST', body),
  batch: (id: string) => request<BatchDetail>(batch(id)),
  qa: (id: string) => request<QAState>(`${batch(id)}/qa`),
  aiTranslateBatch: (id: string, body: { auto_commit_text?: boolean; translate_types?: TranslateType[];
    retranslate_mode?: 'untranslated' | 'all' | 'verbose_only' } = {}) =>
    request<{ stage_run_id: string; retranslate_mode?: string; count?: number | null }>(`${batch(id)}/ai-translate`, 'POST', body),
  returnReady: (id: string, body: ReturnOptions) => request(`${batch(id)}/return-ready`, 'POST', body),
  qaDecision: (id: string, body: { card_id: string; action: QAAction; decided_by: string; decision_comment?: string;
    build?: BuildOptions; paths?: string[]; message?: string }) => request(`${batch(id)}/qa/decision`, 'POST', body),
  waive: (id: string, issue: string, card_id: string, decided_by: string, reason: string) =>
    request(`${batch(id)}/qa/issues/${issue}/waive`, 'POST', { card_id, decided_by, reason }),
  resumeQA: (id: string, recover: boolean) => request(`${batch(id)}/qa/${recover ? 'recover-import' : 'resume'}`, 'POST'),
  externalDelivery: (id: string, body: { decided_by: string; revision: number; note: string; manifest: unknown }) =>
    request(`${batch(id)}/qa/external-delivery`, 'POST', body),
  approve: (id: string, card_id: string, decided_by: string, confirm_pending = false) =>
    request<{ stage_run_id: string }>(`${batch(id)}/approve`, 'POST', { card_id, decided_by, confirm_pending }),
  rerun: (id: string, stage: Stage) => request<{ stage_run_id: string }>(`${batch(id)}/stages/${stage}/rerun`, 'POST'),
  logs: (id: string, run: string) => `/api${batch(id)}/stages/${run}/logs`,
  assets: (id: string, filters: { bucket: Bucket; module: string; effects_only: boolean; page: number; size: number }) =>
    request<Assets>(`${batch(id)}/assets?${query(filters)}`),
  review: (id: string, asset: string, data: Review) => request<Asset>(`${batch(id)}/assets/${asset}`, 'PATCH', data),
  adopt: (id: string, reviewer: string, bucket: Exclude<Bucket, 'UNCERTAIN'>, module: string, effects_only: boolean) =>
    request<{ updated: number }>(`${batch(id)}/assets/adopt`, 'POST', { reviewer, bucket, module: module || null, effects_only }),
  preview: (id: string, asset: string, thumb: boolean) => `/api${batch(id)}/assets/${asset}/preview?thumb=${thumb}`,
  remember: (id: string, asset: string, scope: 'project' | 'global', note: string) =>
    request<Rule>(`${batch(id)}/assets/${asset}/remember-rule`, 'POST', { scope, note }),
  rules: (scope: string) => request<Rule[]>(`/rules?${query({ project_id: scope })}`),
  saveRule: (id: string, body: RuleData) => id ? request<Rule>(`/rules/${id}`, 'PUT', body) : request<Rule>('/rules', 'POST', body),
  deleteRule: (id: string) => request<void>(`/rules/${id}`, 'DELETE'),
  skills: (project_id: string, include_global = true) => request<Skill[]>(`/skills?${query({ project_id, include_global })}`),
  saveSkill: (body: SkillData, id?: string) => id ? request<Skill>(`/skills/${id}`, 'PUT', body) : request<Skill>('/skills', 'POST', body),
  deleteSkill: (id: string) => request<void>(`/skills/${id}`, 'DELETE'),
  testSkill: (id: string, project_id: string) => request<SkillTest>(`/skills/${id}/test`, 'POST', { project_id }),
  copilotPlan: (project_id: string, prompt: string) => request<PlanCard>('/copilot/plan', 'POST', { project_id, prompt }),
  copilotChat,
  atlasDiagnose: (project_id: string, atlas_name: string) =>
    request<AtlasCard>('/copilot/atlas-diagnose', 'POST', { project_id, atlas_name }),
  weeklyReport: (project_id: string, days = 7) =>
    request<{ report_md: string }>('/copilot/weekly-report', 'POST', { project_id, days }),
};
