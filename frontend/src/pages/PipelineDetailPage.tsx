import { ArrowLeft, ArrowRight, RotateCcw, Search, Sparkles, Terminal } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { api, BatchDetail, Run, Stage, TextTranslationSummary } from '../api/client';
import { useWorkspace } from '../components/Layout';
import { PipelineStepper, stageLabel } from '../components/PipelineStepper';
import { errorText, Modal, Status } from '../components/UI';
import { workflowNames } from '../components/ActionCard';
import { CopyText } from '../components/CopyText';
import { DeliveryReport, ReturnForm } from './QAApprovalPage';

function TextTranslationPanel({ data, canRetranslate, busy, autoCommit, onAutoCommitChange, onRetranslate }: {
  data: TextTranslationSummary;
  canRetranslate: boolean;
  busy: boolean;
  autoCommit: boolean;
  onAutoCommitChange: (value: boolean) => void;
  onRetranslate: (mode: 'all' | 'verbose_only') => void;
}) {
  const [filter, setFilter] = useState<'ALL' | 'P0' | 'P1' | 'P2'>('ALL');
  const [queryText, setQueryText] = useState('');
  const [limit, setLimit] = useState(100);
  const q = queryText.trim().toLowerCase();
  const filtered = data.items.filter((item) => {
    if (filter !== 'ALL' && item.priority !== filter) return false;
    if (q && !item.source.toLowerCase().includes(q) && !item.translation.toLowerCase().includes(q)) return false;
    return true;
  });
  const shown = filtered.slice(0, limit);
  const badgeStyle = (priority: 'P0' | 'P1' | 'P2') => ({
    display: 'inline-block', padding: '2px 8px', borderRadius: 999, fontSize: 12, fontWeight: 600,
    background: priority === 'P0' ? '#fee2e2' : priority === 'P1' ? '#fef3c7' : '#dcfce7',
    color: priority === 'P0' ? '#991b1b' : priority === 'P1' ? '#92400e' : '#166534',
  });

  return <section className="panel">
    <header className="panel-head">
      <div>
        <p className="eyebrow">AI 增量文本翻译审查</p>
        <h2>共 {data.total} 条新增文本 · 成功 {data.translated} / 失败 {data.failed}</h2>
      </div>
      <div className="muted" style={{ fontSize: 13 }}>
        术语库：{data.glossary_size.toLocaleString()} 条 · 重试修复：{data.retried_count} 条 · 二次精简：{data.compressed_count || 0} 条
        {data.excel_rel_path && <> · 增量表：<code>{data.excel_rel_path}</code></>}
      </div>
    </header>
    <div className="panel-body form-stack">
      {canRetranslate && data.items.length > 0 && <div className="notice between" style={{ flexWrap: 'wrap', gap: 10 }}>
        <div>
          <strong><Sparkles size={14} style={{ verticalAlign: '-2px', marginRight: 5 }} />一键重翻本批文本（采用「先保语义 → 再压缩精简」策略）</strong>
          <label className="qa-check" style={{ marginTop: 4 }}>
            <input type="checkbox" checked={autoCommit} onChange={(e) => onAutoCommitChange(e.target.checked)} />
            <span>质检 0 阻断时自动覆盖写入 <code>game.json</code>、执行 Unity 应用翻译并提交 SVN</span>
          </label>
        </div>
        <div className="actions">
          <button type="button" className="button small" disabled={busy} onClick={() => onRetranslate('verbose_only')}>仅重翻偏长条目</button>
          <button type="button" className="button small primary" disabled={busy} onClick={() => onRetranslate('all')}>整批重新 AI 翻译</button>
        </div>
      </div>}
      <div className="between" style={{ flexWrap: 'wrap', gap: 10 }}>
        <div className="actions" style={{ flexWrap: 'wrap' }}>
          <button type="button" className={`button small ${filter === 'ALL' ? 'primary' : ''}`} onClick={() => setFilter('ALL')}>全部 ({data.items.length})</button>
          <button type="button" className={`button small ${filter === 'P0' ? 'primary' : ''}`} onClick={() => setFilter('P0')}>P0 需重点复核 ({data.priority_counts.P0 || 0})</button>
          <button type="button" className={`button small ${filter === 'P1' ? 'primary' : ''}`} onClick={() => setFilter('P1')}>P1 建议抽检 ({data.priority_counts.P1 || 0})</button>
          <button type="button" className={`button small ${filter === 'P2' ? 'primary' : ''}`} onClick={() => setFilter('P2')}>P2 常规通过 ({data.priority_counts.P2 || 0})</button>
        </div>
        <label style={{ display: 'flex', alignItems: 'center', gap: 6, margin: 0 }}>
          <Search size={15} />
          <input type="search" placeholder="搜索原文或译文…" value={queryText} onChange={(e) => { setQueryText(e.target.value); setLimit(100); }} style={{ minWidth: 220 }} />
        </label>
      </div>
      {!shown.length ? <p className="muted">{data.total === 0 ? '本次增量导出无新增待翻译文本。' : '当前筛选条件下没有匹配的文本条目。'}</p>
        : <div className="table-scroll">
          <table>
            <thead><tr><th style={{ width: 96 }}>优先级</th><th style={{ width: '40%' }}>中文原文</th><th style={{ width: '40%' }}>AI 译文 ({data.target_lang || '目标语言'})</th><th>质检提示</th></tr></thead>
            <tbody>{shown.map((item) => <tr key={item.id}>
              <td><span style={badgeStyle(item.priority)}>{item.priority} {item.priority_label}</span></td>
              <td style={{ whiteSpace: 'pre-wrap', wordBreak: 'break-word' }}>{item.source}</td>
              <td style={{ whiteSpace: 'pre-wrap', wordBreak: 'break-word' }}>{item.translation || <em className="muted">（未生成译文）</em>}</td>
              <td style={{ fontSize: 12 }}>
                {item.reasons.length ? item.reasons.map((r, i) => <div key={i}>{r}</div>) : <span className="muted">红线通过</span>}
              </td>
            </tr>)}</tbody>
          </table>
        </div>}
      {filtered.length > shown.length && <div className="actions">
        <button type="button" className="button small" onClick={() => setLimit((n) => n + 200)}>加载更多（已显示 {shown.length} / {filtered.length}）</button>
      </div>}
    </div>
  </section>;
}

function LiveLogs({ batch, run, onDone }: { batch: string; run: Run; onDone: () => void }) {
  const [lines, setLines] = useState<{ at: string; message: string }[]>([]);
  const [state, setState] = useState('连接中');
  const viewport = useRef<HTMLDivElement>(null);
  const follow = useRef(true);
  const done = useRef(onDone);
  done.current = onDone;
  useEffect(() => {
    const events = new EventSource(api.logs(batch, run.id));
    events.onopen = () => setState('已连接');
    events.onerror = () => setState('连接中断，正在重连');
    events.addEventListener('log', (event) => { try { const line = JSON.parse(event.data); setLines((items) => [...items.slice(-1999), line]); } catch { /* 忽略损坏的单条日志。 */ } });
    events.addEventListener('done', () => { setState('日志已结束'); events.close(); done.current(); });
    return () => events.close();
  }, [batch, run.id]);
  useEffect(() => { if (follow.current && viewport.current) viewport.current.scrollTop = viewport.current.scrollHeight; }, [lines]);
  return <section className="terminal"><header className="between"><span><Terminal size={16} />实时日志</span><small>{state}</small></header>
    <div ref={viewport} className="log-lines" role="log" aria-live="off" tabIndex={0} onScroll={(event) => {
      const el = event.currentTarget; follow.current = el.scrollHeight - el.clientHeight - el.scrollTop < 24;
    }}>{lines.length ? lines.map((line, i) => <div key={i}><time>{new Date(line.at).toLocaleTimeString('zh-CN', { hour12: false })}</time>{line.message}</div>) : <div>暂无执行日志。</div>}</div>
  </section>;
}

function Outputs({ run }: { run: Run }) {
  const { runner_jobs: _jobs, text_translation: _tr, ...output } = run.output_payload;
  if (!Object.keys(output).length) return null;
  const files: { label: string; path: string }[] = [];
  function collect(value: unknown, trail: string[]) {
    if (!value || typeof value !== 'object') return;
    if (Array.isArray(value)) { value.forEach((entry, i) => collect(entry, [...trail, String(entry?.name || i + 1)])); return; }
    Object.entries(value).forEach(([key, entry]) => {
      if (typeof entry === 'string' && (key.endsWith('_path') || key === 'zip')) files.push({ label: [...trail, key].join(' / '), path: entry });
      else collect(entry, [...trail, key]);
    });
  }
  collect(output, []);
  return <section className="outputs"><h3>阶段输出</h3>{files.length > 0 && <dl>{files.map(({ label, path }) => <div key={`${label}:${path}`}><dt>{label}</dt><dd><code>{path}</code></dd></div>)}</dl>}
    <details><summary>查看输出明细</summary><pre>{JSON.stringify(output, null, 2)}</pre></details></section>;
}

export function PipelineDetailPage() {
  const { id = '' } = useParams();
  return <Pipeline key={id} id={id} />;
}

function Pipeline({ id }: { id: string }) {
  const { projectId, setProject, setCopilotStage } = useWorkspace();
  const [batch, setBatch] = useState<BatchDetail | null>(null);
  const [selected, setSelected] = useState<Stage | null>(null);
  const [attempt, setAttempt] = useState('');
  const [confirm, setConfirm] = useState<'approve' | 'rerun' | null>(null);
  const [person, setPerson] = useState(() => localStorage.getItem('uet.reviewer') || '');
  const [autoCommitTrigger, setAutoCommitTrigger] = useState(true);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  function load() { return api.batch(id).then(setBatch).catch((err) => setError(errorText(err))); }
  useEffect(() => {
    let current = true;
    const refresh = () => api.batch(id).then((row) => { if (current) setBatch(row); }).catch((err) => { if (current) setError(errorText(err)); });
    void refresh(); const timer = window.setInterval(refresh, 1600);
    return () => { current = false; clearInterval(timer); };
  }, [id]);
  useEffect(() => { if (batch && batch.project_id !== projectId) setProject(batch.project_id); }, [batch?.project_id]);
  const contextStage = selected || batch?.current_stage;
  useEffect(() => {
    if (contextStage) setCopilotStage({ id, stage: contextStage });
    return () => setCopilotStage(null);
  }, [id, contextStage, setCopilotStage]);
  if (!batch) return <p role={error ? 'alert' : undefined}>{error || '正在加载批次…'}</p>;
  const stage = selected || batch.current_stage;
  const runs = batch.stage_runs.filter((row) => row.stage_key === stage);
  const run = runs.find((row) => row.id === attempt) || runs.at(-1);
  const packaging = batch.stage_runs.some((row) => row.stage_key === 'S4');
  const hasQA = batch.stage_runs.some((row) => row.stage_key === 'S6');
  const rerunnable = run && !hasQA && Number(stage.slice(1)) <= Number(batch.current_stage.slice(1)) && batch.status !== 'RUNNING' && (stage === 'S4' || (!packaging && ['S1', 'S2'].includes(stage)));
  const isTextOnly = batch.workflow_type === 'TEXT_ONLY';
  const s2Runs = batch.stage_runs.filter((row) => row.stage_key === 'S2');
  const latestS2 = [...s2Runs].reverse().find((row) => {
    const tr = row.output_payload?.text_translation as TextTranslationSummary | undefined;
    return Boolean(tr && tr.items && tr.items.length > 0);
  }) || s2Runs.at(-1);
  const textTranslation = (latestS2?.output_payload?.text_translation as TextTranslationSummary | undefined) || null;
  const hasTranslatedItems = Boolean(textTranslation && textTranslation.items.length > 0);
  const canTriggerAiTranslate = isTextOnly && !hasTranslatedItems
    && batch.stage_runs.some((row) => row.stage_key === 'S1' && row.status === 'SUCCEEDED')
    && ((batch.current_stage === 'S5' && batch.status === 'WAITING_EXTERNAL')
      || (batch.current_stage === 'S3' && batch.status === 'WAITING_APPROVAL')
      || (batch.current_stage === 'S2' && batch.status === 'FAILED')
      || (batch.current_stage === 'S6' && batch.status === 'FAILED'));

  async function execute() {
    if (!batch) return;
    setBusy(true); setError('');
    try {
      if (confirm === 'approve' && batch.approval_card) {
        await api.approve(id, batch.approval_card.id, person.trim()); localStorage.setItem('uet.reviewer', person.trim());
      } else if (confirm === 'rerun') { await api.rerun(id, stage); }
      setAttempt(''); setSelected(null); setConfirm(null); await load();
    } catch (err) { setError(errorText(err)); } finally { setBusy(false); }
  }

  async function triggerAiTranslate(retranslate_mode: 'untranslated' | 'all' | 'verbose_only' = 'untranslated') {
    setBusy(true); setError('');
    try {
      await api.aiTranslateBatch(id, { auto_commit_text: autoCommitTrigger, retranslate_mode });
      setSelected(null);
      await load();
    } catch (err) { setError(errorText(err)); } finally { setBusy(false); }
  }

  const noDeliveryImages = batch.stage_runs.filter((row) => row.stage_key === 'S5').at(-1)?.output_payload.no_images === true;
  return <><Link to={isTextOnly ? '/workflows/text' : '/workflows/art'} className="breadcrumb"><ArrowLeft size={16} />{isTextOnly ? '文本翻译' : '图片翻译'}</Link><header className="page-head"><div>
    <p className="eyebrow">{isTextOnly ? '文本翻译进度' : '图片翻译进度'}</p><h1>{batch.batch_code}</h1><p className="muted">{batch.project_id} · {workflowNames[batch.workflow_type]} · 发起人：{batch.created_by}</p>
    </div><Status state={batch.status} /></header>
    {error && !confirm && <p role="alert" className="notice error">{error}</p>}
    <section className="panel step-panel"><PipelineStepper runs={batch.stage_runs} current={batch.current_stage} selected={stage} workflowType={batch.workflow_type} onSelect={(value) => { setSelected(value === batch.current_stage ? null : value); setAttempt(''); }} /></section>
    {batch.current_stage === 'S0' && batch.approval_card && <section className="notice between"><div><strong>导出计划待确认</strong><p>确认后会在 Runner 上开始导出。</p></div><button className="button primary" onClick={() => setConfirm('approve')}>确认并开始导出 <ArrowRight size={16} /></button></section>}
    {!isTextOnly && batch.current_stage === 'S3' && batch.status === 'WAITING_APPROVAL' && <section className="notice between"><div><strong>策划审核待处理</strong><p>请审阅 AI 分类与文案，再确认筛图打包。</p></div><Link className="button primary" to={`/batches/${id}/triage`}>进入图文审核 <ArrowRight size={16} /></Link></section>}
    {canTriggerAiTranslate && <section className="notice between" style={{ flexWrap: 'wrap', gap: 12 }}>
      <div>
        <strong><Sparkles size={15} style={{ verticalAlign: '-2px', marginRight: 6 }} />可用 AI 自动翻译增量文本</strong>
        <p>自动扫描空白译文行，结合项目 <code>game.json</code> 术语库批量翻译并过红线质检。</p>
        <label className="qa-check" style={{ marginTop: 6 }}>
          <input type="checkbox" checked={autoCommitTrigger} onChange={(e) => setAutoCommitTrigger(e.target.checked)} />
          <span>质检 0 阻断时自动合表应用并提交 SVN</span>
        </label>
      </div>
      <button className="button primary" disabled={busy} onClick={() => void triggerAiTranslate()}>{busy ? '正在启动 AI 翻译…' : '一键 AI 自动翻译'} <ArrowRight size={16} /></button>
    </section>}
    {batch.current_stage === 'S5' && <section className="notice between"><div><strong>外发产物已生成，等待回传</strong><p>{noDeliveryImages ? '无待翻译图片，可直接点击上方 AI 自动翻译，或手动回传 game.xlsx。' : '输出文件位于 Runner 构建机，路径见下方阶段输出。'}</p></div>{!isTextOnly && <Link className="button" to={`/batches/${id}/triage`}>查看审核结果 <ArrowRight size={16} /></Link>}</section>}
    {(batch.current_stage === 'S5' || batch.current_stage === 'S6' && batch.status === 'FAILED') && <ReturnForm id={id} textOnly={isTextOnly || noDeliveryImages} onStart={() => { setSelected(null); void load(); }} />}
    {hasQA && <section className="notice between"><strong>回流质检、提交审批与交付</strong><Link className="button" to={`/batches/${id}/qa`}>质检与审批中心 <ArrowRight size={16} /></Link></section>}
    {batch.current_stage === 'S4' && batch.status === 'FAILED' && <Link className="button" to={`/batches/${id}/triage`}>检查审核结果 <ArrowRight size={16} /></Link>}
    {textTranslation && <TextTranslationPanel
      data={textTranslation}
      canRetranslate={isTextOnly && batch.status !== 'RUNNING'}
      busy={busy}
      autoCommit={autoCommitTrigger}
      onAutoCommitChange={setAutoCommitTrigger}
      onRetranslate={(mode) => void triggerAiTranslate(mode)}
    />}
    <section className="panel"><header className="panel-head"><div><p className="eyebrow">{stage}</p><h2>{stageLabel(stage, batch.workflow_type)}</h2></div><div className="actions">
      {runs.length > 1 && <select aria-label="执行记录" value={attempt} onChange={(event) => setAttempt(event.target.value)}><option value="">最新一次</option>{runs.map((item) => <option value={item.id} key={item.id}>第 {item.attempt} 次</option>)}</select>}
      {rerunnable && <button className="button" onClick={() => setConfirm('rerun')}><RotateCcw size={16} />从此节点重跑</button>}</div></header>
      <div className="panel-body">{stage === 'S0' && <dl className="version-list">{Object.entries(batch.version_ranges_json).map(([module, version]) => <div key={module}><dt>{module}</dt><dd>{version}</dd></div>)}</dl>}
      {run ? <><div className="between"><Status state={run.status} /><small className="muted">第 {run.attempt} 次执行</small></div>{run.error_message && <p className="notice error">{run.error_message}</p>}
        {stage === 'S3' && typeof run.output_payload.message === 'string' && <p>{run.output_payload.message}</p>}
        {['S1', 'S2', 'S4', 'S6', 'S8', 'S9', 'S10'].includes(stage) && run.log_path && <LiveLogs key={run.id} batch={id} run={run} onDone={() => { void load(); }} />}
        {stage === 'S5' && typeof run.output_payload.rejection_list === 'string' && <CopyText value={run.output_payload.rejection_list}>复制异常退回清单</CopyText>}
        <Outputs run={run} /></> : <p className="muted">此阶段尚未执行。</p>}</div>
    </section>
    {batch.summary_md && <DeliveryReport value={batch.summary_md} />}
    {confirm && <Modal title={confirm === 'approve' ? '确认执行导出计划' : `重跑 ${stage} · ${stageLabel(stage, batch.workflow_type)}`} close={() => setConfirm(null)}><form className="form-stack" onSubmit={(event) => { event.preventDefault(); void execute(); }}>
      {confirm === 'approve' ? <label>确认人<input required maxLength={80} value={person} onChange={(event) => setPerson(event.target.value)} /></label> : <p className="muted">新执行会保留此前记录和人工审核结果。重跑筛图时使用当前审核清单。</p>}
      {error && <p role="alert" className="notice error">{error}</p>}<div className="actions"><button type="button" className="button" disabled={busy} onClick={() => setConfirm(null)}>取消</button><button className="button primary" disabled={busy}>确认执行</button></div>
    </form></Modal>}
  </>;
}
