import { Edit3, Plus, Search, Trash2 } from 'lucide-react';
import { FormEvent, useEffect, useState } from 'react';
import { api, LedgerCategory, LedgerData, LedgerEntry, ledgerCategories } from '../api/client';
import { useWorkspace } from '../components/Layout';
import { errorText, Modal } from '../components/UI';

function LedgerForm({ projectId, current, close, saved }: { projectId: string; current: LedgerEntry | null; close: () => void; saved: () => void }) {
  const [data, setData] = useState<LedgerData>(() => ({
    project_id: projectId, file_path: current?.file_path ?? '', category: current?.category ?? 'OTHER',
    summary: current?.summary ?? '', related_rev: current?.related_rev ?? null,
    created_by: current?.created_by ?? localStorage.getItem('uet.reviewer') ?? '',
  }));
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  async function submit(event: FormEvent) { event.preventDefault(); setBusy(true); setError(''); try { if (!data.created_by.trim()) throw new Error('请填写记录人。'); await api.saveLedger({ ...data, created_by: data.created_by.trim() }, current?.id); saved(); } catch (err) { setError(errorText(err)); } finally { setBusy(false); } }
  return <Modal title={current ? '编辑渠道台账' : '新增渠道台账'} close={close}><form className="form-stack" onSubmit={submit}><label>文件路径<input required value={data.file_path} onChange={(event) => setData({ ...data, file_path: event.target.value })} /></label><label>分类<select value={data.category} onChange={(event) => setData({ ...data, category: event.target.value as LedgerCategory })}>{Object.entries(ledgerCategories).map(([value, label]) => <option value={value} key={value}>{label}</option>)}</select></label><label>定制说明<textarea required rows={4} value={data.summary} onChange={(event) => setData({ ...data, summary: event.target.value })} /></label><div className="form-grid"><label>关联版本<input type="number" min="1" value={data.related_rev || ''} onChange={(event) => setData({ ...data, related_rev: event.target.value ? Number(event.target.value) : null })} /></label><label>记录人<input required value={data.created_by} onChange={(event) => setData({ ...data, created_by: event.target.value })} /></label></div>{error && <p className="notice error">{error}</p>}<div className="actions"><button type="button" className="button" onClick={close}>取消</button><button className="button primary" disabled={busy}>{busy ? '保存中…' : '保存记录'}</button></div></form></Modal>;
}

export function ChannelLedgerPage() {
  const { projectId } = useWorkspace();
  return <LedgerWorkspace key={projectId} projectId={projectId} />;
}

function LedgerWorkspace({ projectId }: { projectId: string }) {
  const [rows, setRows] = useState<LedgerEntry[]>([]); const [category, setCategory] = useState<LedgerCategory | ''>(''); const [q, setQ] = useState(''); const [editing, setEditing] = useState<LedgerEntry | null | undefined>(); const [error, setError] = useState('');
  const load = () => api.ledger(projectId, category, q, 0, 200).then(setRows).catch((err) => setError(errorText(err))); useEffect(() => { void load(); }, [projectId, category]);
  async function remove(id: string) { if (!window.confirm('确定删除这条渠道定制记录吗？')) return; try { await api.deleteLedger(id); void load(); } catch (err) { setError(errorText(err)); } }
  return <><header className="page-head"><div><p className="eyebrow">工作流 · 版本合并</p><h1>渠道定制台账</h1><p className="muted">记录保留分支版本的文件、原因和关联修订，为后续冲突研判积累依据。</p></div><button className="button primary" onClick={() => setEditing(null)}><Plus size={17} />新增记录</button></header><section className="panel"><div className="filter-bar"><label>分类<select value={category} onChange={(event) => setCategory(event.target.value as LedgerCategory | '')}><option value="">全部分类</option>{Object.entries(ledgerCategories).map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></label><label className="ledger-search"><span>关键词</span><div className="search-input"><Search size={15} /><input value={q} onChange={(event) => setQ(event.target.value)} onKeyDown={(event) => { if (event.key === 'Enter') void load(); }} placeholder="文件路径或说明" /></div></label><button className="button small" onClick={() => void load()}>搜索</button></div>{error && <p className="notice error">{error}</p>}{!rows.length ? <div className="empty">当前没有渠道定制记录。</div> : <div className="table-scroll"><table><thead><tr><th>文件</th><th>分类</th><th>定制说明</th><th>关联版本</th><th>记录人</th><th /></tr></thead><tbody>{rows.map((row) => <tr key={row.id}><td className="mono">{row.file_path}</td><td><span className="tag">{ledgerCategories[row.category]}</span></td><td>{row.summary}</td><td>{row.related_rev ? `r${row.related_rev}` : '—'}</td><td>{row.created_by}</td><td><div className="actions compact"><button className="icon-button" aria-label="编辑" onClick={() => setEditing(row)}><Edit3 size={15} /></button><button className="icon-button" aria-label="删除" onClick={() => void remove(row.id)}><Trash2 size={15} /></button></div></td></tr>)}</tbody></table></div>}</section>{editing !== undefined && <LedgerForm projectId={projectId} current={editing} close={() => setEditing(undefined)} saved={() => { setEditing(undefined); void load(); }} />}</>;
}
