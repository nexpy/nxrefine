from nexusformat.nexus import nxopen

from nxrefine.nxparent import NXParent
from nxrefine.plugins.refine.select_files import OTHERS, SCANS, ScanSelection
from test_parent_sync import make_registry, make_scan, sample_dir  # noqa: F401


def register(parent_file, names, sample_dir):
    for i, name in enumerate(names):
        make_scan(sample_dir / f'{name}.nxs', float(i + 1))
    parent = make_registry(parent_file, [])
    for name in names:
        parent.add_scan(f'{name}.nxs')
    return NXParent(parent_file)


def parent_pointer(path):
    with nxopen(path) as root:
        if 'entry/nxscans/parent' in root:
            return root['entry/nxscans/parent'].nxvalue
    return None


class TestRemoveScans:

    def test_scan_is_dropped_and_its_pointer_removed(self, sample_dir):  # noqa: F811
        parent_file = sample_dir / 'sample_scans.nxs'
        parent = register(parent_file, ['sample_a', 'sample_b'], sample_dir)
        assert parent_pointer(sample_dir / 'sample_a.nxs') == parent_file.name
        assert parent.remove_scans(['sample_a.nxs']) == ['sample_a']
        parent = NXParent(parent_file)
        assert parent.scans == ['sample_b']
        assert parent.selected == [True]
        assert parent_pointer(sample_dir / 'sample_a.nxs') is None
        assert parent_pointer(sample_dir / 'sample_b.nxs') == parent_file.name

    def test_selection_of_remaining_scans_is_kept(self, sample_dir):  # noqa: F811
        parent_file = sample_dir / 'sample_scans.nxs'
        parent = register(parent_file, ['sample_a', 'sample_b', 'sample_c'],
                          sample_dir)
        with nxopen(parent_file, 'rw') as root:
            root['entry/nxscans/selected'][1] = False
        parent = NXParent(parent_file)
        parent.remove_scans(['sample_a'])
        parent = NXParent(parent_file)
        assert parent.scans == ['sample_b', 'sample_c']
        assert parent.selected == [False, True]

    def test_all_scans_can_be_removed_and_added_again(self, sample_dir):  # noqa: F811
        parent_file = sample_dir / 'sample_scans.nxs'
        parent = register(parent_file, ['sample_a'], sample_dir)
        parent.remove_scans(['sample_a'])
        parent = NXParent(parent_file)
        assert parent.scans == []
        parent.add_scan('sample_a.nxs')
        assert NXParent(parent_file).scans == ['sample_a']

    def test_scan_with_another_parent_keeps_its_pointer(self, sample_dir):  # noqa: F811
        parent_file = sample_dir / 'sample_scans.nxs'
        parent = register(parent_file, ['sample_a'], sample_dir)
        other = make_registry(sample_dir / 'other_scans.nxs', [])
        other.add_scan('sample_a.nxs')
        parent.remove_scans(['sample_a'])
        assert parent_pointer(sample_dir / 'sample_a.nxs') == 'other_scans.nxs'

    def test_unregistered_scans_are_ignored(self, sample_dir):  # noqa: F811
        parent_file = sample_dir / 'sample_scans.nxs'
        parent = register(parent_file, ['sample_a'], sample_dir)
        make_scan(sample_dir / 'sample_z.nxs', 5.0)
        assert parent.remove_scans(['sample_z.nxs']) == []
        assert NXParent(parent_file).scans == ['sample_a']


class TestScanSelection:

    @staticmethod
    def selection():
        return ScanSelection(
            {'cno_30K.nxs': True, 'cno_40K.nxs': False},
            {'cno_30K_atten.nxs': False, 'cno_100K_atten.nxs': False,
             'cno_50K.nxs': False})

    def test_match_checks_files_containing_the_text(self):
        selection = self.selection()
        selection.match(OTHERS, 'ATTEN')
        assert selection.others == {'cno_30K_atten.nxs': True,
                                    'cno_100K_atten.nxs': True,
                                    'cno_50K.nxs': False}
        assert selection.scans == {'cno_30K.nxs': True, 'cno_40K.nxs': False}

    def test_match_unchecks_files_that_do_not_match(self):
        selection = self.selection()
        selection.match(SCANS, '40K')
        assert selection.scans == {'cno_30K.nxs': False, 'cno_40K.nxs': True}
        selection.match(SCANS, '')
        assert not any(selection.scans.values())

    def test_set_all_acts_on_one_tab(self):
        selection = self.selection()
        selection.set_all(OTHERS, True)
        assert all(selection.others.values())
        selection.set_all(SCANS, False)
        assert not any(selection.scans.values())
        assert all(selection.others.values())

    def test_checked_files_move_to_the_other_tab_checked(self):
        selection = self.selection()
        selection.match(OTHERS, 'atten')
        assert selection.move(OTHERS) == ['cno_30K_atten.nxs',
                                          'cno_100K_atten.nxs']
        assert list(selection.scans) == ['cno_30K.nxs', 'cno_30K_atten.nxs',
                                         'cno_40K.nxs', 'cno_100K_atten.nxs']
        assert selection.scans['cno_30K_atten.nxs'] is True
        assert list(selection.others) == ['cno_50K.nxs']
        assert selection.added == ['cno_30K_atten.nxs', 'cno_100K_atten.nxs']
        assert selection.removed == []

    def test_scans_are_removed_by_moving_them(self):
        selection = self.selection()
        assert selection.move(SCANS) == ['cno_30K.nxs']
        assert selection.removed == ['cno_30K.nxs']
        assert 'cno_30K.nxs' in selection.others
        assert selection.modified

    def test_moving_a_scan_back_restores_the_selection(self):
        selection = self.selection()
        selection.move(SCANS)
        selection.move(OTHERS)
        assert selection.removed == [] and selection.added == []
        assert selection.scans['cno_30K.nxs'] is True

    def test_modified(self):
        selection = self.selection()
        assert not selection.modified
        selection.scans['cno_40K.nxs'] = True
        assert selection.modified
