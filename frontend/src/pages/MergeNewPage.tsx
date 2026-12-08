import { ArrowRight, Check, ChevronDown, GitCommitHorizontal } from 'lucide-react';
import { FormEvent, useEffect, useMemo, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { api, MergeModule, PriorityGroup } from '../api/client';
import { useWorkspace } from '../components/Layout';
import { errorText } from '../components/UI';

const groups: PriorityGroup[] = ['P1-A', 'P1-B', 'P2', 'P3'];
const groupNames: Record<PriorityGroup, string> = { 'P1-A': 'P1-A · UI 资源', 'P1-B': 'P1-B · 客户端资源与代码', P2: 'P2 · 配置与服务端', P3: 'P3 · 运维与工具' };

export function MergeNewPage() {
  const { projectId } = useWorkspace();
  return <MergeForm key={projectId} projectId={projectId} />;
}

function MergeForm({ projectId }: { projectId: string }) {
  const navigate = useNavigate();
  const [catalog, setCatalog] = useState<MergeModule[]>([]);
  const [selected, setSelected] = useState<Record<string, boolean>>({});
  const [versions, setVersions] = useState<Record<string, string>>({});
  const [title, setTitle] = useState('版本合并');
  const [person, setPerson] = useState(() => localStorage.getItem('uet.reviewer') || '');
  const [unified, setUnified] = useState('');
  const [open, setOpen] = useState<Record<string, boolean>>({ 'P1-A': true, 'P1-B': true, P2: true, P3: true });
  const [logs, setLogs] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => { api.mergeCatalog().then(setCatalog).catch((err) => setError(errorText(err))); }, []);
  const byGroup = useMemo(() => Object.fromEntries(groups.map((group) => [group, catalog.filter((row) => row.priority_group === group)])) as Record<PriorityGroup, MergeModule[]>, [catalog]);
  function toggleGroup(group: PriorityGroup) {
    const rows = byGroup[group] || [];
    const enabled = rows.every((row) => selected[row.module_name]);
    setSelected((old) => ({ ...old, ...Object.fromEntries(rows.map((row) => [row.module_name, !enabled])) }));
  }
  function applyUnified() { if (unified.trim()) setVersions((old) => ({ ...old, ...Object.fromEntries(catalog.filter((row) => selected[row.module_name]).map((row) => [row.module_name, unified.trim()])) })); }
  async function scan(row: MergeModule) {
    setLogs((old) => ({ ...old, [row.module_name]: '正在查询…' }));
    try { const result = await api.mergeSvnLog(projectId, row.module_name); setLogs((old) => ({ ...old, [row.module_name]: result.slice(0, 5).map((item) => `r${item.rev} · ${item.message}`).join('\n') || '暂无提交' })); }
    catch (err) { setLogs((old) => ({ ...old, [row.module_name]: errorText(err) })); }
  }
  async function submit(event: FormEvent) {
    event.preventDefault(); setError(''); setBusy(true);
    try {
      const modules = catalog.filter((row) => selected[row.module_name]);
      const missing = modules.filter((row) => !versions[row.module_name]?.trim());
      if (missing.length) throw new Error(`请填写这些模块的版本区间：${missing.map((row) => row.module_name).join('、')}。`);
      if (!modules.length || !title.trim() || !person.trim()) throw new Error('请填写任务名称和发起人，并至少选择一个模块。');
      const batch = await api.createMerge({ project_id: projectId, title: title.trim(), created_by: person.trim(),
        modules: modules.map((row) => ({ module_name: row.module_name, version_range: versions[row.module_name].trim() })) });
      localStorage.setItem('uet.reviewer', person.trim());
      navigate(`/workflows/merge/${batch.id}`);
    } catch (err) { setError(errorText(err)); } finally { setBusy(false); }
  }
  return <><header className="page-head"><div><p className="eyebrow">工作流 · 版本合并</p><h1>发起合并</h1><p className="muted">按 P1-A → P1-B → P2 → P3 的工程优先级创建模块合并批次。所有 Runner 写操作均需在详情页逐步确认。</p></div><Link className="button" to="/workflows/merge">合并记录</Link></header>
    <form className="panel form-stack merge-new-form" onSubmit={submit}><div className="form-grid"><label>任务名称<input required value={title} onChange={(event) => setTitle(event.target.value)} /></label><label>发起人<input required value={person} onChange={(event) => setPerson(event.target.value)} /></label></div>
      <div className="subpanel unified-version"><label>统一填充选中模块版本区间<input value={unified} placeholder="例如 417127-417774" onChange={(event) => setUnified(event.target.value)} /></label><button type="button" className="button small" onClick={applyUnified} disabled={!unified.trim()}>填充已选模块</button></div>
      {groups.map((group) => <section className="merge-group" key={group}><header className="between"><button type="button" className="merge-group-title" onClick={() => setOpen((old) => ({ ...old, [group]: !old[group] }))}><ChevronDown size={16} className={!open[group] ? 'collapsed' : ''} />{groupNames[group]} <span className="tag">{(byGroup[group] || []).filter((row) => selected[row.module_name]).length}/{(byGroup[group] || []).length}</span></button><button type="button" className="button small" onClick={() => toggleGroup(group)}><Check size={14} />整组选择</button></header>{open[group] && <div className="merge-catalog-grid">{(byGroup[group] || []).map((row) => <div className={`subpanel merge-module-card${selected[row.module_name] ? ' selected' : ''}`} key={row.module_name}><label className="check-label"><input type="checkbox" checked={!!selected[row.module_name]} onChange={(event) => setSelected({ ...selected, [row.module_name]: event.target.checked })} /><strong>{row.module_name}</strong><span className="tag">{row.priority_group}</span></label><input disabled={!selected[row.module_name]} value={versions[row.module_name] || ''} placeholder="版本区间" onChange={(event) => setVersions({ ...versions, [row.module_name]: event.target.value })} /><button type="button" className="link-button" onClick={() => void scan(row)}><GitCommitHorizontal size={14} />查 SVN 日志</button>{logs[row.module_name] && <small className="muted merge-log">{logs[row.module_name]}</small>}</div>)}</div>}</section>)}
      {error && <p className="notice error" role="alert">{error}</p>}<div className="actions"><Link className="button" to="/workflows/merge">取消</Link><button className="button primary" disabled={busy}>{busy ? '正在创建…' : '创建合并任务'}<ArrowRight size={16} /></button></div>
    </form></>;
}
