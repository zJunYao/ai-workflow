import asyncio
import json
import logging
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import Field, StringConstraints

from ..ai.ops_copilot import CopilotError, OpsCopilotSkill
from ..schemas import Model, Name

router = APIRouter(prefix='/api/copilot', tags=['AI 副驾驶'])
logger = logging.getLogger(__name__)
Message = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class ProjectRequest(Model):
    project_id: Name


class PlanRequest(ProjectRequest):
    prompt: Message


class HistoryEntry(Model):
    role: Literal['user', 'assistant']
    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=6000)]


class ChatRequest(ProjectRequest):
    message: Message
    skill_id: str | None = Field(default=None, pattern=r'^[a-f0-9]{32}$')
    batch_id: str | None = Field(default=None, pattern=r'^[a-f0-9]{32}$')
    stage_key: str | None = Field(default=None, pattern=r'^S(?:[0-9]|10)$')
    history: list[HistoryEntry] = Field(default_factory=list, max_length=8)


class AtlasRequest(ProjectRequest):
    atlas_name: Message = Field(max_length=128)
    max_atlas_size: int = Field(default=1024, ge=1, le=16384)


class ReportRequest(ProjectRequest):
    days: int = Field(default=7, ge=1, le=90)


async def copilot(request: Request):
    skill = request.app.state.copilot
    if skill is None:
        raise HTTPException(503, '服务端已关闭 AI 副驾驶。')
    task = asyncio.current_task()
    request.app.state.copilot_requests.add(task)
    try:
        yield skill
    finally:
        request.app.state.copilot_requests.discard(task)


@router.post('/plan')
async def plan(body: PlanRequest, skill: OpsCopilotSkill = Depends(copilot)):
    try:
        return await skill.propose_batch_plan(body.project_id, body.prompt)
    except CopilotError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.post('/chat')
async def chat(body: ChatRequest, skill: OpsCopilotSkill = Depends(copilot)):
    try:
        return await skill.chat(**dict(body))
    except CopilotError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.post('/chat/stream')
async def chat_stream(body: ChatRequest, request: Request):
    state = request.app.state
    if state.copilot is None:
        raise HTTPException(503, '服务端已关闭 AI 副驾驶。')

    async def stream():
        skill = state.copilot
        events = asyncio.Queue()

        def progress(message):
            events.put_nowait({'type': 'progress', 'message': message})

        async def run():
            try:
                if skill is None:
                    raise CopilotError('服务端已关闭 AI 副驾驶。', 503)
                reply = await skill.chat(**dict(body), progress=progress)
                events.put_nowait({'type': 'reply', 'reply': reply})
            except CopilotError as exc:
                events.put_nowait({'type': 'error', 'message': str(exc)})
            except Exception as exc:
                logger.warning('副驾驶对话失败：%s', type(exc).__name__)
                events.put_nowait({'type': 'error', 'message': '副驾驶处理失败，请重试。'})

        progress('正在处理你的请求…')
        task = asyncio.create_task(run())
        state.copilot_requests.add(task)
        task.add_done_callback(state.copilot_requests.discard)
        try:
            while True:
                try:
                    event = await asyncio.wait_for(events.get(), timeout=10)
                except TimeoutError:
                    # 等待模型时保持传输活跃，不伪造进度或模型输出。
                    yield '\n'
                    continue
                yield json.dumps(event, ensure_ascii=False) + '\n'
                if event['type'] in ('reply', 'error'):
                    break
        finally:
            if not task.done():
                task.cancel()

    return StreamingResponse(stream(), media_type='application/x-ndjson', headers={
        'Cache-Control': 'no-cache, no-transform', 'X-Accel-Buffering': 'no',
    })


@router.post('/atlas-diagnose')
async def atlas(body: AtlasRequest, skill: OpsCopilotSkill = Depends(copilot)):
    try:
        return await skill.atlas_diagnose_overflow(**body.model_dump())
    except CopilotError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.post('/weekly-report')
def weekly_report(body: ReportRequest, skill: OpsCopilotSkill = Depends(copilot)):
    try:
        return skill.generate_weekly_report(**body.model_dump())
    except CopilotError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
