import { ArrowLeft, ShieldCheck } from 'lucide-react';
import { useEffect, useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { api, BuildOptions, QAAction, QAIssue, QAState, ReturnOptions, translateTypes } from '../api/client';
import { errorText, Modal, Status } from '../components/UI';

import { CopyText } from '../components/CopyText';

export function DeliveryReport({ value }: { value: string }) {
  const sections = value.split(/\n(?=## )/);
  return <section className="panel"><header className="panel-head"><h2>交付报告</h2><CopyText value={value}>复制周报</CopyText></header>
    <div className="panel-body qa-report">{sections.map((section, index) => {
      const [title, ...rows] = section.trim().split('\n');
      return <div key={index}><h3>{title.replace(/^#+\s*/, '')}</h3><ul>{rows.filter((row) => row.startsWith('- ')).map((row, i) =>
        <li key={i}>{row.slice(2).replace(/^`|`$/g, '')}</li>)}</ul></div>;
    })}</div></section>;
}

export function ReturnForm({ id, textOnly, onStart }: { id: string; textOnly: boolean; onStart: () => void }) {
  const [mode, setMode] = useState<ReturnOptions['mode']>('strict');
  const [update, setUpdate] = useState(false);
  const [excel, setExcel] = useState('');
  const [mask, setMask] = useState('');
  const [vlm, setVlm] = useState('default');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  return <section className="panel"><header className="panel-head"><h2>启动 S6 回流质检</h2></header>
    <form className="panel-body form-stack" onSubmit={async (event) => {
      event.preventDefault(); setBusy(true); setError('');
      try {
        await api.returnReady(id, { mode, svn_update_first: update, text_excel_path: excel.trim() || null,
          mask_lua_path: mask.trim() || null, run_vlm_qa: vlm === 'default' ? null : vlm === 'on' });
        onStart();
      } catch (err) { setError(errorText(err)); } finally { setBusy(false); }
    }}><div className="qa-grid">
      <label>回传模式<select value={mode} onChange={(event) => setMode(event.target.value as ReturnOptions['mode'])}>
        <option value="strict">全量严格校验</option><option value="partial">分批回传（未变更图留待下批）</option></select></label>
      <label>内网 VLM 视觉质检<select value={vlm} onChange={(event) => setVlm(event.target.value)}>
        <option value="default">跟随服务配置</option><option value="on">启用（需服务已开启 VLM）</option><option value="off">关闭</option></select></label>
      <label>game.xlsx 相对路径<input required={textOnly} placeholder="回传批次/game.xlsx" value={excel} onChange={(event) => setExcel(event.target.value)} /></label>
      <label>language_mask.lua 相对路径<input placeholder="可选，回传批次/language_mask.lua" value={mask} onChange={(event) => setMask(event.target.value)} /></label>
    </div><label className="qa-check"><input type="checkbox" checked={update} onChange={(event) => setUpdate(event.target.checked)} />校验前更新回传目录 SVN（仅图片批次）</label>
      <p className="muted">文本路径以服务配置的美术回传根为起点。</p>
      {error && <p role="alert" className="notice error">{error}</p>}
      <div className="actions"><button className="button primary" disabled={busy}><ShieldCheck size={16} />回传已就绪，开始质检</button></div>
    </form></section>;
}

const groups = [{ code: 'BLOCKER', title: '阻断' }, { code: 'WARNING', title: '警告' }, { code: 'INFO', title: '特效派单' }] as const;
const decisions: Record<QAAction, string> = {
  AUTO_FIX_AND_RECHECK: '一键自动修复并重跑', REJECT_TO_VENDOR: '退回合作方', APPROVE_AND_IMPORT: '通过并开始 S8 回导打包',
  APPROVE_COMMIT: '确认执行 SVN Commit', REVERT_AND_ABORT: '放弃本次回导并 Revert 工作区',
};

export function QAApprovalPage() {
  const { id = '' } = useParams();
  return <QAApproval key={id} id={id} />;
}

function QAApproval({ id }: { id: string }) {
  const [state, setState] = useState<QAState | null>(null);
  const [error, setError] = useState('');
  useEffect(() => {
    let active = true;
    const load = async () => {
      try { const next = await api.qa(id); if (active) setState(next); }
      catch (err) { if (active) setError(errorText(err)); }
    };
    void load();
    const interval = window.setInterval(load, 1600);
    return () => { active = false; window.clearInterval(interval); };
  }, [id]);
  if (!state) return <p role={error ? 'alert' : undefined}>{error || '正在加载质检与审批…'}</p>;
  return <><Link className="breadcrumb" to={`/batches/${id}`}><ArrowLeft size={16} />返回流水线</Link>
    <header className="page-head"><div><p className="eyebrow">{state.project_id} / {state.batch_code}</p><h1>质检与审批中心</h1></div><Status state={state.status} /></header>
    {error && <p role="alert" className="notice error">{error}</p>}
    <QAControls key={state.approval_card?.id || state.run?.id} state={state} refresh={async () => setState(await api.qa(id))} />
    {state.summary_md && <DeliveryReport value={state.summary_md} />}</>;
}

function QAControls({ state, refresh }: { state: QAState; refresh: () => Promise<void> }) {
  const { id, approval_card: card, run } = state;
  const scope = card?.payload_json;
  const files = scope?.files || [];
  const s7 = state.current_stage === 'S7' && card?.status === 'PENDING';
  const s9 = state.current_stage === 'S9' && card?.status === 'PENDING';
  const retryRollback = state.current_stage === 'S9' && run?.input_payload?.rollback === true;
  const [person, setPerson] = useState(() => localStorage.getItem('uet.reviewer') || '');
  const [message, setMessage] = useState(scope?.message || '');
  const [paths, setPaths] = useState(() => files.filter((file) => file.commit_allowed).map((file) => file.path));
  const [build, setBuild] = useState<BuildOptions>(() => ({
    build_target: null,
    run_atlas_rebuild: state.has_modules,
    run_bundle: state.has_modules,
    translate_types: state.translate_types_json || [],
    allow_dirty_workspace: state.workflow_type === 'TEXT_ONLY',
  }));
  const [confirm, setConfirm] = useState<QAAction | 'WAIVE' | 'RECOVER' | 'EXTERNAL' | null>(null);
  const [selectedIssue, setSelectedIssue] = useState<QAIssue | null>(null);
  const [preview, setPreview] = useState<QAIssue | null>(null);
  const [comment, setComment] = useState('');
  const [revision, setRevision] = useState('');
  const [manifestFile, setManifestFile] = useState<File | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const blockers = state.issues.filter((item) => item.severity === 'BLOCKER' && item.status === 'OPEN').length;
  function ask(action: typeof confirm) { setComment(''); setError(''); setConfirm(action); }
  async function submit(action: NonNullable<typeof confirm> | 'RESUME') {
    setError(''); setBusy(true);
    try {
      if (action === 'RECOVER' || action === 'RESUME') await api.resumeQA(id, action === 'RECOVER');
      else if (action === 'EXTERNAL') {
        if (!manifestFile || manifestFile.size > 64 * 1024) throw new Error('请选择验收包内不超过 64 KB 的 manifest.json。');
        let manifest: unknown;
        try { manifest = JSON.parse(await manifestFile.text()); }
        catch { throw new Error('验收清单不是有效的 JSON 文件。'); }
        await api.externalDelivery(id, { decided_by: person.trim(), revision: Number(revision.trim()), note: comment.trim(), manifest });
        localStorage.setItem('uet.reviewer', person.trim());
      }
      else if (card) {
        if (action === 'WAIVE' && selectedIssue) await api.waive(id, selectedIssue.id, card.id, person.trim(), comment.trim());
        else if (action !== 'WAIVE') await api.qaDecision(id, { card_id: card.id, action, decided_by: person.trim(),
          decision_comment: comment.trim(), ...(action === 'APPROVE_AND_IMPORT' && { build }),
          ...(action === 'APPROVE_COMMIT' && { paths, message: message.trim() }) });
        localStorage.setItem('uet.reviewer', person.trim());
      }
      setConfirm(null); await refresh();
    } catch (err) { setError(errorText(err)); } finally { setBusy(false); }
  }
  return <>
    {error && !confirm && <p role="alert" className="notice error">{error}</p>}
    {state.status === 'RUNNING' && <p className="notice">{state.current_stage} 正在执行。<Link to={`/batches/${id}`}>查看实时日志</Link></p>}
    {state.status === 'FAILED' && <div className="notice error" role="alert"><p>{run?.error_message}</p>
      {state.current_stage === 'S6' ? <Link to={`/batches/${id}`}>返回流水线重新发起质检</Link> :
        !run?.output_payload.terminal_failure ? <button className="button" disabled={busy} onClick={() => void submit('RESUME')}>续接原 Runner 任务</button> :
        state.current_stage === 'S8' || retryRollback ? <button className="button" disabled={busy} onClick={() => ask('RECOVER')}>
          {retryRollback ? '重试回滚' : '核对并回滚本次回导'}
        </button> : <span>请核对 Runner 作业和工作副本后再处理。</span>}
      {state.external_delivery_available && <div className="actions"><button className="button" disabled={busy} onClick={() => ask('EXTERNAL')}>登记外部补交付</button></div>}
    </div>}
    {state.current_stage === 'S5' && <section className="notice"><p>批次正在等待回传。<Link to={`/batches/${id}`}>返回流水线</Link></p>
      {state.rejection_list && <><pre>{state.rejection_list}</pre><CopyText value={state.rejection_list}>复制异常退回清单</CopyText></>}</section>}
    {(s7 || state.issues.length > 0 && !s9) && <section className="panel">
      <header className="panel-head"><h2>回传质检结果</h2><CopyText value={state.issue_list}>复制异常退回清单</CopyText></header>
      <div className="panel-body form-stack"><div className="qa-grid qa-stats">{groups.map((group) => <div className={`qa-stat ${group.code.toLowerCase()}`} key={group.code}>
        <strong>{state.issues.filter((issue) => issue.severity === group.code && issue.status === 'OPEN').length}</strong><span>{group.title}</span></div>)}</div>
      <p className="muted">校验图片 {state.checked} 张 · 待下批 {state.pending_next_batch.length} 张</p>
      {state.pending_next_batch.length > 0 && <details><summary>待下批回传清单</summary><ul>{state.pending_next_batch.map((item) => <li key={`${item.module}/${item.rel_path}`}>{item.module}/{item.rel_path}</li>)}</ul></details>}
      {groups.map((group) => { const issues = state.issues.filter((item) => item.severity === group.code); return issues.length > 0 && <section key={group.code} className="form-stack"><h3>{group.title}</h3>
        {issues.map((issue) => <article key={issue.id} className="qa-issue"><div className="between"><strong>{issue.title}</strong><small>{({ WAIVED: '已豁免', AUTO_FIXED: '已修复' } as Record<string, string>)[issue.status] || '待处理'}</small></div>
          <p>{issue.detail}</p><code>{issue.rule_code}</code>
          {issue.auto_fixable && issue.suggested_fix_json && <div className="qa-grid"><div><small>修复前</small><pre>{issue.suggested_fix_json.before}</pre></div><div><small>修复后</small><pre>{issue.suggested_fix_json.after}</pre></div></div>}
          <div className="actions">{issue.asset_item_id && <button className="button" onClick={() => setPreview(issue)}>预览回传图</button>}
            {s7 && issue.severity === 'WARNING' && issue.status === 'OPEN' && <button className="button" onClick={() => { setSelectedIssue(issue); ask('WAIVE'); }}>豁免</button>}</div>
        </article>)}</section>; })}
      {s7 && state.issues.some((issue) => issue.auto_fixable && issue.status === 'OPEN') && <div className="actions"><button className="button" onClick={() => ask('AUTO_FIX_AND_RECHECK')}>{decisions.AUTO_FIX_AND_RECHECK}</button></div>}
      </div></section>}
    {s7 && <section className="panel"><header className="panel-head"><h2>回导参数</h2></header><div className="panel-body form-stack">
      {!state.workspace_configured && <p className="notice error">当前项目未配置服务端回导工作区。</p>}
      {!state.has_modules && <p className="muted">无图片模块回导；将合并增量 Excel 到 <code>game.json</code>，并按下方勾选执行 Unity 文本应用。</p>}
      {state.has_modules && <><label>构建目标<select value={build.build_target || ''} onChange={(event) => setBuild({ ...build, build_target: event.target.value as BuildOptions['build_target'] || null })}>
        <option value="">Runner 默认</option>{['Win64', 'Android', 'iOS'].map((target) => <option key={target}>{target}</option>)}</select></label>
      <div className="qa-grid"><label className="qa-check"><input type="checkbox" checked={build.run_atlas_rebuild} onChange={(event) => setBuild({ ...build, run_atlas_rebuild: event.target.checked })} />重建图集</label>
        <label className="qa-check"><input type="checkbox" checked={build.run_bundle} onChange={(event) => setBuild({ ...build, run_bundle: event.target.checked })} />打包资源</label></div></>}
      <fieldset><legend>应用翻译类型（TRANSLATE_APPLY）</legend><div className="qa-grid">{translateTypes.map((type) => <label className="qa-check" key={type}><input type="checkbox" checked={build.translate_types.includes(type)} onChange={(event) => {
        const conflict = type === 'Prefabs' ? 'LayoutPrefabs' : type === 'LayoutPrefabs' ? 'Prefabs' : null;
        setBuild({ ...build, translate_types: event.target.checked ? [...build.translate_types.filter((v) => v !== conflict && v !== type), type] : build.translate_types.filter((value) => value !== type) });
      }} />{type}</label>)}</div></fieldset>
      <label className="qa-check"><input type="checkbox" checked={build.allow_dirty_workspace} onChange={(event) => setBuild({ ...build, allow_dirty_workspace: event.target.checked })} />允许工作区已有本地改动</label>
      <div className="actions"><button className="button danger" onClick={() => ask('REJECT_TO_VENDOR')}>{decisions.REJECT_TO_VENDOR}</button><button className="button primary" disabled={blockers > 0 || !state.workspace_configured} onClick={() => ask('APPROVE_AND_IMPORT')}>{decisions.APPROVE_AND_IMPORT}</button></div>
    </div></section>}
    {s9 && <section className="panel"><header className="panel-head"><h2>SVN 变更确认</h2></header><div className="panel-body form-stack">
      {scope?.backup_id && <p>回导备份：<code>{scope.backup_id}</code></p>}
      {!!scope?.skipped_not_in_branch?.length && <p className="notice error">分支缺少以下图片，已跳过：{scope.skipped_not_in_branch.join('、')}</p>}
      {!!scope?.skipped_over_limit?.length && <p className="notice error">以下图片超出体积限制，已跳过：{scope.skipped_over_limit.join('、')}</p>}
      {files.length ? <div className="qa-table"><table><thead><tr><th>纳入提交</th><th>状态</th><th>文件路径</th></tr></thead><tbody>{files.map((file) => <tr key={file.path}>
        <td><input type="checkbox" aria-label={`提交 ${file.path}`} disabled={!file.commit_allowed} checked={paths.includes(file.path)} onChange={(event) => setPaths(event.target.checked ? [...paths, file.path] : paths.filter((path) => path !== file.path))} /></td>
        <td>{file.status}</td><td><code>{file.path}</code>{!file.commit_allowed && <small className="muted"> · 不可提交</small>}</td>
      </tr>)}</tbody></table></div> : <p className="muted">没有 SVN 工作副本变更。</p>}
      <label>提交说明<textarea maxLength={10000} value={message} onChange={(event) => setMessage(event.target.value)} /></label>
      <div className="actions"><button className="button danger" onClick={() => ask('REVERT_AND_ABORT')}>{decisions.REVERT_AND_ABORT}</button>
        <button className="button primary" disabled={files.some((file) => file.commit_allowed) && (!paths.length || !message.trim())} onClick={() => ask('APPROVE_COMMIT')}>{paths.length ? decisions.APPROVE_COMMIT : '确认生成交付报告'}</button></div>
    </div></section>}
    {confirm && <Modal title={confirm === 'WAIVE' ? '豁免警告' : confirm === 'RECOVER' ? (retryRollback ? '重试回滚' : '回滚失败的回导') : confirm === 'EXTERNAL' ? '登记外部补交付' : decisions[confirm]} close={() => { if (!busy) setConfirm(null); }}>
      <form className="form-stack" onSubmit={(event) => { event.preventDefault(); void submit(confirm); }}>
        {confirm === 'APPROVE_COMMIT' && <p>确认后会提交勾选的 {paths.length} 个文件，并生成交付报告。</p>}
        {['REVERT_AND_ABORT', 'RECOVER'].includes(confirm) && <p>将按回导备份恢复文件并复查 SVN 状态，成功后回到 S7。</p>}
        {confirm === 'AUTO_FIX_AND_RECHECK' && <p>将备份词表并应用已列出的补丁，然后重新执行 S6。</p>}
        {confirm === 'EXTERNAL' && <>
          <p>请先完成验收与 SVN 提交。平台会核对已提交的新版图片和 Win64 产物，保留原回导、回滚记录。</p>
          <label>补交付 SVN 修订号<input required type="number" min={1} max={2147483647} value={revision} onChange={(event) => setRevision(event.target.value)} /></label>
          <label>验收清单（manifest.json）<input required type="file" accept=".json,application/json" onChange={(event) => setManifestFile(event.target.files?.[0] || null)} /></label>
          <label>验收说明<textarea required maxLength={2000} value={comment} onChange={(event) => setComment(event.target.value)} /></label>
        </>}
        {confirm !== 'RECOVER' && <label>审批人<input autoComplete="name" required maxLength={80} value={person} onChange={(event) => setPerson(event.target.value)} /></label>}
        {(confirm === 'WAIVE' || confirm === 'REJECT_TO_VENDOR') && <label>{confirm === 'WAIVE' ? '豁免原因' : '退回备注'}<textarea required maxLength={2000} value={comment} onChange={(event) => setComment(event.target.value)} /></label>}
        {error && <p role="alert" className="notice error">{error}</p>}<div className="actions"><button type="button" className="button" disabled={busy} onClick={() => setConfirm(null)}>取消</button><button className="button primary" disabled={busy || confirm !== 'RECOVER' && !person.trim()}>确认执行</button></div>
      </form></Modal>}
    {preview?.asset_item_id && <Modal title={preview.title} close={() => setPreview(null)}><p>{preview.detail}</p><div className="qa-preview"><img alt="回传图片" src={api.preview(id, preview.asset_item_id, false)} onError={(event) => { event.currentTarget.hidden = true; event.currentTarget.nextElementSibling?.removeAttribute('hidden'); }} /><p hidden>图片缺失或格式无效，无法预览。</p></div></Modal>}
  </>;
}
