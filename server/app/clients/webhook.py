import logging
from urllib.parse import urlsplit

import httpx


def allowed_url(settings):
    expected = {'wecom': ('qyapi.weixin.qq.com', '/cgi-bin/webhook/send'),
                'dingtalk': ('oapi.dingtalk.com', '/robot/send'),
                'feishu': ('open.feishu.cn', '/open-apis/bot/v2/hook/')}[settings.provider]
    try:
        url = httpx.URL(settings.url.get_secret_value())
        parsed = urlsplit(str(url))
        return (url.scheme == 'https' and url.host == expected[0] and url.port in (None, 443)
                and not url.userinfo and not url.fragment
                and (parsed.path.startswith(expected[1]) if settings.provider == 'feishu' else parsed.path == expected[1]))
    except (httpx.InvalidURL, ValueError):
        return False


def notice_payload(provider, text, *, test_card):
    if test_card:
        title = 'UET 设置中心 · 测试通知'
        if provider == 'feishu':
            return {'msg_type': 'interactive', 'card': {
                'header': {'title': {'tag': 'plain_text', 'content': title}},
                'elements': [{'tag': 'markdown', 'content': text}],
            }}
        markdown = f'**{title}**\n\n{text}'
        return {'msgtype': 'markdown', 'markdown': (
            {'title': title, 'text': markdown} if provider == 'dingtalk' else {'content': markdown})}
    if provider == 'feishu':
        return {'msg_type': 'text', 'content': {'text': text}}
    return {'msgtype': 'text', 'text': {'content': text}}


async def send_notice(settings, client, text, *, test_card=False):
    status = None
    if not allowed_url(settings):
        return {'ok': False, 'status_code': None, 'error': '请配置有效的官方群机器人 Webhook。'}
    payload = notice_payload(settings.provider, text, test_card=test_card)
    try:
        response = await client.post(settings.url.get_secret_value(), json=payload, timeout=5, follow_redirects=False)
        status = response.status_code
        response.raise_for_status()
        body = response.json()
        code = body.get('errcode', body.get('code', body.get('StatusCode')))
        if code == 0:
            return {'ok': True, 'status_code': status, 'error': ''}
        error = '群机器人拒绝消息，请检查 Webhook 及安全设置。'
    except httpx.HTTPStatusError:
        error = f'群机器人返回 HTTP {status}。'
    except httpx.RequestError:
        error = '无法连接群机器人或请求超时。'
    except (ValueError, AttributeError):
        error = '群机器人返回无效响应。'
    return {'ok': False, 'status_code': status, 'error': error}


async def notify_review(settings, client, project_id, batch_id, batch_code, pending):
    await notify_approval(settings, client, project_id, batch_id, batch_code,
                          f'等待策划审图，待确认 {pending} 张。', 'triage')


async def notify_approval(settings, client, project_id, batch_id, batch_code, message, page='qa'):
    url = settings.url.get_secret_value()
    if not url:
        return
    text = f'{project_id} / {batch_code} {message}'
    if settings.public_url:
        text += f'\n{settings.public_url.rstrip("/")}/batches/{batch_id}/{page}'
    if not (await send_notice(settings, client, text))['ok']:
        logging.getLogger(__name__).warning('审批通知失败：%s / %s', project_id, batch_code)
