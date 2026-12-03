from unittest.mock import Mock

import pytest

from examples import uu_mass_update_categories as script
from examples.uu_mass_update_categories import apply_changes, prepare, read_requests


@pytest.fixture
def catalog():
    return {
        'channels': [
            {'oid': 'c1', 'title': 'Faculty A', 'parent_oid': None},
            {'oid': 'c2', 'title': 'Faculty B', 'parent_oid': None},
            {'oid': 'c3', 'title': 'Course', 'parent_oid': 'c1'},
            {'oid': 'c4', 'title': 'Subcourse', 'parent_oid': 'c3'},
        ],
        'videos': [
            {'oid': 'v1', 'title': 'One', 'parent_oid': 'c3', 'categories': 'Hoorcollege\nNiet verwijderen'},
            {'oid': 'v2', 'title': 'Two', 'parent_oid': 'c4', 'categories': ''},
            {'oid': 'v3', 'title': 'Three', 'parent_oid': 'c2', 'categories': 'Hoorcollege'},
        ],
    }


def test_read_requests(tmp_path):
    path = tmp_path / 'input.csv'
    path.write_text('Video;Channel;Add_Category;Remove_Category\n'
                    'v1;c3;hoorcollege;NIET VERWIJDEREN\n', encoding='utf-8')
    assert read_requests(path) == [{
        'video': 'v1', 'channel': 'c3', 'add_category': 'hoorcollege',
        'remove_category': 'NIET VERWIJDEREN',
    }]
    path.write_text('video,channel,add_category,remove_category\n'
                    ',,Hoorcollege,\n', encoding='utf-8')
    with pytest.raises(ValueError, match='video or channel'):
        read_requests(path)


def test_prepare_expands_deduplicates_and_filters(catalog):
    requests = [{
        'video': 'V1', 'channel': 'C3', 'add_category': 'hoorcollege',
        'remove_category': 'niet verwijderen',
    }, {
        'video': 'v3', 'channel': '', 'add_category': '',
        'remove_category': 'Hoorcollege',
    }]
    records = prepare(catalog, requests, {'c1'})
    assert [(r['video_oid'], r['action'], r['category'], r['status']) for r in records] == [
        ('v1', 'remove', 'Niet verwijderen', 'pending'),
        ('v1', 'add', 'hoorcollege', 'skipped'),
        ('v2', 'remove', 'niet verwijderen', 'skipped'),
        ('v2', 'add', 'Hoorcollege', 'pending'),
        ('v3', 'remove', 'Hoorcollege', 'outside_faculty'),
    ]


def test_missing_oid_and_conflicting_actions(catalog):
    row = {'video': 'v9', 'channel': 'c9', 'add_category': 'A', 'remove_category': ''}
    assert [r['status'] for r in prepare(catalog, [row], {'c1'})] == ['not_found', 'not_found']
    row['video'] = 'v2'
    row['channel'] = ''
    row['remove_category'] = 'a'
    with pytest.raises(ValueError, match='Conflicting'):
        prepare(catalog, [row], {'c1'})


def test_dry_run_writes_report_without_updates(catalog, tmp_path, monkeypatch, capsys):
    source = tmp_path / 'input.csv'
    source.write_text('video,channel,add_category,remove_category\n'
                      'v2,,Hoorcollege,\n', encoding='utf-8')
    report = tmp_path / 'report.csv'
    client = Mock()
    client.get_catalog.return_value = catalog
    monkeypatch.setattr(script, 'NudgisClient', lambda _: client)
    monkeypatch.setattr('builtins.input', lambda _: '1')
    script.main(['--conf', 'config.json', '--csv', str(source), '--report', str(report)])
    assert 'Fetching catalog to list faculties...' in capsys.readouterr().out
    assert 'pending' in report.read_text(encoding='utf-8-sig')
    client.api.assert_not_called()


@pytest.mark.parametrize('choice,expected', [('0', 'pending'), ('', 'pending'), ('2', 'outside_faculty'),
                                              ('1, 2', 'pending')])
def test_faculty_menu_choices(catalog, tmp_path, monkeypatch, choice, expected):
    source = tmp_path / 'input.csv'
    source.write_text('video,channel,add_category,remove_category\n'
                      'v2,,Hoorcollege,\n', encoding='utf-8')
    report = tmp_path / 'report.csv'
    client = Mock()
    client.get_catalog.return_value = catalog
    monkeypatch.setattr(script, 'NudgisClient', lambda _: client)
    monkeypatch.setattr('builtins.input', lambda _: choice)
    script.main(['--conf', 'config.json', '--csv', str(source), '--report', str(report)])
    assert expected in report.read_text(encoding='utf-8-sig')
    client.api.assert_not_called()


@pytest.mark.parametrize('choice', ['x', '3', '0,1', '-1'])
def test_invalid_faculty_menu_choices(catalog, tmp_path, monkeypatch, choice):
    client = Mock()
    client.get_catalog.return_value = catalog
    monkeypatch.setattr(script, 'NudgisClient', lambda _: client)
    monkeypatch.setattr('builtins.input', lambda _: choice)
    with pytest.raises(SystemExit) as exc:
        script.main(['--conf', 'config.json', '--csv', str(tmp_path / 'input.csv')])
    assert exc.value.code == 2
    client.api.assert_not_called()


def test_apply_changes_updates_only_confirmed_oids(catalog):
    requests = [{'video': '', 'channel': 'c3', 'add_category': 'Hoorcollege',
                 'remove_category': ''}]
    records = prepare(catalog, requests, {'c1'})
    client = Mock()
    client.api.return_value = {'updated': {}}
    apply_changes(client, records)
    client.api.assert_called_once_with('catalog/bulk-update-categories/', method='post', data={
        'oids': 'v2', 'action': 'add', 'category': 'Hoorcollege',
    })
    assert records[-1]['status'] == 'error'
    assert records[-1]['reason'] == 'Server did not confirm update'
