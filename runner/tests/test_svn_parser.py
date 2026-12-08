import sys

import pytest

from runner.app.adapters.external_exe import decode_output, run_process
from runner.app.adapters.svn_cli import DiffEntry, parse_diff, parse_log, parse_status
from runner.app.schemas import RunnerError


def test_log_xml_preserves_chinese_and_multiline_message():
    entries = parse_log('''<?xml version="1.0" encoding="UTF-8"?><log>
    <logentry revision="5"><author>研发</author><date>2026-01-10T09:00:00Z</date>
    <msg>第一行 &amp; 图集\n第二行</msg></logentry><logentry revision="2"/></log>''')
    assert entries[0].model_dump(exclude_unset=True) == {'rev': 5, 'author': '研发', 'date': '2026-01-10T09:00:00Z',
                                     'message': '第一行 & 图集\n第二行'}
    assert entries[1].message == ''


def test_diff_xml_handles_paths_with_spaces_and_deletions():
    entries = parse_diff('''<diff><paths><path kind="file" item="added" props="none">D:/项目/一 张.png</path>
    <path kind="dir" item="deleted" props="none">D:/项目/目录</path></paths></diff>''')
    assert entries == [DiffEntry('D:/项目/一 张.png', 'added', 'file'), DiffEntry('D:/项目/目录', 'deleted', 'dir')]


def test_status_xml_checks_property_changes_and_conflicts():
    nodes = ['<entry path="%s"><wc-status item="%s" props="%s"/></entry>' % (str(i), item, props)
             for i, (item, props) in enumerate([('added', 'none'), ('modified', 'normal'),
                 ('deleted', 'none'), ('unversioned', 'none'), ('normal', 'modified'), ('normal', 'normal'),
                 ('missing', 'none'), ('normal', 'conflicted')])]
    entries = parse_status('<status><target path=".">' + ''.join(nodes) + '</target></status>')
    assert [entry.status for entry in entries] == ['A', 'M', 'D', '?', 'M', '!', 'C']


@pytest.mark.parametrize('encoding', ['utf-8', 'utf-8-sig', 'gbk'])
def test_decode_output(encoding):
    assert decode_output('新增：图集'.encode(encoding)) == '新增：图集'


def test_process_timeout():
    with pytest.raises(RunnerError) as error:
        run_process(sys.executable, ['-c', 'import time; time.sleep(30)'], 0.2, lambda _: None, tool='TEST')
    assert error.value.info.code == 'TEST_TIMEOUT'
