import re
import unicodedata
from collections import Counter


def issue(code, title, detail, severity='BLOCKER', *, asset_id=None, patch=None):
    return dict(rule_code=code, title=title, detail=detail, severity=severity,
                asset_item_id=asset_id, auto_fixable=patch is not None, suggested_fix_json=patch)


PLACEHOLDER = re.compile(r'%%|%[sdf]|\{\d+\}')
TAG = re.compile(r'<[^<>\r\n]+>')
HAN = re.compile(r'[\u4e00-\u9fff]')
PUNCTUATION = re.compile('[“”【】]')


def richtext(text):
    tokens, stack = [], []
    for match in TAG.finditer(text):
        token = match.group()
        tag = re.fullmatch(r'<(/?)([^\s=/>]+)([^<>]*)>', token)
        if not tag:
            continue
        close, name, attrs = tag.groups()
        if name not in {'color', 'a'}:
            tokens.append(token)
            continue
        if close:
            if attrs.strip() or not stack or stack.pop() != name:
                return None
        else:
            if name == 'color' and not re.fullmatch(r'\s*=\s*[^\s<>]+\s*', attrs):
                return None
            stack.append(name)
        tokens.append(token)
    return None if stack else tokens


def paired_punctuation(text):
    stack = []
    for mark in PUNCTUATION.findall(text):
        if mark in '“【':
            stack.append(mark)
        elif not stack or stack.pop() != {'”': '“', '】': '【'}[mark]:
            return False
    return not stack


def plain_text(text):
    return PLACEHOLDER.sub('', TAG.sub('', text)).strip()


def display_width(text):
    return sum(2 if unicodedata.east_asian_width(char) in {'W', 'F'} else 1
               for char in text if not unicodedata.combining(char) and unicodedata.category(char)[0] != 'C')


def check_line(source, target, target_lang, location):
    result = []

    def add(code, title, severity='BLOCKER'):
        result.append(issue(code, title, location, severity))

    chinese = target_lang.casefold().startswith('zh')
    if not target.strip():
        add('EMPTY_OR_UNTRANSLATED', '译文为空', 'WARNING')
        return result  # M1 跳过空译文，不会覆盖既有译文。
    left, right = PLACEHOLDER.findall(source), PLACEHOLDER.findall(target)
    # 编号占位符允许按目标语序移动；printf 占位符顺序必须一致。
    if (Counter(left) != Counter(right) or
            [p for p in left if p.startswith('%')] != [p for p in right if p.startswith('%')]):
        add('PLACEHOLDER_MISMATCH', '占位符不一致')
    source_tags, target_tags = richtext(source), richtext(target)
    if target_tags is None or source_tags != target_tags or re.findall(r'\\n|\n', source) != re.findall(r'\\n|\n', target):
        add('RICHTEXT_TAG_MISMATCH', '富文本标签或换行标记不一致')
    if (Counter(PUNCTUATION.findall(source)) != Counter(PUNCTUATION.findall(target))
            or not paired_punctuation(target)):
        add('SPECIAL_PUNCTUATION_MISMATCH', '特殊标点或配对不一致', 'WARNING')
    visible_source, visible_target = plain_text(source), plain_text(target)
    if not chinese and HAN.search(visible_target):
        add('EMPTY_OR_UNTRANSLATED', '非中文译文含残余汉字', 'WARNING')
    if not chinese and 0 < len(visible_source) <= 8 and display_width(visible_target) > 2 * display_width(visible_source):
        add('LENGTH_EXPANSION_RISK', '短词显示宽度超过原文两倍', 'WARNING')
    return result


HEADER_SOURCE = {'原文', '源文', 'source', 'string'}
HEADER_TARGET = {'译文', '翻译', 'translate', 'translation'}


def check_excel(stream, target_lang):
    from openpyxl import load_workbook

    workbook = load_workbook(stream, read_only=True, data_only=False, keep_links=False)
    issues, previous = [], {}
    try:
        for index, (source, target) in enumerate(workbook.active.iter_rows(min_col=1, max_col=2), 1):
            a, b = ('' if cell.value is None else str(cell.value).replace('\r\n', '\n') for cell in (source, target))
            if index == 1 and a.strip().casefold() in HEADER_SOURCE and b.strip().casefold() in HEADER_TARGET:
                continue
            location = f'{workbook.active.title} 第 {index} 行（A 列原文 / B 列译文）'
            if source.data_type == 'f' or target.data_type == 'f':
                issues.append(issue('EXCEL_FORMULA_NOT_ALLOWED', '翻译表不接受公式', location))
                continue
            if not a:
                continue
            if b.strip():
                if a in previous and previous[a] != b:
                    issues.append(issue('EXCEL_DUPLICATE_SOURCE', '重复原文的译文冲突', location))
                previous[a] = b
            issues.extend(check_line(a, b, target_lang, location))
    finally:
        workbook.close()
    return issues


# 本项目的词表格式是每行一个带引号的词条。遇到不明语法只报错，不猜测如何改写。
ENTRY = re.compile(r'''^([ \t]*)(["'])(.*?)\2[ \t]*([,;]?)[ \t]*(?:--[^\r\n]*)?(?:\r?\n)?$''')
OPEN_TABLE = re.compile(r'^(?:return\s+|(?:local\s+)?[\w.]+\s*=\s*)?\{\s*(?:--.*)?$')
INIT = re.compile(r'^[\w.]+\s*=\s*[\w.]+\s+or\s*\{\s*\}\s*(?:--.*)?$')
CLOSE_TABLE = re.compile(r'^\}\s*;?\s*(?:--.*)?$')
VALID_ESCAPE = re.compile(r'''\\(?:[abfnrtvz\\"']|x[0-9a-fA-F]{2}|u\{[0-9a-fA-F]+\}|[0-9]{1,3})''')


def escape_word(word, quote):
    result, pattern, quoting = [], False, False
    offset = percent_count = 0
    while offset < len(word):
        char = word[offset]
        if char == '\\':
            escaped = VALID_ESCAPE.match(word, offset)
            if escaped:
                result.append(escaped.group())
                offset = escaped.end()
                percent_count = 0
                continue
            char, quoting = '\\\\', True
        elif char == quote:
            char, quoting = '\\' + char, True
        elif char in '-*' and percent_count % 2 == 0:
            char, pattern = '%' + char, True
        result.append(char)
        percent_count = percent_count + 1 if char == '%' else 0
        offset += 1
    return ''.join(result), pattern, quoting


def check_mask(text):
    issues = []
    in_table = found_table = False
    needs_separator = False
    for index, line in enumerate(text.splitlines(keepends=True), 1):
        content = line.strip()
        if not content or content.startswith('--') and not content.startswith('--[['):
            continue
        if not in_table and not found_table and INIT.fullmatch(content):
            continue
        if not in_table and not found_table and OPEN_TABLE.fullmatch(content):
            in_table = found_table = True
            continue
        if in_table and CLOSE_TABLE.fullmatch(content):
            in_table = False
            continue
        entry = ENTRY.fullmatch(line) if in_table else None
        location = f'language_mask.lua 第 {index} 行'
        if not entry or re.search(r'''["']\s*[,;]\s*["']''', entry[3]):
            issues.append(issue('LUA_MASK_SYNTAX_CHECK', '词表引号、大括号或行结构异常', location))
            continue
        if needs_separator:
            issues.append(issue('LUA_MASK_SYNTAX_CHECK', '相邻词条缺少分隔符', location))
        needs_separator = not entry[4]
        word, pattern, quoting = escape_word(entry[3], entry[2])
        after = line[:entry.start(3)] + word + line[entry.end(3):]
        patch = dict(line=index, before=line, after=after)
        if pattern:
            issues.append(issue('LUA_MASK_UNESCAPED_PATTERN', '屏蔽词模式字符未转义', location, patch=patch))
        if quoting:
            issues.append(issue('LUA_MASK_UNESCAPED_QUOTE', '屏蔽词引号或反斜线未转义', location, patch=patch))
        if (len(entry[3]) - len(entry[3].rstrip('\\'))) % 2:
            issues.append(issue('LUA_MASK_SYNTAX_CHECK', '词条结尾引号未闭合', location))
    if in_table or not found_table:
        issues.append(issue('LUA_MASK_SYNTAX_CHECK', '词表大括号未配对', 'language_mask.lua'))
    return issues


def apply_mask_patches(text, patches):
    lines = text.splitlines(keepends=True)
    replacements = {}
    for patch in patches:
        index = patch['line'] - 1
        if not 0 <= index < len(lines) or lines[index] not in {patch['before'], patch['after']}:
            raise ValueError('屏蔽词文件已变更，请重新质检后再修复。')
        if index in replacements and replacements[index] != patch['after']:
            raise ValueError('屏蔽词补丁冲突。')
        replacements[index] = patch['after']
    for index, replacement in replacements.items():
        lines[index] = replacement
    return ''.join(lines)
