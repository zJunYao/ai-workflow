import { AlertTriangle, Check, Eye, GitMerge, RotateCcw, Search, Sparkles } from 'lucide-react';
import { FormEvent, useCallback, useEffect, useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import { api, AutoResolution, ConflictAdvice, ledgerCategories, LedgerCategory, MergeDetail, MergeFilePreview, MergeResolution, MergeRun, ReviewPriority } from '../api/client';
import { CopyText } from '../components/CopyText';
import { errorText, Modal, Status } from '../components/UI';

const activeStates = ['MERGING', 'RESOLVING', 'COMMITTING', 'ROLLING_BACK'];
const reviewer = () => localStorage.getItem('uet.reviewer') || '';
const conflictKinds = { text: '文本', property: '属性', tree: '树' };
const adviceLabels = { 'theirs-full': '采用主干', 'mine-full': '保留分支', 'ai-merge': 'AI 融合代码', manual: '建议手动处理' };
const adoptionThreshold = 0.85;
const priorityLabels = { P0: '优先复核', P1: '重点复核', P2: '常规复核', P3: '低风险' };
const reviewPriorities: ReviewPriority[] = ['P0', 'P1', 'P2', 'P3'];
const legacyPriorities = { 'ai-merge': 'P0', 'mine-full': 'P1', 'theirs-full': 'P3' } as const;
const reviewPriority = (entry: AutoResolution) => entry.review_priority ?? legacyPriorities[entry.accept];

function ConflictAdviceCard({ advice }: { advice: ConflictAdvice }) {
  return <div className="merge-advice">
    <div className="tags">
      <span className="tag" style={advice.recommended === 'ai-merge' ? { background: '#e6f4ea', color: '#137333' } : undefined}>
        {adviceLabels[advice.recommended]} · {Math.floor(advice.confidence * 100)}%
      </span>
      {advice.verify_in_game_required && <span className="tag merge-review-warning">需实机验证</span>}
    </div>
    <p className="merge-path">{advice.reason}</p>
    {advice.merged_preview && <details style={{ marginTop: '0.35rem', border: '1px solid #b7dfbf', borderRadius: '0.4rem', padding: '0.4rem 0.6rem', background: '#f6fcf7' }}>
      <summary style={{ cursor: 'pointer', fontSize: '0.84rem', fontWeight: 600, color: '#137333' }}>预览 AI 融合后的代码</summary>
      <pre style={{ marginTop: '0.4rem', maxHeight: '220px', overflow: 'auto', fontSize: '0.78rem', whiteSpace: 'pre-wrap', wordBreak: 'break-all' }}>{advice.merged_preview}</pre>
    </details>}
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
  const [continueAuto, setContinueAuto] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [analyzing, setAnalyzing] = useState(false);
  const [analysisError, setAnalysisError] = useState('');
  const [adopted, setAdopted] = useState(0);
  const [previewPath, setPreviewPath] = useState<string | null>(null);
  const analysis = run.resolve_result_json?.ai_analysis;
  const byPath = new Map(analysis?.items.map((item) => [item.path, item]));
  const adoptable = analysis?.items.filter((item) => paths.includes(item.path) &&
    item.confidence >= adoptionThreshold && item.recommended !== 'manual') ?? [];

  function shouldSave(item: MergeResolution) {
    return (item.accept === 'mine-full' || item.accept === 'ai-merge') && (item.save_to_ledger ?? !!byPath.get(item.path)?.suggest_save_ledger);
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
        continue_auto: continueAuto, rebuild_atlas: atlas, bundle_ui_atlas: atlas && bundle,
        build_target: atlasRetry?.build_target ?? null });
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
      const isImage = /\.(png|jpe?g|webp|gif|bmp)$/i.test(path);
      return <article className="conflict-item" key={path}>
        <div className="between wrap" style={{ gap: '0.4rem' }}>
          <strong>{path}</strong>
          <button type="button" className="button small" onClick={() => setPreviewPath(path)}>
            <Eye size={13} aria-hidden="true" />{isImage ? '查看图片对比' : '查看文件'}
          </button>
        </div>
        {entries.filter((entry) => entry.path === path).map((entry) => <div key={entry.kind}>
          <span className="tag">{entry.is_binary ? '二进制' : conflictKinds[entry.kind]}</span>
          {entry.conflict_snippet && <pre className="conflict-snippet">{entry.conflict_snippet}</pre>}
        </div>)}
        {advice && <ConflictAdviceCard advice={advice} />}
        <div className="actions compact">
          {advice?.recommended === 'ai-merge' && <button type="button" className="button small" aria-pressed={decision?.accept === 'ai-merge'}
            onClick={() => update(path, { accept: 'ai-merge' })}><Sparkles size={13} aria-hidden="true" />采纳 AI 融合代码 (ai-merge)</button>}
          <button type="button" className="button small" aria-pressed={decision?.accept === 'theirs-full'}
            onClick={() => update(path, { accept: 'theirs-full' })}>采用主干 (theirs-full)</button>
          <button type="button" className="button small" aria-pressed={decision?.accept === 'mine-full'}
            onClick={() => update(path, { accept: 'mine-full' })}>保留分支 (mine-full)</button>
        </div>
        {(decision?.accept === 'mine-full' || decision?.accept === 'ai-merge') && <div className="ledger-inline">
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
    {run.resolve_result_json?.auto_mode?.auto_resolve && <label className="check-line">
      <input type="checkbox" checked={continueAuto} onChange={(event) => setContinueAuto(event.target.checked)} />
      {run.resolve_result_json.auto_mode.auto_commit ? '处理完当前冲突后继续全自动续合并提交后续模块' : '处理完当前冲突后继续自动解冲突，提交仍需人工审批'}
    </label>}
    {error && <p className="notice error" role="alert">{error}</p>}
    <div className="actions"><button className="button primary" disabled={busy || !person.trim() ||
       paths.some((path) => !decisions[path] || (shouldSave(decisions[path]) && !decisions[path].ledger_summary?.trim()))}>
      {busy ? '正在提交…' : '确认冲突处理'}
    </button></div>
    {previewPath && <MergeFilePreviewModal batchId={batchId} runId={run.id} filePath={previewPath}
      onClose={() => setPreviewPath(null)}
      onPick={(accept) => { update(previewPath, { accept }); setPreviewPath(null); }} />}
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
      <p role="status" className={`notice ${report.status === 'BLOCKER' ? 'error' : report.status === 'WARNING' ? 'merge-review-warning' : 'success'}`}>
        <strong>{report.status === 'BLOCKER' ? '阻断自动提交' : report.status === 'WARNING' ? '需要复核' : report.optimized_files.length ? '核验通过' : '未发现变更'}</strong> {report.summary}
      </p>
      <p className="muted merge-path"><code>{report.config_path}</code> · <time dateTime={report.verified_at}>{new Date(report.verified_at).toLocaleString()}</time></p>
      {!!report.optimized_files.length && files('优化配置文件', report.optimized_files, report.status === 'PASSED')}
      {report.status === 'BLOCKER' && <>
        {files('阻断路径', report.blocking_paths ?? [], true)}
        <p>{report.advice}</p>
      </>}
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

type FileCategory = 'image' | 'code' | 'table' | 'asset' | 'other';
const fileCategoryMeta: Record<FileCategory, { label: string; badgeBg: string; badgeColor: string }> = {
  image: { label: '图片/图集', badgeBg: '#e6f4ea', badgeColor: '#137333' },
  code: { label: '代码/脚本', badgeBg: '#e8f0fe', badgeColor: '#1967d2' },
  table: { label: '表格/配置', badgeBg: '#fef7e0', badgeColor: '#b06000' },
  asset: { label: '预制件/资源', badgeBg: '#f3e8fd', badgeColor: '#7627bb' },
  other: { label: '其它', badgeBg: '#f1f3f4', badgeColor: '#5f6368' },
};
const svnStatusMeta: Record<string, { label: string; bg: string; color: string }> = {
  A: { label: 'A 新增', bg: '#e6f4ea', color: '#137333' },
  M: { label: 'M 修改', bg: '#e8f0fe', color: '#1967d2' },
  D: { label: 'D 删除', bg: '#fce8e6', color: '#c5221f' },
  R: { label: 'R 替换', bg: '#fef7e0', color: '#b06000' },
};

function classifyCommitFile(filePath: string): FileCategory {
  const lower = filePath.toLowerCase();
  if (/\.(png|jpg|jpeg|tga|psd|bmp|webp|gif)$/.test(lower)) return 'image';
  if (/\.(lua|cs|cpp|cc|c|h|hpp|py|js|ts|tsx|sh|bat|ps1|shader|cginc)$/.test(lower)) return 'code';
  if (/\.(xlsx|xls|xlsm|csv|tsv|xml|json|yaml|yml|txt|ini|cfg)$/.test(lower)) return 'table';
  if (/\.(prefab|unity|asset|mat|controller|anim|fbx|bytes|meta)$/.test(lower)) return 'asset';
  return 'other';
}

function splitRelative(filePath: string, baseRel: string): { folder: string; name: string } {
  const norm = filePath.replace(/\\/g, '/');
  const prefix = baseRel.replace(/\\/g, '/').replace(/\/+$/, '') + '/';
  const short = norm.toLowerCase().startsWith(prefix.toLowerCase()) ? norm.slice(prefix.length) : norm;
  const idx = short.lastIndexOf('/');
  return idx >= 0 ? { folder: short.slice(0, idx), name: short.slice(idx + 1) } : { folder: '（根目录）', name: short };
}

function MergeFilePreviewModal({ batchId, runId, filePath, onClose, onPick, audit }: {
  batchId: string; runId: string; filePath: string; onClose: () => void;
  onPick?: (accept: 'theirs-full' | 'mine-full') => void;
  audit?: AutoResolution;
}) {
  const [data, setData] = useState<MergeFilePreview | null>(null);
  const [error, setError] = useState('');
  const [sheetIdx, setSheetIdx] = useState(0);

  useEffect(() => {
    let live = true;
    setData(null); setError(''); setSheetIdx(0);
    api.mergeFilePreview(batchId, runId, filePath)
      .then((res) => { if (live) setData(res); })
      .catch((err) => { if (live) setError(errorText(err)); });
    return () => { live = false; };
  }, [batchId, runId, filePath]);

  const formatSize = (bytes: number) => bytes >= 1024 * 1024 ? `${(bytes / 1024 / 1024).toFixed(2)} MB` : `${(bytes / 1024).toFixed(1)} KB`;
  const renderDiff = (text: string) => <pre style={{
    margin: 0, maxHeight: '340px', overflow: 'auto', padding: '0.6rem', borderRadius: '0.45rem',
    background: '#f8fafc', border: '1px solid var(--line)', fontSize: '0.78rem', lineHeight: 1.45,
  }}>{text.split('\n').map((line, i) => {
    const bg = line.startsWith('+') && !line.startsWith('+++') ? '#e6f4ea'
      : line.startsWith('-') && !line.startsWith('---') ? '#fce8e6'
        : line.startsWith('@@') ? '#e8f0fe' : 'transparent';
    const color = line.startsWith('+') && !line.startsWith('+++') ? '#137333'
      : line.startsWith('-') && !line.startsWith('---') ? '#c5221f'
        : line.startsWith('@@') ? '#1967d2' : 'inherit';
    return <div key={i} style={{ background: bg, color, whiteSpace: 'pre-wrap', wordBreak: 'break-all' }}>{line || ' '}</div>;
  })}</pre>;

  const activeSheet = data?.sheets?.[sheetIdx];
  const resolution = audit ?? (onPick ? undefined : data?.auto_resolution);
  const confidence = resolution?.confidence === undefined ? data?.ai_advice?.confidence : resolution.confidence;
  const adviceReason = resolution?.reason ?? data?.ai_advice?.reason;

  return <Modal title="文件变更与冲突详情" close={onClose}>
    <div className="form-stack" style={{ minWidth: 'min(760px, 82vw)' }}>
      <div className="between wrap" style={{ gap: '0.4rem' }}>
        <code style={{ fontSize: '0.82rem', wordBreak: 'break-all' }}>{filePath}</code>
        {data && <div className="tags">
          {data.status && <span className="tag" style={{ background: svnStatusMeta[data.status]?.bg, color: svnStatusMeta[data.status]?.color }}>
            {svnStatusMeta[data.status]?.label ?? data.status}
          </span>}
          {data.exists && <span className="tag">{formatSize(data.size_bytes)}</span>}
          {data.width && data.height && <span className="tag">{data.width} × {data.height} px</span>}
        </div>}
      </div>

      {error && <p className="notice error" role="alert">{error}</p>}
      {!data && !error && <p className="muted">正在读取文件内容与差异…</p>}

      {data && <>
        {(resolution || data.ai_advice) && <div className="merge-advice notice" style={{ display: 'grid', gap: '0.3rem' }}>
          <div className="tags">
            <strong style={{ fontSize: '0.88rem' }}><Sparkles size={14} aria-hidden="true" /> AI 冲突处理说明</strong>
            {resolution && <span className={`tag merge-risk-${reviewPriority(resolution).toLowerCase()}`}>
              {reviewPriority(resolution)} · 已执行：{adviceLabels[resolution.accept]} ({resolution.accept})
            </span>}
            {resolution?.pass_no && <span className="tag">第 {resolution.pass_no} 轮</span>}
            {resolution?.rule_source === 'auto_fallback' && <span className="tag merge-review-warning">自动兜底</span>}
            {confidence != null && <span className="tag">置信度 {Math.floor(confidence * 100)}%</span>}
            {(resolution?.verify_in_game_required ?? data.ai_advice?.verify_in_game_required) && <span className="tag merge-review-warning">需实机验证</span>}
          </div>
          {adviceReason && <p className="merge-path">{adviceReason}</p>}
          {audit && <small className="muted">审核说明对应所选轮次；文件预览展示最终提交差异或当前工作副本。</small>}
        </div>}

        {data.conflict_snippet && <details open style={{ border: '1px solid #f6c2c2', borderRadius: '0.45rem', padding: '0.5rem 0.65rem', background: '#fff8f8' }}>
          <summary style={{ cursor: 'pointer', fontSize: '0.85rem', fontWeight: 600, color: '#b42318' }}>原冲突位置（合并时冲突片段）</summary>
          <pre style={{ marginTop: '0.45rem', maxHeight: '220px', overflow: 'auto', fontSize: '0.78rem', whiteSpace: 'pre-wrap', wordBreak: 'break-all' }}>{data.conflict_snippet}</pre>
        </details>}

        {data.kind === 'image' && (data.conflict_sides?.mine?.exists && data.conflict_sides?.theirs?.exists ? <div className="form-stack">
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(300px, 1fr))', gap: '0.75rem' }}>
            {([
              { key: 'mine' as const, label: '分支当前图 (mine-full)', meta: data.conflict_sides.mine, bg: '#fef7e0', color: '#b06000' },
              { key: 'theirs' as const, label: '主干新图 (theirs-full)', meta: data.conflict_sides.theirs, bg: '#e8f0fe', color: '#1967d2' },
            ]).map((item) => {
              const url = api.mergeFilePreviewImageUrl(batchId, runId, filePath, item.key);
              return <div key={item.key} style={{ border: '1px solid var(--line)', borderRadius: '0.5rem', overflow: 'hidden', display: 'grid' }}>
                <div className="between wrap" style={{ padding: '0.45rem 0.65rem', background: '#f8fafc', borderBottom: '1px solid var(--line)', gap: '0.35rem' }}>
                  <span className="tag" style={{ background: item.bg, color: item.color }}>{item.label}</span>
                  <small className="muted">
                    {item.meta?.width && item.meta?.height ? `${item.meta.width}×${item.meta.height} · ` : ''}{formatSize(item.meta?.size_bytes ?? 0)}
                  </small>
                </div>
                <a href={url} target="_blank" rel="noreferrer" title="点击在新标签页查看原图" style={{
                  display: 'flex', justifyContent: 'center', alignItems: 'center', padding: '0.8rem', minHeight: '220px',
                  backgroundImage: 'linear-gradient(45deg, #e5e7eb 25%, transparent 25%), linear-gradient(-45deg, #e5e7eb 25%, transparent 25%), linear-gradient(45deg, transparent 75%, #e5e7eb 75%), linear-gradient(-45deg, transparent 75%, #e5e7eb 75%)',
                  backgroundSize: '16px 16px', backgroundPosition: '0 0, 0 8px, 8px -8px, -8px 0', backgroundColor: '#f9fafb',
                }}>
                  <img src={url} alt={item.label} style={{ maxWidth: '100%', maxHeight: '360px', objectFit: 'contain' }} />
                </a>
              </div>;
            })}
          </div>
          {onPick && <div className="actions">
            <button type="button" className="button" onClick={() => onPick('mine-full')}>选择：保留分支 (mine-full)</button>
            <button type="button" className="button primary" onClick={() => onPick('theirs-full')}>选择：采用主干 (theirs-full)</button>
          </div>}
        </div> : data.exists ? <div style={{
          display: 'flex', justifyContent: 'center', alignItems: 'center', padding: '1rem', borderRadius: '0.5rem',
          border: '1px solid var(--line)',
          backgroundImage: 'linear-gradient(45deg, #e5e7eb 25%, transparent 25%), linear-gradient(-45deg, #e5e7eb 25%, transparent 25%), linear-gradient(45deg, transparent 75%, #e5e7eb 75%), linear-gradient(-45deg, transparent 75%, #e5e7eb 75%)',
          backgroundSize: '16px 16px', backgroundPosition: '0 0, 0 8px, 8px -8px, -8px 0', backgroundColor: '#f9fafb',
        }}>
          <img src={api.mergeFilePreviewImageUrl(batchId, runId, filePath)} alt={filePath}
            style={{ maxWidth: '100%', maxHeight: '420px', objectFit: 'contain' }} />
        </div> : <p className="notice">该图片在当前工作副本中不存在（可能已在本次合并中按主干删除）。</p>)}

        {data.kind === 'code' && (data.diff_text ? <div className="form-stack">
          <strong style={{ fontSize: '0.86rem' }}>{data.diff_revision ? `已提交修订 r${data.diff_revision} 的差异` : '当前工作副本实际改动（svn diff）'}</strong>
          {renderDiff(data.diff_text)}
        </div> : data.file_preview ? <div className="form-stack">
          <strong style={{ fontSize: '0.86rem' }}>当前文件内容预览（新增或无本地差异）</strong>
          <pre style={{ margin: 0, maxHeight: '340px', overflow: 'auto', padding: '0.6rem', borderRadius: '0.45rem', background: '#f8fafc', border: '1px solid var(--line)', fontSize: '0.78rem' }}>{data.file_preview}</pre>
        </div> : <p className="muted">当前文件无文本差异可展示（可能已被删除或与分支基线一致）。</p>)}

        {data.kind === 'table' && (data.sheets?.length ? <div className="form-stack">
          <div className="actions compact">
            {data.sheets.map((s, idx) => <button key={s.name} type="button" className={`button small ${idx === sheetIdx ? 'primary' : ''}`}
              onClick={() => setSheetIdx(idx)}>{s.name}</button>)}
          </div>
          {activeSheet && <div className="table-scroll" style={{ maxHeight: '340px', overflow: 'auto', border: '1px solid var(--line)', borderRadius: '0.45rem' }}>
            <table><tbody>
              {activeSheet.rows.map((r, ri) => <tr key={ri}>{r.map((cell, ci) => ri === 0
                ? <th key={ci} style={{ fontSize: '0.78rem', whiteSpace: 'nowrap' }}>{cell}</th>
                : <td key={ci} style={{ fontSize: '0.78rem', whiteSpace: 'nowrap' }}>{cell}</td>)}</tr>)}
            </tbody></table>
          </div>}
        </div> : <p className="muted">该表格暂无可预览内容。</p>)}

        {data.kind === 'binary' && <p className="muted">该文件为二进制资源（{data.exists ? formatSize(data.size_bytes) : '已删除'}），暂不支持直接文本预览。</p>}
      </>}
    </div>
  </Modal>;
}

function AutoResolutionReview({ run, readOnly, onPreview }: {
  run: MergeRun; readOnly: boolean; onPreview: (item: AutoResolution) => void;
}) {
  const [filter, setFilter] = useState<ReviewPriority | 'all'>('all');
  const oldAdvice = new Map(run.resolve_result_json?.ai_analysis?.items.map((item) => [item.path, item]));
  const entries = (run.resolve_result_json?.auto_resolutions ?? []).map((item) => {
    if (item.review_priority) return item;
    const advice = oldAdvice.get(item.path);
    return { ...item, reason: advice?.reason, confidence: advice?.confidence,
      verify_in_game_required: advice?.verify_in_game_required, priority_reasons: ['按历史记录的处理策略评级'] };
  });
  if (!entries.length) return null;

  const reasons = (item: AutoResolution) => item.priority_reasons?.join('；');
  const cause = (item: AutoResolution) => item.reason || '未记录 AI 理由';
  const previewButton = (item: AutoResolution) => <button type="button" className="button small" onClick={() => onPreview(item)}>
    <Eye size={13} aria-hidden="true" />{item.rule_source === 'auto_fallback' ? '查看对比 / 差异' : '查看文件'}</button>;
  return <section className="merge-advice merge-audit notice" aria-label="自动解冲突复核">
    <strong><Sparkles size={15} aria-hidden="true" /> AI 已自动处理 {entries.length} 项冲突</strong>
    <div className="actions compact wrap" role="group" aria-label="按审核优先级筛选">
      {(['all', ...reviewPriorities] as const).map((priority) => <button key={priority} type="button"
        className={`button small ${filter === priority ? 'primary' : ''}`} aria-pressed={filter === priority}
        onClick={() => setFilter(priority)}>{priority === 'all' ? `全部 (${entries.length})` : `${priority} (${run.review_priority_counts[priority]})`}</button>)}
    </div>
    {filter !== 'all' && !run.review_priority_counts[filter] && <p className="muted" role="status">此级别没有自动处理记录。</p>}
    {reviewPriorities.filter((priority) => filter === 'all' || filter === priority).map((priority) => {
      const group = entries.filter((item) => reviewPriority(item) === priority)
        .sort((a, b) => (a.confidence ?? -1) - (b.confidence ?? -1) || a.path.localeCompare(b.path) || (a.pass_no ?? 0) - (b.pass_no ?? 0));
      if (!group.length) return null;
      const high = priority === 'P0' || priority === 'P1';
      const buckets = new Map<string, AutoResolution[]>();
      if (!high) for (const item of group) {
        const key = JSON.stringify([item.accept, cause(item), reasons(item)]);
        const bucket = buckets.get(key) ?? [];
        bucket.push(item);
        buckets.set(key, bucket);
      }
      return <details className="merge-audit-group" key={priority} open={high}>
        <summary><span className={`tag merge-risk-${priority.toLowerCase()}`}>{priority} · {priorityLabels[priority]}</span> {group.length} 项</summary>
        {high ? group.map((item) => <article className="merge-audit-item" key={`${item.pass_no ?? 'legacy'}:${item.path}`}>
          <div className="between wrap"><strong className="merge-path">{item.path}</strong>{previewButton(item)}</div>
          <div className="tags">
            <span className="tag">{adviceLabels[item.accept]} ({item.accept})</span>
            <span className="tag">置信度 {item.confidence == null ? '未记录' : `${Math.floor(item.confidence * 100)}%`}</span>
            <span className="tag">{item.pass_no ? `第 ${item.pass_no} 轮` : '轮次未记录'}</span>
            {item.rule_source === 'auto_fallback' && <span className="tag merge-review-warning">自动兜底</span>}
            {item.verify_in_game_required && <span className="tag merge-review-warning">需实机验证</span>}
          </div>
          {reasons(item) && <p className="merge-path"><strong>评级原因：</strong>{reasons(item)}</p>}
          <p className="merge-path"><strong>AI 理由：</strong>{cause(item)}</p>
        </article>) : Array.from(buckets, ([key, items]) => <details key={key} className="merge-audit-item">
          <summary className="merge-path"><strong>{adviceLabels[items[0].accept]} · {items.length} 项</strong> — {cause(items[0])}</summary>
          {reasons(items[0]) && <p className="muted merge-path">{reasons(items[0])}</p>}
          {items.map((item) => <div className="between wrap merge-audit-file" key={`${item.pass_no ?? 'legacy'}:${item.path}`}>
            <code className="merge-path">{item.path}</code>{previewButton(item)}
          </div>)}
        </details>)}
      </details>;
    })}
    <small className="muted">{run.status === 'ROLLED_BACK' ? '此模块已回滚，此处保留原合并审核记录。'
      : readOnly ? '发现合并有误时，可使用上方「回退此模块提交」。' : '提交前若需撤销，可「放弃并回退工作区」；提交后可单独回滚有误模块。'}</small>
  </section>;
}

function ModuleReviewBadge({ run }: { run: MergeRun }) {
  if (run.status !== 'READY_COMMIT' && run.status !== 'COMMITTED') return null;
  const { P0, P1, P2, P3 } = run.review_priority_counts;
  if (P0) return <span className="tag merge-risk-p0">P0 × {P0}</span>;
  if (P1) return <span className="tag merge-risk-p1">P1 × {P1}</span>;
  return P2 || P3 ? <span className="tag merge-risk-p3">低风险</span> : null;
}

function CommitPanel({ run, batchId, onDone }: { run: MergeRun; batchId: string; onDone: () => void }) {
  const readOnly = run.commit_rev !== null || run.status === 'COMMITTED' || run.status === 'ROLLED_BACK';
  const incomplete = !!(run.merge_result_json?.incomplete || run.merge_result_json?.more_revisions_pending);
  const scope = (readOnly ? run.resolve_result_json?.committed_scope : null)
    ?? run.resolve_result_json?.commit_scope ?? run.merge_result_json;
  const files = scope?.changed_files.filter((entry) => !entry.is_dir && ['A', 'M', 'D', 'R'].includes(entry.status)) ?? [];
  const allDirs = Array.from(new Set([
    ...(scope?.mergeinfo_dirs ?? []),
    ...(scope?.changed_files.filter((entry) => entry.is_dir && ['A', 'D', 'R'].includes(entry.status)).map((entry) => entry.path) ?? []),
  ]));
  const [paths, setPaths] = useState(() => files.map((entry) => entry.path));
  const [dirs, setDirs] = useState(() => allDirs);
  const [message, setMessage] = useState(`[合并] ${run.module_name} r${run.version_range}`);
  const [person, setPerson] = useState(reviewer);
  const [categoryFilter, setCategoryFilter] = useState<FileCategory | 'all'>('all');
  const [statusFilter, setStatusFilter] = useState<string>('all');
  const [search, setSearch] = useState('');
  const [hideMeta, setHideMeta] = useState(() => files.some((entry) => entry.path.toLowerCase().endsWith('.meta')));
  const [autoNextCommit, setAutoNextCommit] = useState(true);
  const [preview, setPreview] = useState<{ path: string; audit?: AutoResolution } | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const selectedSet = new Set(paths);
  const toggle = (list: string[], path: string) => list.includes(path) ? list.filter((value) => value !== path) : [...list, path];

  const aiResolutions = run.resolve_result_json?.auto_resolutions ?? [];
  const aiResolutionByPath = new Map(aiResolutions.map((item) => [item.path, item]));

  const enriched = files.map((entry) => {
    const category = classifyCommitFile(entry.path);
    const { folder, name } = splitRelative(entry.path, run.branch_rel_path);
    return { ...entry, category, folder, name, isMeta: entry.path.toLowerCase().endsWith('.meta') };
  });

  const metaCount = enriched.filter((item) => item.isMeta).length;
  const businessFiles = hideMeta ? enriched.filter((item) => !item.isMeta) : enriched;
  const categoryCounts: Record<FileCategory, number> = { image: 0, code: 0, table: 0, asset: 0, other: 0 };
  const statusCounts: Record<string, number> = { A: 0, M: 0, D: 0, R: 0 };
  for (const item of businessFiles) {
    categoryCounts[item.category] += 1;
    statusCounts[item.status] = (statusCounts[item.status] ?? 0) + 1;
  }

  const keyword = search.trim().toLowerCase();
  const visible = businessFiles.filter((item) =>
    (categoryFilter === 'all' || item.category === categoryFilter)
    && (statusFilter === 'all' || item.status === statusFilter)
    && (!keyword || item.path.toLowerCase().includes(keyword)),
  );

  const groupedByFolder = (() => {
    const map = new Map<string, typeof visible>();
    for (const item of visible) {
      const list = map.get(item.folder) ?? [];
      list.push(item);
      map.set(item.folder, list);
    }
    return Array.from(map.entries()).sort((a, b) => b[1].length - a[1].length || a[0].localeCompare(b[0]));
  })();
  const autoOpenFolders = visible.length <= 25 || groupedByFolder.length <= 2;

  function setBatchSelection(targetPaths: string[], checked: boolean) {
    setPaths((old) => {
      const next = new Set(old);
      for (const p of targetPaths) {
        if (checked) next.add(p);
        else next.delete(p);
      }
      return Array.from(next);
    });
  }

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (readOnly || incomplete) return;
    setBusy(true);
    setError('');
    try {
      await api.mergeCommit(batchId, run.id, {
        mergeinfo_dirs: dirs, paths, message: message.trim(), decided_by: person.trim(),
        auto_next: true, auto_next_commit: autoNextCommit,
      });
      localStorage.setItem('uet.reviewer', person.trim());
      onDone();
    } catch (err) { setError(errorText(err)); }
    finally { setBusy(false); }
  }

  return <form className="panel panel-body commit-panel" onSubmit={submit}>
    <div className="between wrap">
      <h3>{readOnly ? '合并变更与审查记录' : '审批提交范围'}</h3>
      <span className="status">{readOnly ? `${files.length} 个变更文件` : `已勾选 ${paths.length}/${files.length} 个文件`} · {dirs.length} 个 mergeinfo 目录</span>
    </div>

    <AutoResolutionReview run={run} readOnly={readOnly} onPreview={(audit) => setPreview({ path: audit.path, audit })} />

    <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.4rem', alignItems: 'center' }}>
      <button type="button" className={`button small ${categoryFilter === 'all' ? 'primary' : ''}`}
        onClick={() => setCategoryFilter('all')}>全部 ({businessFiles.length})</button>
      {(['image', 'code', 'table', 'asset', 'other'] as FileCategory[]).filter((cat) => categoryCounts[cat] > 0).map((cat) =>
        <button key={cat} type="button" className={`button small ${categoryFilter === cat ? 'primary' : ''}`}
          onClick={() => setCategoryFilter(cat)}>{fileCategoryMeta[cat].label} ({categoryCounts[cat]})</button>)}
      <span style={{ width: '1px', height: '18px', background: 'var(--line)', margin: '0 0.2rem' }} />
      {(['A', 'M', 'D', 'R'] as const).filter((st) => statusCounts[st] > 0).map((st) =>
        <button key={st} type="button" className={`button small ${statusFilter === st ? 'primary' : ''}`}
          onClick={() => setStatusFilter(statusFilter === st ? 'all' : st)}>{svnStatusMeta[st].label} ({statusCounts[st]})</button>)}
    </div>

    <div className="between wrap" style={{ gap: '0.5rem' }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: '0.4rem', flex: '1 1 220px' }}>
        <Search size={15} aria-hidden="true" />
        <input value={search} placeholder="按文件名或目录筛选…" onChange={(event) => setSearch(event.target.value)} style={{ flex: 1 }} />
      </div>
      <div className="actions compact">
        {metaCount > 0 && <label className="check-line" style={{ margin: 0, fontSize: '0.84rem' }}>
          <input type="checkbox" checked={hideMeta} onChange={(event) => setHideMeta(event.target.checked)} />
          隐藏 .meta（{metaCount} 个{readOnly ? '' : '，默认仍勾选提交'}）
        </label>}
        {!readOnly && <>
          <button type="button" className="button small" onClick={() => setBatchSelection(visible.map((v) => v.path), true)}>全选当前</button>
          <button type="button" className="button small" onClick={() => setBatchSelection(visible.map((v) => v.path), false)}>取消当前</button>
        </>}
      </div>
    </div>

    <fieldset><legend>变更文件（按目录分组 · 当前显示 {visible.length} 项）</legend>
      {groupedByFolder.length > 0 ? <div style={{ maxHeight: '340px', overflowY: 'auto', display: 'grid', gap: '0.45rem', paddingRight: '0.2rem' }}>
        {groupedByFolder.map(([folder, items]) => {
          const folderPaths = items.map((item) => item.path);
          const checkedCount = folderPaths.filter((p) => selectedSet.has(p)).length;
          const allChecked = checkedCount === folderPaths.length;
          const fCounts = items.reduce<Record<string, number>>((acc, item) => ({ ...acc, [item.status]: (acc[item.status] ?? 0) + 1 }), {});
          return <details key={folder} open={autoOpenFolders}
            style={{ border: '1px solid var(--line)', borderRadius: '0.45rem', background: '#fff', padding: '0.4rem 0.65rem' }}>
            <summary style={{ cursor: 'pointer', display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '0.5rem', flexWrap: 'wrap' }}>
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: '0.45rem' }}>
                {!readOnly && <input type="checkbox" aria-label={`选择目录 ${folder}`} checked={allChecked} ref={(el) => { if (el) el.indeterminate = checkedCount > 0 && !allChecked; }}
                  onClick={(event) => event.stopPropagation()} onChange={(event) => setBatchSelection(folderPaths, event.target.checked)} />}
                <strong style={{ fontSize: '0.88rem' }}>{folder}</strong>
                <small className="muted">({readOnly ? items.length : `${checkedCount}/${items.length}`})</small>
              </span>
              <span className="tags">
                {Object.entries(fCounts).map(([st, cnt]) => <span key={st} className="tag"
                  style={{ background: svnStatusMeta[st]?.bg, color: svnStatusMeta[st]?.color }}>{st}:{cnt}</span>)}
              </span>
            </summary>
            <div style={{ marginTop: '0.4rem', display: 'grid', gap: '0.22rem', paddingLeft: '0.35rem' }}>
              {items.map((item) => {
                const catStyle = fileCategoryMeta[item.category];
                const stStyle = svnStatusMeta[item.status];
                const aiRes = aiResolutionByPath.get(item.path);
                const previewLabel = item.category === 'image' ? '看图' : item.category === 'code' ? '看差异' : item.category === 'table' ? '看表格' : '详情';
                return <div key={item.path} className="check-line" title={item.path}
                  style={{ justifyContent: 'space-between', fontSize: '0.84rem', padding: '0.15rem 0.25rem', borderRadius: '0.3rem' }}>
                  <label style={{ display: 'inline-flex', alignItems: 'center', gap: '0.4rem', minWidth: 0, cursor: 'pointer' }}>
                    {!readOnly && <input type="checkbox" checked={selectedSet.has(item.path)} onChange={() => setPaths(toggle(paths, item.path))} />}
                    <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{item.name}</span>
                  </label>
                  <span className="tags" style={{ flexShrink: 0, alignItems: 'center' }}>
                    <span className="tag" style={{ background: catStyle.badgeBg, color: catStyle.badgeColor }}>{catStyle.label}</span>
                    <span className="tag" style={{ background: stStyle?.bg, color: stStyle?.color }}>{stStyle?.label ?? item.status}</span>
                    {aiRes && <span className="tag" style={aiRes.accept === 'ai-merge'
                      ? { background: '#e6f4ea', color: '#137333' }
                      : aiRes.accept === 'mine-full' ? { background: '#fef7e0', color: '#b06000' } : { background: '#e8f0fe', color: '#1967d2' }}>
                      {aiRes.accept === 'ai-merge' ? 'AI:融合代码' : aiRes.accept === 'theirs-full' ? 'AI:主干' : 'AI:分支'}
                    </span>}
                    <button type="button" className="button small" style={{ padding: '0.12rem 0.45rem', fontSize: '0.76rem' }}
                      onClick={() => setPreview({ path: item.path })}><Eye size={13} aria-hidden="true" />{previewLabel}</button>
                  </span>
                </div>;
              })}
            </div>
          </details>;
        })}
      </div> : <p className="muted">{files.length ? '当前筛选条件下没有匹配文件。' : '没有可精准提交的变更文件。'}</p>}
    </fieldset>

    <details style={{ border: '1px solid var(--line)', borderRadius: '0.45rem', padding: '0.45rem 0.65rem' }}>
      <summary style={{ cursor: 'pointer', fontSize: '0.86rem' }}>
        <strong>合并目录（svn:mergeinfo / 新增与删除目录）</strong> · {readOnly ? `${dirs.length} 个` : `已选 ${dirs.length}/${allDirs.length}`}
      </summary>
      <div style={{ marginTop: '0.4rem' }}>
        {allDirs.map((path) => <label key={path} className="check-line">
          {!readOnly && <input type="checkbox" checked={dirs.includes(path)} onChange={() => setDirs(toggle(dirs, path))} />}<code>{path}</code>
        </label>)}
        {!allDirs.length && <p className="muted">没有待提交的目录变更。</p>}
      </div>
    </details>

    {!readOnly && !incomplete && <><div className="form-grid">
      <label>提交说明<textarea required maxLength={10000} value={message} onChange={(event) => setMessage(event.target.value)} /></label>
      <label>审批人<input required maxLength={80} value={person} onChange={(event) => setPerson(event.target.value)} /></label>
    </div>
    <label className="check-line"><input type="checkbox" checked={autoNextCommit} onChange={(event) => setAutoNextCommit(event.target.checked)} />
      提交后继续全自动合并并提交后续待处理模块（自动处理结果可事后复核）</label>
    {error && <p className="notice error" role="alert">{error}</p>}
    <div className="actions"><button className="button primary" disabled={busy || !person.trim() || !message.trim() || !(paths.length || dirs.length)}>
      {busy ? '正在提交…' : '确认精准提交'}
    </button></div></>}
    {preview && <MergeFilePreviewModal batchId={batchId} runId={run.id} filePath={preview.path} audit={preview.audit} onClose={() => setPreview(null)} />}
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
  const [rollback, setRollback] = useState<'batch' | MergeRun | null>(null);
  const [person, setPerson] = useState(reviewer);
  const [reason, setReason] = useState('');
  const [rollbackError, setRollbackError] = useState('');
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
  const committedRuns = batch.modules.filter((item) => item.status === 'COMMITTED' && item.commit_rev !== null).reverse();
  const canRollback = !active && !batch.modules.some((item) => item.recovery_required ||
    (item.status === 'FAILED' && item.commit_rev !== null));
  const canPreview = ['PENDING', 'PREVIEWED', 'ABORTED'].includes(run.status) && !run.workspace_owned;
  const canMerge = ['PENDING', 'PREVIEWED', 'ABORTED'].includes(run.status) && !run.workspace_owned;
  const needsReview = run.status === 'CONFLICT_REVIEW';
  const hasConflicts = !!(run.resolve_result_json?.remaining_conflicts ?? run.merge_result_json?.conflicts)?.length;
  const mergeIncomplete = run.merge_result_json?.incomplete || run.merge_result_json?.more_revisions_pending;
  const isReady = !mergeIncomplete && (run.status === 'READY_COMMIT' || (needsReview && !hasConflicts && run.workspace_owned));
  const committed = run.status === 'COMMITTED';
  const rolledBack = run.status === 'ROLLED_BACK';
  const resolving = (needsReview && hasConflicts) || run.can_retry_atlas;
  const canAbort = run.workspace_owned && !activeStates.includes(run.status) && !run.recovery_required;
  const formKey = `${run.id}/${run.started_at ?? ''}`;
  const rollbackRuns = rollback === 'batch' ? committedRuns : rollback ? [rollback] : [];
  function askRollback(target: 'batch' | MergeRun) {
    setPerson(reviewer() || batch?.created_by || '');
    setReason('');
    setRollbackError('');
    setRollback(target);
  }

  async function confirmRollback(event: FormEvent) {
    event.preventDefault();
    if (!rollback || !canRollback || !person.trim() || busy) return;
    setBusy(true);
    setRollbackError('');
    try {
      const body = { decided_by: person.trim(), reason: reason.trim() || undefined };
      const response = rollback === 'batch'
        ? await api.mergeBatchRollback(id, body)
        : await api.mergeModuleRollback(id, rollback.id, body);
      localStorage.setItem('uet.reviewer', person.trim());
      setSelected(response.run_id);
      setRollback(null);
      await load();
    } catch (err) { setRollbackError(errorText(err)); }
    finally { setBusy(false); }
  }
  const steps = [
    { name: '冲突预演', active: canPreview && !run.preview_json, done: !!run.preview_json || (!!run.merge_result_json && run.status !== 'ABORTED') },
    { name: '执行合并', active: run.status === 'MERGING', done: !!run.merge_result_json && run.status !== 'ABORTED' },
    { name: '冲突处理', active: resolving || run.status === 'RESOLVING', done: isReady || committed || rolledBack },
    { name: '审批提交', active: isReady || run.status === 'COMMITTING', done: committed || rolledBack },
  ];

  return <>
    <header className="page-head"><div>
      <Link className="breadcrumb" to="/workflows/merge">← 合并记录</Link>
      <p className="eyebrow">版本合并工作台 · {batch.project_id}</p><h1>{batch.title}</h1>
      <p className="muted">{batch.created_by} · 已提交 {batch.committed_count}/{batch.module_count} 个模块 · <Status state={batch.status} /></p>
    </div><div className="actions">
      <Link className="button" to="/workflows/merge/ledger">查看渠道台账</Link>
      {canRollback && committedRuns.length > 0 && <button className="button danger" disabled={busy}
        onClick={() => askRollback('batch')}><RotateCcw size={15} aria-hidden="true" />一键回滚已提交模块</button>}
    </div></header>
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
           <span className="merge-module-badges"><Status state={item.status} /><ModuleReviewBadge run={item} /></span>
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
            {rolledBack && <div className="notice success">
              <strong>已回滚（撤销 r{run.commit_rev}{run.rollback_rev ? ` → r${run.rollback_rev}` : ' · 无需新提交'}）</strong>
              <p>{run.rolled_back_by} · {run.rolled_back_at && new Date(run.rolled_back_at).toLocaleString('zh-CN', { hour12: false })}</p>
            </div>}
            {run.resolve_result_json?.rollback_conflicts?.length ? <ul className="merge-preview-list merge-path">
              {run.resolve_result_json.rollback_conflicts.map((item) => <li key={`${item.path}-${item.kind}`}>
                {conflictKinds[item.kind]}冲突 · {item.path}
              </li>)}
            </ul> : null}
            <div className="actions">
              {canMerge && <button className="button primary" disabled={busy || batch.status === 'ROLLING_BACK'} onClick={() => void action(() => api.mergeExecute(id, run.id, false, true, true))}><Sparkles size={15} />全自动合并并提交（自动串联后续模块）</button>}
              {canMerge && <button className="button" disabled={busy || batch.status === 'ROLLING_BACK'} onClick={() => void action(() => api.mergeExecute(id, run.id, false, true, false))}>仅自动合并（待人工审批）</button>}
              {run.status === 'CONFLICT_REVIEW' && run.workspace_owned && !resolving && run.merge_result_json?.more_revisions_pending && !run.merge_result_json?.incomplete && <button className="button primary" disabled={busy || batch.status === 'ROLLING_BACK'} onClick={() => void action(() => api.mergeContinue(id, run.id))}><Sparkles size={15} />继续续合剩余修订（保留已合进度）</button>}
              {canPreview && <button className="button" disabled={busy || batch.status === 'ROLLING_BACK'} onClick={() => void action(() => api.mergePreview(id, run.id))}>仅冲突预演 (dry-run)</button>}
              {committed && run.commit_rev !== null && canRollback && <button className="button danger" disabled={busy}
                onClick={() => askRollback(run)}><RotateCcw size={15} aria-hidden="true" />回退此模块提交（r{run.commit_rev}）</button>}
              {run.recovery_required && <button className="button" disabled={busy} onClick={() => void action(() => api.mergeResume(id, run.id))}>恢复 Runner 任务</button>}
              {canAbort && <button className="button danger" disabled={busy} onClick={() => {
                if (window.confirm(`回退将撤销 ${run.module_name} 目标目录内所有未提交的纳管改动。确认回退？`)) {
                  void action(() => api.mergeAbort(id, run.id));
                }
               }}><RotateCcw size={15} />{run.commit_rev !== null ? '放弃回退' : '放弃并回退工作区'}</button>}
            </div>
          </div>
        </section>
         {resolving && <ConflictReview key={formKey} batchId={id} run={run} onDone={load} />}
         {run.module_name === 'XlsData' && (isReady || committed || run.status === 'CONFLICT_REVIEW') &&
           <ConfigVerificationPanel key={formKey} batchId={id} run={run} onDone={load} />}
         {(isReady || committed || rolledBack || (run.status === 'CONFLICT_REVIEW' && !resolving && !run.merge_result_json?.more_revisions_pending)) && <CommitPanel key={`${formKey}/${run.status}`} batchId={id} run={run} onDone={refresh} />}
        <RunConsole key={run.id} batchId={id} run={run} onDone={refresh} />
      </div>
    </div>
    {rollback && <Modal title={rollback === 'batch' ? '确认一键回滚已提交模块' : '确认回退此模块提交'}
      close={() => { if (!busy) setRollback(null); }}>
      <form className="form-stack" onSubmit={confirmRollback}>
        <p>将按以下顺序反向合并；每个模块无冲突时才提交回滚。遇到冲突或失败会保留现场并停止。</p>
        <ol>{rollbackRuns.map((item) => <li key={item.id}>{item.priority_group} · {item.module_name}（r{item.commit_rev}）</li>)}</ol>
        <label>操作人<input required maxLength={80} value={person} onChange={(event) => setPerson(event.target.value)} /></label>
        <label>回滚原因<textarea maxLength={500} placeholder="人工审核后回退本次合并" value={reason} onChange={(event) => setReason(event.target.value)} /></label>
        {rollbackError && <p className="notice error" role="alert">{rollbackError}</p>}
        <div className="actions">
          <button type="button" className="button" disabled={busy} onClick={() => setRollback(null)}>取消</button>
          <button className="button danger" disabled={busy || !canRollback || !rollbackRuns.length || !person.trim()}>
            {busy ? '正在提交请求…' : '确认执行回滚'}
          </button>
        </div>
      </form>
    </Modal>}
  </>;
}
