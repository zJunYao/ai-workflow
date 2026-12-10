from pathlib import PurePosixPath


PRIORITY_LABELS = {'P0': '优先复核', 'P1': '重点复核', 'P2': '常规复核', 'P3': '低风险'}
LEGACY_PRIORITIES = {'ai-merge': 'P0', 'mine-full': 'P1', 'theirs-full': 'P3'}
AUTO_FALLBACK_REASON = 'AI 未给出明确可执行结论，已按兜底策略自动执行，请务必事后复核'
CONFIG_EXTS = {'.xlsx', '.xlsm', '.json', '.xml'}
CODE_EXTS = {'.lua', '.cs', '.js', '.ts', '.jsx', '.tsx', '.py', '.php', '.java', '.go', '.rs',
             '.c', '.cpp', '.cc', '.h', '.hpp', '.sql', '.sh', '.ps1', '.bat', '.shader', '.cginc'}


def rate_conflict_review_priority(module_name, path, conflict_meta, advice, accept, threshold=0.80):
    """按命中的最高风险评级，同时保留所有命中原因。"""
    confidence = advice.get('confidence')
    if type(confidence) not in (int, float) or not 0 <= confidence <= 1:
        confidence = None
    source = advice.get('rule_source') or ''
    verify = bool(advice.get('verify_in_game_required'))
    ext = PurePosixPath(path.replace('\\', '/')).suffix.lower()
    risk_factors = [
        ('P0', confidence is None, '置信度缺失或无效'),
        ('P0', confidence is not None and confidence < threshold, f'置信度低于 {threshold:.0%}'),
        ('P0', source == 'auto_fallback', AUTO_FALLBACK_REASON),
        ('P0', advice.get('degraded') or source in {'fallback', 'auto_fallback'}, '研判降级'),
        ('P0', accept == 'ai-merge', 'AI 融合代码'),
        ('P0', verify, '需实机验证'),
        ('P0', conflict_meta.get('tree_conflicted') or conflict_meta.get('kind') == 'tree', 'SVN 树冲突'),
        ('P0', module_name in {'XlsData', '后台配置', '后台脚本'}, f'{module_name} 属于关键配置或后台模块'),
        ('P0', ext in CONFIG_EXTS, f'{ext} 属于表格或配置文件'),
        ('P1', accept == 'mine-full' and source != 'revision_counter', '保留分支版本'),
        ('P1', module_name == 'Lua' or ext in CODE_EXTS, 'Lua 模块或业务代码文件'),
        ('P1', source == 'vlm', '采用视觉模型图片研判'),
    ]
    matches = [(priority, reason) for priority, matched, reason in risk_factors if matched]
    if not matches:
        if module_name in {'UISprite', 'UIAtlas'} and accept == 'theirs-full' and confidence is not None and confidence >= .90:
            matches = [('P3', '图集资源采用主干且置信度至少 90%')]
        else:
            matches = [('P2', '常规冲突，未命中高风险或图集低风险条件')]
    priority = matches[0][0]
    return {'review_priority': priority, 'priority_label': PRIORITY_LABELS[priority],
            'priority_reasons': [reason for _, reason in matches], 'confidence': confidence,
            'rule_source': source, 'verify_in_game_required': verify}


def review_priority(entry):
    priority = entry.get('review_priority')
    return priority if priority in PRIORITY_LABELS else LEGACY_PRIORITIES.get(entry.get('accept'), 'P2')


def review_priority_counts(entries):
    counts = dict.fromkeys(PRIORITY_LABELS, 0)
    for entry in entries:
        counts[review_priority(entry)] += 1
    return counts
