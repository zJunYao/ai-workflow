import asyncio
import os
from time import perf_counter
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from pydantic import ValidationError
from yaml import YAMLError

from config_files import secret_view
from ..ai.llm_client import LLMClient, model_http_client, redact_text
from ..ai.ops_copilot import OpsCopilotSkill
from ..clients.runner_client import RunnerFailure
from ..clients.webhook import allowed_url, send_notice
from ..config import SECRET_ENV, config_payload, persist_settings


def settings_origin(request: Request):
    allowed_hosts = {'localhost', '127.0.0.1', '::1', *os.environ.get('UET_SETTINGS_HOSTS', '').split()}
    if request.url.hostname not in allowed_hosts and request.app.state.settings_path is not None:
        raise HTTPException(403, '设置中心仅可从已授权的平台地址访问。')
    origin = request.headers.get('origin')
    expected = f'{request.url.scheme}://{request.url.netloc}'
    if origin and origin != expected and origin not in request.app.state.settings.cors_origins:
        raise HTTPException(403, '请从平台页面访问设置接口。')
    if request.headers.get('sec-fetch-site') == 'cross-site' and origin not in request.app.state.settings.cors_origins:
        raise HTTPException(403, '请从平台页面访问设置接口。')


router = APIRouter(prefix='/api/settings', tags=['系统设置'], dependencies=[Depends(settings_origin)])


def view(section, current):
    env, key = SECRET_ENV[section]
    result = current.model_dump(mode='json', exclude={key})
    result[key] = secret_view(getattr(current, key), env if env in os.environ else None)
    return result


def merge(state, section, changes):
    env, key = SECRET_ENV[section]
    current = getattr(state.settings, section)
    values = {**changes}
    clear = values.pop('clear_secret', False)
    if type(clear) is not bool or (key in values and not isinstance(values[key], str)):
        raise HTTPException(422, '密钥或清除选项格式无效。')
    replacement = values.pop(key, '').strip()
    if (clear or replacement) and env in os.environ:
        raise HTTPException(409, f'此密钥由环境变量 {env} 接管。')
    if clear and replacement:
        raise HTTPException(422, '清除密钥和填写新密钥不能同时使用。')
    secret = replacement if replacement or clear else getattr(current, key).get_secret_value()
    try:
        candidate = type(current).model_validate({**current.model_dump(exclude={key}), **values, key: secret})
    except ValidationError as exc:
        raise HTTPException(422, [{'loc': ['body', *item['loc']], 'msg': '设置字段或值无效。'}
                                  for item in exc.errors()]) from None
    return candidate


def persist(state, section, candidate):
    env, key = SECRET_ENV[section]
    values = candidate.model_dump(mode='json', exclude={key})
    try:
        if env not in os.environ:
            values[key] = getattr(candidate, key).get_secret_value()
        elif state.settings_path is not None:
            disk = config_payload(state.settings_path).get(section, {})
            if key in disk:
                values[key] = disk[key]
        persist_settings(state, section, values)
    except (OSError, ValueError, YAMLError):
        raise HTTPException(503, '无法写入服务端配置文件。') from None


def rebuild_copilot(state):
    state.copilot = (OpsCopilotSkill(read_session=state.db.read, svn_log=state.runner.svn_log,
        scan_files=state.runner.scan_files, mergeinfo_eligible=state.runner.mergeinfo_eligible,
        llm=state.llm, settings=state.settings, log_root=state.workflow.root)
        if state.settings.llm.copilot_enabled else None)


@router.get('')
async def get_settings(request: Request, response: Response):
    response.headers['Cache-Control'] = 'no-store'
    state = request.app.state
    try:
        runner_config = await state.runner.config()
        online, message = True, ''
    except RunnerFailure:
        runner_config = None
        try:
            await state.runner.health(timeout=3)
            online, message = True, 'Runner 在线，但设置接口不可用。请核对版本与服务端令牌。'
        except RunnerFailure:
            online, message = False, '无法连接 Runner。'
    return {'llm': view('llm', state.settings.llm), 'webhook': view('webhook', state.settings.webhook),
            'runner': view('runner', state.settings.runner), 'runner_online': online,
            'runner_message': message, 'runner_config': runner_config,
            'qa_workspaces': {key: value.model_dump(mode='json') for key, value in state.settings.qa_workspaces.items()}}


@router.put('/runner-tools')
async def runner_tools(request: Request, body: dict = Body(...)):
    if set(body) - {'defaults', 'max_unity_concurrency'}:
        raise HTTPException(422, '此接口仅接受工具链配置。')
    return await request.app.state.runner.config(body)


@router.post('/runner-tools/check')
async def check_runner_tools(request: Request, body: dict = Body(...)):
    return await request.app.state.runner.check_tools(body)


def validate_model_url(candidate):
    url = candidate.base_url
    if url.username or url.password or url.query or url.fragment:
        raise HTTPException(422, '模型地址不可包含凭据、查询参数或片段。')


@router.put('/llm')
async def save_llm(request: Request, body: dict = Body(...)):
    state = request.app.state
    candidate = merge(state, 'llm', body)
    validate_model_url(candidate)
    client = LLMClient(candidate, transport=state.llm_transport)
    try:
        persist(state, 'llm', candidate)
    except Exception:
        await client.close()
        raise
    old = state.llm
    state.settings.llm = candidate
    state.llm = state.workflow.llm = client
    rebuild_copilot(state)
    users = [*state.workflow.tasks.values(), *state.copilot_requests]
    if users:
        async def retire():
            await asyncio.wait(users)
            await old.close()
        task = asyncio.create_task(retire())
        state.retiring_llms.add(task)
        task.add_done_callback(state.retiring_llms.discard)
    else:
        await old.close()
    return view('llm', candidate)


@router.post('/llm/models')
async def list_models(request: Request, body: dict = Body(default={})):
    state = request.app.state
    # 拉取模型列表允许先于填写 vlm_model，临时关闭 model_required 校验。
    candidate = merge(state, 'llm', {**body, 'vlm_enabled': False})
    validate_model_url(candidate)
    url = str(candidate.base_url).rstrip('/')
    key = candidate.api_key.get_secret_value() or 'local'
    models, error = [], ''
    try:
        timeout = min(candidate.timeout_seconds, 20)
        async with asyncio.timeout(timeout), model_http_client(state.llm_transport) as client:
            response = await client.get(url + '/models', headers={'Authorization': f'Bearer {key}'}, timeout=timeout)
            response.raise_for_status()
            payload = response.json()
            items = payload.get('data') if isinstance(payload, dict) else payload
            if not isinstance(items, list):
                raise ValueError
            found = {row['id'].strip() for row in items if isinstance(row, dict) and isinstance(row.get('id'), str) and row['id'].strip()}
            models = sorted(found)
            if not models:
                error = '接口未返回任何可用模型，请手工填写模型名。'
    except httpx.HTTPStatusError as exc:
        error = f'拉取模型列表返回 HTTP {exc.response.status_code}。请检查接口地址、API 密钥或是否开放 /models。'
    except (httpx.RequestError, TimeoutError):
        error = '无法连接内网模型接口或请求超时。请检查地址和网络。'
    except (LookupError, TypeError, ValueError):
        error = '接口返回的不是有效的 OpenAI /models 列表格式，请手工填写模型名。'
    return {'ok': not error, 'models': models, 'error': error}


@router.post('/llm/test')
async def test_model(request: Request, body: dict = Body(default={})):
    state = request.app.state
    candidate = merge(state, 'llm', body)
    validate_model_url(candidate)
    model = candidate.text_model.strip() or candidate.vlm_model.strip()
    url = str(candidate.base_url).rstrip('/')
    key = candidate.api_key.get_secret_value() or 'local'
    start = perf_counter()
    preview, error = '', ''
    secrets = (key, state.settings.llm.api_key.get_secret_value(), state.settings.runner.token.get_secret_value(),
               state.settings.webhook.url.get_secret_value())
    if not model:
        error = '请填写文本模型或 VLM 模型名。'
    else:
        try:
            timeout = min(candidate.timeout_seconds, 30)
            req_body = {'model': model, 'messages': [{'role': 'user', 'content': '请只回复 OK。'}], 'max_tokens': 16}
            if candidate.reasoning_effort:
                req_body['reasoning_effort'] = candidate.reasoning_effort
            async with asyncio.timeout(timeout), model_http_client(state.llm_transport) as client:
                response = await client.post(url + '/chat/completions', headers={'Authorization': f'Bearer {key}'},
                    json=req_body, timeout=timeout)
                response.raise_for_status()
                content = response.json()['choices'][0]['message']['content']
                if not isinstance(content, str) or not content.strip():
                    raise ValueError
                preview = redact_text(content, secrets)[:160]
        except httpx.HTTPStatusError as exc:
            error = f'模型返回 HTTP {exc.response.status_code}。请检查模型名、接口地址及凭据。'
        except (httpx.RequestError, TimeoutError):
            error = '无法连接内网模型或请求超时。请检查地址和网络。'
        except (LookupError, TypeError, ValueError):
            error = '模型响应不是有效的聊天补全结果。'
    return {'ok': not error, 'model': redact_text(model, secrets), 'latency_ms': round((perf_counter() - start) * 1000),
            'reply_preview': preview, 'error': error}


def validated_webhook(state, body):
    candidate = merge(state, 'webhook', body)
    if candidate.public_url:
        try:
            url = urlsplit(candidate.public_url)
            if url.scheme not in {'http', 'https'} or not url.hostname or url.username or url.password or url.query or url.fragment:
                raise ValueError
        except ValueError:
            raise HTTPException(422, '平台地址须为不含凭据的 HTTP(S) 地址。') from None
    if candidate.url.get_secret_value():
        if not allowed_url(candidate):
            raise HTTPException(422, '请填写所选平台的官方 HTTPS 群机器人 Webhook。')
    return candidate


@router.put('/webhook')
async def save_webhook(request: Request, body: dict = Body(...)):
    state = request.app.state
    candidate = validated_webhook(state, body)
    persist(state, 'webhook', candidate)
    state.settings.webhook = candidate
    rebuild_copilot(state)
    return view('webhook', candidate)


@router.post('/webhook/test')
async def test_webhook(request: Request, body: dict = Body(default={})):
    state = request.app.state
    candidate = validated_webhook(state, body)
    return await send_notice(candidate, state.webhook_http, '这是一条来自 UET 工作流平台的测试消息。', test_card=True)
