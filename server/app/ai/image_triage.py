import re
from fnmatch import fnmatchcase

import regex


RULES = {'IMAGE_ALWAYS_KEEP': 'NEED_TRANSLATE', 'IMAGE_ALWAYS_DROP': 'NO_TEXT_DROP'}
AUTO_REVIEWER = 'AI自动初筛'
_HAN_RE = re.compile(r'[\u4e00-\u9fff]')
_NON_TRANSLATABLE_TOKEN_RE = re.compile(
    r'^(?:'
    r'[\d+\-.,:%/xX*!?.#&()]+|'
    r'[A-Za-z]|'
    r'(?:VIP|SVIP|GM|LV\.?|HP|MP|ATK|DEF|EXP|SP|SSR|SR|UR|LR|SS|EX|NEW|HOT|MAX|TOP|OK|VS|PK|PVP|PVE|BOSS|BUFF|DEBUFF|CD|KO|MVP|TV|HD|3D|2D)\d*\+?|'
    r'[SVA-Z]\d{1,3}\+?'
    r')$',
    re.I,
)


def is_non_translatable_label(text: str) -> bool:
    """判断文本是否仅由纯数字、运算符号或通用等级/徽记标识（如 18+、100、S/A/B、S2、VIP）构成。"""
    cleaned = (text or '').strip()
    if not cleaned:
        return True
    if _HAN_RE.search(cleaned):
        return False
    tokens = [tok for tok in re.split(r'[\s/|,;]+', cleaned) if tok]
    return bool(tokens) and all(_NON_TRANSLATABLE_TOKEN_RE.fullmatch(tok) for tok in tokens)


def triage_values(category, confidence, reason, text='', hint='', risk=False):
    return {'ai_category': category, 'ai_confidence': confidence, 'ai_reason': reason,
            'ai_text': text, 'ai_highlight_hint': hint, 'is_effect_risk': risk}


class ImageTriageSkill:
    def __init__(self, llm, rules, project_id):
        self.llm = llm
        self.rules = sorted((rule for rule in rules if rule['enabled'] and rule['rule_type'] in RULES
                             and rule['project_id'] in {project_id, '_global'}),
                            key=lambda rule: (rule['project_id'] == project_id, rule['match_mode'] == 'exact',
                                              rule['created_at'], rule['id']), reverse=True)

    @staticmethod
    def matches(rule, path):
        pattern = rule['pattern']
        if rule['match_mode'] == 'regex':
            try:
                return bool(regex.search(pattern, path, flags=regex.I, timeout=.02))
            except (regex.error, TimeoutError):
                return False
        pattern = pattern.replace('\\', '/').casefold()
        return path.casefold() == pattern if rule['match_mode'] == 'exact' else fnmatchcase(path.casefold(), pattern)

    def path_rule(self, asset):
        path = asset['rel_path'].replace('\\', '/')
        rule = next((rule for rule in self.rules if self.matches(rule, path)), None)
        if rule:
            return self.protect_texture(asset, triage_values(RULES[rule['rule_type']], 1.0,
                '匹配路径规则：' + rule['pattern'], asset['ocr_text'].strip()))

    @staticmethod
    def protect_texture(asset, values):
        if asset['module_name'] == 'Texture':
            return {**values, 'is_effect_risk': True, 'ai_category': 'EFFECT_NEED_FOLLOWUP'}
        return values

    async def classify(self, asset, load_image):
        return self.path_rule(asset) or await self.classify_unmatched(asset, load_image)

    async def classify_unmatched(self, asset, load_image):
        text = asset['ocr_text'].strip()
        hint = ''
        risk = False
        if not self.llm.enabled:
            category, confidence = ('NEED_TRANSLATE', .85) if text else ('UNCERTAIN', 0)
            reason = 'VLM 未启用，按 OCR 初筛。' if text else '无 OCR 文本，请人工确认。'
        else:
            try:
                result = await self.llm.classify(load_image, asset)
                category, confidence = result.category, result.confidence
                text, hint, risk, reason = result.corrected_text, result.highlight_hint, result.is_effect_risk, result.reason
                non_translatable = is_non_translatable_label(text)
                has_han = bool(_HAN_RE.search(text or ''))
                if category == 'NO_TEXT_DROP':
                    if confidence < .85:
                        category = 'UNCERTAIN'
                    elif (result.has_text or text.strip()) and not (non_translatable and confidence >= .90):
                        category = 'UNCERTAIN'
                elif category == 'NEED_TRANSLATE':
                    if confidence < .85 or not result.has_text:
                        category = 'UNCERTAIN'
                elif category == 'UNCERTAIN':
                    if has_han and confidence >= .85:
                        category = 'NEED_TRANSLATE'
                        if not hint and reason:
                            hint = reason[:200]
            except Exception:
                category, confidence, reason = 'UNCERTAIN', 0, 'VLM解析失败，请人工确认'
        return self.protect_texture(asset, triage_values(category, confidence, reason, text, hint, risk))
