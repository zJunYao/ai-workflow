import { ArrowRight, ChevronDown, ChevronRight, FileText, GitCommitHorizontal, GitMerge, Image, Layers, ScanLine, ShieldCheck } from 'lucide-react';
import { useId, useRef, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { api, AtlasCard, CommitSummaryCard, CopilotCard, CreatedBatch, MergePlanCard, PlanCard, RuleData, Workflow } from '../api/client';
import { errorText } from './UI';

export const workflowNames: Record<Workflow, string> = { ART_ONLY: '仅美术', ART_AND_TEXT: '美术 + 文本', TEXT_ONLY: '仅文本' };
const workflowTitles: Record<Workflow, string> = { ART_ONLY: '图片翻译', ART_AND_TEXT: '图片 + 文本翻译', TEXT_ONLY: '文本翻译' };

function BatchPlan({ card }: { card: PlanCard }) {
  const navigate = useNavigate();
  const [workflow, setWorkflow] = useState(card.workflow_type);
  const [versions, setVersions] = useState(() => Object.fromEntries(card.modules.map((row) => [row.name, row.version_range])));
  const [person, setPerson] = useState(() => localStorage.getItem('uet.reviewer') || '');
  const [autoPackage, setAutoPackage] = useState(true);
  const autoPackageHint = useId();
  const [created, setCreated] = useState<CreatedBatch | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const submitting = useRef(false);
  const selected = Object.fromEntries(Object.entries(versions).map(([name, value]) => [name, value.trim()]).filter(([, value]) => value));
  const textOnly = workflow === 'TEXT_ONLY';
  const canExecute = Boolean(person.trim()) && (textOnly || Object.keys(selected).length > 0);
  const WorkflowIcon = textOnly ? FileText : Image;

  async function execute() {
    if (submitting.current || !canExecute) return;
    submitting.current = true;
    setBusy(true); setError('');
    let plan = created;
    try {
      if (!plan) {
        plan = await api.createBatch({ project_id: card.project_id, created_by: person.trim(), workflow_type: workflow,
          version_ranges_json: textOnly ? {} : selected, auto_package: !textOnly && autoPackage });
        setCreated(plan);
      }
      await api.approve(plan.id, plan.approval_card.id, plan.created_by);
      localStorage.setItem('uet.reviewer', plan.created_by);
      navigate(`/batches/${plan.id}`);
    } catch (err) {
      setError(plan ? `S0 计划已创建。${errorText(err)} 可进入流水线核对当前状态。` : errorText(err));
    } finally {
      setBusy(false);
      submitting.current = false;
    }
  }

  return <section className="panel action-card"><header className="panel-head"><h3><GitCommitHorizontal size={17} aria-hidden="true" />执行计划确认卡</h3><span className="workflow-badge"><WorkflowIcon size={14} aria-hidden="true" />{workflowTitles[workflow]}</span><span className="status">{card.project_id}</span></header>
    <div className="panel-body form-stack">
      {textOnly ? <p className="muted">确认后将调用 TranslateTool，按工程内 <code>versions.json</code> 导出增量 <code>game.xlsx</code>。</p> :
        <p className="muted">{card.reasoning}{card.degraded && '（确定性推算）'}</p>}
      <fieldset disabled={busy || Boolean(created)} className="form-stack">
        <div className="form-grid"><label>工作流<select value={workflow} onChange={(event) => setWorkflow(event.target.value as Workflow)}>
          {Object.entries(workflowTitles).filter(([value]) => value === 'TEXT_ONLY' || card.modules.length > 0 || value === card.workflow_type)
            .map(([value, label]) => <option value={value} key={value}>{label}</option>)}
        </select></label><label>发起人<input required maxLength={80} value={person} onChange={(event) => setPerson(event.target.value)} /></label></div>
        {workflow !== 'TEXT_ONLY' && <><p className="muted">版本留空表示不导出该模块；例如 419554 或 419554-419600。</p>
          {card.modules.map((row) => <div className="subpanel form-stack" key={row.name}>
            <label>{row.name} 版本区间<input value={versions[row.name] || ''} maxLength={4096} onChange={(event) => setVersions({ ...versions, [row.name]: event.target.value })} /></label>
            {row.recent_logs.length ? <details><summary>最近提交 · r{row.latest_rev}</summary><ul>{row.recent_logs.map((log) => <li key={log.rev}><button type="button" className="link-button" onClick={() => setVersions({ ...versions, [row.name]: String(log.rev) })}>r{log.rev}</button> · {log.author} · {log.message}</li>)}</ul></details> :
              <small className="muted">{row.log_unavailable ? 'SVN 日志暂不可用' : '没有可用的 SVN 日志'}</small>}
          </div>)}
          <label className="check-line"><input type="checkbox" checked={autoPackage} aria-describedby={autoPackageHint}
            onChange={(event) => setAutoPackage(event.target.checked)} />高置信度自动剔除并直接打包外发</label>
          <small className="muted" id={autoPackageHint}>勾选后跳过策划确认，保留疑难图和特效图，生成外发 ZIP。取消勾选可先人工审图。</small>
        </>}
      </fieldset>
      {error && <p className="notice error" role="alert">{error}</p>}
      <div className="actions">{created && <Link className="button" to={`/batches/${created.id}`}>查看流水线</Link>}
        <button type="button" className="button primary" onClick={() => void execute()} disabled={busy || !canExecute}>{busy ? '正在启动…' : created ? '重试启动' : '确认并立即执行'}<ArrowRight size={16} aria-hidden="true" /></button></div>
    </div></section>;
}

function MergePlan({ card }: { card: MergePlanCard }) {
  const navigate = useNavigate();
  const [versions, setVersions] = useState(() => Object.fromEntries(card.modules.map((row) => [row.module_name, row.version_range])));
  const [person, setPerson] = useState(() => localStorage.getItem('uet.reviewer') || '');
  const [title, setTitle] = useState(card.title || '主干版本合并');
  const [autoCommit, setAutoCommit] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  async function create() {
    if (!person.trim() || !Object.values(versions).some(Boolean) || busy) return;
    setBusy(true); setError('');
    try {
      const batch = await api.createMerge({ project_id: card.project_id, title: title.trim(), created_by: person.trim(), auto_run: true, auto_commit: autoCommit,
        modules: card.modules.filter((row) => versions[row.module_name]?.trim()).map((row) => ({ module_name: row.module_name, version_range: versions[row.module_name].trim() })) });
      localStorage.setItem('uet.reviewer', person.trim());
      navigate(`/workflows/merge/${batch.id}`);
    } catch (err) { setError(errorText(err)); } finally { setBusy(false); }
  }
  return <section className="panel action-card"><header className="panel-head"><h3><GitMerge size={17} aria-hidden="true" />CREATE_MERGE_PLAN · 版本合并确认</h3><span className="status">{card.project_id}</span></header>
    <div className="panel-body form-stack"><p className="muted">{card.reasoning}</p>
      <div className="form-grid"><label>合并任务名称<input value={title} maxLength={160} onChange={(event) => setTitle(event.target.value)} /></label>
        <label>发起人<input required value={person} maxLength={80} onChange={(event) => setPerson(event.target.value)} /></label></div>
      <div className="merge-card-modules">{card.modules.map((row) => <label className="subpanel" key={row.module_name}><span><strong>{row.module_name}</strong> <span className="tag">{row.priority_group}</span></span>
        <input value={versions[row.module_name] || ''} maxLength={4096} onChange={(event) => setVersions({ ...versions, [row.module_name]: event.target.value })} /></label>)}</div>
      <label className="check-line"><input type="checkbox" checked={autoCommit} disabled={busy}
        onChange={(event) => setAutoCommit(event.target.checked)} />AI 解决可自动处理的冲突后提交 SVN（事后按优先级复核，可单独回滚有误模块）</label>
      {error && <p className="notice error" role="alert">{error}</p>}
      <div className="actions"><button className="button primary" disabled={busy || !person.trim() || !Object.values(versions).some(Boolean)} onClick={() => void create()}>{busy ? '正在创建并启动…' : '确认创建并自动执行合并'}<ArrowRight size={16} /></button></div>
    </div></section>;
}

const percent = (ratio: number) => `${(ratio * 100).toFixed(1)}%`;
const number = (value: number) => value.toLocaleString('zh-CN');

function AtlasDiagnosis({ card }: { card: AtlasCard }) {
  return <section className="panel action-card"><header className="panel-head"><h3><ScanLine size={17} aria-hidden="true" />图集诊断 · {card.atlas_name}</h3><span className="status">{card.project_id}</span></header>
    <div className="panel-body"><div className="form-grid">
      <div className="subpanel"><h4>主干 · {card.trunk_exists ? `${card.trunk_count} 张` : '目录不存在'}</h4><strong>{percent(card.trunk_area_ratio)}</strong> <small>{number(card.trunk_total_area)} px²</small></div>
      <div className="subpanel"><h4>分支 · {card.branch_exists ? `${card.branch_count} 张` : '目录不存在'}</h4><strong>{percent(card.branch_area_ratio)}</strong> <small>{number(card.branch_total_area)} px²</small></div>
    </div><p className="muted">最大图集 {card.max_atlas_size} × {card.max_atlas_size}（{number(card.max_atlas_area)} px²）。占比按散图面积估算，不含打包间距。</p>
    <details><summary>分支多出的图片（{card.branch_only_files.length}）</summary><ul>{card.branch_only_files.map((path) => <li key={path}>{path}</li>)}</ul></details>
    <details><summary>分支尺寸变大的图片（{card.size_changed_files.length}）</summary><ul>{card.size_changed_files.map((row) =>
      <li key={row.rel_path}>{row.rel_path} · {row.trunk_width} × {row.trunk_height} → {row.width} × {row.height}</li>)}</ul></details>
    {(card.skipped.trunk.length > 0 || card.skipped.branch.length > 0) && <p className="notice">部分文件未能读取，统计未纳入它们（主干 {card.skipped.trunk.length}，分支 {card.skipped.branch.length}）。</p>}
    <div><h4>建议优先迁出的图片 · Top 5</h4>{card.top_move_candidates.length ? <div className="table-scroll"><table><thead><tr><th scope="col">文件</th><th scope="col">尺寸</th><th scope="col">占比</th></tr></thead>
      <tbody>{card.top_move_candidates.map((row) => <tr key={row.rel_path}><td>{row.rel_path}</td><td>{row.width} × {row.height}</td><td>{percent(row.ratio)}</td></tr>)}</tbody></table></div> : <p className="muted">没有候选图片。</p>}</div>
    <ol>{card.recommended_steps.map((step) => <li key={step}>{step}</li>)}</ol></div></section>;
}

const ruleLabels: Record<RuleData['rule_type'], string> = { IMAGE_ALWAYS_DROP: '图片始终剔除', IMAGE_ALWAYS_KEEP: '图片始终保留', TEXT_EXCLUDE: '文本排除', QA_WHITELIST: '质检白名单' };

function RuleDraft({ rule }: { rule: RuleData }) {
  const [state, setState] = useState<'idle' | 'saving' | 'saved'>('idle');
  const [error, setError] = useState('');
  return <section className="panel action-card"><header className="panel-head"><h3><ShieldCheck size={17} aria-hidden="true" />规则草稿</h3><span className="status">{rule.project_id}</span></header>
    <div className="panel-body"><p>{ruleLabels[rule.rule_type]} · {rule.match_mode} · {rule.enabled ? '启用' : '停用'}</p><code>{rule.pattern}</code>{rule.note && <p>{rule.note}</p>}
      {error && <p className="notice error" role="alert">{error}</p>}
      <div className="actions"><button className="button primary" disabled={state !== 'idle'} onClick={async () => {
        setState('saving'); setError('');
        try { await api.saveRule('', rule); setState('saved'); }
        catch (err) { setError(errorText(err)); setState('idle'); }
      }}>{state === 'saved' ? '已写入规则库' : state === 'saving' ? '正在写入…' : '一键写入规则库'}</button></div></div></section>;
}

function CommitSummaryBoard({ card }: { card: CommitSummaryCard }) {
  const firstActive = card.sections.find((s) => s.commit_count > 0)?.module_name ?? '';
  const [expanded, setExpanded] = useState<string>(firstActive);
  const active = card.sections.find((s) => s.module_name === expanded);

  return <section className="panel action-card">
    <header className="panel-head">
      <h3><Layers size={17} aria-hidden="true" />模块提交分段统计{card.keyword ? ` · “${card.keyword}”` : ''}</h3>
      <span className="status">{card.ai_filtered ? `AI 筛选命中 ${card.total_commits} 条（候选 ${card.candidate_commits ?? card.total_commits} 条）` : `共命中 ${card.total_commits} 条唯一提交`}</span>
    </header>
    <div className="panel-body form-stack">
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(145px, 1fr))', gap: '0.5rem' }}>
        {card.sections.map((sec) => {
          const isSelected = expanded === sec.module_name;
          const hasHits = sec.commit_count > 0;
          return <button key={sec.module_name} type="button" onClick={() => setExpanded(isSelected ? '' : sec.module_name)}
            style={{
              display: 'grid', gap: '0.2rem', textAlign: 'left', padding: '0.55rem 0.7rem', borderRadius: '0.5rem',
              border: `1px solid ${isSelected ? 'var(--accent)' : 'var(--line)'}`,
              background: isSelected ? 'var(--pale)' : hasHits ? '#fff' : '#f7f9fb',
              opacity: hasHits ? 1 : 0.6,
            }}>
            <span style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '0.3rem' }}>
              <strong style={{ fontSize: '0.92rem' }}>{sec.module_name}</strong>
              <span className="tag">{sec.priority_group}</span>
            </span>
            <span style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', fontSize: '0.84rem' }}>
              <span style={{ color: hasHits ? 'var(--accent-dark)' : 'var(--muted)', fontWeight: 700 }}>{sec.commit_count} 条</span>
              {hasHits && (isSelected ? <ChevronDown size={14} /> : <ChevronRight size={14} />)}
            </span>
            {sec.last_merged_rev && <small className="muted" style={{ fontSize: '0.72rem' }}>已合至 r{sec.last_merged_rev}</small>}
          </button>;
        })}
      </div>
      {active && active.commits.length > 0 && <div className="subpanel form-stack">
        <div className="between">
          <strong>{active.module_name}（{active.commit_count} 条）</strong>
          <small className="muted">版本区间：<code>{active.version_range}</code></small>
        </div>
        <div style={{ maxHeight: '220px', overflowY: 'auto', display: 'grid', gap: '0.4rem' }}>
          {active.commits.map((item) => <details key={`${active.module_name}-${item.rev}`} style={{ background: '#fff', padding: '0.45rem 0.6rem', borderRadius: '0.4rem', border: '1px solid var(--line)' }}>
            <summary style={{ cursor: 'pointer', fontSize: '0.86rem' }}>
              <strong>r{item.rev}</strong> · {item.author} · {item.message || '（无提交说明）'} <small className="muted">({item.changed_path_count} 个文件)</small>
            </summary>
            {item.changed_paths.length > 0 && <ul style={{ marginTop: '0.35rem', fontSize: '0.8rem' }}>
              {item.changed_paths.map((p) => <li key={`${p.action}:${p.path}`}><code>[{p.action}] {p.path}</code></li>)}
            </ul>}
          </details>)}
        </div>
      </div>}
    </div>
  </section>;
}

export function ActionCard({ card }: { card: CopilotCard }) {
  if (card.card_type === 'COMMIT_SUMMARY_BOARD') return <CommitSummaryBoard card={card} />;
  if (card.card_type === 'CREATE_BATCH_PLAN') return <BatchPlan card={card} />;
  if (card.card_type === 'CREATE_MERGE_PLAN') return <MergePlan card={card} />;
  if (card.card_type === 'ATLAS_DIAGNOSIS') return <AtlasDiagnosis card={card} />;
  if (card.card_type === 'SAVE_RULE_DRAFT') return <RuleDraft rule={card.rule} />;
  return null;
}
