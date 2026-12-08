import { ArrowRight, ChevronLeft, ChevronRight, FileText, Plus } from 'lucide-react';
import { FormEvent, useEffect, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { api, Batch, Project } from '../api/client';
import { useWorkspace } from '../components/Layout';
import { stageNames } from '../components/PipelineStepper';
import { errorText, Status } from '../components/UI';

const batchDate = (date: string) => new Date(date).toLocaleString('zh-CN', { hour12: false });

function TextExportForm({ project }: { project: Project }) {
  const navigate = useNavigate();
  const [person, setPerson] = useState(() => localStorage.getItem('uet.reviewer') || '');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [created, setCreated] = useState<{ id: string; cardId?: string; reviewer: string } | null>(null);

  async function submit(event: FormEvent) {
    event.preventDefault();
    setError(''); setBusy(true);
    try {
      let pending = created;
      if (!pending) {
        const reviewer = person.trim();
        const plan = await api.createBatch({
          project_id: project.id, created_by: reviewer, workflow_type: 'TEXT_ONLY', version_ranges_json: {},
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
      <p className="muted">为 <strong>{project.name}</strong> 调用 TranslateTool 导出增量文本，无需填写图片版本号。</p>
      <label className="export-person">发起人<input required disabled={busy || !!created} maxLength={80} placeholder="例如 Yao" value={person} onChange={(e) => setPerson(e.target.value)} /></label>
      <div className="export-modules">
        <section className="subpanel"><h2>版本来源</h2><p className="muted">沿用工程内的 <code>versions.json</code>。</p></section>
        <section className="subpanel"><h2>排除规则</h2><p className="muted">沿用工程内的 Exclude 规则。</p></section>
        <section className="subpanel"><h2>导出文件</h2><p className="muted">生成增量 <code>game.xlsx</code>，可在批次中查看进度。</p></section>
      </div>
      {error && <div className="notice error" role="alert">{error}</div>}
      <div className="actions">
        <Link className="button" to={created ? `/batches/${created.id}` : '/workflows/text'}>{created ? '查看已创建批次' : '取消'}</Link>
        <button className="button primary" disabled={busy}>{busy ? '正在启动导出…' : created ? '重试启动导出' : '立即开始导出'} <ArrowRight size={16} /></button>
      </div>
    </form>;
}

export function TextExportPage() {
  const { projectId, projects } = useWorkspace();
  const project = projects.find(({ id }) => id === projectId);
  return <>
    <header className="page-head"><div><p className="eyebrow">文本翻译</p><h1>发起文本导出</h1>
      <p className="muted">按工程规则导出本次需要送译的增量文案。</p></div>
      <Link className="button" to="/workflows/text">历史记录</Link></header>
    {project ? <TextExportForm key={project.id} project={project} /> : <p className="notice">请先在系统设置中配置项目。</p>}
  </>;
}

export function TextTranslationPage() {
  const { projectId, projects } = useWorkspace();
  const project = projects.find((row) => row.id === projectId);
  const [rows, setRows] = useState<Batch[] | null>(null);
  const [page, setPage] = useState(0);
  const [error, setError] = useState('');

  useEffect(() => { setPage(0); setRows(null); }, [projectId]);
  useEffect(() => {
    let current = true;
    if (!projectId) return;
    const load = () => api.batches(projectId, page * 20).then((items) => {
      if (current) { setRows(items.filter((item) => item.workflow_type === 'TEXT_ONLY')); setError(''); }
    }).catch((err) => { if (current) setError(errorText(err)); });
    void load(); const timer = window.setInterval(load, 5000);
    return () => { current = false; clearInterval(timer); };
  }, [projectId, page]);

  return <>
    <header className="page-head">
      <div>
        <p className="eyebrow">文本本地化</p>
        <h1>文本翻译</h1>
        <p className="muted">独立管理文案导出、回传红线质检（屏蔽词转义 / 占位符 / 富文本）与写回提交，不与图片排期互相阻塞。</p>
      </div>
      {project && <Link className="button primary" to="/workflows/text/new"><Plus size={18} />新建文本翻译</Link>}
    </header>
    {error && <p role="alert" className="notice error">{error}</p>}
    <section className="panel">
      <header className="panel-head"><h2><FileText size={17} style={{ verticalAlign: '-3px', marginRight: 6 }} />文本翻译记录</h2><span className="muted">{project?.name || '未选择项目'}</span></header>
      {!project ? <div className="empty">请先在系统设置中配置项目。</div>
        : !rows ? <div className="empty">正在加载…</div>
        : !rows.length ? <div className="empty">当前没有文本翻译记录。点击右上角「新建文本翻译」导出增量 game.xlsx。</div>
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
  </>;
}
