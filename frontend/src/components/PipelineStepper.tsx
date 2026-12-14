import { Check, Clock3, X } from 'lucide-react';
import { Run, Stage, Workflow } from '../api/client';

export const stageNames = ['计划确认', '增量导出', 'AI 初筛', '策划审图', '筛图打包', '等待回传', '回传质检', '质检审批', '回导构建', '提交确认', '已交付'];

const TEXT_STAGES: Stage[] = ['S1', 'S2', 'S5', 'S6', 'S7', 'S8', 'S9', 'S10'];
const TEXT_LABELS: Partial<Record<Stage, string>> = {
  S1: '导出文本', S2: 'AI 翻译', S5: '等待回传', S6: '红线质检', S7: '质检审批', S8: '写回构建', S9: '提交确认', S10: '已交付',
};

export const stageLabel = (stage: Stage, workflow?: Workflow) =>
  (workflow === 'TEXT_ONLY' && TEXT_LABELS[stage]) || stageNames[Number(stage.slice(1))];

export function PipelineStepper({ runs, current, selected, workflowType, onSelect }: {
  runs: Run[]; current: Stage; selected: Stage; workflowType?: Workflow; onSelect: (stage: Stage) => void;
}) {
  const visibleStages: Stage[] = workflowType === 'TEXT_ONLY'
    ? (current === 'S0' ? (['S0', ...TEXT_STAGES] as Stage[]) : TEXT_STAGES)
    : (current === 'S0' ? (stageNames.map((_, i) => `S${i}` as Stage)) : (stageNames.slice(1).map((_, i) => `S${i + 1}` as Stage)));

  const currentIdx = Number(current.slice(1));
  return <ol className="stepper" aria-label="流程步骤">{visibleStages.map((stage, displayIdx) => {
    const idx = Number(stage.slice(1));
    const label = stageLabel(stage, workflowType);
    const run = runs.filter((item) => item.stage_key === stage).at(-1);
    const state = idx > currentIdx ? '' : run?.status;
    return <li key={stage}><button type="button" className={`step ${selected === stage ? 'selected' : ''}`} aria-current={current === stage ? 'step' : undefined} onClick={() => onSelect(stage)}>
      <span className={`step-number ${state === 'SUCCEEDED' ? 'complete' : ''}`}>
        {state === 'SUCCEEDED' ? <Check size={15} /> : state === 'FAILED' ? <X size={15} /> : current === stage ? <Clock3 size={15} /> : displayIdx + 1}
      </span><small>{label}</small>
    </button></li>;
  })}</ol>;
}
