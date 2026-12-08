import { ArrowRight, GitMerge, Plus } from 'lucide-react';
import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { api, MergeBatch } from '../api/client';
import { useWorkspace } from '../components/Layout';
import { errorText, Status } from '../components/UI';

export function MergeListPage() {
  const { projectId } = useWorkspace(); const [rows, setRows] = useState<MergeBatch[] | null>(null); const [error, setError] = useState('');
  useEffect(() => { let live = true; const load = () => api.merges(projectId, 0, 50).then((data) => live && setRows(data)).catch((err) => live && setError(errorText(err))); void load(); const timer = window.setInterval(load, 5000); return () => { live = false; clearInterval(timer); }; }, [projectId]);
  return <><header className="page-head"><div><p className="eyebrow">工作流 · 版本合并</p><h1>合并记录</h1><p className="muted">追踪模块预演、冲突处理、精准提交与回退结果。</p></div><Link className="button primary" to="/workflows/merge/new"><Plus size={17} />发起合并</Link></header>{error && <p className="notice error">{error}</p>}<section className="panel"><header className="panel-head"><h2><GitMerge size={18} />当前项目合并批次</h2><span className="muted">{projectId}</span></header>{!rows ? <div className="empty">正在加载…</div> : !rows.length ? <div className="empty">还没有合并批次，先发起一次版本合并。</div> : <div className="table-scroll"><table><thead><tr><th>批次</th><th>状态</th><th>进度</th><th>创建时间</th><th /></tr></thead><tbody>{rows.map((row) => <tr key={row.id}><td><Link className="identifier" to={`/workflows/merge/${row.id}`}>{row.title}</Link><small className="muted">{row.created_by}</small></td><td><Status state={row.status} /></td><td>已提交 {row.committed_count}/{row.module_count} 个模块</td><td>{new Date(row.updated_at).toLocaleString('zh-CN', { hour12: false })}</td><td><Link className="button small" to={`/workflows/merge/${row.id}`}>进入工作台<ArrowRight size={14} /></Link></td></tr>)}</tbody></table></div>}</section></>;
}
