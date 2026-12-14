import asyncio
import io
import json
from collections import defaultdict
from pathlib import Path

from openpyxl import Workbook, load_workbook

from .qa_rules import HEADER_SOURCE, HEADER_TARGET, check_line, display_width, plain_text
from .translation_qa import atomic_write


LANG_NAMES = {
    'th': '泰语 (Thai)',
    'th-th': '泰语 (Thai)',
    'vi': '越南语 (Vietnamese)',
    'vi-vn': '越南语 (Vietnamese)',
    'zh-tw': '繁体中文 (Traditional Chinese)',
    'zh-hk': '繁体中文 (Traditional Chinese)',
    'en': '英语 (English)',
    'en-us': '英语 (English)',
    'ja': '日语 (Japanese)',
    'ja-jp': '日语 (Japanese)',
    'ko': '韩语 (Korean)',
    'ko-kr': '韩语 (Korean)',
    'id': '印尼语 (Indonesian)',
    'id-id': '印尼语 (Indonesian)',
}

PRIORITY_LABELS = {
    'P0': '需重点复核',
    'P1': '建议抽检',
    'P2': '常规通过',
}

PRIORITY_ORDER = {'P0': 0, 'P1': 1, 'P2': 2}


def language_label(target_lang: str) -> str:
    key = (target_lang or '').strip().casefold()
    return LANG_NAMES.get(key) or LANG_NAMES.get(key.split('-', 1)[0]) or (target_lang or '目标语言')


def _normalize_text(value) -> str:
    if value is None:
        return ''
    return str(value).replace('\r\n', '\n')


def extract_untranslated_and_glossary(
    game_xlsx: Path | None,
    game_json: Path | None,
) -> tuple[list[str], dict[str, str], dict[str, list[str]]]:
    """提取增量未翻译原文（空译文）与 game.json 既有术语表，绝不覆盖已有译文。"""
    glossary: dict[str, str] = {}
    source_files: dict[str, list[str]] = {}
    json_filled: set[str] = set()
    json_untranslated: list[str] = []

    if game_json and game_json.is_file():
        data = json.loads(game_json.read_text(encoding='utf-8-sig'))
        if isinstance(data, dict):
            for key, entry in data.items():
                if not isinstance(key, str) or not key.strip() or not isinstance(entry, dict):
                    continue
                src = _normalize_text(key)
                dst = _normalize_text(entry.get('Translate'))
                files = entry.get('SourceFiles')
                if isinstance(files, list) and files:
                    source_files[src] = [str(item) for item in files[:3]]
                if dst.strip():
                    json_filled.add(src)
                    if 2 <= len(src) <= 16 and '\n' not in src and '\n' not in dst:
                        glossary[src] = dst.strip()
                else:
                    json_untranslated.append(src)

    untranslated: list[str] = []
    seen: set[str] = set()

    if game_xlsx and game_xlsx.is_file():
        workbook = load_workbook(game_xlsx, read_only=True, data_only=True, keep_links=False)
        try:
            for index, row in enumerate(workbook.active.iter_rows(min_col=1, max_col=2), 1):
                src = _normalize_text(row[0].value if len(row) > 0 else None)
                dst = _normalize_text(row[1].value if len(row) > 1 else None)
                if index == 1 and src.strip().casefold() in HEADER_SOURCE and dst.strip().casefold() in HEADER_TARGET:
                    continue
                if not src.strip():
                    continue
                if dst.strip():
                    if 2 <= len(src) <= 16 and '\n' not in src and '\n' not in dst and src not in glossary:
                        glossary[src] = dst.strip()
                    continue
                if src in json_filled or src in seen:
                    continue
                seen.add(src)
                untranslated.append(src)
        finally:
            workbook.close()

    for src in json_untranslated:
        if src not in seen and src not in json_filled:
            seen.add(src)
            untranslated.append(src)

    return untranslated, glossary, source_files


class GlossaryIndex:
    """基于 2-gram 前缀索引的轻量术语匹配器，可在毫秒内从 10 万条 game.json 中召回相关术语。"""

    def __init__(self, glossary: dict[str, str]):
        self.size = len(glossary)
        buckets: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for src, dst in glossary.items():
            if len(src) >= 2 and dst:
                buckets[src[:2]].append((src, dst))
        self._buckets = buckets

    def match(self, sources: list[str], limit: int = 40) -> list[tuple[str, str]]:
        if not self._buckets or not sources:
            return []
        blob = '\n'.join(sources)
        if len(blob) < 2:
            return []
        bigrams = {blob[i:i + 2] for i in range(len(blob) - 1)}
        matched: dict[str, str] = {}
        for prefix in bigrams:
            bucket = self._buckets.get(prefix)
            if not bucket:
                continue
            for term, dst in bucket:
                if term not in matched and term in blob:
                    matched[term] = dst
        ranked = sorted(matched.items(), key=lambda pair: (-len(pair[0]), pair[0]))
        return ranked[:limit]


def build_batches(
    indexed_sources: list[tuple[int, str]],
    batch_size: int = 20,
    max_char_budget: int = 5000,
) -> list[list[tuple[int, str]]]:
    batches: list[list[tuple[int, str]]] = []
    current: list[tuple[int, str]] = []
    chars = 0
    for item in indexed_sources:
        length = len(item[1])
        if current and (len(current) >= batch_size or chars + length > max_char_budget):
            batches.append(current)
            current = []
            chars = 0
        current.append(item)
        chars += length
    if current:
        batches.append(current)
    return batches


def _translate_messages(
    batch_items: list[tuple[int, str]],
    target_lang: str,
    glossary_hits: list[tuple[str, str]],
    source_files: dict[str, list[str]],
) -> list[dict]:
    lang = language_label(target_lang)
    chinese_target = target_lang.casefold().startswith('zh')
    han_rule = '' if chinese_target else '6. 严禁残留未翻译的简体/繁体汉字（代码标签或占位符除外）。\n'
    system_prompt = (
        f'你是资深出海手游本地化翻译专家，负责将游戏增量文案精准翻译为 {lang}（目标语言代码：{target_lang}）。\n'
        '【两步思考策略】（在内部严格按以下两步完成，最终 JSON 只输出第二步精简后的译文）：\n'
        '  第一步【直译保语义】：先对照项目术语表完整理解原文的数值、触发条件、奖励与系统含义，确保零漏译、零误译；\n'
        '  第二步【UI 精简压缩】：在不丢失任何核心语义、数值和条件的前提下，将直译稿压缩成最紧凑地道的游戏内文案：\n'
        '    - 短 UI 按钮/标题/称号/道具/坐骑名（原文 ≤ 8 字）：压缩为最短的游戏惯用词，去掉"的/之/แห่ง/ของ/ที่"等冗余连接词，绝不展开成解释短语；\n'
        '    - 中长描述/规则/公告：省略多余敬语、寒暄词与冗长从句（如泰语非必要不加 ครับ/ค่ะ/กรุณา/โปรด 等填充词），直奔核心数值、条件与效果。\n'
        '【必须严格遵守的红线】（违反任意一条都会导致线上崩溃或乱码）：\n'
        '1. 严格保留所有占位符（%s、%d、%f、%%、{0}、{1} 等），个数必须完全一致，printf 类 % 占位符顺序不可调换。\n'
        '2. 严格原样保留所有富文本/样式标签（如 <t:Default>、</t:Default>、<t:CC04>、<color=#...>、</color>、<style ...>、</style>、<br>、<a>、</a> 等），标签名、属性、顺序和嵌套必须与原文一字不差，只翻译标签之间的自然语言文本。\n'
        '3. 严格保留原文中的所有换行符（实际换行或字面 \\n）数量与位置。\n'
        '4. 优先沿用下面提供的「项目既有术语表」译法，保持全服游戏专有名词统一。\n'
        f'{han_rule}'
        '只输出合法 JSON，不要附带任何解释或 Markdown 之外的多余文字，格式严格为：\n'
        '{"items": [{"id": 0, "translation": "第二步精简后的最终译文"}]}'
    )
    payload_items = []
    for idx, src in batch_items:
        row: dict = {'id': idx, 'source': src}
        files = source_files.get(src)
        if files:
            row['files'] = files
        payload_items.append(row)

    parts = []
    if glossary_hits:
        lines = '\n'.join(f'- {src} => {dst}' for src, dst in glossary_hits)
        parts.append(f'项目既有术语表（请务必统一沿用）：\n{lines}')
    parts.append('待翻译文本列表（请逐条按 id 返回）：\n' + json.dumps(payload_items, ensure_ascii=False))
    return [
        {'role': 'system', 'content': system_prompt},
        {'role': 'user', 'content': '\n\n'.join(parts)},
    ]


def _repair_messages(
    repair_items: list[dict],
    target_lang: str,
    glossary_hits: list[tuple[str, str]],
) -> list[dict]:
    lang = language_label(target_lang)
    system_prompt = (
        f'你是游戏本地化质检修复专家，请根据红线错误提示修复以下 {lang}（{target_lang}）译文。\n'
        '必须满足：占位符（%s/%d/%f/%%/{0}）数量与 printf 顺序完全一致；'
        '所有 <...> 富文本标签原样保留、顺序和嵌套完全一致；换行符数量与原文一致；非中文目标语言不残留汉字；'
        '同时在保证语义准确的前提下尽量精简字数，省略多余填充词与客套语，避免 UI 超框。\n'
        '只输出合法 JSON：{"items": [{"id": 0, "translation": "修复后的译文"}]}'
    )
    parts = []
    if glossary_hits:
        lines = '\n'.join(f'- {src} => {dst}' for src, dst in glossary_hits)
        parts.append(f'参考术语表：\n{lines}')
    parts.append('待修复条目：\n' + json.dumps(repair_items, ensure_ascii=False))
    return [
        {'role': 'system', 'content': system_prompt},
        {'role': 'user', 'content': '\n\n'.join(parts)},
    ]


def _compress_messages(
    compress_items: list[dict],
    target_lang: str,
    glossary_hits: list[tuple[str, str]],
) -> list[dict]:
    lang = language_label(target_lang)
    system_prompt = (
        f'你是游戏 UI 文案精简专家，以下 {lang}（{target_lang}）译文偏长，容易导致游戏界面超框。\n'
        '请在**完全保留原意、核心数值与条件**的前提下，对每条译文做二次精简压缩，尽量控制在目标宽度以内：\n'
        '1. 优先去掉冗余连接词、修饰词与客套语（如泰语多余的 แห่ง/ของ/ที่/การ/กรุณา/โปรด/ครับ/ค่ะ），采用更凝练的游戏惯用词或短语；\n'
        '2. 严禁改动任何占位符（%s/%d/%f/%%/{0}）、<...> 富文本标签及换行符；非中文目标语言严禁残留汉字；\n'
        '3. 优先尊重既有术语表中的核心专有名词。\n'
        '只输出合法 JSON：{"items": [{"id": 0, "translation": "压缩精简后的译文"}]}'
    )
    parts = []
    if glossary_hits:
        lines = '\n'.join(f'- {src} => {dst}' for src, dst in glossary_hits)
        parts.append(f'参考术语表：\n{lines}')
    parts.append('待精简压缩条目：\n' + json.dumps(compress_items, ensure_ascii=False))
    return [
        {'role': 'system', 'content': system_prompt},
        {'role': 'user', 'content': '\n\n'.join(parts)},
    ]


def _needs_compression(source: str, target: str, target_lang: str) -> tuple[bool, int, int]:
    """检测非中文译文是否过长需要二次精简压缩，返回 (是否超长, 当前显示宽度, 建议目标宽度)。"""
    if target_lang.casefold().startswith('zh'):
        return False, 0, 0
    vs, vt = plain_text(source), plain_text(target)
    src_w, dst_w = display_width(vs), display_width(vt)
    if src_w <= 0 or dst_w <= 0:
        return False, dst_w, src_w
    if len(vs) <= 8:
        max_w = max(12, int(src_w * 1.8))
        return dst_w > max_w, dst_w, max_w
    max_w = max(16, int(src_w * 1.65))
    return dst_w > max_w, dst_w, max_w


def _extract_id_map(response: dict | None) -> dict[int, str]:
    if not isinstance(response, dict):
        return {}
    raw_items = response.get('items')
    if not isinstance(raw_items, list):
        return {}
    result: dict[int, str] = {}
    for entry in raw_items:
        if not isinstance(entry, dict) or 'id' not in entry:
            continue
        try:
            item_id = int(entry['id'])
        except (TypeError, ValueError):
            continue
        translation = entry.get('translation')
        if isinstance(translation, str):
            result[item_id] = translation.replace('\r\n', '\n')
    return result


def _evaluate_item(idx: int, src: str, dst: str, target_lang: str, *, retried: bool, compressed: bool = False) -> dict:
    issues = check_line(src, dst, target_lang, f'第 {idx + 1} 条')
    blockers = [item for item in issues if item['severity'] == 'BLOCKER']
    warnings = [item for item in issues if item['severity'] == 'WARNING']
    chinese_target = target_lang.casefold().startswith('zh')
    has_residual_han = (not chinese_target) and any(
        item['rule_code'] == 'EMPTY_OR_UNTRANSLATED' and '残余汉字' in item['title'] for item in warnings
    )
    missing = not dst.strip()

    status = 'FAILED' if (missing or blockers) else 'OK'
    reasons: list[str] = []
    if missing:
        reasons.append('模型未返回有效译文')
    for item in blockers:
        reasons.append(f"[阻断] {item['title']}")
    for item in warnings:
        if not (missing and item['rule_code'] == 'EMPTY_OR_UNTRANSLATED'):
            reasons.append(f"[警告] {item['title']}")
    if retried:
        reasons.append('经 1 次自动修复重试')
    if compressed:
        reasons.append('经二次精简压缩')

    if status == 'FAILED' or has_residual_han:
        priority = 'P0'
    elif retried or warnings or (len(src) >= 120 and '<' in src):
        priority = 'P1'
        if not reasons and len(src) >= 120 and '<' in src:
            reasons.append('长段富文本建议抽检')
    else:
        priority = 'P2'

    return {
        'id': idx,
        'source': src,
        'translation': dst,
        'status': status,
        'retried': retried,
        'compressed': compressed,
        'priority': priority,
        'priority_label': PRIORITY_LABELS[priority],
        'qa_issues': [
            {'rule_code': item['rule_code'], 'severity': item['severity'], 'title': item['title']}
            for item in issues
        ],
        'reasons': reasons,
    }


def _needs_retry(evaluated: dict, target_lang: str) -> bool:
    if evaluated['status'] == 'FAILED':
        return True
    if not target_lang.casefold().startswith('zh'):
        if any(item['rule_code'] == 'EMPTY_OR_UNTRANSLATED' for item in evaluated['qa_issues']):
            return True
    return False


async def _call_translation_json(llm, messages, *, secrets=()):
    """批量文本翻译调用：取消读取/思考超时（wait_for_model=True），保留连接超时并尊重模型配置的推理强度。"""
    try:
        return await llm.chat_json(messages, secrets=secrets, wait_for_model=True)
    except TypeError:
        return await llm.chat_json(messages, secrets=secrets)


async def translate_incremental_texts(
    llm,
    sources: list[str],
    target_lang: str,
    glossary: dict[str, str],
    *,
    source_files: dict[str, list[str]] | None = None,
    progress=None,
    secrets=(),
    batch_size: int = 8,
    max_char_budget: int = 1800,
    max_concurrency: int = 1,
) -> dict:
    """使用内网文本大模型批量翻译增量文案，自动注入术语表、校验占位符/富文本红线并重试 1 次。"""
    source_files = source_files or {}
    glossary_index = GlossaryIndex(glossary)

    def report(message: str):
        if progress:
            progress(message)

    if not sources:
        return {
            'total': 0,
            'translated': 0,
            'failed': 0,
            'retried_count': 0,
            'compressed_count': 0,
            'glossary_size': glossary_index.size,
            'priority_counts': {'P0': 0, 'P1': 0, 'P2': 0},
            'items': [],
        }

    if not getattr(llm, 'text_sdk', None):
        items = [
            {
                'id': idx,
                'source': src,
                'translation': '',
                'status': 'FAILED',
                'retried': False,
                'compressed': False,
                'priority': 'P0',
                'priority_label': PRIORITY_LABELS['P0'],
                'qa_issues': [{'rule_code': 'LLM_DISABLED', 'severity': 'BLOCKER', 'title': '文本大模型未启用'}],
                'reasons': ['未启用文本大模型（copilot_enabled=false）'],
            }
            for idx, src in enumerate(sources)
        ]
        report('未启用文本大模型（copilot_enabled=false），无法执行 AI 自动翻译。')
        return {
            'total': len(sources),
            'translated': 0,
            'failed': len(sources),
            'retried_count': 0,
            'compressed_count': 0,
            'glossary_size': glossary_index.size,
            'priority_counts': {'P0': len(sources), 'P1': 0, 'P2': 0},
            'items': items,
        }

    indexed = list(enumerate(sources))
    batches = build_batches(indexed, batch_size=batch_size, max_char_budget=max_char_budget)
    translations: dict[int, str] = {}
    done_batches = 0
    concurrency = max(1, min(max_concurrency, getattr(llm, 'max_vlm_concurrency', max_concurrency) or max_concurrency))
    sem = asyncio.Semaphore(concurrency)

    report(f'开始 AI 批量翻译：{len(sources)} 条增量文本，共 {len(batches)} 批，并发 {concurrency}。')

    async def run_first_pass(batch_no: int, batch_items: list[tuple[int, str]]):
        nonlocal done_batches
        hits = glossary_index.match([src for _, src in batch_items], limit=25)
        messages = _translate_messages(batch_items, target_lang, hits, source_files)
        async with sem:
            response = await _call_translation_json(llm, messages, secrets=secrets)
        parsed = _extract_id_map(response)
        if not parsed:
            report(f'第 {batch_no}/{len(batches)} 批（{len(batch_items)} 条）未返回有效 JSON，将进入重试。')
        for idx, _ in batch_items:
            if idx in parsed:
                translations[idx] = parsed[idx]
        done_batches += 1
        if done_batches % 3 == 0 or done_batches == len(batches):
            report(f'初译进度：{done_batches}/{len(batches)} 批（已获得 {len(translations)}/{len(sources)} 条译文）。')

    await asyncio.gather(*(run_first_pass(i, b) for i, b in enumerate(batches, 1)))

    evaluated: dict[int, dict] = {}
    retry_candidates: list[dict] = []
    for idx, src in indexed:
        dst = translations.get(idx, '')
        ev = _evaluate_item(idx, src, dst, target_lang, retried=False)
        evaluated[idx] = ev
        if _needs_retry(ev, target_lang):
            retry_candidates.append({
                'id': idx,
                'source': src,
                'previous_translation': dst,
                'errors': ev['reasons'] or ['红线校验未通过'],
            })

    retried_count = 0
    if retry_candidates:
        report(f'红线质检发现 {len(retry_candidates)} 条需自动修复重试…')
        retry_chunks = [retry_candidates[i:i + 5] for i in range(0, len(retry_candidates), 5)]

        async def run_retry(chunk: list[dict]):
            hits = glossary_index.match([item['source'] for item in chunk], limit=25)
            messages = _repair_messages(chunk, target_lang, hits)
            async with sem:
                response = await _call_translation_json(llm, messages, secrets=secrets)
            parsed = _extract_id_map(response)
            for item in chunk:
                idx = item['id']
                if idx in parsed:
                    translations[idx] = parsed[idx]

        await asyncio.gather(*(run_retry(chunk) for chunk in retry_chunks))
        for item in retry_candidates:
            idx = item['id']
            retried_count += 1
            evaluated[idx] = _evaluate_item(idx, item['source'], translations.get(idx, ''), target_lang, retried=True)

    # 二次精简压缩：对红线通过但显示宽度超标的译文，自动触发一次保语义压缩；仅采纳严格更短且红线无损的结果。
    compress_candidates: list[dict] = []
    for idx, src in indexed:
        ev = evaluated[idx]
        if ev['status'] != 'OK':
            continue
        too_long, cur_w, max_w = _needs_compression(src, ev['translation'], target_lang)
        if too_long:
            compress_candidates.append({
                'id': idx,
                'source': src,
                'current_translation': ev['translation'],
                'current_width': cur_w,
                'target_max_width': max_w,
            })

    compressed_count = 0
    if compress_candidates:
        report(f'检测到 {len(compress_candidates)} 条译文偏长，自动触发二次精简压缩…')
        compress_chunks = [compress_candidates[i:i + 8] for i in range(0, len(compress_candidates), 8)]
        compressed_map: dict[int, str] = {}

        async def run_compress(chunk: list[dict]):
            hits = glossary_index.match([item['source'] for item in chunk], limit=25)
            messages = _compress_messages(chunk, target_lang, hits)
            async with sem:
                response = await _call_translation_json(llm, messages, secrets=secrets)
            parsed = _extract_id_map(response)
            for item in chunk:
                idx = item['id']
                if idx in parsed:
                    compressed_map[idx] = parsed[idx]

        await asyncio.gather(*(run_compress(chunk) for chunk in compress_chunks))
        for item in compress_candidates:
            idx = item['id']
            candidate_dst = compressed_map.get(idx, '')
            if not candidate_dst.strip():
                continue
            old_ev = evaluated[idx]
            new_ev = _evaluate_item(idx, item['source'], candidate_dst, target_lang,
                                    retried=old_ev['retried'], compressed=True)
            if new_ev['status'] != 'OK':
                continue
            if not target_lang.casefold().startswith('zh') and any(
                issue['rule_code'] == 'EMPTY_OR_UNTRANSLATED' for issue in new_ev['qa_issues']
            ):
                continue
            old_w = display_width(plain_text(old_ev['translation']))
            new_w = display_width(plain_text(candidate_dst))
            if 0 < new_w < old_w:
                translations[idx] = candidate_dst
                evaluated[idx] = new_ev
                compressed_count += 1
        report(f'二次精简完成：成功压缩 {compressed_count}/{len(compress_candidates)} 条偏长译文。')

    ordered = sorted(evaluated.values(), key=lambda row: (PRIORITY_ORDER[row['priority']], row['id']))
    priority_counts = {'P0': 0, 'P1': 0, 'P2': 0}
    translated_count = 0
    failed_count = 0
    for row in ordered:
        priority_counts[row['priority']] += 1
        if row['status'] == 'OK':
            translated_count += 1
        else:
            failed_count += 1

    report(
        f'AI 增量翻译完成：成功 {translated_count}/{len(sources)} 条，失败 {failed_count} 条，'
        f"自动重试 {retried_count} 条，二次精简 {compressed_count} 条"
        f"（P0: {priority_counts['P0']}, P1: {priority_counts['P1']}, P2: {priority_counts['P2']}）。"
    )
    return {
        'total': len(sources),
        'translated': translated_count,
        'failed': failed_count,
        'retried_count': retried_count,
        'compressed_count': compressed_count,
        'glossary_size': glossary_index.size,
        'priority_counts': priority_counts,
        'items': ordered,
    }


def write_incremental_excel(output_path: Path, items: list[dict]) -> int:
    """只将质检通过的新增译文写入增量 Excel（纯字符串单元格，防止公式注入）。"""
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = 'Content'
    written = 0
    for item in items:
        if item.get('status') != 'OK':
            continue
        src = _normalize_text(item.get('source'))
        dst = _normalize_text(item.get('translation'))
        if not src.strip() or not dst.strip():
            continue
        written += 1
        cell_a = sheet.cell(row=written, column=1, value=src)
        cell_b = sheet.cell(row=written, column=2, value=dst)
        cell_a.data_type = 's'
        cell_b.data_type = 's'
    buffer = io.BytesIO()
    workbook.save(buffer)
    workbook.close()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(output_path, buffer.getvalue())
    return written
