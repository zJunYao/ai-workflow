import { Copy } from 'lucide-react';
import { ReactNode, useState } from 'react';

export function CopyText({ value, children }: { value: string; children: ReactNode }) {
  const [feedback, setFeedback] = useState('');
  return <span><button type="button" className="button" onClick={async () => {
    try { await navigator.clipboard.writeText(value); setFeedback('已复制'); }
    catch { setFeedback('无法访问剪贴板，请手动复制。'); }
  }}><Copy size={15} aria-hidden="true" />{children}</button> <small role="status">{feedback}</small></span>;
}
