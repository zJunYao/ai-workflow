import { ArrowRight, ChevronLeft, ChevronRight, FileText, Plus, Sparkles } from 'lucide-react';
import { FormEvent, useEffect, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { api, Batch, Project, TranslateType, translateTypes } from '../api/client';
import { useWorkspace } from '../components/Layout';
import { stageLabel } from '../components/PipelineStepper';
import { errorText, Status } from '../components/UI';

const batchDate = (date: string) => new Date(date).toLocaleString('zh-CN', { hour12: false });
const DEFAULT_TEXT_TYPES: TranslateType[] = ['Lua', 'Server', 'ManagerTool', 'Center', 'Prefabs'];

function TextExportForm({ project }: { project: Project }) {
  const navigate = useNavigate();
  const [person, setPerson] = useState(() => localStorage.getItem('uet.reviewer') || '');
  const [autoTranslate, setAutoTranslate] = useState(true);
  const [autoCommit, setAutoCommit] = useState(true);
  const [selectedTypes, setSelectedTypes] = useState<TranslateType[]>(DEFAULT_TEXT_TYPES);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [created, setCreated] = useState<{ id: string; cardId?: string; reviewer: string } | null>(null);

  function toggleType(type: TranslateType, checked: boolean) {
    setSelectedTypes((prev) => {
      if (!checked) return prev.filter((item) => item !== type);
      const conflict = type === 'Prefabs' ? 'LayoutPrefabs' : type === 'LayoutPrefabs' ? 'Prefabs' : null;
      return [...prev.filter((item) => item !== conflict && item !== type), type];
    });
  }

  async function submit(event: FormEvent) {
    event.preventDefault();
    setError(''); setBusy(true);
    try {
      let pending = created;
      if (!pending) {
        const reviewer = person.trim();
        const plan = await api.createBatch({
          project_id: project.id,
          created_by: reviewer,
          workflow_type: 'TEXT_ONLY',
          version_ranges_json: {},
          auto_translate: autoTranslate,
          auto_commit_text: autoTranslate && autoCommit,
          translate_types_json: autoTranslate && autoCommit ? selectedTypes : [],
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
      <p className="muted">为 <strong>{project.name}</strong>（目标语言：<code>{project.target_lang}</code>）调用 TranslateTool 导出合并后的新增增量文本。</p>
      <label className="export-person">发起人<input required disabled={busy || !!created} maxLength={80} placeholder="例如 Yao" value={person} onChange={(e) => setPerson(e.target.value)} /></label>
      <section className="subpanel form-stack">
        <h2><Sparkles size={16} style={{ verticalAlign: '-3px', marginRight: 6 }} />AI 全自动增量文本翻译</h2>
        <label className="qa-check">
          <input type="checkbox" disabled={busy || !!created} checked={autoTranslate} onChange={(e) => setAutoTranslate(e.target.checked)} />
          <span>导出后自动用 AI 翻译新增未译文案（自动加载 <code>game.json</code> 术语表，严格校验占位符/富文本并重试修复）</span>
        </label>
        {autoTranslate && <>
          <label className="qa-check">
            <input type="checkbox" disabled={busy || !!created} checked={autoCommit} onChange={(e) => setAutoCommit(e.target.checked)} />
            <span>红线质检 0 阻断时，自动合表写入 <code>game.json</code>、执行 Unity 应用翻译并自动提交 SVN（有阻断则暂停待人工核对）</span>
          </label>
          {autoCommit && <fieldset disabled={busy || !!created}>
            <legend>自动应用翻译范围（TranslatePatterns）</legend>
            <div className="qa-grid">
              {translateTypes.map((type) => <label className="qa-check" key={type}>
                <input type="checkbox" checked={selectedTypes.includes(type)} onChange={(e) => toggleType(type, e.target.checked)} />
                {type}
              </label>)}
            </div>
            <p className="muted">若需仅合并 <code>game.json</code> 而不执行 Unity 应用翻译，可取消全部勾选。</p>
          </fieldset>}
        </>}
      </section>
      <div className="export-modules">
        <section className="subpanel"><h2>增量识别</h2><p className="muted">仅翻译本次新增的空白译文行，既有 <code>game.json</code> 历史译文零改动。</p></section>
        <section className="subpanel"><h2>红线守护</h2><p className="muted">逐条核对 <code>%s/%d/&#123;0&#125;</code>、<code>&lt;t:...&gt;/&lt;color&gt;</code>、换行与残余中文，异常自动重试。</p></section>
        <section className="subpanel"><h2>事后复核</h2><p className="muted">生成 <code>P0 / P1 / P2</code> 原文对照审查表，并保留增量 <code>game.xlsx</code> 随时可下载修改。</p></section>
      </div>
      {error && <div className="notice error" role="alert">{error}</div>}
      <div className="actions">
        <Link className="button" to={created ? `/batches/${created.id}` : '/workflows/text'}>{created ? '查看已创建批次' : '取消'}</Link>
        <button className="button primary" disabled={busy}>{busy ? '正在启动…' : created ? '重试启动' : autoTranslate ? '开始导出并 AI 自动翻译' : '仅导出增量文本'} <ArrowRight size={16} /></button>
      </div>
    </form>;
}

export function TextExportPage() {
  const { projectId, projects } = useWorkspace();
  const project = projects.find(({ id }) => id === projectId);
  return <>
    <header className="page-head"><div><p className="eyebrow">文本翻译</p><h1>发起文本翻译</h1>
      <p className="muted">基于分支已合并的最新版本导出增量文案，支持 AI 自动翻译、质检与一键应用提交。</p></div>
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
        <p className="muted">独立管理增量文案导出、AI 术语库自动翻译、红线质检与写回提交，不与图片排期互相阻塞。</p>
      </div>
      {project && <Link className="button primary" to="/workflows/text/new"><Plus size={18} />新建文本翻译</Link>}
    </header>
    {error && <p role="alert" className="notice error">{error}</p>}
    <section className="panel">
      <header className="panel-head"><h2><FileText size={17} style={{ verticalAlign: '-3px', marginRight: 6 }} />文本翻译记录</h2><span className="muted">{project?.name || '未选择项目'}</span></header>
      {!project ? <div className="empty">请先在系统设置中配置项目。</div>
        : !rows ? <div className="empty">正在加载…</div>
        : !rows.length ? <div className="empty">当前没有文本翻译记录。点击右上角「新建文本翻译」导出增量文案并自动翻译。</div>
        : <div className="table-scroll"><table>
            <thead><tr><th>批次编号</th><th>当前进度</th><th>模式</th><th>创建时间</th><th><span className="sr-only">操作</span></th></tr></thead>
            <tbody>{rows.map((row) => <tr key={row.id}>
              <td><Link className="identifier" to={`/batches/${row.id}`}>{row.batch_code}</Link><small className="muted">{row.created_by}</small></td>
              <td><Status state={row.status} /><small className="muted">{stageLabel(row.current_stage, row.workflow_type)}</small></td>
              <td><small className="muted">{row.auto_translate ? (row.auto_commit_text ? 'AI 全自动提交' : 'AI 自动翻译') : '人工外发回传'}</small></td>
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
