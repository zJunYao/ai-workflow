import { ChevronDown, FileText, GitBranch, GitMerge, House, Image as ImageIcon, Layers3, ListFilter, Settings2, Sparkles, Workflow } from 'lucide-react';
import { createContext, useContext, useEffect, useRef, useState } from 'react';
import { Link, NavLink, Outlet, useLocation, useMatch, useNavigate } from 'react-router-dom';
import { api, BatchDetail, Health, Project, Stage } from '../api/client';
import { CopilotDrawer } from './CopilotDrawer';

const Workspace = createContext({ projects: [] as Project[], projectId: '', setProject: (_id: string) => {}, reload: () => {},
  setCopilotStage: (_value: { id: string; stage: Stage } | null) => {} });
export const useWorkspace = () => useContext(Workspace);

export function Layout() {
  const navigate = useNavigate();
  const location = useLocation();
  const batchId = useMatch('/batches/:id/*')?.params.id;
  const [projects, setProjects] = useState<Project[]>([]);
  const [projectId, setId] = useState(() => localStorage.getItem('uet.project') || 'f8tw');
  const [health, setHealth] = useState<Health | null>(null);
  const [error, setError] = useState('');
  const [revision, setRevision] = useState(0);
  const [copilotOpen, setCopilotOpen] = useState(false);
  const [workflowsOpen, setWorkflowsOpen] = useState(true);
  const [workflow, setWorkflow] = useState<'merge' | 'art' | 'text' | null>('art');
  useEffect(() => {
    const match = /^\/workflows\/(merge|art|text)(?:\/|$)/.exec(location.pathname);
    if (match) {
      setWorkflow(match[1] as 'merge' | 'art' | 'text');
      setWorkflowsOpen(true);
    }
  }, [location.pathname]);
  const home = location.pathname === '/';
  const [batch, setBatch] = useState<BatchDetail | null>(null);
  const [copilotStage, setCopilotStage] = useState<{ id: string; stage: Stage } | null>(null);
  const copilotToggle = useRef<HTMLButtonElement>(null);
  function setProject(id: string) { setId(id); localStorage.setItem('uet.project', id); }
  useEffect(() => {
    let current = true;
    api.projects().then((rows) => {
      if (!current) return;
      setProjects(rows); setError('');
      setId((id) => rows.some((row) => row.id === id) ? id : rows[0]?.id || '');
    }).catch((err: Error) => current && setError(err.message));
    return () => { current = false; };
  }, [revision]);
  useEffect(() => {
    setHealth(null);
    if (!projectId) return;
    let current = true;
    const load = () => api.health(projectId).then((result) => current && setHealth(result)).catch(() => {
      if (current) setHealth({ online: false, status: 'offline', project: null });
    });
    void load();
    const timer = window.setInterval(load, 12000);
    return () => { current = false; clearInterval(timer); };
  }, [projectId]);
  useEffect(() => {
    if (!copilotOpen || !batchId) return;
    let current = true;
    const load = () => api.batch(batchId).then((result) => { if (current) setBatch(result); })
      .catch(() => { if (current) setBatch(null); });
    void load();
    const timer = window.setInterval(load, 2500);
    return () => { current = false; window.clearInterval(timer); };
  }, [copilotOpen, batchId]);
  const activeBatch = batchId && batch?.id === batchId ? batch : null;
  const contextProject = batchId ? activeBatch?.project_id || '' : projectId;
  const contextStage = copilotStage?.id === batchId && location.pathname === `/batches/${batchId}` ? copilotStage?.stage : activeBatch?.current_stage;
  const locks = health?.project;
  const busy = locks && (locks.trunk_locked || locks.branch_locked || locks.art_export_locked);
  const label = !health ? '检测 Runner…' : !health.online ? 'Runner 离线' : !locks ? 'Runner 在线 · 项目未配置' : busy ? 'Runner 在线 · 工作区占用' : health.status === 'ok' ? 'Runner 在线' : 'Runner 在线 · 工具异常';
  return <Workspace.Provider value={{ projects, projectId, setProject, reload: () => setRevision((n) => n + 1), setCopilotStage }}>
    <div className="workspace">
      <aside className="sidebar"><Link to="/" className="brand"><span className="brand-mark"><Layers3 size={22} /></span><span>海外发行工作台<small>UET 工作流平台</small></span></Link>
        <div className="nav-label">工作区</div>
        <nav aria-label="工作区">
          <NavLink to="/" end><House size={17} />首页</NavLink>
          <div className="nav-group">
            <button type="button" className="nav-group-title" aria-expanded={workflowsOpen} aria-controls="workflow-nav"
              onClick={() => setWorkflowsOpen((open) => !open)}><Workflow size={17} />工作流<ChevronDown size={15} className="nav-chevron" /></button>
            <div id="workflow-nav" className="nav-submenu" hidden={!workflowsOpen}>
                {([{ id: 'merge', label: '版本合并', Icon: GitMerge }, { id: 'art', label: '图片翻译', Icon: ImageIcon }, { id: 'text', label: '文本翻译', Icon: FileText }] as const).map(({ id, label, Icon }) =>
                 <div className="nav-level" key={id}>
                   <button type="button" className="nav-group-title" aria-expanded={workflow === id} aria-controls={`workflow-${id}`}
                     onClick={() => setWorkflow((current) => current === id ? null : id)}><Icon size={15} />{label}<ChevronDown size={14} className="nav-chevron" /></button>
                   <div className="nav-submenu" id={`workflow-${id}`} hidden={workflow !== id}>
                      <NavLink to={`/workflows/${id}/new`} end>{id === 'merge' ? '发起合并' : '发起导出'}</NavLink>
                      <NavLink to={`/workflows/${id}`} end>{id === 'merge' ? '合并记录' : '历史记录'}</NavLink>
                      {id === 'merge' && <NavLink to="/workflows/merge/ledger" end>渠道定制台账</NavLink>}
                   </div>
                 </div>)}
            </div>
          </div>
           <NavLink to="/settings"><ListFilter size={17} />规则与技能库</NavLink>
          <NavLink to="/system-settings"><Settings2 size={17} />系统设置</NavLink>
        </nav>
        <div className="sidebar-foot"><span className="dot" /> M4 · 图文本地化</div>
      </aside>
      <div className="workspace-main"><header className="topbar"><label className="project-select"><GitBranch size={16} /><span className="sr-only">切换项目</span>
        <select value={projectId} onChange={(event) => {
           setProject(event.target.value);
           if (location.pathname.startsWith('/batches/')) navigate('/');
           if (/^\/workflows\/merge\/[a-f0-9]{32}$/.test(location.pathname)) navigate('/workflows/merge');
        }}>{projects.length === 0 && <option value={projectId}>暂无项目</option>}{projects.map((project) => <option key={project.id} value={project.id}>{project.name} ({project.id})</option>)}</select>
      </label><div className="topbar-actions"><span className={`runner-state ${health?.online && locks && health.status === 'ok' && !busy ? 'online' : ''}`} title={label}><span className="dot" />{label}</span>
       {!home && <button ref={copilotToggle} className={`button ${copilotOpen ? 'copilot-active' : ''}`} type="button" aria-expanded={copilotOpen}
         aria-controls={copilotOpen ? 'copilot-drawer' : undefined} onClick={() => setCopilotOpen(!copilotOpen)}><Sparkles size={16} aria-hidden="true" />AI 副驾驶</button>}<Link to="/system-settings" className="button"><Settings2 size={16} aria-hidden="true" />设置</Link></div></header>
       <div className={`workspace-body${copilotOpen && !home ? ' with-copilot' : ''}`}>
        <main className="content">{error && <p role="alert" className="notice error">{error} <button onClick={() => setRevision((n) => n + 1)}>重试</button></p>}<Outlet /></main>
         {copilotOpen && !home && <CopilotDrawer key={`${contextProject}/${batchId || ''}`} projectId={contextProject} batchId={batchId}
          batchCode={activeBatch?.batch_code} stage={contextStage} close={() => { setCopilotOpen(false); copilotToggle.current?.focus(); }} />}
      </div></div>
    </div>
  </Workspace.Provider>;
}
