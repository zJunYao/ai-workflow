import asyncio

import pytest
from pydantic import ValidationError

from server.app.ai.image_triage import ImageTriageSkill
from server.app.ai.llm_client import parse_result


GOOD = ('{"has_text":true,"corrected_text":"标题","category":"NEED_TRANSLATE",'
        '"confidence":0.90,"highlight_hint":"加亮","is_effect_risk":false,"reason":"标题清晰"}')


class LLM:
    def __init__(self, output=GOOD, enabled=True):
        self.output, self.enabled, self.calls = output, enabled, 0

    async def classify(self, load, asset):
        self.calls += 1
        if isinstance(self.output, Exception):
            raise self.output
        return parse_result(self.output)


def rule(project, kind, pattern, mode='glob', enabled=True):
    return {'project_id': project, 'rule_type': kind, 'pattern': pattern, 'match_mode': mode,
            'enabled': enabled, 'created_at': '2026-12-03', 'id': project + pattern}


def classify(llm, rules=(), path='shop/title.png', text='OCR 文案', module='UISprite'):
    async def should_not_load():
        raise AssertionError('此测试不需要请求图片')
    return asyncio.run(ImageTriageSkill(llm, rules, 'f8tw').classify(
        {'module_name': module, 'rel_path': path, 'ocr_text': text}, should_not_load))


def test_rules_project_overrides_global_and_skips_model():
    llm = LLM()
    rules = [rule('_global', 'IMAGE_ALWAYS_DROP', 'shop/*'),
             rule('f8vn', 'IMAGE_ALWAYS_DROP', 'shop/title.png', 'exact'),
             rule('f8tw', 'IMAGE_ALWAYS_KEEP', r'^shop/title\.png$', 'regex'),
             rule('f8tw', 'IMAGE_ALWAYS_KEEP', 'shop/off.png', enabled=False)]
    assert classify(llm, rules)['ai_category'] == 'NEED_TRANSLATE'
    assert classify(llm, rules)['ai_confidence'] == 1
    assert classify(llm, rules, path='shop/off.png')['ai_category'] == 'NO_TEXT_DROP'
    effect = classify(llm, rules, path='shop/effect.png', module='Texture')
    assert effect['is_effect_risk'] and effect['ai_category'] == 'EFFECT_NEED_FOLLOWUP'
    assert llm.calls == 0


@pytest.mark.parametrize('response', ['非 JSON', '{"has_text":true}', TimeoutError()])
def test_invalid_or_timeout_degrades_one_image(response):
    result = classify(LLM(response))
    assert result['ai_category'] == 'UNCERTAIN'
    assert result['ai_reason'] == 'VLM解析失败，请人工确认'
    assert result['ai_text'] == 'OCR 文案'


def test_json_confidence_and_ocr_fallback():
    assert classify(LLM('```json\n' + GOOD + '\n```'))['ai_category'] == 'NEED_TRANSLATE'
    assert classify(LLM(GOOD.replace('0.90', '0.84')))['ai_category'] == 'UNCERTAIN'
    assert classify(LLM(GOOD.replace('0.90', '0.85')))['ai_category'] == 'NEED_TRANSLATE'
    with pytest.raises(ValidationError):
        parse_result(GOOD.replace('true', '"yes"'))
    llm = LLM(enabled=False)
    assert classify(llm)['ai_category'] == 'NEED_TRANSLATE'
    assert classify(llm, text='  ')['ai_category'] == 'UNCERTAIN'
    assert llm.calls == 0


def test_non_translatable_numbers_badges_and_han_promotion():
    import base64
    import io
    from PIL import Image
    from server.app.ai.image_triage import is_non_translatable_label
    from server.app.ai.llm_client import triage_png_data_url

    for sample in ('1', '100', '11000', '18+', '+10', 'x2', 'S', 'A', 'B', 'S2', 'VIP', 'SSR'):
        assert is_non_translatable_label(sample) is True
        payload = (f'{{"has_text":true,"corrected_text":"{sample}","category":"NO_TEXT_DROP",'
                   '"confidence":0.95,"highlight_hint":"","is_effect_risk":false,"reason":"纯数字或通用标识"}')
        assert classify(LLM(payload))['ai_category'] == 'NO_TEXT_DROP'

    # 含汉字时严禁被放行 NO_TEXT_DROP
    assert is_non_translatable_label('首充礼包') is False
    bad_drop = ('{"has_text":true,"corrected_text":"首充礼包","category":"NO_TEXT_DROP",'
                '"confidence":0.99,"highlight_hint":"","is_effect_risk":false,"reason":"误判"}')
    assert classify(LLM(bad_drop))['ai_category'] == 'UNCERTAIN'

    # 已明确辨认出汉字但模型返回 UNCERTAIN 时自动晋升 NEED_TRANSLATE
    partial_han = ('{"has_text":true,"corrected_text":"江湖令","category":"UNCERTAIN",'
                   '"confidence":0.86,"highlight_hint":"","is_effect_risk":false,"reason":"底部为江湖令，角落小字模糊"}')
    promoted = classify(LLM(partial_han))
    assert promoted['ai_category'] == 'NEED_TRANSLATE'
    assert '江湖令' in promoted['ai_highlight_hint']

    # 小图透明 PNG 预处理会 2x 放大并铺底纹
    buf = io.BytesIO()
    Image.new('RGBA', (100, 100), (255, 255, 255, 128)).save(buf, format='PNG')
    url = triage_png_data_url(buf.getvalue())
    raw = base64.b64decode(url.split(',', 1)[1])
    with Image.open(io.BytesIO(raw)) as img:
        assert img.size == (200, 200) and img.mode == 'RGB'
