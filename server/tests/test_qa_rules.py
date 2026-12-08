import io

from openpyxl import Workbook
import pytest

from server.app.ai.qa_rules import apply_mask_patches, check_excel, check_line, check_mask
from server.app.ai.translation_qa import digest, fix_mask
from server.app.config import QAWorkspace


def codes(issues):
    return {item['rule_code'] for item in issues}


def test_text_rules_and_language():
    source = '<color=red>“【确定】” %s %d %f %% {0}</color>\\n'
    target = '<color=红>【確定 %d %s %% {1}</color>'
    assert codes(check_line(source, target, 'vi-VN', '第 1 行')) == {
        'PLACEHOLDER_MISMATCH', 'RICHTEXT_TAG_MISMATCH', 'SPECIAL_PUNCTUATION_MISMATCH', 'EMPTY_OR_UNTRANSLATED'}
    assert not check_line('确定', '確定', 'zh-TW', '')
    assert codes(check_line('确定', '確定', 'vi-VN', '')) == {'EMPTY_OR_UNTRANSLATED'}
    assert codes(check_line('确认', 'Xác nhận thông tin', 'vi-VN', '')) == {'LENGTH_EXPANSION_RISK'}
    assert codes(check_line('确认', '', 'zh-TW', '')) == {'EMPTY_OR_UNTRANSLATED'}
    assert not check_line('<a href="id">%s %d %f %% {0} {1}</a>', '<a href="id">%s %d %f %% {1} {0}</a>', 'vi-VN', '')
    assert codes(check_line('<a href="id">%s</a>', '<a href="id">%s', 'vi-VN', '')) == {'RICHTEXT_TAG_MISMATCH'}


def test_excel_validation():
    book = Workbook()
    for row in [('原文', '译文'), ('确认', 'OK'), ('确认', 'Yes'), ('余额', '=1+1'), ('取消', None)]:
        book.active.append(row)
    stream = io.BytesIO()
    book.save(stream)
    assert codes(check_excel(stream, 'zh-TW')) == {'EXCEL_DUPLICATE_SOURCE', 'EXCEL_FORMULA_NOT_ALLOWED', 'EMPTY_OR_UNTRANSLATED'}


def test_mask_fix_is_atomic_idempotent_and_preserves_bytes(tmp_path):
    text = 'Language = Language or {}\r\nLanguage.Mask = {\r\n"vip%%*free-a", -- "注释"\r\n"some"word\\q",\r\n"already%-ok%*",\r\n}\r\n'
    issues = check_mask(text)
    assert codes(issues) == {'LUA_MASK_UNESCAPED_PATTERN', 'LUA_MASK_UNESCAPED_QUOTE'}
    edits = [row['suggested_fix_json'] for row in issues]
    fixed = apply_mask_patches(text, edits)
    assert 'vip%%%*free%-a' in fixed and 'some\\"word\\\\q' in fixed
    assert not check_mask(fixed)
    assert 'LUA_MASK_SYNTAX_CHECK' in codes(check_mask('Language.Mask = {\n"broken\n'))
    assert 'LUA_MASK_SYNTAX_CHECK' in codes(check_mask('Language.Mask = {\n"first"\n"second"\n}\n'))
    with pytest.raises(ValueError, match='已变更'):
        apply_mask_patches(text.replace('vip', 'other'), edits)
    root = tmp_path / 'return'
    root.mkdir()
    path = root / 'language_mask.lua'
    original = text.encode('utf-8-sig')
    path.write_bytes(original)
    workspace = QAWorkspace(art_root=root, branch_root=tmp_path)
    backup = tmp_path / 'backups' / 'language_mask.lua'
    for _ in range(2):
        fix_mask(workspace, path.name, digest(original), edits, backup)
    assert backup.read_bytes() == original
    assert path.read_bytes() == fixed.encode('utf-8-sig')
