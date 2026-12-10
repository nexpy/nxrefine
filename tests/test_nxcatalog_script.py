"""Tests for the nxcatalog command-line script."""

import pytest

from nxrefine.nxcatalog import NXCatalog
from nxrefine.scripts.nxcatalog import FAILED, SUCCESS, ProgressBar, main
from test_catalog import data_tree  # noqa: F401


def run(database, *args):
    return main(['-D', str(database), *args])


def test_add_root_creates_and_fills_the_catalog(tmp_path, data_tree):  # noqa: F811
    database = tmp_path / 'server' / 'nxcatalog.db'
    assert run(database, '-a', str(data_tree)) == SUCCESS
    catalog = NXCatalog(database)
    assert catalog.roots == [data_tree.resolve()]
    assert len(catalog.get_scans()) == 3
    assert len(catalog.get_parents()) == 1


def test_update_skips_unchanged_files(tmp_path, data_tree, capsys):  # noqa: F811
    database = tmp_path / 'nxcatalog.db'
    run(database, '-a', str(data_tree))
    capsys.readouterr()
    assert run(database) == SUCCESS
    assert '0 files read, 4 unchanged' in capsys.readouterr().out


def test_rebuild_rereads_all_files(tmp_path, data_tree, capsys):  # noqa: F811
    database = tmp_path / 'nxcatalog.db'
    run(database, '-a', str(data_tree))
    capsys.readouterr()
    assert run(database, '--rebuild') == SUCCESS
    assert '4 files read, 0 unchanged' in capsys.readouterr().out


def test_remove_root_empties_the_catalog(tmp_path, data_tree):  # noqa: F811
    database = tmp_path / 'nxcatalog.db'
    run(database, '-a', str(data_tree))
    assert run(database, '-r', str(data_tree), '--no-update') == SUCCESS
    catalog = NXCatalog(database)
    assert catalog.roots == []
    assert catalog.get_scans() == []


def test_list_does_not_update(tmp_path, data_tree, capsys):  # noqa: F811
    database = tmp_path / 'nxcatalog.db'
    run(database, '-a', str(data_tree), '--no-update')
    assert run(database, '--list') == SUCCESS
    output = capsys.readouterr().out
    assert str(data_tree.resolve()) in output
    assert '0 experiments, 0 parents, 0 scans' in output


def test_adding_a_missing_directory_fails(tmp_path):
    database = tmp_path / 'nxcatalog.db'
    assert run(database, '-a', str(tmp_path / 'missing'),
               '--no-update') == FAILED
    assert NXCatalog(database).roots == []


def test_update_without_roots_fails(tmp_path, capsys):
    assert run(tmp_path / 'nxcatalog.db') == FAILED
    assert 'No root directories' in capsys.readouterr().err


def test_update_option_updates_without_changing_roots(tmp_path, data_tree,  # noqa: F811
                                                      capsys):
    database = tmp_path / 'nxcatalog.db'
    run(database, '-a', str(data_tree))
    capsys.readouterr()
    assert run(database, '-u') == SUCCESS
    assert '0 files read, 4 unchanged' in capsys.readouterr().out


def test_update_conflicts_with_no_update_and_list(tmp_path):
    for option in ('--no-update', '--list'):
        with pytest.raises(SystemExit):
            run(tmp_path / 'nxcatalog.db', '-u', option)


def test_progress_bar_is_drawn_on_one_line_for_a_terminal(tmp_path, data_tree,  # noqa: F811
                                                          capsys, monkeypatch):
    monkeypatch.setattr('sys.stdout.isatty', lambda: True, raising=False)
    bar = ProgressBar()
    bar.update(2, 4)
    bar.update(4, 4)
    bar.finish()
    output = capsys.readouterr().out
    assert output.count('\n') == 1
    assert '\r[' + '#' * 20 + '.' * 20 + '] 2 / 4' in output
    assert '\r[' + '#' * 40 + '] 4 / 4' in output


def test_progress_bar_is_not_drawn_without_a_terminal(capsys):
    bar = ProgressBar()
    bar.update(2, 4)
    bar.finish()
    assert capsys.readouterr().out == ''
