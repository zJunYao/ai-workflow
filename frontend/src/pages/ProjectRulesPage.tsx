import { Pencil, Plus, Trash2 } from 'lucide-react';
import { FormEvent, useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { api, Rule, RuleData } from '../api/client';
import { useWorkspace } from '../components/Layout';
import { SkillsPanel } from '../components/SkillsPanel';
import { errorText, Modal } from '../components/UI';

const ruleNames: Record<RuleData['rule_type'], string> = { IMAGE_ALWAYS_KEEP: '始终保留图片', IMAGE_ALWAYS_DROP: '始终剔除图片', TEXT_EXCLUDE: '文本排除（预留）', QA_WHITELIST: '质检白名单（预留）' };
const modeNames: Record<RuleData['match_mode'], string> = { exact: '精确路径', glob: '通配符', regex: '正则表达式' };

function RuleForm({ rule, scope, close, saved }: { rule: Rule | null; scope: string; close: () => void; saved: () => void }) {
  const [values, setValues] = useState<RuleData>(() => rule ? {
    project_id: rule.project_id, rule_type: rule.rule_type, match_mode: rule.match_mode, pattern: rule.pattern, note: rule.note, enabled: rule.enabled,
  } : { project_id: scope, rule_type: 'IMAGE_ALWAYS_DROP', match_mode: 'glob', pattern: '', note: '', enabled: true });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  async function submit(event: FormEvent) {
    event.preventDefault(); setBusy(true); setError('');
    try { await api.saveRule(rule?.id ?? '', values); saved(); }
    catch (err) { setError(errorText(err)); } finally { setBusy(false); }
  }
  return <Modal title={rule ? '编辑规则' : '新增规则'} close={close}><form onSubmit={submit} className="form-stack">
    <p className="muted">适用范围：{scope === '_global' ? '所有项目' : scope}</p>
    <div className="form-grid"><label>规则类型<select value={values.rule_type} onChange={(event) => setValues({ ...values, rule_type: event.target.value as RuleData['rule_type'] })}>{Object.entries(ruleNames).map(([key, name]) => <option key={key} value={key}>{name}</option>)}</select></label>
      <label>匹配模式<select value={values.match_mode} onChange={(event) => setValues({ ...values, match_mode: event.target.value as RuleData['match_mode'] })}>{Object.entries(modeNames).map(([key, name]) => <option key={key} value={key}>{name}</option>)}</select></label></div>
    <label>匹配路径<input required maxLength={4096} value={values.pattern} placeholder="例如 main_ui/*.png" onChange={(event) => setValues({ ...values, pattern: event.target.value })} /></label>
    <label>备注<textarea rows={2} maxLength={2000} value={values.note} onChange={(event) => setValues({ ...values, note: event.target.value })} /></label>
    <label className="check-label"><input type="checkbox" checked={values.enabled} onChange={(event) => setValues({ ...values, enabled: event.target.checked })} />启用规则</label>
    {error && <p className="notice error" role="alert">{error}</p>}<div className="actions"><button type="button" className="button" onClick={close}>取消</button><button className="button primary" disabled={busy}>保存规则</button></div>
  </form></Modal>;
}

export function ProjectRulesPage() {
  const [tab, setTab] = useState<'rules' | 'skills'>('rules');
  const { projectId, projects } = useWorkspace();
  return <>
    <header className="page-head"><div><p className="eyebrow">工作区配置</p><h1>规则与技能库</h1>
      <p className="muted">维护审图路径规则，配置 AI 指挥台的目录检索技能。</p></div>
      <Link className="button" to="/system-settings">项目与工作区设置</Link></header>
    <div className="tabs library-tabs" role="group" aria-label="库类别">
      <button aria-pressed={tab === 'rules'} className={tab === 'rules' ? 'active' : ''} onClick={() => setTab('rules')}>路径规则</button>
      <button aria-pressed={tab === 'skills'} className={tab === 'skills' ? 'active' : ''} onClick={() => setTab('skills')}>AI 技能 (Skill)</button>
    </div>
    {tab === 'rules' ? <ProjectRulesPanel key={projectId} /> :
      <SkillsPanel key={projectId} project={projects.find(({ id }) => id === projectId)} />}
  </>;
}

function ProjectRulesPanel() {
  const { projectId } = useWorkspace();
  const [global, setGlobal] = useState(false);
  const scope = global ? '_global' : projectId;
  const [rules, setRules] = useState<Rule[] | null>(null);
  const [ruleForm, setRuleForm] = useState<'new' | Rule | null>(null);
  const [deleting, setDeleting] = useState<{ id: string; name: string } | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    let current = true;
    setRules(null); setError(''); setRuleForm(null);
    if (scope) api.rules(scope).then((rows) => { if (current) setRules(rows); }).catch((err) => current && setError(errorText(err)));
    return () => { current = false; };
  }, [scope, revision]);
  async function remove() {
    if (!deleting) return;
    setError(''); setBusy(true);
    try {
      await api.deleteRule(deleting.id); setRevision((n) => n + 1);
      setDeleting(null);
    } catch (err) { setError(errorText(err)); } finally { setBusy(false); }
  }
  return <>
    {error && !deleting && <p role="alert" className="notice error">{error}</p>}
    <section className="panel"><header className="panel-head"><div><h2>路径规则</h2><p className="muted">项目规则优先于公共规则。</p></div><button className="button" disabled={!scope} onClick={() => setRuleForm('new')}><Plus size={16} />新增规则</button></header>
      <div className="tabs"><button aria-pressed={!global} className={!global ? 'active' : ''} onClick={() => setGlobal(false)}>当前项目</button><button aria-pressed={global} className={global ? 'active' : ''} onClick={() => setGlobal(true)}>公共规则</button></div>
      {rules?.length ? <div className="table-scroll"><table><thead><tr><th>匹配模式 / 路径</th><th>规则</th><th>状态</th><th>操作</th></tr></thead><tbody>{rules.map((rule) => <tr key={rule.id}>
        <td><span className="identifier">{rule.pattern}</span><small className="muted">{modeNames[rule.match_mode]}{rule.note ? ` · ${rule.note}` : ''}</small></td><td>{ruleNames[rule.rule_type]}</td><td>{rule.enabled ? '已启用' : '已停用'}</td>
        <td><div className="actions"><button className="icon-button" aria-label={`编辑 ${rule.pattern}`} onClick={() => setRuleForm(rule)}><Pencil size={16} /></button><button className="icon-button" aria-label={`删除 ${rule.pattern}`} onClick={() => { setError(''); setDeleting({ id: rule.id, name: rule.pattern }); }}><Trash2 size={16} /></button></div></td>
      </tr>)}</tbody></table></div> : <div className="empty">{rules ? '此范围暂无规则。' : !scope ? '请先选择项目。' : error ? '规则加载失败。' : '正在加载规则…'}</div>}
    </section>
    {ruleForm && <RuleForm rule={ruleForm === 'new' ? null : ruleForm} scope={scope} close={() => setRuleForm(null)} saved={() => { setRuleForm(null); setRevision((n) => n + 1); }} />}
    {deleting && <Modal title="确认删除" close={() => setDeleting(null)}><div className="form-stack"><p>确定删除 {deleting.name}？</p>{error && <p role="alert" className="notice error">{error}</p>}<div className="actions"><button className="button" onClick={() => setDeleting(null)}>取消</button><button className="button drop" disabled={busy} onClick={() => void remove()}>删除</button></div></div></Modal>}
  </>;
}
