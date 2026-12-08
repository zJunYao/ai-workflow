import { AlertCircle, ArrowRight, CheckCircle2, Clock3, FileText, Image as ImageIcon, Inbox, Sparkles } from 'lucide-react';
import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { api, Batch } from '../api/client';
import { CopilotDrawer } from '../components/CopilotDrawer';
import { useWorkspace } from '../components/Layout';
import { stageLabel } from '../components/PipelineStepper';
import { errorText, Status } from '../components/UI';

const workflowLabel = (workflow: Batch['workflow_type']) => workflow === 'TEXT_ONLY' ? '文本翻译' : '图片翻译';
const businessStage = (batch: Batch) => stageLabel(batch.current_stage, batch.workflow_type) || '处理中';
const inboxTitle = (batch: Batch) => {
  if (batch.status === 'FAILED') return `${businessStage(batch)}失败`;
  if (batch.status === 'WAITING_EXTERNAL') return '等待外部回传';
  if (batch.current_stage === 'S3') return '待策划审图';
  if (batch.current_stage === 'S7') return '待质检审批';
  if (batch.current_stage === 'S9') return '待提交确认';
  return `${businessStage(batch)}待处理`;
};
const entryPath = (batch: Batch) => {
  if (batch.status === 'WAITING_APPROVAL' && batch.current_stage === 'S3') return `/batches/${batch.id}/triage`;
  if (batch.status === 'WAITING_APPROVAL' && ['S7', 'S9'].includes(batch.current_stage)) return `/batches/${batch.id}/qa`;
  return `/batches/${batch.id}`;
};

function WorkflowBadge({ batch }: { batch: Batch }) {
  const text = batch.workflow_type === 'TEXT_ONLY';
  return <span className="workflow-badge">{text ? <FileText size={13} aria-hidden="true" /> : <ImageIcon size={13} aria-hidden="true" />}{workflowLabel(batch.workflow_type)}</span>;
}

function InboxPanel({ rows }: { rows: Batch[] }) {
  const actionable = rows.filter((row) => ['WAITING_APPROVAL', 'FAILED', 'WAITING_EXTERNAL'].includes(row.status));
  return <section className="panel home-inbox"><header className="panel-head"><h2><Inbox size={17} aria-hidden="true" />待处理消息</h2><span className="muted">需要人工介入</span></header>
    {!actionable.length ? <div className="home-empty"><CheckCircle2 size={22} aria-hidden="true" /><span>当前暂无待处理审批或异常</span></div> : <div className="home-list">{actionable.map((batch) => <Link className="home-inbox-row" to={entryPath(batch)} key={batch.id}>
      <span className={`home-alert ${batch.status === 'FAILED' ? 'error' : batch.status === 'WAITING_EXTERNAL' ? 'info' : 'warning'}`}><AlertCircle size={17} aria-hidden="true" /></span><span className="home-row-main"><strong>{inboxTitle(batch)}</strong><small>{batch.batch_code} · {workflowLabel(batch.workflow_type)}</small></span><ArrowRight size={16} aria-hidden="true" />
    </Link>)}</div>}
  </section>;
}

function RecentPanel({ rows }: { rows: Batch[] }) {
  return <section className="panel home-recent"><header className="panel-head"><h2><Clock3 size={17} aria-hidden="true" />最近处理的任务</h2><span className="muted">最近 8 条</span></header>
    {!rows.length ? <div className="home-empty"><span>还没有任务记录。</span></div> : <div className="home-list">{rows.slice(0, 8).map((batch) => <Link className="home-recent-row" to={`/batches/${batch.id}`} key={batch.id}>
      <span className="home-row-main"><span className="home-row-title"><WorkflowBadge batch={batch} /><strong>{batch.batch_code}</strong></span><small>{businessStage(batch)} · 发起人：{batch.created_by}</small></span><span className="home-row-status"><Status state={batch.status} /><span className="home-task-entry">进入处理 <ArrowRight size={15} aria-hidden="true" /></span></span>
    </Link>)}</div>}
  </section>;
}

function HomeTasks({ projectId }: { projectId: string }) {
  const [rows, setRows] = useState<Batch[] | null>(null);
  const [error, setError] = useState('');
  const [refresh, setRefresh] = useState(0);

  useEffect(() => {
    let current = true;
    let timer: number | undefined;
    async function load() {
      try {
        const items = new Map<string, Batch>();
        const pageSize = 200;
        for (let offset = 0; current; offset += pageSize) {
          const page = await api.batches(projectId, offset, pageSize);
          for (const batch of page) items.set(batch.id, batch);
          if (page.length < pageSize) break;
        }
        if (current) {
          const byActivity = (batch: Batch) => Date.parse(batch.updated_at || batch.created_at);
          setRows([...items.values()].sort((a, b) => byActivity(b) - byActivity(a)));
          setError('');
        }
      } catch (err) {
        if (current) setError(errorText(err));
      } finally {
        if (current) timer = window.setTimeout(load, 12000);
      }
    }
    void load();
    return () => { current = false; window.clearTimeout(timer); };
  }, [projectId, refresh]);

  return <>
    {error && <div role="alert" className="notice error between"><span>任务加载失败：{error}</span><button type="button" className="button small" onClick={() => setRefresh((value) => value + 1)}>重试</button></div>}
    {rows ? <div className="home-support"><InboxPanel rows={rows} /><RecentPanel rows={rows} /></div>
      : !error && <p role="status" className="muted">正在加载待办与最近任务…</p>}
  </>;
}

export function HomePage() {
  const { projectId, projects } = useWorkspace();
  const project = projects.find((row) => row.id === projectId);

  return <div className="home-page">
    <header className="home-hero"><div><p className="eyebrow"><Sparkles size={15} aria-hidden="true" />AI 工作流指挥台</p><h1>今天要推进什么？</h1><p className="muted">用一句话发起图片或文本翻译、诊断图集、汇总周报，或用 AI 技能查询目录和 SVN 变动。</p></div><span className="home-project">{project?.name || projectId || '未选择项目'}</span></header>
    <section className="home-copilot panel" aria-labelledby="home-copilot-title"><header className="panel-head"><div><h2 id="home-copilot-title"><Sparkles size={17} aria-hidden="true" />AI 工作流对话</h2><p className="muted">技能检索只读；导出计划经你确认后才会启动。</p></div><span className="home-safe-badge">确认后执行</span></header>
      <CopilotDrawer key={projectId} projectId={project?.id || ''} embedded />
    </section>
    {project ? <HomeTasks key={project.id} projectId={project.id} /> : <p className="muted">选择项目后即可查看待办和最近任务。</p>}
  </div>;
}
