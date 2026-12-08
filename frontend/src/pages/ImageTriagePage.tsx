import { ArrowLeft, Check, ChevronLeft, ChevronRight, Maximize2, Moon, Sun, X } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import { api, Asset, Assets, BatchDetail, Bucket, Decision } from '../api/client';
import { useWorkspace } from '../components/Layout';
import { errorText, Modal, Status } from '../components/UI';

const buckets: { key: Bucket; label: string }[] = [
  { key: 'UNCERTAIN', label: '存疑待看' }, { key: 'NEED_TRANSLATE', label: 'AI 建议保留' }, { key: 'NO_TEXT_DROP', label: 'AI 建议剔除' },
];

function Preview({ batch, item, dark, full }: { batch: string; item: Asset; dark: boolean; full: boolean }) {
  const [broken, setBroken] = useState(false);
  return <span className={`picture ${dark ? 'dark' : 'checker'} ${full ? 'full' : ''}`}>
    {broken ? <span className="picture-error">{item.may_be_removed ? '图片可能已被筛除' : '暂时无法预览'}</span> :
      <img src={api.preview(batch, item.id, !full)} alt={item.rel_path} loading={full ? 'eager' : 'lazy'} onError={() => setBroken(true)} />}
  </span>;
}

function AssetCard({ batch, item, active, dark, editable, busy, select, open, change, remember }: {
  batch: string; item: Asset; active: boolean; dark: boolean; editable: boolean; busy: boolean; select: () => void;
  open: () => void; change: (decision?: Decision, text?: string, hint?: string) => Promise<boolean>; remember: () => void;
}) {
  const originalText = item.human_final_text ?? item.ai_text;
  const originalHint = item.highlight_hint ?? item.ai_highlight_hint;
  const [text, setText] = useState(originalText);
  const [hint, setHint] = useState(originalHint);
  useEffect(() => { setText(originalText); setHint(originalHint); }, [originalText, originalHint]);
  const opposite = (item.ai_category === 'NEED_TRANSLATE' && item.human_decision === 'DROP') ||
    (item.ai_category === 'NO_TEXT_DROP' && item.human_decision === 'KEEP');
  return <article className={`panel asset-card ${active ? 'asset-active' : ''}`} onFocus={select} onClick={select}>
    <button type="button" className="preview-button" aria-label={`查看大图 ${item.rel_path}`} onClick={open}>
      <Preview batch={batch} item={item} dark={dark} full={false} /><span className="zoom-icon"><Maximize2 size={16} /></span>
    </button>
    <div className="asset-body"><div className="between"><span className="tag">{item.module_name}</span><Status state={item.human_decision} /></div>
      <h3 title={item.rel_path}>{item.rel_path}</h3>
      <p className="muted">{item.width} × {item.height} · AI {Math.round(item.ai_confidence * 100)}%{item.is_effect_risk ? ' · 特效关联' : ''}</p>
      <p className="ai-reason">{item.ai_reason}</p><p className="ocr"><strong>OCR：</strong>{item.ocr_text || '无'}</p>
      <label>最终文案<textarea rows={2} maxLength={8000} value={text} disabled={!editable || busy} onChange={(event) => setText(event.target.value)} /></label>
      <label>高亮提示<input maxLength={8000} value={hint} disabled={!editable || busy} onChange={(event) => setHint(event.target.value)} /></label>
      <div className="actions compact"><button type="button" className="button small" disabled={!editable || busy || (text === originalText && hint === originalHint)} onClick={() => void change(undefined, text, hint)}>保存文案</button>
        <button type="button" className="button small keep" disabled={!editable || busy || item.may_be_removed} onClick={() => void change('KEEP', text, hint)}><Check size={15} />保留</button>
        <button type="button" className="button small drop" disabled={!editable || busy} onClick={() => void change('DROP', text, hint)}><X size={15} />剔除</button></div>
      {opposite && <button className="link-button" type="button" disabled={busy} onClick={remember}>记住此路径规则</button>}
    </div>
  </article>;
}

export function ImageTriagePage() {
  const { id = '' } = useParams();
  return <Triage key={id} id={id} />;
}

function Triage({ id }: { id: string }) {
  const { setProject } = useWorkspace();
  const navigate = useNavigate();
  const [batch, setBatch] = useState<BatchDetail | null>(null);
  const [data, setData] = useState<Assets | null>(null);
  const [bucket, setBucket] = useState<Bucket>('UNCERTAIN');
  const [module, setModule] = useState('');
  const [effects, setEffects] = useState(false);
  const [page, setPage] = useState(1);
  const [activeId, setActive] = useState('');
  const [dark, setDark] = useState(false);
  const [person, setPerson] = useState(() => localStorage.getItem('uet.reviewer') || '');
  const [zoom, setZoom] = useState(false);
  const [modal, setModal] = useState<'finish' | 'adopt' | Asset | null>(null);
  const [scope, setScope] = useState<'project' | 'global'>('project');
  const [note, setNote] = useState('');
  const [confirmPending, setConfirmPending] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [info, setInfo] = useState('');
  const [revision, setRevision] = useState(0);
  const cards = useRef<Record<string, HTMLDivElement | null>>({});
  const size = 12;
  useEffect(() => {
    let current = true;
    api.batch(id).then((row) => { if (current) { setBatch(row); setProject(row.project_id); } }).catch((err) => current && setError(errorText(err)));
    return () => { current = false; };
  }, [id, revision]);
  useEffect(() => {
    let current = true;
    api.assets(id, { bucket, module, effects_only: effects, page, size }).then((result) => {
      if (!current) return;
      if (!result.items.length && page > 1 && (page - 1) * size >= result.total) { setPage(Math.max(1, Math.ceil(result.total / size))); return; }
      setData(result); setActive((previous) => result.items.some((item) => item.id === previous) ? previous : result.items[0]?.id || '');
    }).catch((err) => { if (current) setError(errorText(err)); });
    return () => { current = false; };
  }, [id, bucket, module, effects, page, revision]);
  const active = data?.items.find((item) => item.id === activeId);
  const editable = batch?.current_stage === 'S3' && batch.status === 'WAITING_APPROVAL' ||
    batch?.current_stage === 'S4' && batch.status === 'FAILED' || batch?.status === 'WAITING_EXTERNAL' && !batch.stage_runs.some((run) => run.stage_key === 'S6');
  const canFinish = batch?.current_stage === 'S3' && !!batch.approval_card;
  function move(delta: number, scroll: boolean) {
    if (!data?.items.length) return;
    const index = data.items.findIndex((item) => item.id === activeId);
    const next = data.items[index + delta];
    if (next) { setActive(next.id); if (scroll) cards.current[next.id]?.scrollIntoView({ block: 'nearest' }); }
  }
  async function perform(action: () => Promise<void>) {
    setBusy(true); setError(''); setInfo('');
    try { await action(); return true; } catch (err) { setError(errorText(err)); return false; }
    finally { setBusy(false); }
  }
  function reviewer() {
    if (!person.trim()) throw new Error('请先填写审核人。');
    localStorage.setItem('uet.reviewer', person.trim());
    return person.trim();
  }
  async function change(item: Asset, decision?: Decision, text?: string, hint?: string) {
    return perform(async () => {
      const saved = await api.review(id, item.id, { reviewer: reviewer(), human_decision: decision, human_final_text: text, highlight_hint: hint });
      setData((previous) => previous && { ...previous, pending: previous.pending - Number(item.human_decision === 'PENDING') + Number(saved.human_decision === 'PENDING'),
        items: previous.items.map((row) => row.id === saved.id ? saved : row) });
      setInfo(decision === 'KEEP' ? '已标记保留。' : decision === 'DROP' ? '已标记剔除。' : '已保存文案。');
    });
  }
  useEffect(() => {
    const shortcuts = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.isComposing || event.altKey || event.ctrlKey || event.metaKey || modal || busy) return;
      if (event.target instanceof HTMLElement && event.target.closest('input,textarea,select,[contenteditable]')) return;
      if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') { event.preventDefault(); move(event.key === 'ArrowLeft' ? -1 : 1, !zoom); }
      if (!zoom && editable && active && !event.repeat) {
        const key = event.key.toLowerCase();
        if (key === 'd' || (key === 'k' && !active.may_be_removed)) { event.preventDefault(); void change(active, key === 'k' ? 'KEEP' : 'DROP'); }
      }
    };
    window.addEventListener('keydown', shortcuts);
    return () => window.removeEventListener('keydown', shortcuts);
  });
  function selectFilter(update: () => void) { update(); setPage(1); setData(null); setError(''); }
  async function confirm() {
    await perform(async () => {
      if (modal === 'finish' && batch?.approval_card) {
        await api.approve(id, batch.approval_card.id, reviewer(), confirmPending);
        navigate(`/batches/${id}`);
      } else if (modal === 'adopt' && bucket !== 'UNCERTAIN') {
        const result = await api.adopt(id, reviewer(), bucket, module, effects);
        setInfo(`已采纳 ${result.updated} 张图片的 AI 建议。`); setRevision((n) => n + 1);
      } else if (modal && typeof modal === 'object') {
        await api.remember(id, modal.id, scope, note); setInfo('已保存路径规则。');
      }
      setModal(null);
    });
  }

  if (!batch) return <p role={error ? 'alert' : undefined}>{error || '正在加载批次…'}</p>;
  return <><Link to={`/batches/${id}`} className="breadcrumb"><ArrowLeft size={16} />返回流水线</Link>
    <header className="page-head"><div><p className="eyebrow">S3 · 策划审图</p><h1>图文审核工作台</h1><p className="muted">{batch.project_id} / {batch.batch_code} · {data ? `待确认 ${data.pending} 张` : '正在加载图片'}</p></div>
      {canFinish && <button className="button primary" disabled={busy || !data} onClick={() => { setError(''); setConfirmPending(false); setModal('finish'); }}><Check size={18} />完成审图并执行 S4 滤图</button>}</header>
    <div className="panel triage-toolbar"><div className="tabs" aria-label="AI 分类">{buckets.map(({ key, label }) => <button key={key} type="button" className={bucket === key ? 'active' : ''} aria-pressed={bucket === key} onClick={() => { if (bucket !== key) selectFilter(() => setBucket(key)); }}>{label}<span>{data?.counts[key] ?? 0}</span></button>)}</div>
      <div className="filter-bar"><label>模块<select value={module} onChange={(event) => selectFilter(() => setModule(event.target.value))}><option value="">全部模块</option>{Object.keys(batch.version_ranges_json).map((name) => <option key={name}>{name}</option>)}</select></label>
        <label className="check-label"><input type="checkbox" checked={effects} onChange={(event) => selectFilter(() => setEffects(event.target.checked))} />仅看特效关联图</label>
        <button className="button" onClick={() => setDark(!dark)} aria-pressed={dark}>{dark ? <Sun size={16} /> : <Moon size={16} />}{dark ? '切换棋盘格' : '切换深色底'}</button>
        <label>审核人<input maxLength={80} value={person} placeholder="填写姓名" onChange={(event) => setPerson(event.target.value)} /></label>
      </div></div>
    <div className="between wrap"><p className="muted keyboard">快捷键：<kbd>K</kbd> 保留 <kbd>D</kbd> 剔除 <kbd>←</kbd><kbd>→</kbd> 切换图片</p>
      <button className="button" disabled={!editable || busy || bucket === 'UNCERTAIN' || !data?.total} onClick={() => { setError(''); setModal('adopt'); }}>本桶全部采纳 AI 建议</button></div>
    {error && !modal && <p role="alert" className="notice error">{error}</p>}{info && <p role="status" className="notice">{info}</p>}
    {!data ? !error && <p>正在加载图片…</p> : !data.items.length ? <div className="empty panel">当前分类没有符合条件的图片。</div> :
      <div className="asset-grid">{data.items.map((item) => <div key={item.id} ref={(node) => { cards.current[item.id] = node; }}>
        <AssetCard batch={id} item={item} active={activeId === item.id} dark={dark} editable={Boolean(editable)} busy={busy} select={() => setActive(item.id)}
          open={() => { setActive(item.id); setZoom(true); }} change={(...args) => change(item, ...args)} remember={() => { setScope('project'); setNote(''); setError(''); setModal(item); }} />
      </div>)}</div>}
    {data && data.total > size && <div className="pager"><button className="button" disabled={page === 1} onClick={() => { setData(null); setPage(page - 1); }}><ChevronLeft size={16} />上一页</button><span>{page} / {Math.ceil(data.total / size)}</span><button className="button" disabled={page * size >= data.total} onClick={() => { setData(null); setPage(page + 1); }}>下一页<ChevronRight size={16} /></button></div>}
    {zoom && active && <Modal title={active.rel_path} close={() => setZoom(false)}><Preview key={active.id} batch={id} item={active} dark={dark} full />
      <div className="pager"><button className="button" disabled={data?.items[0]?.id === active.id} onClick={() => move(-1, false)}><ChevronLeft size={16} />上一张</button>
        <button className="button" onClick={() => setDark(!dark)}>{dark ? '切换棋盘格' : '切换深色底'}</button><button className="button" disabled={data?.items.at(-1)?.id === active.id} onClick={() => move(1, false)}>下一张<ChevronRight size={16} /></button></div></Modal>}
    {modal && <Modal title={modal === 'finish' ? '确认筛图打包' : modal === 'adopt' ? '批量采纳 AI 建议' : '记住此路径规则'} close={() => setModal(null)}><form className="form-stack" onSubmit={(event) => { event.preventDefault(); void confirm(); }}>
      {modal === 'finish' ? <><p>Runner 将删除标记剔除的图片，并生成外发 Excel 与 ZIP。</p>{Boolean(data?.pending) && <label className="check-label"><input required type="checkbox" checked={confirmPending} onChange={(event) => setConfirmPending(event.target.checked)} />保留剩余 {data?.pending} 张未确认图片并继续</label>}</>
        : modal === 'adopt' ? <p>将按 AI 建议{bucket === 'NEED_TRANSLATE' ? '保留' : '剔除'}当前筛选条件下所有待确认图片，包括其他分页，保留已有人工决策。</p>
        : <><p className="identifier">{modal.rel_path}</p><label>适用范围<select value={scope} onChange={(event) => setScope(event.target.value as 'project' | 'global')}><option value="project">仅 {batch.project_id}</option><option value="global">所有项目</option></select></label><label>规则备注<input maxLength={2000} value={note} onChange={(event) => setNote(event.target.value)} /></label></>}
      {error && <p role="alert" className="notice error">{error}</p>}<div className="actions"><button type="button" className="button" disabled={busy} onClick={() => setModal(null)}>取消</button><button className="button primary" disabled={busy}>确认</button></div>
    </form></Modal>}
  </>;
}
