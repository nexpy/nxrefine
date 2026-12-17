"""Tests for the NXCatalog database of experiments, parents and scans."""

import os
import sqlite3

import pytest
from nexusformat.nexus import (NeXusError, NXdata, NXentry, NXfield,
                               NXinstrument, NXparameters, NXprocess,
                               NXsample, NXsubentry, nxopen)

from nxrefine.nxcatalog import FILE_TASKS, NXCatalog, file_summary
from nxrefine.nxdatabase import DONE, NOT_STARTED, NXDatabase


def make_scan(path, temperature, parent='sample_scans.nxs', done=(),
              field=None, settings=None):
    """Create a wrapper file with one entry and the tasks marked as done.

    A parent of None creates a scan that deliberately has no parent, whose
    own scan settings can be given. An empty parent creates a scan with no
    nxscans group, which falls back to the sample's scans file. A field
    defines the electric field of the sample.
    """
    with nxopen(path, 'w') as root:
        root['entry'] = NXentry()
        root['entry/sample'] = NXsample(
            name='sample', chemical_formula='NaCl',
            space_group='F m -3 m', temperature=temperature,
            unitcell_a=5.6)
        if field is not None:
            root['entry/sample/electric_field'] = field
        root['entry/instrument'] = NXinstrument()
        if parent is None:
            root['entry/nxscans'] = NXprocess()
            if settings:
                root['entry/nxscans/settings'] = NXparameters(**settings)
        elif parent:
            root['entry/nxscans'] = NXprocess(parent=parent)
        root['f1'] = NXentry(data=NXdata(), instrument=NXinstrument())
        for task in done:
            root['f1'][task] = NXprocess()


def make_parent(path, scans, **settings):
    with nxopen(path, 'w') as root:
        root['entry'] = NXentry()
        root['entry/sample'] = NXsample(space_group='F m -3 m',
                                        unitcell_a=5.6)
        root['entry/nxscans'] = NXprocess(
            scans=NXfield(scans), selected=NXfield([True] * len(scans)),
            settings=NXparameters(**settings))


@pytest.fixture
def data_tree(tmp_path):
    """Create an experiment with a parent, two scans and a parentless scan."""
    experiment = tmp_path / 'exp1'
    (experiment / 'tasks').mkdir(parents=True)
    label = experiment / 'sample' / 'label'
    label.mkdir(parents=True)
    make_parent(label / 'sample_scans.nxs', ['sample_100K', 'sample_200K'])
    make_scan(label / 'sample_100K.nxs', 100.0, done=['nxlink'])
    make_scan(label / 'sample_200K.nxs', 200.0)
    make_scan(label / 'sample_300K.nxs', 300.0, parent=None)
    (tmp_path / 'not_an_experiment' / 'sample' / 'label').mkdir(parents=True)
    return tmp_path


@pytest.fixture
def catalog(tmp_path, data_tree):
    catalog = NXCatalog(tmp_path / 'server' / 'nxcatalog.db')
    catalog.add_root(data_tree)
    return catalog


def test_scan_tree(catalog):
    counts = catalog.scan_tree()
    assert counts['experiments'] == 1
    assert counts['failed'] == 0
    assert [e['name'] for e in catalog.get_experiments()] == ['exp1']
    parents = catalog.get_parents()
    assert len(parents) == 1
    assert parents[0]['n_scans'] == 2
    assert parents[0]['n_selected'] == 2
    scans = {s['scan']: s for s in catalog.get_scans()}
    assert set(scans) == {'100K', '200K', '300K'}
    assert scans['100K']['temperature'] == 100.0
    assert scans['100K']['chemical_formula'] == 'NaCl'
    assert scans['100K']['unitcell_a'] == 5.6
    assert scans['100K']['path'] == 'exp1/sample/label/sample_100K.nxs'


def test_parent_link(catalog):
    catalog.scan_tree()
    scans = {s['scan']: s for s in catalog.get_scans()}
    assert scans['100K']['parent_file'] == 'sample_scans.nxs'
    assert scans['200K']['parent_id'] == scans['100K']['parent_id']
    assert scans['100K']['parent_n_selected'] == 2
    assert scans['300K']['parent_id'] is None
    assert scans['300K']['parent_file'] is None
    parent = catalog.get_parents()[0]
    assert parent['experiment'] == 'exp1'
    assert parent['file'] == 'sample_scans.nxs'
    assert parent['n_linked'] == 2
    assert parent['root'] == str(catalog.roots[0])


def test_status_matches_database(catalog, data_tree):
    catalog.scan_tree()
    scans = {s['scan']: s for s in catalog.get_scans()}
    assert scans['100K']['nxlink'] == DONE
    assert scans['200K']['nxlink'] == NOT_STARTED
    scan_file = data_tree / 'exp1/sample/label/sample_100K.nxs'
    with nxopen(scan_file) as root:
        status, _ = NXDatabase.get_root_status(root)
    assert all(scans['100K'][task] == value
               for task, value in status.items())


def test_nxload_from_raw_files(catalog, data_tree):
    scan_directory = data_tree / 'exp1/sample/label/100K'
    scan_directory.mkdir()
    (scan_directory / 'f1.h5').touch()
    catalog.scan_tree()
    scans = {s['scan']: s for s in catalog.get_scans()}
    assert scans['100K']['nxload'] == DONE
    assert scans['200K']['nxload'] == NOT_STARTED


def test_update_is_incremental(catalog, data_tree):
    catalog.scan_tree()
    counts = catalog.scan_tree()
    assert counts['read'] == 0
    assert counts['unchanged'] == 4
    scan_file = data_tree / 'exp1/sample/label/sample_200K.nxs'
    make_scan(scan_file, 250.0, done=['nxlink'])
    counts = catalog.scan_tree()
    assert counts['read'] == 1
    scans = {s['scan']: s for s in catalog.get_scans()}
    assert scans['200K']['temperature'] == 250.0
    assert scans['200K']['nxlink'] == DONE


def test_vanished_files_are_removed(catalog, data_tree):
    catalog.scan_tree()
    (data_tree / 'exp1/sample/label/sample_300K.nxs').unlink()
    (data_tree / 'exp1/sample/label/sample_scans.nxs').unlink()
    catalog.scan_tree()
    scans = {s['scan']: s for s in catalog.get_scans()}
    assert set(scans) == {'100K', '200K'}
    assert catalog.get_parents() == []
    assert all(s['parent_id'] is None for s in scans.values())


@pytest.fixture
def second_disk(tmp_path):
    """Create a second root with an experiment of the same name."""
    disk = tmp_path / 'disk2'
    (disk / 'exp1' / 'tasks').mkdir(parents=True)
    (disk / 'exp2' / 'tasks').mkdir(parents=True)
    for experiment in ('exp1', 'exp2'):
        label = disk / experiment / 'sample' / 'label'
        label.mkdir(parents=True)
        make_scan(label / 'sample_400K.nxs', 400.0, parent=None)
    return disk


def test_multiple_roots(catalog, data_tree, second_disk):
    catalog.add_root(second_disk)
    catalog.add_root(second_disk)
    assert catalog.roots == [data_tree.resolve(), second_disk.resolve()]
    counts = catalog.scan_tree()
    assert counts['experiments'] == 3
    assert counts['missing'] == []
    scans = catalog.get_scans()
    assert len(scans) == 5
    assert {s['root'] for s in scans} == {str(data_tree.resolve()),
                                          str(second_disk.resolve())}
    assert [s['experiment'] for s in scans].count('exp1') == 4
    assert len(catalog.get_experiments()) == 3
    exp1 = [s for s in scans if s['scan'] == '400K'
            and s['experiment'] == 'exp1']
    assert exp1[0]['parent_id'] is None
    assert len(catalog.get_parents()) == 1


def test_update_file_on_second_root(catalog, second_disk):
    catalog.add_root(second_disk)
    catalog.scan_tree()
    scan_file = second_disk / 'exp2/sample/label/sample_400K.nxs'
    make_scan(scan_file, 450.0, parent=None)
    assert catalog.update_file(scan_file)
    scans = [s for s in catalog.get_scans() if s['experiment'] == 'exp2']
    assert scans[0]['temperature'] == 450.0
    assert scans[0]['root'] == str(second_disk.resolve())


def test_remove_root(catalog, data_tree, second_disk):
    catalog.add_root(second_disk)
    catalog.scan_tree()
    catalog.remove_root(second_disk)
    assert catalog.roots == [data_tree.resolve()]
    assert len(catalog.get_scans()) == 3
    assert len(catalog.get_experiments()) == 1


def test_unreachable_root_is_kept(catalog, data_tree, second_disk):
    catalog.add_root(second_disk)
    catalog.scan_tree()
    second_disk.rename(second_disk.parent / 'unmounted')
    counts = catalog.scan_tree()
    assert counts['missing'] == [str(second_disk.resolve())]
    assert len(catalog.get_scans()) == 5
    counts = catalog.scan_tree(update=False)
    assert len(catalog.get_scans()) == 5


def test_scan_without_roots(tmp_path):
    catalog = NXCatalog(tmp_path / 'nxcatalog.db')
    with pytest.raises(NeXusError):
        catalog.scan_tree()


def test_old_schema_is_replaced(tmp_path):
    database = tmp_path / 'nxcatalog.db'
    connection = sqlite3.connect(database)
    connection.execute('create table meta (key text, value text)')
    connection.execute('create table experiments (id integer, path text)')
    connection.commit()
    connection.close()
    catalog = NXCatalog(database)
    assert catalog.roots == []
    assert catalog.get_experiments() == []


def test_cancel(catalog):
    counts = catalog.scan_tree(cancel=lambda: True)
    assert counts['stopped']
    assert catalog.get_scans() == []


def test_update_file(catalog, data_tree):
    catalog.scan_tree()
    scan_file = data_tree / 'exp1/sample/label/sample_200K.nxs'
    make_scan(scan_file, 250.0, done=['nxlink'])
    assert catalog.update_file(scan_file)
    scans = {s['scan']: s for s in catalog.get_scans()}
    assert scans['200K']['temperature'] == 250.0
    assert scans['200K']['nxlink'] == DONE
    assert scans['100K']['temperature'] == 100.0
    assert scans['200K']['parent_file'] == 'sample_scans.nxs'


def test_update_new_file_and_parent(catalog, data_tree):
    label = data_tree / 'exp1/sample/label'
    assert catalog.update_file(label / 'sample_100K.nxs')
    scans = catalog.get_scans()
    assert [s['scan'] for s in scans] == ['100K']
    assert scans[0]['parent_file'] == 'sample_scans.nxs'
    assert catalog.get_experiments()[0]['n_scans'] == 1


def test_update_removed_file(catalog, data_tree):
    catalog.scan_tree()
    scan_file = data_tree / 'exp1/sample/label/sample_300K.nxs'
    scan_file.unlink()
    assert catalog.update_file(scan_file)
    assert {s['scan'] for s in catalog.get_scans()} == {'100K', '200K'}


def test_update_file_ignores_other_files(catalog, data_tree, tmp_path):
    label = data_tree / 'exp1/sample/label'
    make_scan(label / 'sample_mask.nxs', 100.0)
    make_scan(tmp_path / 'sample_100K.nxs', 100.0)
    other = data_tree / 'not_an_experiment/sample/label'
    make_scan(other / 'sample_100K.nxs', 100.0)
    assert not catalog.update_file(label / 'sample_mask.nxs')
    assert not catalog.update_file(tmp_path / 'sample_100K.nxs')
    assert not catalog.update_file(other / 'sample_100K.nxs')
    assert catalog.get_scans() == []


def test_update_file_without_root(tmp_path):
    catalog = NXCatalog(tmp_path / 'nxcatalog.db')
    assert not catalog.update_file(tmp_path / 'exp/sample/label/sample_1.nxs')


def test_find(tmp_path, monkeypatch):
    class Settings:
        directory = tmp_path / 'server'

    monkeypatch.setattr('nxrefine.nxcatalog.NXSettings', Settings)
    assert NXCatalog.find() is None
    assert not (tmp_path / 'server' / 'nxcatalog.db').exists()
    catalog = NXCatalog(tmp_path / 'server' / 'nxcatalog.db')
    assert NXCatalog.find() is None
    catalog.add_root(tmp_path)
    assert NXCatalog.find().roots == [tmp_path.resolve()]


def test_default_scan_variable(catalog):
    catalog.scan_tree()
    scans = {s['scan']: s for s in catalog.get_scans()}
    assert scans['100K']['scan_variable'] == 'temperature'
    assert scans['100K']['scan_value'] == 100.0
    assert scans['100K']['scan_units'] == 'K'
    assert scans['100K']['scan_label'] == 'temperature (K)'
    assert scans['300K']['scan_value'] == 300.0


def test_scan_variable_from_parent(tmp_path):
    label = tmp_path / 'exp' / 'sample' / 'label'
    label.mkdir(parents=True)
    (tmp_path / 'exp' / 'tasks').mkdir()
    make_parent(label / 'sample_scans.nxs', ['sample_1kV', 'sample_2kV'],
                scan_path='/entry/sample/electric_field',
                scan_units='kV/mm')
    make_scan(label / 'sample_1kV.nxs', 300.0, field=1.5)
    make_scan(label / 'sample_2kV.nxs', 300.0, field=2.5)
    catalog = NXCatalog(tmp_path / 'server' / 'nxcatalog.db')
    catalog.add_root(tmp_path)
    catalog.scan_tree()
    scans = {s['scan']: s for s in catalog.get_scans()}
    assert scans['1kV']['scan_variable'] == 'electric_field'
    assert scans['1kV']['scan_value'] == 1.5
    assert scans['2kV']['scan_value'] == 2.5
    assert scans['2kV']['scan_label'] == 'electric_field (kV/mm)'
    assert scans['2kV']['temperature'] == 300.0


def test_scan_variable_from_own_settings(catalog, data_tree):
    scan_file = data_tree / 'exp1/sample/label/sample_300K.nxs'
    make_scan(scan_file, 300.0, parent=None, field=3.5,
              settings={'scan_path': '/entry/sample/electric_field',
                        'scan_units': 'V'})
    catalog.scan_tree()
    scans = {s['scan']: s for s in catalog.get_scans()}
    assert scans['300K']['scan_label'] == 'electric_field (V)'
    assert scans['300K']['scan_value'] == 3.5


def test_old_schema_keeps_roots(tmp_path):
    database = tmp_path / 'nxcatalog.db'
    connection = sqlite3.connect(database)
    connection.execute('create table roots (id integer primary key, '
                       'path text)')
    connection.execute("insert into roots (path) values ('/data')")
    connection.execute('create table scans (id integer primary key)')
    connection.commit()
    connection.close()
    catalog = NXCatalog(database)
    assert [str(root) for root in catalog.roots] == ['/data']
    assert catalog.get_scans() == []


def test_workflow_path():
    pytest.importorskip('nexpy.gui.pyqt')
    from nxrefine.plugins.server.view_catalog import workflow_path
    parent = {'path': 'e/s/l/s_scans.nxs'}
    registered = {'path': 'e/s/l/s_1K.nxs', 'parent_path': 'e/s/l/s_scans.nxs'}
    parentless = {'path': 'e/s/l/s_2K.nxs', 'parent_path': None}
    assert workflow_path(parent) == 'e/s/l/s_scans.nxs'
    assert workflow_path(registered) == 'e/s/l/s_scans.nxs'
    assert workflow_path(parentless) == 'e/s/l/s_2K.nxs'


def test_search_syntax():
    pytest.importorskip('nexpy.gui.pyqt')
    from nxrefine.plugins.server.view_catalog import (parse_query,
                                                      query_matches)

    def found(query, fields):
        fields = [''.join(field.lower().split()) for field in fields]
        return query_matches(parse_query(query), fields)

    fields = ['GUP-75927', 'cno', 'bg_1_highres', '150', 'F d -3 m :2']
    assert found('', fields)
    assert found('cno bg_1', fields)
    assert found('cno AND bg_1', fields)
    assert not found('cno AND pmn', fields)
    assert found('pmn OR cno', fields)
    assert found('pmn AND 150 OR cno AND bg_1', fields)
    assert not found('pmn AND 150 OR cno AND 200', fields)
    assert not found('cno -highres', fields)
    assert found('cno -pmn', fields)
    assert found('-pmn', fields)
    assert found('"f d -3 m"', fields)
    assert found('Fd-3m', fields)
    assert not found('"f m -3 m"', fields)
    assert not found('Fm-3m', fields)
    assert not found('cno -"f d -3 m"', fields)
    assert not found('cno -Fd-3m', fields)
    assert found('cno OR', fields)
    assert not found('150f', fields)
    assert parse_query('a OR OR b') == [[(False, 'a')], [(False, 'b')]]
    assert parse_query('-') == [[(False, '-')]]
    assert parse_query('"F d -3 m"') == [[(False, 'fd-3m')]]


def scan_files(catalog, scan='100K'):
    scans = {s['scan']: s for s in catalog.get_scans()}
    return {task: file_summary(scans[scan]['files'], task)
            for task in FILE_TASKS}


def test_external_files(catalog, data_tree):
    scan_directory = data_tree / 'exp1/sample/label/100K'
    scan_directory.mkdir()
    for name in ('f1.h5', 'f1_transform.nxs', 'transform.nxs',
                 'symm_transform.nxs', 'pdf.nxs'):
        (scan_directory / name).touch()
    catalog.scan_tree()
    files = scan_files(catalog)
    assert files['nxload'] == (['f1.h5'], [])
    assert files['nxprepare'] == ([], ['f1_mask.nxs'])
    assert files['nxtransform'] == (['f1_transform.nxs'], [])
    assert files['nxmasked_transform'] == ([], ['f1_masked_transform.nxs'])
    assert files['nxcombine'] == (['transform.nxs'], [])
    assert files['nxmasked_combine'] == ([], ['masked_transform.nxs'])
    assert files['nxpdf'] == (['symm_transform.nxs', 'pdf.nxs'],
                              ['total_pdf.nxs'])
    assert files['nxmasked_pdf'][0] == []
    assert scan_files(catalog, '200K')['nxload'] == ([], ['f1.h5'])
    assert file_summary(None, 'nxload') is None
    assert file_summary('{}', 'nxlink') is None
    assert file_summary('{"tasks": {}}', 'nxprepare') is None


def test_external_files_nxs_raw_data(catalog, data_tree):
    scan_directory = data_tree / 'exp1/sample/label/100K'
    scan_directory.mkdir()
    (scan_directory / 'f1.nxs').touch()
    catalog.scan_tree()
    assert scan_files(catalog)['nxload'] == (['f1.nxs'], [])


def test_external_files_copied_later(catalog, data_tree):
    catalog.scan_tree()
    assert scan_files(catalog)['nxtransform'] == ([], ['f1_transform.nxs'])
    scan_directory = data_tree / 'exp1/sample/label/100K'
    scan_directory.mkdir()
    (scan_directory / 'f1_transform.nxs').touch()
    counts = catalog.scan_tree()
    assert counts['read'] == 0
    assert scan_files(catalog)['nxtransform'] == (['f1_transform.nxs'], [])
    (scan_directory / 'f1_transform.nxs').unlink()
    catalog.scan_tree()
    assert scan_files(catalog)['nxtransform'] == ([], ['f1_transform.nxs'])


def test_external_files_updated_with_file(catalog, data_tree):
    catalog.scan_tree()
    scan_directory = data_tree / 'exp1/sample/label/100K'
    scan_directory.mkdir()
    (scan_directory / 'f1.h5').touch()
    assert catalog.update_file(data_tree / 'exp1/sample/label/sample_100K.nxs')
    assert scan_files(catalog)['nxload'] == (['f1.h5'], [])


def test_external_files_not_checked_with_subentries(catalog, data_tree):
    scan_file = data_tree / 'exp1/sample/label/sample_100K.nxs'
    with nxopen(scan_file, 'rw') as root:
        root['entry/mysub'] = NXsubentry()
    catalog.scan_tree()
    scans = {s['scan']: s for s in catalog.get_scans()}
    assert scans['100K']['files'] is None
    assert scans['200K']['files'] is not None


def test_file_colors_and_tooltips():
    view_catalog = pytest.importorskip('nxrefine.plugins.server.view_catalog')
    model = view_catalog.CatalogModel
    names = ['f1_transform.nxs', 'f2_transform.nxs']
    assert model.file_color(DONE, names, []) == view_catalog.DONE_COLOR
    assert model.file_color(NOT_STARTED, names, []) == view_catalog.DONE_COLOR
    assert (model.file_color(DONE, names[:1], names[1:])
            == view_catalog.PARTIAL_COLOR)
    assert model.file_color(DONE, [], names) == view_catalog.MISSING_COLOR
    assert model.file_color(NOT_STARTED, [], names) is None
    assert (model.file_tooltip(names[:1], names[1:]) ==
            'Present (1 of 2): f1_transform.nxs\nMissing: f2_transform.nxs')
    assert model.file_tooltip([], names) == 'No external files found'


@pytest.fixture
def unreadable(tmp_path):
    """Make directories unreadable, restoring them after the test."""
    if os.geteuid() == 0:
        pytest.skip("permissions are not enforced for root")
    directories = []

    def make_unreadable(directory):
        directory.chmod(0)
        directories.append(directory)
    yield make_unreadable
    for directory in reversed(directories):
        directory.chmod(0o755)


def test_unreadable_experiment_is_skipped(catalog, data_tree, unreadable):
    blocked = data_tree / 'exp2'
    (blocked / 'tasks').mkdir(parents=True)
    unreadable(blocked)
    counts = catalog.scan_tree()
    assert counts['denied'] == [str(blocked)]
    assert [e['name'] for e in catalog.get_experiments()] == ['exp1']
    assert len(catalog.get_scans()) == 3


def test_unreadable_folders_keep_their_rows(catalog, data_tree, unreadable):
    catalog.scan_tree()
    label = data_tree / 'exp1/sample/label'
    unreadable(label)
    counts = catalog.scan_tree()
    assert counts['denied'] == [str(label)]
    assert len(catalog.get_scans()) == 3
    assert len(catalog.get_parents()) == 1
    label.chmod(0o755)
    unreadable(data_tree / 'exp1')
    counts = catalog.scan_tree()
    assert counts['denied'] == [str(data_tree / 'exp1')]
    assert [e['name'] for e in catalog.get_experiments()] == ['exp1']
    assert len(catalog.get_scans()) == 3


def test_readable_tree_has_no_denied_folders(catalog):
    assert catalog.scan_tree()['denied'] == []


def test_rows_are_in_natural_order(tmp_path):
    label = tmp_path / 'exp1' / 'sample' / 'label'
    (tmp_path / 'exp1' / 'tasks').mkdir(parents=True)
    label.mkdir(parents=True)
    temperatures = [300, 30, 3, 100]
    for temperature in temperatures:
        make_scan(label / f'sample_{temperature}K.nxs', float(temperature),
                  parent=None)
    catalog = NXCatalog(tmp_path / 'server' / 'nxcatalog.db')
    catalog.add_root(tmp_path)
    catalog.scan_tree()

    scans = [row['scan'] for row in catalog.get_scans()]

    assert scans == ['3K', '30K', '100K', '300K']
