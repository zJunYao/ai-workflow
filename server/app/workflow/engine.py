import asyncio
import hashlib
import json
import logging
from collections import defaultdict

from fastapi import HTTPException
from sqlalchemy import func, select

from ..ai.image_triage import AUTO_REVIEWER
from ..ai.translation_qa import QAError
from ..clients.runner_client import RunnerFailure
from ..clients.webhook import notify_approval, notify_review
from ..db.models import ApprovalCard, Asset, Batch, QAIssue, StageRun, now, uid
from . import return_stages, stages


STAGES = {'S0': '计划确认', 'S1': '增量导出', 'S2': 'AI 初筛', 'S3': '策划审图', 'S4': '筛图打包', 'S5': '等待回传'}
EXECUTOR = {'S0': 'HUMAN', 'S1': 'RUNNER', 'S2': 'AI_AGENT', 'S3': 'HUMAN', 'S4': 'RUNNER', 'S5': 'HUMAN'}
STAGES.update(S6='回传校验与质检', S7='人工质检', S8='回导与构建', S9='提交确认', S10='提交与报告')
EXECUTOR.update(S6='AI_AGENT', S7='HUMAN', S8='RUNNER', S9='HUMAN', S10='RUNNER')
logger = logging.getLogger(__name__)


def latest(session, batch_id, stage):
    return session.scalar(select(StageRun).where(StageRun.batch_id == batch_id, StageRun.stage_key == stage)
                          .order_by(StageRun.attempt.desc()).limit(1))


def add_stage(session, batch, stage, status, payload=None):
    previous = latest(session, batch.id, stage)
    row = StageRun(id=uid(), batch_id=batch.id, stage_key=stage, attempt=1 if not previous else previous.attempt + 1,
                   executor_type=EXECUTOR[stage], status=status, input_payload=payload or {},
                   started_at=now() if status != 'PENDING' else None,
                   finished_at=now() if status in {'SUCCEEDED', 'SKIPPED'} else None)
    session.add(row)
    batch.current_stage = stage
    session.flush()
    return row


class WorkflowEngine:
    def __init__(self, db, runner, llm, settings, http):
        self.db, self.runner, self.llm, self.settings, self.http = db, runner, llm, settings, http
        self.root = settings.db_path.parent / (settings.db_path.name + '.logs')
        self.root.mkdir(exist_ok=True)
        self.tasks = {}
        self.runner_lock = asyncio.Lock()

    def path(self, run_id):
        return self.root / f'{run_id}.jsonl'

    def log(self, run_id, message):
        entry = json.dumps({'at': now(), 'message': str(message)}, ensure_ascii=False).encode('utf-8')
        with self.path(run_id).open('ab') as stream:
            stream.write(entry + b'\n')

    async def logs(self, run_id, offset):
        path = self.path(run_id)
        while True:
            with self.db.read() as session:
                status = session.get(StageRun, run_id).status
            if path.is_file():
                with path.open('rb') as stream:
                    stream.seek(min(offset, path.stat().st_size))
                    lines = stream.readlines(65536)
                for line in lines:
                    if line.endswith(b'\n'):
                        offset += len(line)
                        yield {'event': 'log', 'id': str(offset), 'data': line.decode('utf-8').rstrip('\n')}
                if lines and lines[-1].endswith(b'\n'):
                    continue
            if status not in {'PENDING', 'RUNNING'}:
                yield {'event': 'done', 'data': json.dumps({'status': status})}
                return
            await asyncio.sleep(.2)

    def schedule(self, batch_id):
        if batch_id not in self.tasks:
            task = asyncio.create_task(self.drive(batch_id))
            self.tasks[batch_id] = task
            task.add_done_callback(lambda done: self.finished(batch_id, done))

    def finished(self, batch_id, task):
        if self.tasks.get(batch_id) is not task:
            return
        self.tasks.pop(batch_id, None)
        if not task.cancelled() and task.exception():
            logger.error('批次调度异常：%s', batch_id, exc_info=task.exception())
        if not task.cancelled() and not task.exception():
            with self.db.read() as session:
                batch = session.get(Batch, batch_id)
                if batch and batch.status == 'RUNNING':
                    self.schedule(batch_id)

    def resume(self):
        with self.db.read() as session:
            for batch_id in session.scalars(select(Batch.id).where(Batch.status == 'RUNNING')):
                self.schedule(batch_id)

    async def shutdown(self):
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def runner_job(self, run, slot, operation, payload):
        with self.db.read() as session:
            jobs = session.get(StageRun, run['id']).output_payload.get('runner_jobs', {})
            record = jobs.get(slot, {})
        # 每个 HTTP 任务使用同一阶段 ID 派生的稳定键；一个阶段内的多模块不可共用键。
        key = run['id'] if slot == 'images' else hashlib.sha256(f"{run['id']}:{slot}".encode()).hexdigest()[:32]

        def save(**values):
            with self.db.write() as session:
                row = session.get(StageRun, run['id'])
                data = dict(row.output_payload)
                jobs = dict(data.get('runner_jobs', {}))
                jobs[slot] = {**jobs.get(slot, {}), **values}
                row.output_payload = {**data, 'runner_jobs': jobs}

        def accept(job_id):
            self.log(run['id'], f'{slot}：Runner 接受任务 {job_id}')
            save(job_id=job_id)

        def report(message, cursor):
            self.log(run['id'], f'[{slot}] {message}')
            save(cursor=cursor)

        return await self.runner.run_job(operation, payload, key=key, job_id=record.get('job_id'),
                                         on_job=accept, cursor=record.get('cursor', '0'), log=report)

    async def drive(self, batch_id):
        while True:
            with self.db.write() as session:
                batch = session.get(Batch, batch_id)
                if batch.status != 'RUNNING':
                    return
                current = latest(session, batch_id, batch.current_stage)
                if current is None or (current.stage_key not in stages.AUTOMATED and
                                       not (current.stage_key == 'S9' and current.input_payload.get('rollback'))):
                    raise RuntimeError('无可运行的阶段。')
                current.started_at = current.started_at or now()
                current.status = 'RUNNING'
                current.log_path = self.path(current.id).name
                run, snapshot = current.view(), batch.view()
            self.log(run['id'], STAGES[run['stage_key']] + '开始。')
            try:
                stage = run['stage_key']
                action = return_stages.revert if stage == 'S9' else stages.AUTOMATED[stage]
                if stage == 'S2':
                    output = await action(self, run, snapshot)
                else:
                    async with self.runner_lock:
                        output = await action(self, run, snapshot)
                self.log(run['id'], '阶段完成。')
                with self.db.write() as session:
                    current = session.get(StageRun, run['id'])
                    issues = output.pop('issues', []) if stage == 'S6' else []
                    current.output_payload = {**current.output_payload, **output}
                    current.status, current.finished_at = 'SUCCEEDED', now()
                    batch = session.get(Batch, batch_id)
                    if stage == 'S1':
                        add_stage(session, batch, 'S2', 'PENDING')
                        continue
                    if stage == 'S2':
                        if batch.auto_package and batch.workflow_type != 'TEXT_ONLY':
                            message = approve_triage_automatically(session, batch, output['prefilled'])
                            self.log(run['id'], message)
                            if batch.status == 'RUNNING':
                                continue
                            return
                        pending = session.scalar(select(func.count()).select_from(Asset).where(
                            Asset.batch_id == batch_id, Asset.human_decision == 'PENDING'))
                        review = add_stage(session, batch, 'S3', 'WAITING_HUMAN')
                        session.add(ApprovalCard(batch_id=batch_id, stage_run_id=review.id, card_type='IMAGE_TRIAGE_CONFIRM',
                                                 assignee_role='PLANNER', title='确认图文审核', payload_json={'pending': pending}))
                        batch.status = 'WAITING_APPROVAL'
                    elif stage == 'S4':
                        exported = latest(session, batch_id, 'S1').output_payload
                        waiting = add_stage(session, batch, 'S5', 'SUCCEEDED')
                        waiting.output_payload = {'batch_path': exported.get('batch_path'), 'text': exported.get('text'),
                                                  'packages': output['modules']}
                        if run['input_payload'].get('no_images'):
                            waiting.output_payload = {**waiting.output_payload, 'no_images': True}
                        batch.status = 'WAITING_EXTERNAL'
                    elif stage == 'S6':
                        session.add_all(QAIssue(batch_id=batch_id, stage_run_id=current.id, **issue) for issue in issues)
                        qa_card(session, batch, 'S7', current.id, output)
                    elif stage == 'S8':
                        review = add_stage(session, batch, 'S9', 'WAITING_HUMAN', {'import_id': current.id})
                        session.add(ApprovalCard(batch_id=batch_id, stage_run_id=review.id, card_type='COMMIT_CONFIRM',
                                                 assignee_role='DEV', title='确认 SVN 提交', payload_json={
                                                     key: output[key] for key in ('backup_id', 'files', 'message',
                                                                                  'skipped_not_in_branch', 'skipped_over_limit', 'unity')}))
                        batch.status = 'WAITING_APPROVAL'
                    elif stage == 'S9':
                        source = session.get(StageRun, run['input_payload']['qa_id'])
                        qa_card(session, batch, 'S7', source.id, source.output_payload)
                    elif stage == 'S10':
                        batch.summary_md, batch.status = output['summary_md'], 'COMPLETED'
                if stage == 'S2':
                    await notify_review(self.settings.webhook, self.http, snapshot['project_id'], batch_id,
                                        snapshot['batch_code'], pending)
                elif stage in {'S6', 'S8', 'S9'}:
                    notice = '等待研发确认 SVN 变更。' if stage == 'S8' else '等待人工质检审批。'
                    await notify_approval(self.settings.webhook, self.http, snapshot['project_id'], batch_id,
                                          snapshot['batch_code'], notice)
                return
            except Exception as exc:
                message = str(exc) if isinstance(exc, (RunnerFailure, QAError)) else (
                    '阶段超时，可检查 Runner 后重跑。' if isinstance(exc, TimeoutError) else '阶段执行异常，请查看服务端日志。')
                if not isinstance(exc, (RunnerFailure, QAError, TimeoutError)):
                    logger.exception('阶段执行异常：%s', run['id'])
                self.log(run['id'], message)
                with self.db.write() as session:
                    current, batch = session.get(StageRun, run['id']), session.get(Batch, batch_id)
                    # 通知失效不能使已提交的审批节点倒退。
                    if current.status == 'RUNNING':
                        if run['stage_key'] in {'S8', 'S9', 'S10'}:
                            current.output_payload = {**current.output_payload,
                                'terminal_failure': isinstance(exc, QAError) or (isinstance(exc, RunnerFailure) and exc.terminal)}
                        current.status, current.finished_at, current.error_message = 'FAILED', now(), message
                        batch.status = 'FAILED'
                return


def qa_card(session, batch, stage, source_id, output):
    review = add_stage(session, batch, stage, 'WAITING_HUMAN', {'qa_id': source_id})
    session.add(ApprovalCard(batch_id=batch.id, stage_run_id=review.id, card_type='QA_GATE_DECISION',
                             assignee_role='DEV', title='回流红线质检审批', payload_json={
                                 'qa_id': source_id, 'checked': output['checked'],
                                 'pending_next_batch': output['pending_next_batch']}))
    batch.status = 'WAITING_APPROVAL'


def approve_triage_automatically(session, batch, prefilled):
    decisions = dict(session.execute(select(Asset.human_decision, func.count()).where(
        Asset.batch_id == batch.id).group_by(Asset.human_decision)).all())
    pending_kept = decisions.get('PENDING', 0)
    kept = decisions.get('KEEP', 0) + pending_kept
    dropped = decisions.get('DROP', 0)
    summary = f'自动审图完成：保留 {kept} 张（含疑难或待确认 {pending_kept} 张），剔除 {dropped} 张。'
    if not kept:
        summary += '无待翻译图片。'

    review = add_stage(session, batch, 'S3', 'SUCCEEDED')
    review.output_payload = {'decision': 'AUTO_APPROVE_AND_PACKAGE', 'kept': kept, 'dropped': dropped,
                             'skipped': decisions.get('SKIP', 0), 'pending_kept': pending_kept,
                             'prefilled': prefilled, 'message': summary}
    session.add(ApprovalCard(batch_id=batch.id, stage_run_id=review.id, card_type='IMAGE_TRIAGE_CONFIRM',
        assignee_role='PLANNER', title='自动审图确认', status='APPROVED', payload_json=review.output_payload,
        decided_by=AUTO_REVIEWER, decided_at=review.finished_at,
        decision_action=review.output_payload['decision'], decision_comment=summary))
    if not kept and batch.workflow_type == 'ART_ONLY':
        batch.status, batch.summary_md = 'COMPLETED', summary
    else:
        payload = package_plan(session, batch, confirm_pending_by=AUTO_REVIEWER, skip_empty=True)
        add_stage(session, batch, 'S4', 'PENDING', payload)
    return summary


def package_plan(session, batch, *, confirm_pending_by=None, skip_empty=False):
    rows = list(session.scalars(select(Asset).where(Asset.batch_id == batch.id).order_by(Asset.module_name, Asset.rel_path)))
    if any(row.human_decision == 'PENDING' for row in rows) and not confirm_pending_by:
        raise HTTPException(409, '还有待确认图片，请完成审核或确认将待确认图片全部保留。')
    if skip_empty and not any(row.human_decision in {'KEEP', 'PENDING'} for row in rows):
        return {'keep_by_module': {}, 'no_images': True}
    packages = defaultdict(list)
    for row in rows:
        if row.human_decision == 'PENDING':
            row.human_decision, row.reviewer, row.reviewed_at = 'KEEP', confirm_pending_by, now()
        if row.human_decision == 'KEEP':
            if row.may_be_removed:
                raise HTTPException(409, f'图片可能已被 Runner 删除，无法直接重新保留：{row.rel_path}')
            packages[row.module_name].append({'rel_path': row.rel_path,
                'final_text': row.human_final_text if row.human_final_text is not None else row.ai_text,
                'highlight_hint': row.highlight_hint if row.highlight_hint is not None else row.ai_highlight_hint})
        else:
            packages.setdefault(row.module_name, [])
            row.may_be_removed = True
    return {'keep_by_module': dict(packages)}
