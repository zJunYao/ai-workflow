import pytest
from PIL import Image

from server.app.ai.atlas_diagnose import diagnose_atlas_overflow


def save_png(root, name, size):
    path = root / 'main_ui' / name
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new('RGBA', size).save(path)


def test_compare_atlas_sizes_and_top_five(tmp_path):
    trunk, branch = tmp_path / 'trunk', tmp_path / 'branch'
    save_png(trunk, 'common.PNG', (10, 20))
    save_png(branch, 'common.PNG', (20, 20))
    for width in range(1, 7):
        save_png(branch, f'extra/{width}.png', (width, 100))
    (branch / 'main_ui' / 'broken.png').write_bytes(b'not an image')
    result = diagnose_atlas_overflow(trunk, branch, 'main_ui', 64)

    assert (result['trunk_count'], result['branch_count']) == (1, 7)
    assert (result['trunk_total_area'], result['branch_total_area']) == (200, 2500)
    assert result['max_atlas_area'] == 4096
    assert result['branch_area_ratio'] == pytest.approx(2500 / 4096)
    assert result['branch_only_files'] == [f'extra/{n}.png' for n in range(1, 7)]
    assert [(row['rel_path'], row['trunk_width'], row['width']) for row in result['size_changed_files']] == [
        ('common.PNG', 10, 20),
    ]
    assert [row['area'] for row in result['top_move_candidates']] == [600, 500, 400, 400, 300]
    assert result['top_move_candidates'][0]['ratio'] == pytest.approx(600 / 4096)
    assert result['skipped']['branch'] == ['broken.png']


@pytest.mark.parametrize('name', ['..', '../secret', 'main_ui/nested', r'main_ui\nested', 'C:other', 'CON', 'main_ui.'])
def test_invalid_atlas_names_are_rejected(tmp_path, name):
    with pytest.raises(ValueError):
        diagnose_atlas_overflow(tmp_path, tmp_path, name)


def test_absent_branch_is_not_an_empty_existing_atlas(tmp_path):
    trunk, branch = tmp_path / 'trunk', tmp_path / 'branch'
    save_png(trunk, 'only.png', (2, 3))
    result = diagnose_atlas_overflow(trunk, branch, 'main_ui')
    assert result['trunk_exists'] and not result['branch_exists']
    assert result['max_atlas_area'] == 1048576
    with pytest.raises(FileNotFoundError):
        diagnose_atlas_overflow(trunk, branch, 'other')
