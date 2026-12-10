"""基于 SVN 冲突块（<<<<<<< / ======= / >>>>>>>）的精准代码与配置融合辅助模块。"""

import json
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

FUSION_TEXT_EXTS = {
    '.lua', '.cs', '.cpp', '.cc', '.c', '.h', '.hpp', '.py', '.js', '.ts', '.tsx',
    '.xml', '.json', '.yaml', '.yml', '.txt', '.csv', '.tsv', '.ini', '.cfg',
    '.shader', '.cginc', '.sh', '.bat', '.ps1', '.prefab',
}
MAX_FUSION_BYTES = 2 * 1024 * 1024
MAX_FUSION_BLOCKS = 15


@dataclass(frozen=True)
class ConflictBlock:
    index: int
    start_line: int
    end_line: int  # exclusive
    before_context: str
    mine: str
    base: str
    theirs: str
    after_context: str


def read_text_preserve_eol(path: Path) -> tuple[str, str] | None:
    if not path.is_file() or path.suffix.lower() not in FUSION_TEXT_EXTS:
        return None
    try:
        if path.stat().st_size > MAX_FUSION_BYTES:
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    if b'\x00' in raw:
        return None
    try:
        text = raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        text = raw.decode('gbk', errors='replace')
    eol = '\r\n' if '\r\n' in text else '\n'
    return text.replace('\r\n', '\n'), eol


def extract_conflict_blocks(normalized_text: str, context_lines: int = 15) -> list[ConflictBlock]:
    lines = normalized_text.split('\n')
    blocks: list[ConflictBlock] = []
    i = 0
    total = len(lines)
    while i < total:
        if lines[i].startswith('<<<<<<<'):
            start = i
            i += 1
            mine_lines: list[str] = []
            base_lines: list[str] = []
            theirs_lines: list[str] = []
            section = 'mine'
            closed = False
            while i < total:
                line = lines[i]
                if line.startswith('|||||||') and section == 'mine':
                    section = 'base'
                elif line.startswith('=======') and section in {'mine', 'base'}:
                    section = 'theirs'
                elif line.startswith('>>>>>>>') and section == 'theirs':
                    end = i + 1
                    closed = True
                    before = '\n'.join(lines[max(0, start - context_lines):start])
                    after = '\n'.join(lines[end:min(total, end + context_lines)])
                    blocks.append(ConflictBlock(
                        index=len(blocks), start_line=start, end_line=end,
                        before_context=before, mine='\n'.join(mine_lines),
                        base='\n'.join(base_lines), theirs='\n'.join(theirs_lines),
                        after_context=after,
                    ))
                    i = end
                    break
                else:
                    if section == 'mine':
                        mine_lines.append(line)
                    elif section == 'base':
                        base_lines.append(line)
                    else:
                        theirs_lines.append(line)
                i += 1
            if not closed:
                return []
        else:
            i += 1
    return blocks


def apply_fused_blocks(normalized_text: str, eol: str, blocks: list[ConflictBlock],
                       merged_blocks: list[dict], suffix: str) -> tuple[str, str] | None:
    if not blocks or len(blocks) > MAX_FUSION_BLOCKS:
        return None
    by_index: dict[int, str] = {}
    for item in merged_blocks:
        idx = item.get('index')
        code = item.get('resolved_code')
        if type(idx) is not int or not isinstance(code, str):
            return None
        code = code.replace('\r\n', '\n')
        for marker in ('<<<<<<<', '=======', '>>>>>>>'):
            if any(line.startswith(marker) for line in code.split('\n')):
                return None
        by_index[idx] = code
    if set(by_index.keys()) != {b.index for b in blocks}:
        return None

    lines = normalized_text.split('\n')
    out_lines: list[str] = []
    cursor = 0
    preview_parts: list[str] = []
    for b in blocks:
        out_lines.extend(lines[cursor:b.start_line])
        resolved = by_index[b.index]
        if resolved != '':
            out_lines.extend(resolved.split('\n'))
        cursor = b.end_line
        preview_parts.append(f'-- 冲突块 #{b.index + 1}（行 {b.start_line + 1}~{b.end_line}）融合结果 --\n{resolved}')
    out_lines.extend(lines[cursor:])
    assembled = '\n'.join(out_lines)

    # 再次确保全文无任何残留冲突标记。
    for marker in ('<<<<<<<', '=======', '>>>>>>>'):
        if any(line.startswith(marker) for line in out_lines):
            return None

    # 对结构化配置文件做基础语法校验，避免 AI 融合破坏 JSON/XML 结构。
    ext = suffix.lower()
    if ext == '.json':
        try:
            json.loads(assembled)
        except ValueError:
            return None
    elif ext == '.xml':
        try:
            ET.fromstring(assembled)
        except ET.ParseError:
            return None

    final_content = assembled.replace('\n', eol) if eol != '\n' else assembled
    preview = '\n\n'.join(preview_parts)[:4000]
    return final_content, preview
