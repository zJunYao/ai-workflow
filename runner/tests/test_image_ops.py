import os
from zipfile import ZipFile

import pytest
from openpyxl import load_workbook
from PIL import Image

from runner.app.adapters.image_ops import file_md5, filter_package, include_image, validate_images
from runner.app.config import RESOURCE_LIMIT, inside
from runner.app.schemas import ExpectedItem, FilterRequest, RunnerError, revision_ranges


@pytest.mark.parametrize(('value', 'expected'), [('1,2,3', [(1, 3)]), ('1-3', [(1, 3)]),
    ('8, 3-6, 1, 5-7', [(1, 1), (3, 8)]), ('12,12', [(12, 12)])])
def test_revision_ranges(value, expected):
    assert revision_ranges(value) == expected


@pytest.mark.parametrize('value', ['', '3-1', '0', '-1', '1,', '1-2-3', '9999999999'])
def test_invalid_revision_ranges(value):
    with pytest.raises(ValueError):
        revision_ranges(value)


@pytest.mark.parametrize(('path', 'reverse', 'expected'), [('目录/Quest/a.png', True, True),
    ('目录/QuestExtra/a.png', True, False), ('目录/QUEST/a.PNG', False, False),
    ('目录/not/a.png', False, True), ('目录/Quest/a.png.meta', True, False),
    ('目录/not/a.jpg', False, False)])
def test_include_image(path, reverse, expected):
    assert include_image(path, ['Quest'], reverse) is expected


@pytest.mark.parametrize('path', ['../a.png', 'a/../b.png', r'..\a.png', r'D:\a.png', r'\\host\a.png',
    'NUL.png', 'a/aux/b.png', 'a.png:stream', 'dir. /a.png', '.svn/entries'])
def test_path_whitelist(tmp_path, path):
    with pytest.raises(RunnerError, match='路径'):
        inside(tmp_path, path)


def picture(path, size=(8, 4)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new('RGB', size).save(path)
    return path


def test_validate_images(tmp_path):
    root = tmp_path / 'UISprite'
    good = picture(root / 'good.png')
    picture(root / 'mismatch.png', (7, 4))
    with picture(root / 'large.png').open('ab') as handle:
        handle.truncate(RESOURCE_LIMIT)
    bad = picture(root / 'corrupt.png')
    bad.write_bytes(bad.read_bytes()[:45])
    Image.new('RGB', (8, 4)).save(root / 'not-png.png', format='JPEG')
    names = ['good', 'mismatch', 'large', 'corrupt', 'not-png', 'missing']
    expected = [ExpectedItem(module='UISprite', rel_path=f'{name}.png', width=8, height=4,
                             src_md5=file_md5(good) if name == 'good' else '0' * 32) for name in names]
    result = validate_images(tmp_path, expected, 'strict', RESOURCE_LIMIT)
    assert not result.valid
    assert {issue.rel_path: issue.code for issue in result.issues} == {
        'mismatch.png': 'IMG_SIZE_MISMATCH', 'large.png': 'IMG_OVER_SIZE_LIMIT',
        'corrupt.png': 'IMG_FORMAT_INVALID', 'not-png.png': 'IMG_FORMAT_INVALID', 'missing.png': 'IMG_MISSING'}
    partial = validate_images(tmp_path, [expected[0], expected[-1]], 'partial', RESOURCE_LIMIT)
    assert partial.valid and partial.checked == 0 and partial.pending_next_batch == [expected[0], expected[-1]]


def test_filter_package_preserves_uet_format(tmp_path):
    root = tmp_path / 'UISprite'
    keep = picture(root / '保留' / '图.png')
    picture(root / '移除' / '图.png')
    existing = root / 'readme.txt'
    existing.write_text('保留', encoding='utf-8')
    body = FilterRequest(project_id='test', batch_code='UI1-2', module_name='UISprite', generate_zip=True,
                         keep_items=[{'rel_path': '保留/图.png', 'final_text': '=作为文本', 'highlight_hint': '红色'}])
    response = filter_package(tmp_path, body, lambda _: None)
    assert response['removed'] == 1 and response['kept'] == 1
    assert keep.is_file() and existing.is_file() and not (root / '移除').exists()
    book = load_workbook(response['excel_path'], read_only=True)
    assert list(book['sheet1'].values) == [(1, '保留\\图.png', '=作为文本', '红色')]
    assert book['sheet1']['C1'].data_type == 's'
    book.close()
    with ZipFile(response['zip_path']) as archive:
        assert set(archive.namelist()) == {'UISprite.xlsx', 'UISprite/保留/图.png'}
    assert filter_package(tmp_path, body, lambda _: None)['removed'] == 0


def test_filter_invalid_selection_does_not_delete(tmp_path):
    keep = picture(tmp_path / 'UISprite/图.png')
    body = FilterRequest(project_id='test', batch_code='UI1-2', module_name='UISprite',
                         keep_items=[{'rel_path': '不存在.png'}])
    with pytest.raises(RunnerError):
        filter_package(tmp_path, body, lambda _: None)
    assert keep.is_file()
