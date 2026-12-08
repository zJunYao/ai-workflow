import { Send, Sparkles, X } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import { api, ChatLine, ChatReply, CopilotCard, Skill, Stage } from '../api/client';
import { ActionCard } from './ActionCard';
import { CopyText } from './CopyText';
import { errorText } from './UI';

interface Turn extends ChatLine { cards?: CopilotCard[]; tools?: ChatReply['tools_used']; report?: boolean }
const toolNames: Record<string, string> = {
  batch_get_context: '批次上下文', rules_list_active: '生效规则', svn_query_recent_logs: 'SVN 日志',
  atlas_diagnose_overflow: '图集扫描', propose_batch_plan: '生成待确认计划', generate_weekly_report: '汇总周报',
};

// 只渲染文字与 Markdown 的基础格式；模型不能生成 HTML、外链或按钮。
function Markdown({ text }: { text: string }) {
  const lines = text.split('\n');
  const content = [];
  const cells = (line: string) => line.trim().slice(1, -1).split('|').map((cell) => cell.trim());
  const isRow = (line = '') => /^\s*\|.*\|\s*$/.test(line);
  for (let index = 0; index < lines.length; index++) {
    const line = lines[index];
    if (isRow(line) && isRow(lines[index + 1]) && cells(lines[index + 1]).every((cell) => /^:?-{3,}:?$/.test(cell))) {
      const headers = cells(line);
      const rows = [];
      const start = index;
      index += 2;
      while (isRow(lines[index])) rows.push(cells(lines[index++]));
      index--;
      content.push(<div key={start} className="table-scroll" tabIndex={0} aria-label="检索结果表格"><table><thead><tr>
        {headers.map((header, i) => <th key={i}>{header}</th>)}
      </tr></thead><tbody>{rows.map((row, i) => <tr key={i}>{row.map((cell, j) => <td key={j}>{cell}</td>)}</tr>)}</tbody></table></div>);
      continue;
    }
    content.push(renderLine(line, index));
  }
  return <div className="copilot-markdown">{content}</div>;
  function renderLine(line: string, index: number) {
    if (!line.trim()) return <div className="copilot-gap" key={index} />;
    if (/^#+\s/.test(line)) return <h4 key={index}>{line.replace(/^#+\s+/, '')}</h4>;
    const content = line.split(/(\*\*[^*]+\*\*|`[^`]+`)/g).map((part, i) => part.startsWith('**') && part.endsWith('**') ?
      <strong key={i}>{part.slice(2, -2)}</strong> : part.startsWith('`') && part.endsWith('`') && part.length > 1 ? <code key={i}>{part.slice(1, -1)}</code> : part);
    return <div key={index}>{content}</div>;
  }
}

export function CopilotDrawer({ projectId, batchId, batchCode, stage, close, embedded = false }: {
  projectId: string; batchId?: string; batchCode?: string; stage?: Stage; close?: () => void; embedded?: boolean;
}) {
  const [turns, setTurns] = useState<Turn[]>([]);
  const [message, setMessage] = useState('');
  const [showAtlas, setShowAtlas] = useState(false);
  const [atlas, setAtlas] = useState('');
  const [busy, setBusy] = useState(false);
  const [chatStatus, setChatStatus] = useState('');
  const [canStop, setCanStop] = useState(false);
  const [error, setError] = useState('');
  const [skills, setSkills] = useState<Skill[]>([]);
  const [skillId, setSkillId] = useState('');
  const [skillError, setSkillError] = useState('');
  const transcript = useRef<HTMLDivElement>(null);
  const requestPending = useRef(false);
  const chatController = useRef<AbortController | null>(null);
  const active = useRef(true);
  useEffect(() => {
    active.current = true;
    return () => { active.current = false; chatController.current?.abort(); };
  }, []);
  useEffect(() => {
    if (!embedded || !projectId) return;
    let current = true;
    setSkills([]); setSkillId(''); setSkillError('');
    api.skills(projectId).then((rows) => { if (current) setSkills(rows.filter(({ enabled }) => enabled)); })
      .catch(() => { if (current) setSkillError('技能列表暂不可用'); });
    return () => { current = false; };
  }, [embedded, projectId]);
  useEffect(() => {
    if (transcript.current) transcript.current.scrollTop = transcript.current.scrollHeight;
  }, [turns, busy, chatStatus]);

  async function send(text: string, kind: 'chat' | 'atlas' | 'report' = 'chat', selectedSkill?: string) {
    if (!text.trim() || !projectId || requestPending.current) return;
    requestPending.current = true;
    const controller = kind === 'chat' ? new AbortController() : null;
    chatController.current = controller;
    const content = text.trim();
    const history = turns.filter((row) => !row.report).slice(-8).map(({ role, content }) => ({ role, content: content.slice(0, 6000) }));
    const label = kind === 'atlas' ? `诊断图集：${content}` : content;
    setTurns((rows) => [...rows, { role: 'user', content: label }]);
    setBusy(true); setError('');
    setChatStatus('正在处理你的请求…');
    setCanStop(Boolean(controller));
    try {
      let reply: Turn;
      if (kind === 'atlas') {
        const card = await api.atlasDiagnose(projectId, content);
        reply = { role: 'assistant', content: '已完成主干与分支的散图对比。', cards: [card] };
      } else if (kind === 'report') {
        reply = { role: 'assistant', content: (await api.weeklyReport(projectId)).report_md, report: true,
          tools: [{ name: 'generate_weekly_report' }] };
      } else if (controller) {
        const result = await api.copilotChat({ project_id: projectId, batch_id: batchId, stage_key: stage, message: content, history, skill_id: selectedSkill || undefined },
          controller.signal, (status) => { if (active.current && !controller.signal.aborted) setChatStatus(status); });
        if (controller.signal.aborted) return;
        reply = { role: 'assistant', content: result.reply_md, cards: result.action_cards, tools: result.tools_used,
          report: result.tools_used.some(({ name }) => name === 'generate_weekly_report') };
      } else {
        return;
      }
      if (active.current) setTurns((rows) => [...rows, reply]);
    } catch (err) {
      if (active.current) {
        setTurns((rows) => rows.slice(0, -1));
        if (!controller?.signal.aborted) setError(errorText(err));
        if (kind === 'chat') setMessage((value) => value || content);
      }
    } finally {
      requestPending.current = false;
      chatController.current = null;
      if (active.current) {
        setBusy(false);
        setCanStop(false);
        setChatStatus(controller?.signal.aborted ? '已停止本次分析。' : '');
      }
    }
  }

  const shortcuts: { label: string; action: () => void; disabled?: boolean; expanded?: boolean }[] = embedded ? [
    ...['导出主干最新 UI 图准备发翻译', '导出增量文本 (game.xlsx)', '诊断图集炸裂']
      .map((label) => ({ label, action: () => void send(label) })),
    { label: '生成本周周报', action: () => void send('生成本周周报', 'report') },
  ] : [
    { label: '分析当前报错', action: () => void send('分析当前报错'), disabled: !batchId },
    { label: '诊断图集炸裂', action: () => setShowAtlas(!showAtlas), expanded: showAtlas },
    { label: '生成本周周报', action: () => void send('生成本周周报', 'report') },
  ];

  const shortcutButtons = <div className="copilot-shortcuts" aria-label="快捷指令">
      {shortcuts.map((shortcut) => <button type="button" className="button small" key={shortcut.label} disabled={busy || !projectId || shortcut.disabled}
        aria-expanded={shortcut.expanded} aria-controls={shortcut.expanded ? 'copilot-atlas-form' : undefined} onClick={shortcut.action}>{shortcut.label}</button>)}
    </div>;
  const Container = embedded ? 'div' : 'aside';
  return <Container id={embedded ? undefined : 'copilot-drawer'} className={`copilot-drawer${embedded ? ' copilot-embedded' : ''}`} aria-labelledby={embedded ? undefined : 'copilot-title'} onKeyDown={(event) => {
    if (event.key === 'Escape') close?.();
  }}>
    {!embedded && <header className="copilot-head"><div><h2 id="copilot-title"><Sparkles size={17} aria-hidden="true" />AI 副驾驶</h2>
      <p className="muted">{[projectId, batchCode || (batchId ? '正在加载批次…' : ''), stage].filter(Boolean).join(' · ') || '未选择项目'}</p></div>
      <button className="icon-button" type="button" aria-label="收起 AI 副驾驶" onClick={close}><X size={18} aria-hidden="true" /></button></header>}
    {!embedded && shortcutButtons}
    {showAtlas && !embedded && <form id="copilot-atlas-form" className="copilot-compose" onSubmit={(event) => { event.preventDefault(); void send(atlas, 'atlas'); }}>
      <label>图集目录名<input autoFocus maxLength={128} required value={atlas} placeholder="例如 main_ui" onChange={(event) => setAtlas(event.target.value)} /></label>
      <button className="button" disabled={busy || !atlas.trim()}>诊断</button></form>}
    <div ref={transcript} className="copilot-transcript" role="log" aria-label={embedded ? '工作流对话记录' : '副驾驶对话'} tabIndex={0}>
      {!turns.length && (embedded ? <div className="home-chat-welcome"><Sparkles size={22} aria-hidden="true" /><h3>描述你要处理的任务</h3><p className="muted">可以指定本次要导出的模块、修订范围，或直接选一条快捷指令。</p></div>
        : <p className="muted">可以询问阶段报错、SVN 版本或项目规则。副驾驶读取项目数据并提供建议，写入需在卡片上由你确认。</p>)}
      {turns.map((row, i) => <div className={`copilot-turn ${row.role}`} key={i}>
        <small className="muted">{row.role === 'user' ? '你' : 'AI 副驾驶'}</small>
        {row.report ? <><pre>{row.content}</pre><CopyText value={row.content}>复制周报</CopyText></> : <Markdown text={row.content} />}
        {row.tools && row.tools.length > 0 && <small className="muted">已调用：{row.tools.map(({ name, skill_name }) => skill_name ? `技能：${skill_name}` : toolNames[name] || name).join('、')}</small>}
        {row.cards?.map((card, j) => <ActionCard key={j} card={card} />)}
      </div>)}
      {chatStatus && <div className="copilot-turn assistant copilot-status" role="status"><small className="muted">AI 副驾驶</small><p>{chatStatus}</p></div>}
    </div>
    {error && <p className="notice error copilot-error" role="alert">{error}</p>}
    {embedded && shortcutButtons}
    {embedded && <label className="copilot-skill-select">选择技能
      <select value={skillId} disabled={busy || !projectId || Boolean(skillError)} onChange={(event) => setSkillId(event.target.value)}>
        <option value="">{skillError || '自动匹配技能'}</option>
        {skills.map((skill) => <option key={skill.id} value={skill.id}>{skill.name}{skill.project_id === '_global' ? '（公共）' : ''}</option>)}
      </select></label>}
    <form className="copilot-compose" onSubmit={(event) => { event.preventDefault(); void send(message, 'chat', skillId); setMessage(''); }}>
      <label><span className="sr-only">{embedded ? '描述工作流需求' : '向副驾驶提问'}</span><input value={message} placeholder={embedded ? '例如：只导出 UISprite 的最新改动' : '向副驾驶提问'} maxLength={2000} onChange={(event) => setMessage(event.target.value)} /></label>
       {canStop ? <button className="button" type="button" onClick={() => chatController.current?.abort()}><X size={15} aria-hidden="true" />停止</button>
         : <button className="button primary" disabled={busy || !projectId || !message.trim()}><Send size={15} aria-hidden="true" />发送</button>}
    </form>
  </Container>;
}
