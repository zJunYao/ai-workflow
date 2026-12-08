import { ArrowRight, ChevronLeft, ChevronRight, GitCommitHorizontal, Plus, Sparkles } from 'lucide-react';
import { FormEvent, useEffect, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { api, Batch, PlanCard, Project, Revision } from '../api/client';
import { ActionCard } from '../components/ActionCard';
import { useWorkspace } from '../components/Layout';
import { stageNames } from '../components/PipelineStepper';
import { errorText, Modal, Status } from '../components/UI';

const batchDate = (date: string) => new Date(date).toLocaleString('zh-CN', { hour12: false });

const examples = ['导出主干最新 UI 图准备发翻译', '只导出 UISprite 最新改动'];

function AIPlanModal({ project, close }: { project: Project; close: () => void }) {
  const [prompt, setPrompt] = useState('');
  const [result, setResult] = useState<{ card: PlanCard; sequence: number } | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!prompt.trim() || busy) return;
    setBusy(true); setError(''); setResult(null);
    try {
      const card = await api.copilotPlan(project.id, prompt.trim());
      setResult({ card, sequence: Date.now() });
    } catch (err) { setError(errorText(err)); }
    finally { setBusy(false); }
  }

  return <Modal title="AI 推荐导出版本" close={close}>
    <div className="form-stack">
      <p className="muted">告诉 AI 本次需求，系统会自动结合上次批次与主干 SVN 日志推算版本区间，你核对后再启动。</p>
      <form className="form-stack" onSubmit={submit}>
        <div className="copilot-compose">
          <label><span className="sr-only">导出需求</span><input value={prompt} maxLength={2000} placeholder={examples[0]} onChange={(event) => setPrompt(event.target.value)} /></label>
          <button className="button primary" disabled={busy || !prompt.trim()}>{busy ? '正在推算…' : '生成建议'}</button>
        </div>
        <div className="copilot-shortcuts">
          {examples.map((text) => <button type="button" key={text} className="button small" disabled={busy} onClick={() => setPrompt(text)}>{text}</button>)}
        </div>
      </form>
      {error && <p className="notice error" role="alert">{error}</p>}
      {result && <ActionCard key={result.sequence} card={result.card} />}
    </div>
  </Modal>;
}

function BatchForm({ project }: { project: Project }) {
  const navigate = useNavigate();
  const [person, setPerson] = useState(() => localStorage.getItem('uet.reviewer') || '');
  const [versions, setVersions] = useState<Record<string, string>>({});
  const [logs, setLogs] = useState<Record<string, Revision[]>>({});
  const [waiting, setWaiting] = useState<Record<string, boolean>>({});
  const [logErrors, setLogErrors] = useState<Record<string, string>>({});
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [created, setCreated] = useState<{ id: string; cardId?: string; reviewer: string } | null>(null);

  async function scan(module: string) {
    setWaiting((previous) => ({ ...previous, [module]: true }));
    setLogErrors((previous) => ({ ...previous, [module]: '' }));
    try {
      setLogs((previous) => ({ ...previous, [module]: [] }));
      const entries = await api.svn(project.id, module);
      setLogs((previous) => ({ ...previous, [module]: entries }));
    } catch (err) { setLogErrors((previous) => ({ ...previous, [module]: errorText(err) })); }
    finally { setWaiting((previous) => ({ ...previous, [module]: false })); }
  }

  useEffect(() => { for (const module of project.export_modules_json) void scan(module.name); }, [project.id]);

  async function submit(event: FormEvent) {
    event.preventDefault();
    setError(''); setBusy(true);
    try {
      let pending = created;
      if (!pending) {
        const reviewer = person.trim();
        const ranges = Object.fromEntries(
          Object.entries(versions).filter(([, value]) => value.trim()).map(([name, value]) => [name, value.trim()]),
        );
        if (!Object.keys(ranges).length) throw new Error('请至少填写一个需要导出的图片模块版本区间。');
        const plan = await api.createBatch({
          project_id: project.id, created_by: reviewer, workflow_type: 'ART_ONLY', version_ranges_json: ranges,
        });
        pending = { id: plan.id, cardId: plan.approval_card?.id, reviewer };
        setCreated(pending);
        localStorage.setItem('uet.reviewer', reviewer);
      }
      if (pending.cardId) await api.approve(pending.id, pending.cardId, pending.reviewer);
      navigate(`/batches/${pending.id}`);
    } catch (err) { setError(errorText(err)); } finally { setBusy(false); }
  }

  return <form className="panel export-form form-stack" onSubmit={submit}>
      <p className="muted">为 <strong>{project.name}</strong> 导出增量 UI / 特效图片。只需填写本次有变动的模块（留空模块不导出）。</p>
      <label className="export-person">发起人<input required disabled={busy || !!created} maxLength={80} placeholder="例如 Yao" value={person} onChange={(event) => setPerson(event.target.value)} /></label>
        <p className="muted">支持单个版本（如 <code>419554</code>）、范围（<code>419500-419554</code>）或组合（<code>419500,419550-419554</code>）。</p>
      <div className="export-modules">
        {project.export_modules_json.map(({ name }) => <section className="subpanel" key={name}>
          <label>{name} 版本区间<input disabled={busy || !!created} placeholder="留空则不导出此模块" value={versions[name] || ''} onChange={(event) => setVersions({ ...versions, [name]: event.target.value })} /></label>
          <div className="between">
            <span className="muted">{waiting[name] ? '正在查询最新提交…' : logErrors[name] ? 'SVN 日志查询失败，可手动填入版本号。' : '最近 SVN 提交'}</span>
            <button type="button" className="button small" disabled={waiting[name]} onClick={() => void scan(name)}><GitCommitHorizontal size={15} />查询 SVN</button>
          </div>
          {logErrors[name] && <p className="inline-error">{logErrors[name]}</p>}
          {Boolean(logs[name]?.length) && <select aria-label={`选择 ${name} SVN 修订`} disabled={busy || !!created} value="" onChange={(event) => { if (event.target.value) setVersions({ ...versions, [name]: event.target.value }); }}>
            <option value="">选中一条以填入单个修订号</option>
            {logs[name].map((log) => <option value={log.rev} key={log.rev}>r{log.rev} · {log.author} · {log.message.replace(/\s+/g, ' ').slice(0, 100)}</option>)}
          </select>}
        </section>)}
      </div>
      {error && <div className="notice error" role="alert">{error}</div>}
      <div className="actions">
        <Link className="button" to={created ? `/batches/${created.id}` : '/workflows/art'}>{created ? '查看已创建批次' : '取消'}</Link>
        <button className="button primary" disabled={busy}>{busy ? '正在启动导出…' : created ? '重试启动导出' : '立即开始导出'} <ArrowRight size={16} /></button>
      </div>
    </form>;
}

export function ArtExportPage() {
  const { projectId, projects } = useWorkspace();
  const project = projects.find(({ id }) => id === projectId);
  const [aiPlanning, setAiPlanning] = useState(false);
  useEffect(() => setAiPlanning(false), [projectId]);
  return <>
    <header className="page-head"><div><p className="eyebrow">图片翻译</p><h1>发起图片导出</h1><p className="muted">选择本次要导出的模块和 SVN 版本区间。</p></div>
      <div className="actions"><Link className="button" to="/workflows/art">历史记录</Link>
        <button className="button" disabled={!project} onClick={() => setAiPlanning(true)}><Sparkles size={16} />AI 推荐版本</button></div></header>
    {project ? <BatchForm key={project.id} project={project} /> : <p className="notice">请先在系统设置中配置项目。</p>}
    {aiPlanning && project && <AIPlanModal key={project.id} project={project} close={() => setAiPlanning(false)} />}
  </>;
}

export function BatchListPage() {
  const { projectId, projects } = useWorkspace();
  const project = projects.find((row) => row.id === projectId);
  const [rows, setRows] = useState<Batch[] | null>(null);
  const [page, setPage] = useState(0);
  const [error, setError] = useState('');
  const [aiPlanning, setAiPlanning] = useState(false);

  useEffect(() => { setPage(0); setAiPlanning(false); setRows(null); }, [projectId]);
  useEffect(() => {
    let current = true;
    if (!projectId) return;
    const load = () => api.batches(projectId, page * 20).then((items) => {
      if (current) { setRows(items.filter((item) => item.workflow_type !== 'TEXT_ONLY')); setError(''); }
    }).catch((err) => { if (current) setError(errorText(err)); });
    void load(); const timer = window.setInterval(load, 5000);
    return () => { current = false; clearInterval(timer); };
  }, [projectId, page]);

  return <>
    <header className="page-head">
      <div>
        <p className="eyebrow">美术本地化</p>
        <h1>图片翻译</h1>
        <p className="muted">从主干按版本增量导出 UI / 特效图，经 AI 初筛、策划审图外发，回传后自动质检并回导打包。</p>
      </div>
      <div className="actions">
        <button className="button" disabled={!project} onClick={() => setAiPlanning(true)}><Sparkles size={16} />AI 推荐版本</button>
        {project && <Link className="button primary" to="/workflows/art/new"><Plus size={18} />新建图片翻译</Link>}
      </div>
    </header>
    {error && <p role="alert" className="notice error">{error}</p>}
    <section className="panel">
      <header className="panel-head"><h2>图片翻译记录</h2><span className="muted">{project?.name || '未选择项目'}</span></header>
      {!project ? <div className="empty">请先在系统设置中配置项目。</div>
        : !rows ? <div className="empty">正在加载…</div>
        : !rows.length ? <div className="empty">当前没有图片翻译记录{page === 0 ? '。点击右上角「新建图片翻译」开始导出。' : '。'}</div>
        : <div className="table-scroll"><table>
            <thead><tr><th>批次编号</th><th>当前进度</th><th>创建时间</th><th><span className="sr-only">操作</span></th></tr></thead>
            <tbody>{rows.map((row) => <tr key={row.id}>
              <td><Link className="identifier" to={`/batches/${row.id}`}>{row.batch_code}</Link><small className="muted">{row.created_by}</small></td>
              <td><Status state={row.status} /><small className="muted">{stageNames[Number(row.current_stage.slice(1))]}</small></td>
              <td>{batchDate(row.created_at)}</td>
              <td><Link className="button small" to={`/batches/${row.id}`}>进入处理 <ArrowRight size={14} /></Link></td>
            </tr>)}</tbody>
          </table></div>}
      {(page > 0 || (rows?.length ?? 0) >= 20) && <div className="pager">
        <button className="button small" disabled={page === 0} onClick={() => setPage(page - 1)}><ChevronLeft size={16} />上一页</button>
        <span>第 {page + 1} 页</span>
        <button className="button small" disabled={(rows?.length ?? 0) < 20} onClick={() => setPage(page + 1)}>下一页<ChevronRight size={16} /></button>
      </div>}
    </section>
    {aiPlanning && project && <AIPlanModal key={`ai-${project.id}`} project={project} close={() => setAiPlanning(false)} />}
  </>;
}
