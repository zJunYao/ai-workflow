import { AlertTriangle, Check, GitMerge, RotateCcw, Search, Sparkles } from 'lucide-react';
import { FormEvent, useCallback, useEffect, useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import { api, ConflictAdvice, ledgerCategories, LedgerCategory, MergeDetail, MergeResolution, MergeRun } from '../api/client';
import { CopyText } from '../components/CopyText';
import { errorText, Status } from '../components/UI';

const activeStates = ['MERGING', 'RESOLVING', 'COMMITTING'];
const reviewer = () => localStorage.getItem('uet.reviewer') || '';
const conflictKinds = { text: '文本', property: '属性', tree: '树' };
const adviceLabels = { 'theirs-full': '采用主干', 'mine-full': '保留分支', manual: '建议手动处理' };
const adoptionThreshold = 0.85;

function ConflictAdviceCard({ advice }: { advice: ConflictAdvice }) {
  return <div className="merge-advice">
    <div className="tags">
      <span className="tag">{adviceLabels[advice.recommended]} · {Math.floor(advice.confidence * 100)}%</span>
      {advice.verify_in_game_required && <span className="tag merge-review-warning">需实机验证</span>}
    </div>
    <p className="merge-path">{advice.reason}</p>
    {!!advice.ledger_hits.length && <aside className="ledger-inline">
      <strong>命中渠道定制台账</strong>
      <ul className="merge-path">{advice.ledger_hits.map((hit) => <li key={hit.id}>
        <span className="muted">{hit.created_at.slice(0, 10)} · {hit.related_rev ? `r${hit.related_rev}` : '未记录修订号'}</span>
        <p>{hit.summary}</p><small className="mono">{hit.file_path}</small>
      </li>)}</ul>
    </aside>}
  </div>;
}

function RunConsole({ batchId, run, onDone }: { batchId: string; run: MergeRun; onDone: () => void }) {
  const [lines, setLines] = useState<string[]>([]);
  const active = activeStates.includes(run.status);
  useEffect(() => {
    if (!run.log_path) return;
    setLines([]);
    const events = new EventSource(api.mergeLogs(batchId, run.id));
    events.addEventListener('log', (event) => {
      const { message } = JSON.parse((event as MessageEvent).data);
      setLines((old) => [...old.slice(-499), message]);
    });
    events.addEventListener('done', () => {
      events.close();
      if (active) onDone();
    });
    return () => events.close();
  }, [batchId, run.id, run.log_path, run.started_at, active, onDone]);
  if (!run.log_path) return null;
  return <details className="terminal merge-terminal" open>
    <summary>Runner 日志</summary>
    <pre className="log-lines">{lines.join('\n') || '等待操作日志…'}</pre>
  </details>;
}

function ConflictReview({ run, batchId, onDone }: { run: MergeRun; batchId: string; onDone: () => void | Promise<void> }) {
  const entries = run.resolve_result_json?.remaining_conflicts ?? run.merge_result_json?.conflicts ?? [];
  const paths = [...new Set(entries.map((entry) => entry.path))];
  const atlasCapable = ['UISprite', 'UIAtlas'].includes(run.module_name);
  const atlasRetry = run.resolve_result_json?.atlas_retry;
  const [decisions, setDecisions] = useState<Record<string, MergeResolution>>({});
  const [person, setPerson] = useState(reviewer);
  const [atlas, setAtlas] = useState(run.can_retry_atlas);
  const [bundle, setBundle] = useState(atlasRetry?.bundle_ui_atlas ?? false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [analyzing, setAnalyzing] = useState(false);
  const [analysisError, setAnalysisError] = useState('');
  const [adopted, setAdopted] = useState(0);
  const analysis = run.resolve_result_json?.ai_analysis;
  const byPath = new Map(analysis?.items.map((item) => [item.path, item]));
  const adoptable = analysis?.items.filter((item) => paths.includes(item.path) &&
    item.confidence >= adoptionThreshold && item.recommended !== 'manual') ?? [];

  function shouldSave(item: MergeResolution) {
    return item.accept === 'mine-full' && (item.save_to_ledger ?? !!byPath.get(item.path)?.suggest_save_ledger);
  }

  async function analyze() {
    setAnalyzing(true);
    setAnalysisError('');
    setAdopted(0);
    try {
      await api.analyzeMergeConflicts(batchId, run.id);
      await onDone();
    } catch (err) { setAnalysisError(errorText(err)); }
    finally { setAnalyzing(false); }
  }

  function adopt() {
    setDecisions((old) => {
      const next = { ...old };
      for (const { path, recommended } of adoptable) {
        if (recommended === 'manual') continue;
        next[path] = { ...old[path], path, accept: recommended };
      }
      return next;
    });
    setAdopted(adoptable.length);
  }

  function update(path: string, fields: Partial<MergeResolution>) {
    setDecisions((old) => ({ ...old, [path]: { ...(old[path] ?? { path, accept: 'mine-full' }), ...fields } }));
  }

  async function submit(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError('');
    try {
      const resolutions = paths.map((path) => decisions[path]).filter(Boolean).map((item) =>
        shouldSave(item) ? { ...item, save_to_ledger: true } : { path: item.path, accept: item.accept });
      await api.mergeResolve(batchId, run.id, { resolutions, decided_by: person.trim(),
        rebuild_atlas: atlas, bundle_ui_atlas: atlas && bundle, build_target: atlasRetry?.build_target ?? null });
      localStorage.setItem('uet.reviewer', person.trim());
      onDone();
    } catch (err) { setError(errorText(err)); }
    finally { setBusy(false); }
  }

  return <form className="panel panel-body" onSubmit={submit}>
    <div className="between wrap"><h3><AlertTriangle size={17} /> {run.can_retry_atlas ? '重试图集重建' : `冲突处理 · ${paths.length} 个路径`}</h3>
      <div className="actions compact">
        {run.status === 'CONFLICT_REVIEW' && paths.length > 0 && <button type="button" className="button small"
          disabled={busy || analyzing} onClick={() => void analyze()}><Sparkles size={15} aria-hidden="true" />
          {analyzing ? '正在研判…' : 'AI 冲突研判'}</button>}
        {atlasCapable && paths.length > 0 && <button type="button" className="button small" onClick={() => {
          setAtlas(true);
          setDecisions(Object.fromEntries(paths.map((path) => [path, { path, accept: 'theirs-full' }])));
        }}>全部采用主干并勾选重建图集</button>}
      </div>
    </div>
    {analysisError && <p className="notice error" role="alert">{analysisError}</p>}
    {analysis && <div className="merge-advice notice">
      <p role="status">{analysis.summary}{analysis.degraded && ' 部分证据或模型不可用，已按现有证据研判。'}</p>
      {analysis.suggest_rebuild_atlas && <p>建议解决冲突后勾选图集重建，并核对是否同时打包 UIAtlas。</p>}
      <div className="actions compact"><button type="button" className="button small" disabled={busy || analyzing || !adoptable.length}
        onClick={adopt}>一键采纳 AI 高置信度建议（≥85%）</button></div>
      <small role="status">{adopted ? `已填入 ${adopted} 项建议。` : ''}只填充冲突策略，请人工复核后确认冲突处理。</small>
    </div>}
    {paths.map((path) => {
      const decision = decisions[path];
      const advice = byPath.get(path);
      return <article className="conflict-item" key={path}>
        <strong>{path}</strong>
        {entries.filter((entry) => entry.path === path).map((entry) => <div key={entry.kind}>
          <span className="tag">{entry.is_binary ? '二进制' : conflictKinds[entry.kind]}</span>
          {entry.conflict_snippet && <pre className="conflict-snippet">{entry.conflict_snippet}</pre>}
        </div>)}
        {advice && <ConflictAdviceCard advice={advice} />}
        <div className="actions compact">
          <button type="button" className="button small" aria-pressed={decision?.accept === 'theirs-full'}
            onClick={() => update(path, { accept: 'theirs-full' })}>采用主干 (theirs-full)</button>
          <button type="button" className="button small" aria-pressed={decision?.accept === 'mine-full'}
            onClick={() => update(path, { accept: 'mine-full' })}>保留分支 (mine-full)</button>
        </div>
        {decision?.accept === 'mine-full' && <div className="ledger-inline">
          <label className="check-line"><input type="checkbox" checked={shouldSave(decision)}
            onChange={(event) => update(path, { save_to_ledger: event.target.checked })} />同步记入渠道定制台账</label>
          {shouldSave(decision) && <div className="form-grid">
            <label>分类<select value={decision.ledger_category || 'OTHER'}
              onChange={(event) => update(path, { ledger_category: event.target.value as LedgerCategory })}>
              {Object.entries(ledgerCategories).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
            </select></label>
            <label>保留原因<input required maxLength={2000} value={decision.ledger_summary || ''}
              onChange={(event) => update(path, { ledger_summary: event.target.value })} /></label>
          </div>}
        </div>}
      </article>;
    })}
    <div className="form-grid">
      <label>处理人<input required maxLength={80} value={person} onChange={(event) => setPerson(event.target.value)} /></label>
      {atlasCapable && <div className="form-stack">
        <label className="check-line"><input type="checkbox" checked={atlas} disabled={run.can_retry_atlas}
          onChange={(event) => setAtlas(event.target.checked)} />解决冲突后重建图集</label>
        <label className="check-line"><input type="checkbox" checked={bundle && atlas} disabled={!atlas}
          onChange={(event) => setBundle(event.target.checked)} />同时打包 UIAtlas</label>
      </div>}
    </div>
    {error && <p className="notice error" role="alert">{error}</p>}
    <div className="actions"><button className="button primary" disabled={busy || !person.trim() ||
       paths.some((path) => !decisions[path] || (shouldSave(decisions[path]) && !decisions[path].ledger_summary?.trim()))}>
      {busy ? '正在提交…' : '确认冲突处理'}
    </button></div>
  </form>;
}

function ConfigVerificationPanel({ run, batchId, onDone }: { run: MergeRun; batchId: string; onDone: () => Promise<void> }) {
  const report = run.resolve_result_json?.config_verify;
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function verify() {
    setBusy(true);
    setError('');
    try {
      await api.verifyMergeConfig(batchId, run.id);
      await onDone();
    } catch (err) { setError(errorText(err)); }
    finally { setBusy(false); }
  }

  const files = (title: string, paths: string[], open: boolean) => <details open={open || undefined}>
    <summary>{title}（{paths.length}）</summary>
    <ul className="merge-preview-list merge-path">{paths.map((path) => <li key={path}><code>{path}</code></li>)}</ul>
  </details>;

  return <section className="panel panel-body merge-config-panel" aria-label="XlsData 配置核验">
    <div className="between wrap"><h3>XlsData 配置核验</h3>
      <button type="button" className="button small" disabled={busy} onClick={() => void verify()}>
        <Search size={15} aria-hidden="true" />{busy ? '正在核验…' : '核验 Lua 配置变动'}
      </button>
    </div>
    <p className="muted">检查分支工作副本当前的 Lua 配置变动。请在配置重生成后运行核验。</p>
    {error && <p className="notice error" role="alert">{error}</p>}
    {report && <>
      <p role="status" className={`notice ${report.status === 'WARNING' ? 'merge-review-warning' : 'success'}`}>
        <strong>{report.status === 'WARNING' ? '需要复核' : report.optimized_files.length ? '核验通过' : '未发现变更'}</strong> {report.summary}
      </p>
      <p className="muted merge-path"><code>{report.config_path}</code> · <time dateTime={report.verified_at}>{new Date(report.verified_at).toLocaleString()}</time></p>
      {!!report.optimized_files.length && files('优化配置文件', report.optimized_files, report.status === 'PASSED')}
      {report.status === 'WARNING' && <>
        {files('意外变动的 Lua 文件', report.unexpected_files, true)}
        <h4>疑似漏合的主干 XlsData 修订</h4>
        {!!report.log_warnings.length && <ul className="merge-path">{report.log_warnings.map((warning) => <li key={warning}>{warning}</li>)}</ul>}
        {report.suspected_missing_revisions.length ? <>
          <div className="table-scroll" tabIndex={0} aria-label="疑似漏合修订列表"><table>
            <thead><tr><th>修订号</th><th>作者／日期</th><th>提交说明和命中文件</th></tr></thead>
            <tbody>{report.suspected_missing_revisions.map((row) => <tr key={row.rev}>
              <td className="mono">r{row.rev}</td><td>{row.author}<br />{row.date.slice(0, 10)}</td>
              <td>{row.message}<ul className="merge-path">{row.matched_files.map((path) => <li key={path}><code>{path}</code></li>)}</ul></td>
            </tr>)}</tbody>
          </table></div>
          <div className="actions compact"><CopyText value={report.suspected_missing_revisions.map((row) => row.rev).join(',')}>
            复制疑似漏合版本号</CopyText></div>
        </> : <p className="muted">未从可用日志中定位到候选修订。</p>}
        <p>{report.advice}</p>
        {report.model_advice && <p className="merge-path"><strong>AI 排查建议：</strong>{report.model_advice}</p>}
      </>}
    </>}
  </section>;
}

function CommitPanel({ run, batchId, onDone }: { run: MergeRun; batchId: string; onDone: () => void }) {
  const scope = run.resolve_result_json?.commit_scope ?? run.merge_result_json;
  const files = scope?.changed_files.filter((entry) => !entry.is_dir && ['A', 'M', 'D', 'R'].includes(entry.status)) ?? [];
  const [paths, setPaths] = useState(() => files.map((entry) => entry.path));
  const [dirs, setDirs] = useState(() => scope?.mergeinfo_dirs ?? []);
  const [message, setMessage] = useState(`[合并] ${run.module_name} r${run.version_range}`);
  const [person, setPerson] = useState(reviewer);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const toggle = (list: string[], path: string) => list.includes(path) ? list.filter((value) => value !== path) : [...list, path];

  async function submit(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError('');
    try {
      await api.mergeCommit(batchId, run.id, { mergeinfo_dirs: dirs, paths, message: message.trim(), decided_by: person.trim(), auto_next: true });
      localStorage.setItem('uet.reviewer', person.trim());
      onDone();
    } catch (err) { setError(errorText(err)); }
    finally { setBusy(false); }
  }

  return <form className="panel panel-body commit-panel" onSubmit={submit}>
    <h3>审批提交范围</h3>
    {run.resolve_result_json?.auto_resolved && <div className="merge-advice notice">
      <strong><Sparkles size={15} aria-hidden="true" /> AI 已自动处理 {run.resolve_result_json.auto_resolutions?.length ?? 0} 项冲突</strong>
      {run.resolve_result_json.ai_analysis?.summary && <p>{run.resolve_result_json.ai_analysis.summary}</p>}
      {!!run.resolve_result_json.auto_resolutions?.length && <ul>
        {run.resolve_result_json.auto_resolutions.map((item) => {
          const advice = run.resolve_result_json?.ai_analysis?.items.find((a) => a.path === item.path);
          return <li key={item.path}><code>{item.path}</code> → <strong>{item.accept === 'theirs-full' ? '采用主干' : '保留分支'}</strong>{advice?.reason ? `（${advice.reason}）` : ''}</li>;
        })}
      </ul>}
      <small className="muted">请核对下方变更文件；若认可请直接点击“确认精准提交”，提交后将自动执行下一模块合并；若不认可可点上方“放弃并回退工作区”。</small>
    </div>}
    <p className="muted">仅提交勾选的文件及目录上的 <code>svn:mergeinfo</code> 属性。未勾选的改动会保留在工作副本。</p>
    <fieldset><legend>合并记录目录</legend>
      {(scope?.mergeinfo_dirs ?? []).map((path) => <label key={path} className="check-line">
        <input type="checkbox" checked={dirs.includes(path)} onChange={() => setDirs(toggle(dirs, path))} />{path}
      </label>)}
      {!scope?.mergeinfo_dirs.length && <p className="muted">没有待提交的目录属性。</p>}
    </fieldset>
    <fieldset><legend>变更文件</legend>
      {files.map(({ path, status }) => <label key={path} className="check-line">
        <input type="checkbox" checked={paths.includes(path)} onChange={() => setPaths(toggle(paths, path))} />
        <span>{path}</span><span className="tag">{status}</span>
      </label>)}
      {!files.length && <p className="muted">没有可精准提交的变更文件。</p>}
    </fieldset>
    <div className="form-grid">
      <label>提交说明<textarea required maxLength={10000} value={message} onChange={(event) => setMessage(event.target.value)} /></label>
      <label>审批人<input required maxLength={80} value={person} onChange={(event) => setPerson(event.target.value)} /></label>
    </div>
    {error && <p className="notice error" role="alert">{error}</p>}
    <div className="actions"><button className="button primary" disabled={busy || !person.trim() || !message.trim() || !(paths.length || dirs.length)}>
      {busy ? '正在提交…' : '确认精准提交'}
    </button></div>
  </form>;
}

export function MergeDetailPage() {
  const { id = '' } = useParams();
  return <MergeWorkbench key={id} id={id} />;
}

function MergeWorkbench({ id }: { id: string }) {
  const navigate = useNavigate();
  const [batch, setBatch] = useState<MergeDetail | null>(null);
  const [selected, setSelected] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const load = useCallback(async () => {
    try { setBatch(await api.merge(id)); }
    catch (err) { setError(errorText(err)); }
  }, [id]);
  const refresh = useCallback(() => { void load(); }, [load]);
  const active = batch?.modules.some((module) => activeStates.includes(module.status));
  useEffect(() => { refresh(); }, [refresh]);
  useEffect(() => {
    if (!active) return;
    const timer = window.setInterval(refresh, 1800);
    return () => window.clearInterval(timer);
  }, [active, refresh]);

  async function action(fn: () => Promise<unknown>) {
    setBusy(true);
    setError('');
    try { await fn(); await load(); }
    catch (err) { setError(errorText(err)); }
    finally { setBusy(false); }
  }

  if (!batch) return <p className="empty">{error || '正在加载合并工作台…'}</p>;
  const run = batch.modules.find((item) => item.id === selected) ?? batch.modules[0];
  const canPreview = ['PENDING', 'PREVIEWED', 'ABORTED'].includes(run.status) && !run.workspace_owned;
  const canMerge = ['PENDING', 'PREVIEWED', 'ABORTED'].includes(run.status) && !run.workspace_owned;
  const isReady = run.status === 'READY_COMMIT';
  const committed = run.status === 'COMMITTED';
  const resolving = run.status === 'CONFLICT_REVIEW' || run.can_retry_atlas;
  const canAbort = run.workspace_owned && !activeStates.includes(run.status) && !run.recovery_required;
  const formKey = `${run.id}/${run.started_at ?? ''}`;
  const steps = [
    { name: '冲突预演', active: canPreview && !run.preview_json, done: !!run.preview_json || (!!run.merge_result_json && run.status !== 'ABORTED') },
    { name: '执行合并', active: run.status === 'MERGING', done: !!run.merge_result_json && run.status !== 'ABORTED' },
    { name: '冲突处理', active: resolving || run.status === 'RESOLVING', done: isReady || committed },
    { name: '审批提交', active: isReady || run.status === 'COMMITTING', done: committed },
  ];

  return <>
    <header className="page-head"><div>
      <Link className="breadcrumb" to="/workflows/merge">← 合并记录</Link>
      <p className="eyebrow">版本合并工作台 · {batch.project_id}</p><h1>{batch.title}</h1>
      <p className="muted">{batch.created_by} · 已提交 {batch.committed_count}/{batch.module_count} 个模块 · <Status state={batch.status} /></p>
    </div><Link className="button" to="/workflows/merge/ledger">查看渠道台账</Link></header>
    {error && <p className="notice error" role="alert">{error}</p>}
    {batch.linked_translation_batch_id ? <div className="notice success"><Sparkles size={16} />
      <Link className="identifier" to={`/batches/${batch.linked_translation_batch_id}`}>查看已关联的图片翻译批次</Link>
    </div> : Object.keys(batch.translation_ranges).length > 0 && <div className="notice success">
      <Sparkles size={16} />已提交的图片模块：{Object.entries(batch.translation_ranges).map(([name, range]) => `${name} r${range}`).join('；')}
      <button className="button small" disabled={busy} onClick={() => void action(async () => {
        const result = await api.mergeTranslation(batch.id, reviewer() || batch.created_by);
        navigate(`/batches/${result.id}`);
      })}>一键用这些版本发起图片翻译 →</button>
    </div>}
    <div className="merge-workbench">
      <aside className="panel merge-module-list"><header className="panel-head"><h2>合并模块</h2></header>
        {batch.modules.map((item) => <button type="button" key={item.id} aria-pressed={item.id === run.id}
          className={`merge-module-row ${item.id === run.id ? 'selected' : ''}`} onClick={() => setSelected(item.id)}>
          <span className={`merge-status-dot status-${item.status.toLowerCase()}`} aria-hidden="true" />
          <span><strong>{item.module_name}</strong><small>{item.priority_group} · {item.version_range}</small></span>
          <Status state={item.status} />
        </button>)}
      </aside>
      <div className="merge-main">
        <section className="panel"><header className="panel-head"><div>
          <h2><GitMerge size={18} /> {run.module_name}</h2><p className="muted mono merge-path">{run.module_rel_path} → {run.branch_rel_path}</p>
        </div><span className="tag">{run.version_range}</span></header>
          <ol className="merge-steps">{steps.map((step, index) => <li key={step.name}
            aria-current={step.active ? 'step' : undefined} className={`merge-step ${step.active ? 'active' : ''} ${step.done ? 'done' : ''}`}>
            <span>{step.done ? <Check size={15} aria-label="已完成" /> : index + 1}</span><strong>{step.name}</strong>
          </li>)}</ol>
          <div className="panel-body">
            {run.error_message && <p className="notice error" role="alert">{run.error_message}</p>}
            {run.preview_json && <details><summary>预演：{run.preview_json.changes.length} 项变更，{run.preview_json.conflicts.length} 项冲突</summary>
              <ul className="merge-preview-list merge-path">{run.preview_json.conflicts.map((item) => <li key={`${item.path}-${item.kind}`}>
                {conflictKinds[item.kind]}冲突 · {item.path}
              </li>)}</ul>
              <ul className="merge-preview-list merge-path">{run.preview_json.changes.map((item) => <li key={`${item.action}-${item.path}`}>
                <span className="tag">{item.action.trim() || '变更'}</span> {item.path}
              </li>)}</ul>
            </details>}
            {committed && <p>已提交{run.commit_rev ? `：r${run.commit_rev}` : '（Runner 未返回修订号）'}</p>}
            <div className="actions">
              {canMerge && <button className="button primary" disabled={busy} onClick={() => void action(() => api.mergeExecute(id, run.id, false, true))}><Sparkles size={15} />自动合并（AI 自动处理冲突）</button>}
              {canPreview && <button className="button" disabled={busy} onClick={() => void action(() => api.mergePreview(id, run.id))}>仅冲突预演 (dry-run)</button>}
              {run.recovery_required && <button className="button" disabled={busy} onClick={() => void action(() => api.mergeResume(id, run.id))}>恢复 Runner 任务</button>}
              {canAbort && <button className="button danger" disabled={busy} onClick={() => {
                if (window.confirm(`回退将撤销 ${run.module_name} 目标目录内所有未提交的纳管改动。确认回退？`)) {
                  void action(() => api.mergeAbort(id, run.id));
                }
              }}><RotateCcw size={15} />放弃并回退工作区</button>}
            </div>
          </div>
        </section>
         {resolving && <ConflictReview key={formKey} batchId={id} run={run} onDone={load} />}
         {run.module_name === 'XlsData' && (isReady || committed || run.status === 'CONFLICT_REVIEW') &&
           <ConfigVerificationPanel key={formKey} batchId={id} run={run} onDone={load} />}
        {isReady && <CommitPanel key={formKey} batchId={id} run={run} onDone={refresh} />}
        <RunConsole key={run.id} batchId={id} run={run} onDone={refresh} />
      </div>
    </div>
  </>;
}
