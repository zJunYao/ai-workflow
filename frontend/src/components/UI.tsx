import { X } from 'lucide-react';
import { ReactNode, useEffect, useRef } from 'react';

const labels: Record<string, string> = {
  WAITING_APPROVAL: '等待审批', WAITING_HUMAN: '等待人工', RUNNING: '执行中', PENDING: '待处理',
  FAILED: '执行失败', SUCCEEDED: '已完成', COMPLETED: '已交付', WAITING_EXTERNAL: '等待回传', SKIPPED: '已跳过',
  KEEP: '已保留', DROP: '已剔除', SKIP: '已跳过',
  OPEN: '待开始', IN_PROGRESS: '处理中', PREVIEWED: '已预演', MERGING: '合并中',
  CONFLICT_REVIEW: '待处理冲突', RESOLVING: '处理中', READY_COMMIT: '待审批提交',
  COMMITTING: '提交中', COMMITTED: '已提交', ABORTED: '已回退',
  ROLLING_BACK: '回滚中', ROLLED_BACK: '已回滚',
};
export function Status({ state }: { state: string }) {
  return <span className={`status status-${state.toLowerCase()}`}><i className="dot" />{labels[state] || state}</span>;
}

export function Modal({ title, children, close }: { title: string; children: ReactNode; close: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => { dialog.current?.showModal(); }, []);
  return <dialog ref={dialog} className="modal" aria-label={title} onCancel={(event) => { event.preventDefault(); close(); }}>
    <header className="between"><h2>{title}</h2><button type="button" className="icon-button" aria-label="关闭" onClick={close}><X size={20} /></button></header>
    {children}
  </dialog>;
}

export const errorText = (value: unknown) => value instanceof Error ? value.message : '操作失败，请重试。';
