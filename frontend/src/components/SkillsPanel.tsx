import { Plus, Zap } from 'lucide-react';
import { FormEvent, useEffect, useState } from 'react';
import { api, Project, Skill, SkillData, SkillTest } from '../api/client';
import { errorText, Modal } from './UI';

const modes = { svn_log_verbose: 'SVN 变动文件检索', dir_scan: '本地目录扫描', both: 'SVN 检索 + 目录扫描' };
const sides = { trunk: '主干', branch: '分支', both: '主干与分支' };
const exampleName = 'HD 图片改动检索';
const blankSkill = (scope: string): SkillData => ({
  project_id: scope, name: '', description: '', trigger_keywords_json: [], target_dirs_json: [],
  repo_side: 'trunk', retrieval_mode: 'svn_log_verbose', instructions: '', allow_plan_card: false, enabled: true,
  retrieval_config_json: { limit: 50, path_filter: '', keyword: '', file_pattern: '*.png', max_results: 200, inspect_image_size: false },
});
const lines = (value: string) => value.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);

function SkillForm({ project, scope, skill, close, saved }: {
  project?: Project; scope: string; skill?: Skill; close: () => void; saved: () => void;
}) {
  const [values, setValues] = useState<SkillData>(() => {
    if (!skill) return blankSkill(scope);
    const { id, created_at, updated_at, ...data } = skill;
    return data;
  });
  const [directories, setDirectories] = useState(values.target_dirs_json.join('\n'));
  const [keywords, setKeywords] = useState(values.trigger_keywords_json.join('，'));
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const config = values.retrieval_config_json;
  const change = (data: Partial<SkillData>) => setValues((current) => ({ ...current, ...data }));
  const configure = (data: Partial<SkillData['retrieval_config_json']>) => change({ retrieval_config_json: { ...config, ...data } });

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (busy) return;
    setBusy(true); setError('');
    try {
      await api.saveSkill({ ...values, target_dirs_json: lines(directories),
        trigger_keywords_json: keywords.split(/[,，\n]+/).map((word) => word.trim()).filter(Boolean) }, skill?.id);
      saved();
    } catch (err) { setError(errorText(err)); }
    finally { setBusy(false); }
  }

  return <Modal title={skill ? '编辑 AI 技能' : '新增 AI 技能'} close={() => { if (!busy) close(); }}>
    <form className="form-stack" onSubmit={submit}>
      <fieldset className="subpanel form-stack"><legend>基础信息</legend>
        <label>技能名称<input required maxLength={120} value={values.name} onChange={(e) => change({ name: e.target.value })} /></label>
        <label>作用域<select value={values.project_id} onChange={(e) => change({ project_id: e.target.value })}>
          {project && <option value={project.id}>当前项目 · {project.name}</option>}<option value="_global">公共技能</option>
        </select></label>
        <label>用途说明<input maxLength={1000} value={values.description} onChange={(e) => change({ description: e.target.value })} /></label>
        <label>触发关键词<input value={keywords} placeholder="例如 HD，高清，HD图片" onChange={(e) => setKeywords(e.target.value)} /></label>
      </fieldset>
      <fieldset className="subpanel form-stack"><legend>目标文件夹</legend>
        <label>工作副本<select value={values.repo_side} onChange={(e) => change({ repo_side: e.target.value as SkillData['repo_side'] })}>
          {Object.entries(sides).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select></label>
        <label>相对路径（每行一个，最多 5 个）<textarea required rows={3} value={directories} onChange={(e) => setDirectories(e.target.value)} /></label>
        <div className="actions">{project?.export_modules_json.map(({ name, relative_path }) => <button key={name} type="button" className="button small"
          disabled={lines(directories).length >= 5 || lines(directories).includes(relative_path)}
          onClick={() => setDirectories([...lines(directories), relative_path].join('\n'))}>添加 {name}</button>)}</div>
      </fieldset>
      <fieldset className="subpanel form-stack"><legend>检索方式与过滤条件</legend>
        <label>检索方式<select value={values.retrieval_mode} onChange={(e) => change({ retrieval_mode: e.target.value as SkillData['retrieval_mode'] })}>
          {Object.entries(modes).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select></label>
        {values.retrieval_mode !== 'dir_scan' && <>
          <label>查询最近多少条 SVN 提交<input type="number" required min={1} max={200} value={config.limit || ''} onChange={(e) => configure({ limit: Number(e.target.value) })} /></label>
          <label>变动路径通配符<input maxLength={256} value={config.path_filter} placeholder="例如 *HD*" onChange={(e) => configure({ path_filter: e.target.value })} /></label>
          <label>日志关键词<input maxLength={256} value={config.keyword} placeholder="匹配提交说明或变动路径" onChange={(e) => configure({ keyword: e.target.value })} /></label>
        </>}
        {values.retrieval_mode !== 'svn_log_verbose' && <>
          <label>文件通配符<input required maxLength={512} value={config.file_pattern} onChange={(e) => configure({ file_pattern: e.target.value })} /></label>
          <label>每个目录最多返回的文件数<input type="number" required min={1} max={500} value={config.max_results || ''} onChange={(e) => configure({ max_results: Number(e.target.value) })} /></label>
          <label className="check-line"><input type="checkbox" checked={config.inspect_image_size} onChange={(e) => configure({ inspect_image_size: e.target.checked })} />读取 PNG 宽高</label>
        </>}
      </fieldset>
      <fieldset className="subpanel form-stack"><legend>怎么做</legend>
        <label>AI 分析指令<textarea rows={4} maxLength={4000} value={values.instructions} onChange={(e) => change({ instructions: e.target.value })} /></label>
        <label className="check-line"><input type="checkbox" checked={values.allow_plan_card} onChange={(e) => change({ allow_plan_card: e.target.checked })} />找到主干版本时附带图片翻译计划卡</label>
      </fieldset>
      {error && <p className="notice error" role="alert">{error}</p>}
      <div className="actions"><button type="button" className="button" disabled={busy} onClick={close}>取消</button><button className="button primary" disabled={busy}>{busy ? '正在保存…' : '保存技能'}</button></div>
    </form>
  </Modal>;
}

function Trial({ skill, projectId, close }: { skill: Skill; projectId: string; close: () => void }) {
  const [result, setResult] = useState<SkillTest | null>(null);
  const [error, setError] = useState('');
  useEffect(() => {
    let active = true;
    api.testSkill(skill.id, projectId).then((data) => { if (active) setResult(data); })
      .catch((err) => { if (active) setError(errorText(err)); });
    return () => { active = false; };
  }, [skill.id, projectId]);
  return <Modal title={`试运行检索 · ${skill.name}`} close={close}>
    <div className="form-stack">
      <p className="muted">按已保存的目录及过滤条件查询 SVN 和文件清单；每类最多显示 20 条样例。</p>
      {error ? <p className="notice error" role="alert">{error}</p> : !result ? <p role="status">正在检索…</p> : <>
        {result.successful_queries > 0 && <p><strong>{result.svn_commit_count}</strong> 条 SVN 提交 · <strong>{result.file_count}</strong> 个匹配文件</p>}
        {result.errors.length > 0 && <div className="notice error" role="alert"><strong>{result.successful_queries ? '部分目录查询失败' : '所有目录查询失败'}</strong>
          {result.errors.map(({ repo_side, target_dir, mode, message }, index) => <p key={index}>{sides[repo_side as keyof typeof sides]} / {target_dir}（{modes[mode as keyof typeof modes]}）：{message}</p>)}</div>}
        {result.commits.map((row) => <section key={`${row.repo_side}/${row.rev}`} className="subpanel form-stack">
          <h3>r{row.rev} · {sides[row.repo_side as keyof typeof sides]} · {row.author}</h3><p>{row.message}</p>
          {row.changed_paths.map(({ action, path }) => <code key={path}>{action} {path}</code>)}
          {row.changed_path_count > row.changed_paths.length && <p className="muted">另有 {row.changed_path_count - row.changed_paths.length} 条路径</p>}
        </section>)}
        {result.files.length > 0 && <div className="table-scroll"><table><thead><tr><th>工作副本 / 文件</th><th>大小</th><th>宽高</th><th>修改时间</th></tr></thead>
          <tbody>{result.files.map((row) => <tr key={`${row.repo_side}/${row.rel_path}`}><td>{sides[row.repo_side as keyof typeof sides]} / {row.rel_path}</td>
            <td>{row.size_bytes?.toLocaleString('zh-CN') ?? '—'} 字节</td><td>{row.width && row.height ? `${row.width}×${row.height}` : '—'}</td>
            <td>{row.mtime ? new Date(row.mtime).toLocaleString('zh-CN') : '—'}</td></tr>)}</tbody></table></div>}
      </>}
    </div>
  </Modal>;
}

export function SkillsPanel({ project }: { project?: Project }) {
  const [global, setGlobal] = useState(false);
  const scope = global ? '_global' : project?.id || '';
  const [rows, setRows] = useState<Skill[] | null>(null);
  const [editing, setEditing] = useState<Skill | 'new' | null>(null);
  const [trial, setTrial] = useState<Skill | null>(null);
  const [deleting, setDeleting] = useState<Skill | null>(null);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [busy, setBusy] = useState(false);
  const [revision, refresh] = useState(0);
  const sprite = project?.export_modules_json.find(({ name }) => name.toLowerCase() === 'uisprite');
  useEffect(() => {
    let active = true;
    setRows(null); setError('');
    if (scope) api.skills(scope, false).then((data) => { if (active) setRows(data); })
      .catch((err) => { if (active) setError(errorText(err)); });
    return () => { active = false; };
  }, [scope, revision]);

  async function mutate(action: () => Promise<unknown>, success: string, done?: () => void) {
    if (busy) return;
    setBusy(true); setError(''); setNotice('');
    try { await action(); done?.(); setNotice(success); refresh((n) => n + 1); }
    catch (err) { setError(errorText(err)); }
    finally { setBusy(false); }
  }

  function importExample() {
    if (!sprite || !scope) return;
    const data = blankSkill(scope);
    void mutate(() => api.saveSkill({ ...data, name: exampleName, description: '查询 UISprite 最近提交中路径包含 HD 的变动。',
      trigger_keywords_json: ['HD', '高清', 'HD图片'], target_dirs_json: [sprite.relative_path],
      retrieval_config_json: { ...data.retrieval_config_json, path_filter: '*HD*' },
      instructions: '按 SVN 版本从新到旧列出作者、提交说明和 HD 图片变动路径；仅报告数据中的实际变动。',
    }), `已导入「${exampleName}」。`);
  }

  return <section className="panel">
    <header className="panel-head"><div><h2>AI 技能</h2><p className="muted">设置检索目录、匹配条件及分析指令。</p></div>
      <div className="actions"><button className="button" disabled={!sprite || !rows || busy || rows.some(({ name }) => name === exampleName)} onClick={importExample} title={!sprite ? '当前项目未配置 UISprite 模块' : undefined}><Zap size={16} />一键导入「HD 图片改动检索」示例</button>
        <button className="button primary" disabled={!scope || busy} onClick={() => setEditing('new')}><Plus size={16} />新增 AI 技能</button></div>
    </header>
    <div className="tabs" role="group" aria-label="技能作用域">{[false, true].map((value) => <button key={String(value)} className={global === value ? 'active' : ''}
      disabled={busy} aria-pressed={global === value} onClick={() => { setGlobal(value); setNotice(''); }}>{value ? '公共技能' : '当前项目'}</button>)}</div>
    {error && !deleting && <p className="notice error" role="alert">{error} <button type="button" className="button small" onClick={() => refresh((n) => n + 1)}>刷新列表</button></p>}
    {notice && <p className="skill-feedback muted" role="status">{notice}</p>}
    {rows?.length ? <div className="skill-list">{rows.map((row) => <article className="subpanel skill-card" key={row.id}>
      <div className="form-stack"><div><h3>{row.name}</h3>{row.description && <p className="muted">{row.description}</p>}</div>
        <div className="skill-keywords">{row.trigger_keywords_json.length ? row.trigger_keywords_json.map((word, index) => <span className="pill" key={index}>{word}</span>) : <small className="muted">仅手动选择</small>}</div>
        <p className="muted">{sides[row.repo_side]} · {modes[row.retrieval_mode]}</p>
        <div>{row.target_dirs_json.map((dir) => <code className="skill-path" key={dir}>{dir}</code>)}</div>
      </div>
      <div className="form-stack skill-actions">
        <label className="check-line"><input type="checkbox" checked={row.enabled} disabled={busy} onChange={() => {
          const { id, created_at, updated_at, ...data } = row;
          void mutate(() => api.saveSkill({ ...data, enabled: !row.enabled }, id), row.enabled ? '技能已停用。' : '技能已启用。');
        }} />{row.enabled ? '已启用' : '已停用'}</label>
        <div className="actions"><button className="button small" disabled={!project || busy} onClick={() => setTrial(row)}>试运行检索</button>
          <button className="button small" disabled={busy} onClick={() => setEditing(row)}>编辑</button>
          <button className="button small" disabled={busy} onClick={() => { setError(''); setDeleting(row); }}>删除</button></div>
      </div>
    </article>)}</div> : <div className="empty">{!scope ? '请先选择项目。' : rows ? '此范围暂无技能。' : error ? '技能加载失败。' : '正在加载技能…'}</div>}
    {editing && <SkillForm project={project} scope={scope} skill={editing === 'new' ? undefined : editing} close={() => setEditing(null)} saved={() => { setEditing(null); refresh((n) => n + 1); }} />}
    {trial && project && <Trial skill={trial} projectId={project.id} close={() => setTrial(null)} />}
    {deleting && <Modal title="删除 AI 技能" close={() => { if (!busy) setDeleting(null); }}><div className="form-stack">
      <p>确定删除「{deleting.name}」？</p>{error && <p className="notice error" role="alert">{error}</p>}
      <div className="actions"><button className="button" disabled={busy} onClick={() => setDeleting(null)}>取消</button><button className="button drop" disabled={busy} onClick={() => void mutate(() => api.deleteSkill(deleting.id), '技能已删除。', () => setDeleting(null))}>删除技能</button></div>
    </div></Modal>}
  </section>;
}
