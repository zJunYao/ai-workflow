import { Bell, FolderCog, RefreshCw, Search, Server, Sparkles } from 'lucide-react';
import { FormEvent, KeyboardEvent, ReactNode, useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { api, ConnectionTest, LLMFields, Project, ProjectSettings, ReasoningEffort, RunnerConfig, RunnerDefaults, SecretState, SystemSettings, ToolChecks, ToolPath, WebhookFields } from '../api/client';
import { useWorkspace } from '../components/Layout';
import { ModuleEditor } from '../components/ModuleEditor';
import { errorText, Modal } from '../components/UI';

const tabs = [
  { id: 'project', label: '项目与工作区', icon: FolderCog },
  { id: 'runner', label: '构建机与工具链', icon: Server },
  { id: 'llm', label: '内网大模型', icon: Sparkles },
  { id: 'webhook', label: '消息通知', icon: Bell },
] as const;
const toolFields = [ ['svn_exe', 'svn.exe', 'svn_ok'], ['unity_exe', 'Unity.exe', 'unity_ok'],
  ['ite_exe', 'ImageTextExtractor.exe', 'ite_ok'] ] as const;
const providers = { wecom: '企业微信', dingtalk: '钉钉', feishu: '飞书' } as const;

function Panel({ title, description, children }: { title: string; description: string; children: ReactNode }) {
  return <section className="panel settings-panel"><header className="panel-head"><div><h2>{title}</h2><p className="muted">{description}</p></div></header>
    <div className="panel-body">{children}</div></section>;
}

function Check({ value }: { value?: boolean }) {
  return <span className={`settings-check ${value === true ? 'available' : value === false ? 'missing' : ''}`}>
    {value === true ? '✓ 可用' : value === false ? '× 未找到' : '— 未检测'}
  </span>;
}

function Feedback({ error, message }: { error?: string; message?: string }) {
  return <>{error && <p className="notice error" role="alert">{error}</p>}
    {message && <p className="notice" role="status">{message}</p>}</>;
}

function SecretField({ label, secret, value, clear, setValue, setClear }: {
  label: string; secret: SecretState; value: string; clear: boolean; setValue: (value: string) => void; setClear: (value: boolean) => void;
}) {
  return <div className="form-stack"><label>{label}<input type="password" autoComplete="new-password" spellCheck={false}
    value={value} disabled={!!secret.environment || clear} onChange={(event) => setValue(event.target.value)}
    placeholder={secret.configured ? `${secret.masked}（留空保持原值）` : '尚未配置'} /></label>
    {secret.environment ? <small className="muted">当前由环境变量 {secret.environment} 接管。</small> :
      secret.configured && <label className="check-label"><input type="checkbox" checked={clear} onChange={(event) => {
        setValue(''); setClear(event.target.checked);
      }} />保存时清除已配置的凭据</label>}</div>;
}

function ProjectEditor({ project, config, saved, cancel }: {
  project?: Project; config: SystemSettings; saved: (project: Project, feedback: { error?: string; message?: string }) => Promise<void>; cancel: () => void;
}) {
  const current = project && config.runner_config?.projects[project.id];
  const checks = project && config.runner_config?.checks.projects[project.id];
  const workspace = project && config.qa_workspaces[project.id];
  const [id, setId] = useState(project?.id ?? '');
  const [form, setForm] = useState<ProjectSettings>({
    name: project?.name ?? '', target_lang: project?.target_lang ?? '', res_size_limit_bytes: project?.res_size_limit_bytes ?? 5242880,
    trunk_svn_url: project?.trunk_svn_url ?? '', branch_svn_url: project?.branch_svn_url ?? '',
    trunk_local_root: project?.trunk_local_root || current?.trunk_local_root || '',
    branch_local_root: project?.branch_local_root || workspace?.branch_root || current?.branch_local_root || '',
    art_export_root: project?.art_export_root || workspace?.art_root || current?.art_export_root || '',
    export_modules_json: (project?.export_modules_json ?? []).map((module) => {
      const path = workspace?.module_paths[module.name];
      return !module.branch_relative_path && path && path !== module.relative_path ? { ...module, branch_relative_path: path } : module;
    }),
    unity_project_relative_path: workspace?.unity_path ?? current?.unity_project_relative_path ?? 'trunk/config/3dclient',
    status_paths: workspace?.status_paths ?? [],
  });
  const [statusPaths, setStatusPaths] = useState(form.status_paths.join('\n'));
  const [json, setJson] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [detecting, setDetecting] = useState(false);
  const [detectedChecks, setDetectedChecks] = useState<{ trunk_ok: boolean; branch_ok: boolean; art_export_ok: boolean; headless_entry_ok: boolean } | null>(null);
  const [detectNote, setDetectNote] = useState('');
  const [error, setError] = useState('');
  const roots = [ ['trunk_local_root', '主干工作副本', 'trunk_ok'], ['branch_local_root', '分支工作副本', 'branch_ok'],
    ['art_export_root', '美术导出目录', 'art_export_ok'] ] as const;
  function change<K extends keyof ProjectSettings>(key: K, value: ProjectSettings[K]) {
    setForm((before) => ({ ...before, [key]: value }));
  }
  async function persist(targetId: string, body: ProjectSettings, extraNote = '') {
    const result = await (project ? api.saveProject(targetId, body) : api.createProject(targetId.trim(), body));
    const { sync } = result;
    const prefix = extraNote ? `${extraNote} ` : '';
    await saved(result.project, sync.runner_synced && sync.qa_workspace_synced ? { message: `${prefix}${sync.runner_message}` } : {
      error: `${prefix}项目已保存；质检工作区${sync.qa_workspace_synced ? '已同步' : '未同步'}；Runner 未同步。${sync.runner_message}`,
    });
  }
  async function save(event: FormEvent) {
    event.preventDefault(); setError(''); setDetectNote(''); setBusy(true);
    try {
      const body = { ...form, status_paths: statusPaths.split(/\r?\n/).map((line) => line.trim()).filter(Boolean) };
      await persist(id, body);
    } catch (err) { setError(errorText(err)); } finally { setBusy(false); }
  }
  async function detectAndSave() {
    setError(''); setDetectNote(''); setDetecting(true); setBusy(true);
    try {
      const currentStatusPaths = statusPaths.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
      const detected = await api.detectProject({
        project_id: id.trim(), name: form.name.trim(), target_lang: form.target_lang.trim(),
        res_size_limit_bytes: form.res_size_limit_bytes || 5242880,
        trunk_local_root: form.trunk_local_root, branch_local_root: form.branch_local_root,
        art_export_root: form.art_export_root, unity_project_relative_path: form.unity_project_relative_path,
        trunk_svn_url: form.trunk_svn_url, branch_svn_url: form.branch_svn_url,
        export_modules_json: form.export_modules_json, status_paths: currentStatusPaths,
      });
      const resolvedId = project ? id : (id.trim() || detected.project_id);
      if (!project && resolvedId) setId(resolvedId);
      const merged: ProjectSettings = {
        ...form,
        name: form.name.trim() || detected.name,
        target_lang: form.target_lang.trim() || detected.target_lang,
        res_size_limit_bytes: detected.res_size_limit_bytes || form.res_size_limit_bytes || 5242880,
        trunk_local_root: detected.trunk_local_root,
        branch_local_root: detected.branch_local_root,
        art_export_root: detected.art_export_root,
        unity_project_relative_path: detected.unity_project_relative_path,
        trunk_svn_url: detected.trunk_svn_url,
        branch_svn_url: detected.branch_svn_url,
        export_modules_json: detected.export_modules_json,
        status_paths: detected.status_paths,
      };
      setForm(merged);
      setStatusPaths(detected.status_paths.join('\n'));
      setDetectedChecks(detected.checks);
      const parts: string[] = [];
      if (detected.discovered_files.length) parts.push(`发现 ${detected.discovered_files.length} 个工程配置文件`);
      if (detected.notes.length) parts.push(detected.notes.join('；'));
      if (detected.ai_analyzed && detected.ai_summary) parts.push(`AI 分析：${detected.ai_summary}`);
      const unfilledSvn: string[] = [];
      if (detected.checks.trunk_ok && !merged.trunk_svn_url) unfilledSvn.push('主干');
      if (detected.checks.branch_ok && !merged.branch_svn_url) unfilledSvn.push('分支');
      if (unfilledSvn.length) parts.push(`${unfilledSvn.join('和')} SVN 地址未能自动填充，可留空或手动填写，不影响保存`);
      const summary = parts.length ? parts.map((part) => part.replace(/[。；]+$/u, '')).join('；') + '。' : '已完成配置检测。';
      const missing: string[] = [];
      if (!resolvedId.trim()) missing.push('项目标识');
      if (!merged.name.trim()) missing.push('项目名称');
      if (!merged.target_lang.trim()) missing.push('目标语言');
      if (!merged.trunk_local_root.trim()) missing.push('主干工作副本');
      if (!merged.branch_local_root.trim()) missing.push('分支工作副本');
      if (!merged.art_export_root.trim()) missing.push('美术导出目录');
      if (missing.length) {
        setDetectNote(`${summary} 已自动填充可识别项，请补充：${missing.join('、')} 后保存。`);
        return;
      }
      await persist(resolvedId, merged, summary);
    } catch (err) { setError(errorText(err)); } finally { setDetecting(false); setBusy(false); }
  }
  return <form className="form-stack" onSubmit={save}><fieldset disabled={busy} className="settings-fields">
    <h3>基础信息</h3><div className="form-grid">
      <label>项目标识<input required disabled={!!project} pattern="[A-Za-z0-9][A-Za-z0-9_\-]{0,63}" value={id} onChange={(e) => setId(e.target.value)} /></label>
      <label>项目名称<input required maxLength={120} value={form.name} onChange={(e) => change('name', e.target.value)} /></label>
      <label>目标语言<input required maxLength={32} placeholder="例如 zh-TW" value={form.target_lang} onChange={(e) => change('target_lang', e.target.value)} /></label>
      <label>资源大小上限（字节，最多 5 MiB）<input type="number" min={1} max={5242880} required value={form.res_size_limit_bytes} onChange={(e) => change('res_size_limit_bytes', Number(e.target.value))} /></label>
    </div>
    <h3>工作副本与回导</h3><div className="form-grid">
      {roots.map(([key, label, check]) => <label key={key}><span className="settings-label">{label} <Check value={detectedChecks ? detectedChecks[check] : current?.[key] === form[key] ? checks?.[check] : undefined} /></span>
        <input required value={form[key]} onChange={(e) => { setDetectedChecks(null); change(key, e.target.value); }} /></label>)}
      <label><span className="settings-label">Unity 工程相对路径 <Check value={detectedChecks ? detectedChecks.headless_entry_ok : current?.unity_project_relative_path === form.unity_project_relative_path && current?.branch_local_root === form.branch_local_root ? checks?.headless_entry_ok : undefined} /></span>
        <input required value={form.unity_project_relative_path} onChange={(e) => { setDetectedChecks(null); change('unity_project_relative_path', e.target.value); }} />
        <small className="muted">状态检测分支 Unity 工程的 Assets 目录；执行无头任务时由 Runner 自动临时注入入口脚本。</small></label>
      <label>主干 SVN 地址（选填）<input value={form.trunk_svn_url} onChange={(e) => change('trunk_svn_url', e.target.value)} /></label>
      <label>分支 SVN 地址（选填）<input value={form.branch_svn_url} onChange={(e) => change('branch_svn_url', e.target.value)} /></label>
    </div>
    <label>文本翻译状态目录（每行一个分支相对路径）<textarea rows={3} value={statusPaths} onChange={(e) => setStatusPaths(e.target.value)} /></label>
    <h3>导出模块</h3><ModuleEditor modules={form.export_modules_json} change={(value) => change('export_modules_json', value)} json={json} setJson={setJson} />
  </fieldset><Feedback error={error} message={detectNote} />
  <div className="actions">{!project && <button type="button" className="button" onClick={cancel}>取消新建</button>}
    <button type="button" className="button" disabled={busy || json !== null} onClick={() => void detectAndSave()}>
      <Sparkles size={15} />{detecting ? 'AI 正在查找分析配置…' : 'AI 一键检测并自动填充保存'}
    </button>
    <button className="button primary" disabled={busy || json !== null}>{busy && !detecting ? '正在保存…' : '保存并同步项目'}</button></div></form>;
}

function ToolsEditor({ config, refresh, update }: { config: SystemSettings; refresh: () => Promise<SystemSettings>; update: (value: RunnerConfig) => void }) {
  const [draft, setDraft] = useState<RunnerDefaults | null>(config.runner_config?.defaults ?? null);
  const [concurrency, setConcurrency] = useState(config.runner_config?.max_unity_concurrency ?? 1);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const [detection, setDetection] = useState<{ paths: RunnerDefaults; checks: ToolChecks } | null>(null);
  const saved = config.runner_config;
  async function perform(work: () => Promise<void>) {
    setBusy(true); setError(''); setMessage('');
    try { await work(); } catch (err) { setError(errorText(err)); } finally { setBusy(false); }
  }
  function change(key: ToolPath, value: string) {
    setDraft((previous) => previous && ({ ...previous, [key]: value }));
  }
  return <Panel title="构建机与工具链" description="可检测当前填写的路径，无需先保存。检测仅确认文件是否可用，不会运行工具。">
    <form className="form-stack" onSubmit={(event) => { event.preventDefault(); if (draft) void perform(async () => {
      const result = await api.saveTools(draft, concurrency);
      update(result); setDraft(result.defaults); setDetection(null); setMessage('工具链配置已保存并热生效。');
    }); }}>
      <div className="actions"><span className={`settings-check ${config.runner_online ? 'available' : 'missing'}`}>{config.runner_online ? '✓ Runner 在线' : '× Runner 离线'}</span>
        <span className="muted">{config.runner.base_url}</span></div>
      {config.runner_message && <p className="notice" role="status">{config.runner_message}</p>}
      {config.runner.token.environment && <small className="muted">Runner 令牌由 {config.runner.token.environment} 接管。</small>}
      {draft && <fieldset className="settings-fields" disabled={busy}>
        {toolFields.map(([key, label, check]) => <label key={key}><span className="settings-label">{label}<Check value={
          detection?.paths[key] === draft[key] ? detection.checks[check] : saved?.defaults[key] === draft[key] ? saved.checks[check] : undefined
        } /></span>
          <input required value={draft[key]} onChange={(e) => change(key, e.target.value)} /></label>)}
        <div className="form-grid"><label>默认构建目标<select value={draft.build_target} onChange={(e) => setDraft({ ...draft, build_target: e.target.value as RunnerDefaults['build_target'] })}>
          <option>Win64</option><option>Android</option><option>iOS</option></select></label>
          <label>Unity 最大并发数<input type="number" required min={1} value={concurrency} onChange={(e) => setConcurrency(Number(e.target.value))} /></label></div>
      </fieldset>}
      <Feedback error={error} message={message} />
      <div className="actions"><button type="button" className="button" disabled={busy} onClick={() => void perform(async () => {
        setDetection(null);
        const latest = await refresh();
        if (!latest.runner_config) return;
        const paths = draft ?? latest.runner_config.defaults;
        if (!draft) { setDraft(paths); setConcurrency(latest.runner_config.max_unity_concurrency); }
        const checks = await api.checkTools({ svn_exe: paths.svn_exe, ite_exe: paths.ite_exe, unity_exe: paths.unity_exe });
        setDetection({ paths, checks }); setMessage('已重新检测当前填写的工具路径。');
      })}><RefreshCw size={15} />重新检测</button><button className="button primary" disabled={busy || !draft || !saved}>保存并热生效</button></div>
    </form></Panel>;
}

function ConnectionFeedback({ result }: { result: ConnectionTest | null }) {
  if (!result) return null;
  const details = [result.model, result.latency_ms === undefined ? '' : `${result.latency_ms} ms`,
    result.status_code ? `HTTP ${result.status_code}` : '', result.reply_preview].filter(Boolean).join(' · ');
  return <Feedback error={result.ok ? undefined : [result.error, details].filter(Boolean).join(' · ')}
    message={result.ok ? ['测试成功', details].filter(Boolean).join(' · ') : undefined} />;
}

const reasoningOptions: { value: ReasoningEffort; label: string }[] = [
  { value: '', label: '默认（不传参，兼容所有模型）' },
  { value: 'none', label: '关闭（none）' },
  { value: 'minimal', label: '极低（minimal）' },
  { value: 'low', label: '低（low）' },
  { value: 'medium', label: '中（medium）' },
  { value: 'high', label: '高（high）' },
];

function ModelEditor({ config }: { config: SystemSettings['llm'] }) {
  const { api_key, ...base } = config;
  const [draft, setDraft] = useState<LLMFields>({ ...base, reasoning_effort: base.reasoning_effort ?? '' });
  const [secret, setSecret] = useState(api_key);
  const [key, setKey] = useState('');
  const [clear, setClear] = useState(false);
  const [busy, setBusy] = useState(false);
  const [fetchingModels, setFetchingModels] = useState(false);
  const [models, setModels] = useState<string[]>([]);
  const [modelFilter, setModelFilter] = useState('');
  const [modelError, setModelError] = useState('');
  const [error, setError] = useState('');
  const [saved, setSaved] = useState(false);
  const [result, setResult] = useState<ConnectionTest | null>(null);
  const filteredModels = models.filter((id) => !modelFilter.trim() || id.toLowerCase().includes(modelFilter.trim().toLowerCase()));

  async function fetchModels() {
    setFetchingModels(true); setModelError(''); setError('');
    try {
      const res = await api.listLLMModels({ ...draft, api_key: key, clear_secret: clear });
      if (res.ok) setModels(res.models);
      else { setModels([]); setModelError(res.error || '未获取到模型列表。'); }
    } catch (err) { setModelError(errorText(err)); } finally { setFetchingModels(false); }
  }

  async function perform(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); setBusy(true); setError(''); setSaved(false); setResult(null);
    const body = { ...draft, api_key: key, clear_secret: clear };
    try {
      if ((event.nativeEvent as SubmitEvent).submitter?.getAttribute('value') === 'test') setResult(await api.testLLM(body));
      else { const data = await api.saveLLM(body); setSecret(data.api_key); setKey(''); setClear(false); setSaved(true); }
    } catch (err) { setError(errorText(err)); } finally { setBusy(false); }
  }

  return <Panel title="内网大模型" description="测试与拉取模型均使用当前表单参数，不会自动保存配置。文本模型留空时沿用 VLM 模型。">
    <form className="form-stack" onSubmit={perform}><fieldset className="settings-fields" disabled={busy}>
      <div className="actions"><label className="check-label"><input type="checkbox" checked={draft.vlm_enabled} onChange={(e) => setDraft({ ...draft, vlm_enabled: e.target.checked })} />启用多模态识图 VLM</label>
        <label className="check-label"><input type="checkbox" checked={draft.copilot_enabled} onChange={(e) => setDraft({ ...draft, copilot_enabled: e.target.checked })} />启用 AI 副驾驶</label></div>
      <div style={{ display: 'flex', gap: '0.6rem', alignItems: 'flex-end', flexWrap: 'wrap' }}>
        <label style={{ flex: 1, minWidth: '260px' }}>内网接口地址<input type="url" placeholder="http://127.0.0.1:8010/v1" required value={draft.base_url} onChange={(e) => setDraft({ ...draft, base_url: e.target.value })} /></label>
        <button type="button" className="button" disabled={busy || fetchingModels || !draft.base_url.trim()} onClick={() => void fetchModels()}>
          <Search size={15} />{fetchingModels ? '正在拉取…' : '查找可用模型'}
        </button>
      </div>
      {modelError && <p className="notice error" role="alert">{modelError}</p>}
      {models.length > 0 && <div className="panel" style={{ padding: '0.75rem', background: 'var(--bg-subtle, #f8fafc)' }}>
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '0.5rem', marginBottom: '0.5rem', flexWrap: 'wrap' }}>
          <strong style={{ fontSize: '0.9rem' }}>已拉取 {models.length} 个可用模型（点击一键分配）</strong>
          <input type="search" placeholder="按关键词筛选（如 gpt / 4o / vl / qwen）" value={modelFilter} onChange={(e) => setModelFilter(e.target.value)} style={{ maxWidth: '280px' }} />
        </div>
        <div style={{ maxHeight: '210px', overflowY: 'auto', display: 'grid', gap: '0.35rem' }}>
          {filteredModels.length ? filteredModels.map((id) => {
            const isVlm = draft.vlm_model === id;
            const isText = draft.text_model === id;
            return <div key={id} style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '0.5rem', padding: '0.35rem 0.5rem', borderRadius: '6px', background: '#fff', border: '1px solid var(--border, #e2e8f0)' }}>
              <code style={{ fontSize: '0.85rem', wordBreak: 'break-all' }}>{id}</code>
              <div className="actions compact" style={{ flexShrink: 0 }}>
                <button type="button" className={`button small ${isVlm ? 'primary' : ''}`} onClick={() => setDraft({ ...draft, vlm_model: id })}>{isVlm ? '✓ VLM 模型' : '设为 VLM'}</button>
                <button type="button" className={`button small ${isText ? 'primary' : ''}`} onClick={() => setDraft({ ...draft, text_model: id })}>{isText ? '✓ 文本模型' : '设为文本'}</button>
              </div>
            </div>;
          }) : <p className="muted" style={{ margin: '0.25rem 0' }}>没有匹配 “{modelFilter}” 的模型。</p>}
        </div>
      </div>}
      <datalist id="llm-model-options">{models.map((id) => <option key={id} value={id} />)}</datalist>
      <div className="form-grid">
        <label>VLM 模型<input list="llm-model-options" required={draft.vlm_enabled} value={draft.vlm_model} onChange={(e) => setDraft({ ...draft, vlm_model: e.target.value })} /></label>
        <label>文本模型<input list="llm-model-options" placeholder="留空则沿用 VLM 模型" value={draft.text_model} onChange={(e) => setDraft({ ...draft, text_model: e.target.value })} /></label>
      </div>
      <SecretField label="模型 API 密钥" secret={secret} value={key} clear={clear} setValue={setKey} setClear={setClear} />
      <div className="form-grid">
        <label>思考强度（reasoning_effort）
          <select value={draft.reasoning_effort} onChange={(e) => setDraft({ ...draft, reasoning_effort: e.target.value as ReasoningEffort })}>
            {reasoningOptions.map((opt) => <option key={opt.value} value={opt.value}>{opt.label}</option>)}
          </select>
          <small className="muted">适用于支持 reasoning_effort 的推理/多模态模型；普通模型建议选“默认（不传参）”。</small>
        </label>
        <label>VLM 最大并发数<input type="number" required min={1} max={32} value={draft.max_vlm_concurrency} onChange={(e) => setDraft({ ...draft, max_vlm_concurrency: Number(e.target.value) })} /></label>
        <label>请求超时（秒）<input type="number" required min={0.1} step="any" value={draft.timeout_seconds} onChange={(e) => setDraft({ ...draft, timeout_seconds: Number(e.target.value) })} />
          <small className="muted">SVN 语义筛选建立连接后可继续等待模型，可在对话中手动停止。</small>
        </label>
      </div>
    </fieldset><Feedback error={error} message={saved ? '大模型与副驾驶配置已热生效。' : undefined} /><ConnectionFeedback result={result} />
    <div className="actions"><button className="button primary" disabled={busy}>保存并热生效</button><button className="button" value="test" disabled={busy}>测试连通性</button></div></form>
  </Panel>;
}

function WebhookEditor({ config }: { config: SystemSettings['webhook'] }) {
  const [draft, setDraft] = useState<WebhookFields>({ provider: config.provider, public_url: config.public_url });
  const [secret, setSecret] = useState(config.url);
  const [url, setUrl] = useState('');
  const [clear, setClear] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [saved, setSaved] = useState(false);
  const [result, setResult] = useState<ConnectionTest | null>(null);
  async function perform(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); setBusy(true); setError(''); setSaved(false); setResult(null);
    const body = { ...draft, url, clear_secret: clear };
    try {
      if ((event.nativeEvent as SubmitEvent).submitter?.getAttribute('value') === 'test') setResult(await api.testWebhook(body));
      else { const data = await api.saveWebhook(body); setSecret(data.url); setUrl(''); setClear(false); setSaved(true); }
    } catch (err) { setError(errorText(err)); } finally { setBusy(false); }
  }
  return <Panel title="消息通知" description="接收待审图和待审批提醒。测试会向当前配置指向的群发送一条消息。">
    <form className="form-stack" onSubmit={perform}><fieldset className="settings-fields" disabled={busy}>
      <fieldset className="settings-fields"><legend>通知平台</legend><div className="actions">
        {Object.entries(providers).map(([provider, label]) => <label className="check-label" key={provider}><input type="radio" name="provider" checked={draft.provider === provider}
          onChange={() => setDraft({ ...draft, provider: provider as WebhookFields['provider'] })} />{label}</label>)}
      </div></fieldset>
      <SecretField label="群机器人 Webhook URL" secret={secret} value={url} clear={clear} setValue={setUrl} setClear={setClear} />
      <label>平台访问地址（用于通知中的链接）<input type="url" value={draft.public_url} placeholder="https://uet.example.com" onChange={(e) => setDraft({ ...draft, public_url: e.target.value })} /></label>
    </fieldset><Feedback error={error} message={saved ? '消息通知配置已保存。' : undefined} /><ConnectionFeedback result={result} />
    <div className="actions"><button className="button primary" disabled={busy}>保存</button><button className="button" value="test" disabled={busy || clear}>发送测试消息</button></div></form>
  </Panel>;
}

export function SystemSettingsPage() {
  const workspace = useWorkspace();
  const [tab, setTab] = useState(0);
  const [config, setConfig] = useState<SystemSettings | null>(null);
  const [error, setError] = useState('');
  const [creating, setCreating] = useState(false);
  const [savedProject, setSavedProject] = useState<Project | null>(null);
  const [projectFeedback, setProjectFeedback] = useState<{ error?: string; message?: string }>({});
  const [deleting, setDeleting] = useState<Project | null>(null);
  const [deleteError, setDeleteError] = useState('');
  const [busy, setBusy] = useState(false);
  const tabRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const project = (savedProject?.id === workspace.projectId ? savedProject : null) ?? workspace.projects.find((item) => item.id === workspace.projectId);
  async function refresh() {
    const value = await api.settings(); setConfig(value); setError(''); return value;
  }
  useEffect(() => { void refresh().catch((err) => setError(errorText(err))); }, []);
  function moveTab(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    const next = event.key === 'ArrowLeft' ? (index + tabs.length - 1) % tabs.length : event.key === 'ArrowRight' ? (index + 1) % tabs.length :
      event.key === 'Home' ? 0 : event.key === 'End' ? tabs.length - 1 : null;
    if (next === null) return;
    event.preventDefault(); setTab(next); tabRefs.current[next]?.focus();
  }
  async function remove() {
    if (!deleting) return;
    setBusy(true); setDeleteError('');
    try { await api.deleteProject(deleting.id); setSavedProject(null); setProjectFeedback({}); setDeleting(null); workspace.reload(); }
    catch (err) { setDeleteError(errorText(err)); } finally { setBusy(false); }
  }
  return <><header className="page-head"><div><p className="eyebrow">平台配置</p><h1>设置中心</h1><p className="muted">管理工作区、Runner 工具、内网模型与群通知。</p></div></header>
    <div className="tabs settings-tabs" role="tablist" aria-label="设置分类">{tabs.map(({ id, label, icon: Icon }, index) => <button key={id}
      ref={(element) => { tabRefs.current[index] = element; }} type="button" role="tab" id={`tab-${id}`} aria-selected={tab === index}
      aria-controls={`settings-${id}`} tabIndex={tab === index ? 0 : -1} className={tab === index ? 'active' : ''}
      onClick={() => setTab(index)} onKeyDown={(event) => moveTab(event, index)}><Icon size={17} aria-hidden="true" />{label}</button>)}</div>
    {error && <><Feedback error={error} /><button className="button" onClick={() => void refresh().catch((err) => setError(errorText(err)))}>重新加载设置</button></>}
    {!config && !error && <p className="muted" role="status">正在加载设置…</p>}
    {config && tabs.map(({ id }, index) => <div key={id} role="tabpanel" id={`settings-${id}`} aria-labelledby={`tab-${id}`} hidden={tab !== index}>
      {id === 'project' && <Panel title="项目与工作区" description="保存后同步到质检工作区和构建机。路径规则在规则库中单独维护。">
        <div className="settings-project-actions actions">
          <label>当前项目<select value={creating ? '' : workspace.projectId} onChange={(e) => {
            setCreating(false); setSavedProject(null); setProjectFeedback({}); workspace.setProject(e.target.value);
          }}><option value="" disabled>选择项目</option>{workspace.projects.map((row) => <option key={row.id} value={row.id}>{row.name}（{row.id}）</option>)}</select></label>
          <button className="button" type="button" onClick={() => { setProjectFeedback({}); setCreating(true); }}>新建项目</button>
          {project && !creating && <button type="button" className="button drop" onClick={() => { setDeleteError(''); setDeleting(project); }}>删除项目</button>}
          <Link className="button" to="/settings">路径规则库</Link>
        </div>
        {config.runner_message && <p className="notice">{config.runner_message}</p>}
        {!creating && project?.id === savedProject?.id && <Feedback {...projectFeedback} />}
        {creating || project ? <ProjectEditor key={creating ? 'new' : project?.id} project={creating ? undefined : project} config={config}
          cancel={() => setCreating(false)} saved={async (row, feedback) => {
            await refresh().catch((err) => setError(errorText(err)));
            setSavedProject(row); setProjectFeedback(feedback); setCreating(false);
            workspace.setProject(row.id); workspace.reload();
          }} /> : <p className="muted">请选择或新建项目。</p>}
      </Panel>}
      {id === 'runner' && <ToolsEditor config={config} refresh={refresh} update={(value) => setConfig((prev) => prev && ({ ...prev, runner_online: true, runner_message: '', runner_config: value }))} />}
      {id === 'llm' && <ModelEditor config={config.llm} />}
      {id === 'webhook' && <WebhookEditor config={config.webhook} />}
    </div>)}
    {deleting && <Modal title="确认删除项目" close={() => !busy && setDeleting(null)}><div className="form-stack"><p>从平台移除 {deleting.name}？已有批次、规则或 AI 技能引用时不能删除。</p>
      <p className="muted">此操作仅移除平台项目记录，不删除构建机配置或磁盘文件。</p>
      <Feedback error={deleteError} /><div className="actions"><button className="button" disabled={busy} onClick={() => setDeleting(null)}>取消</button>
        <button className="button drop" disabled={busy} onClick={() => void remove()}>删除项目</button></div></div></Modal>}
  </>;
}
