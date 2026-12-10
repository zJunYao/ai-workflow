from fnmatch import fnmatchcase

import regex


RULES = {'IMAGE_ALWAYS_KEEP': 'NEED_TRANSLATE', 'IMAGE_ALWAYS_DROP': 'NO_TEXT_DROP'}
AUTO_REVIEWER = 'AI自动初筛'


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
                if (confidence < .85 or (category == 'NO_TEXT_DROP' and (result.has_text or text.strip()))
                        or (category == 'NEED_TRANSLATE' and not result.has_text)):
                    category = 'UNCERTAIN'
            except Exception:
                category, confidence, reason = 'UNCERTAIN', 0, 'VLM解析失败，请人工确认'
        return self.protect_texture(asset, triage_values(category, confidence, reason, text, hint, risk))
