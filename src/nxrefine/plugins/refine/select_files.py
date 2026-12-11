# -----------------------------------------------------------------------------
# Copyright (c) 2026, Argonne National Laboratory.
#
# Distributed under the terms of an Open Source License.
#
# The full license is in the file LICENSE.pdf, distributed with this software.
# -----------------------------------------------------------------------------

import threading
from pathlib import Path

from nexpy.gui.dialogs import GridParameters, NXDialog
from nexpy.gui.utils import confirm_action, report_error
from nexpy.gui.widgets import (NXLabel, NXLineEdit, NXPushButton, NXScrollArea,
                               NXWidget)
from nexusformat.nexus.tree import natural_sort
from qtpy import QtCore, QtWidgets

from nxrefine.nxparent import NXParent

# Keeps ScanDataWorker instances alive until their background thread finishes.
_active_workers = set()

SCANS = 'scans'
OTHERS = 'others'


class ScanDataWorker(QtCore.QObject):
    """Run NXParent.update_scan_data() on a daemon thread.

    Lives independently of the FilesDialog so the dialog can close
    immediately while the (potentially slow) consolidation continues.
    A Qt signal is emitted on completion so that reload() is called on
    the main thread via the event loop.
    """

    finished = QtCore.Signal()

    def __init__(self, nxparent):
        super().__init__()
        self._parent = nxparent
        _active_workers.add(self)
        self.finished.connect(nxparent.reload)
        self.finished.connect(lambda: _active_workers.discard(self))

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        self._parent.update_scan_data()
        self.finished.emit()


class ScanSelection:
    """The files in the Scan Files and Other Files tabs and their checks.

    Each tab is a dictionary of file names, in natural order, whose values
    are whether the file is checked. In the Scan Files tab, a checked file
    is selected in the parent. Files are moved between the tabs without
    changing any file until the changes are applied.

    Parameters
    ----------
    scans : dict
        File names of the scans in the parent, and whether each is
        selected.
    others : dict
        File names of the other files, and whether each is checked.
    """

    def __init__(self, scans, others):
        self.original = dict(scans)
        self.tabs = {SCANS: dict(scans), OTHERS: dict(others)}

    @property
    def scans(self):
        return self.tabs[SCANS]

    @property
    def others(self):
        return self.tabs[OTHERS]

    def set_all(self, tab, checked):
        """Check or uncheck all the files in a tab."""
        for name in self.tabs[tab]:
            self.tabs[tab][name] = checked

    def match(self, tab, text):
        """Check the files in a tab whose names contain the text.

        The case is ignored. The other files in the tab are unchecked, as
        are all the files if there is no text.
        """
        text = text.strip().lower()
        for name in self.tabs[tab]:
            self.tabs[tab][name] = bool(text) and text in name.lower()

    def move(self, source):
        """Move the checked files of a tab to the other tab.

        The moved files are checked, so a file added to the scans is
        selected.

        Returns
        -------
        list of str
            The names of the files that were moved.
        """
        target = OTHERS if source == SCANS else SCANS
        moved = [name for name, checked in self.tabs[source].items()
                 if checked]
        for name in moved:
            del self.tabs[source][name]
            self.tabs[target][name] = True
        self.tabs[target] = dict(sorted(self.tabs[target].items(),
                                        key=lambda item: natural_sort(item[0])))
        return moved

    @property
    def removed(self):
        """Names of the scans that are now in the Other Files tab."""
        return [name for name in self.original if name not in self.scans]

    @property
    def added(self):
        """Names of the other files that are now in the Scan Files tab."""
        return [name for name in self.scans if name not in self.original]

    @property
    def modified(self):
        """True if a file has been moved or a scan selection changed."""
        return bool(self.removed or self.added or any(
            self.scans[name] != selected
            for name, selected in self.original.items()
            if name in self.scans))


class FilesDialog(NXDialog):
    """Choose the scans of a parent file and which of them are selected.

    The Scan Files tab lists the scans that are registered in the parent
    and the Other Files tab lists the other scan files in the directory.
    Checked files can be moved between the tabs. Nothing is changed until
    the dialog is saved.
    """

    def __init__(self, scans_file, subentry=None):
        super().__init__()
        self.parent = NXParent(scans_file, subentry=subentry)
        self.parent.sync_scans()   # register copied scans that name this parent

        scans = {self.parent.scan_file(scan).name: bool(selected)
                 for scan, selected
                 in zip(self.parent.scans, self.parent.selected)}
        default = len(scans) == 0
        others = {filename.name: default
                  for filename in self.parent.other_scan_files}
        self.selection = ScanSelection(scans, others)

        self.areas = {SCANS: NXScrollArea(), OTHERS: NXScrollArea()}
        self.grids = {}
        self.tabs_widget = QtWidgets.QTabWidget()
        self.tabs_widget.addTab(self.areas[SCANS], 'Scan Files')
        self.tabs_widget.addTab(self.areas[OTHERS], 'Other Files')
        self.tabs_widget.currentChanged.connect(self.update_buttons)

        self.match_box = NXLineEdit()
        self.match_box.setPlaceholderText('e.g., atten')
        self.match_box.setToolTip(
            'Check the files in this tab with names containing this text')
        self.match_box.textChanged.connect(self.match_files)
        self.remove_button = NXPushButton('Remove Scan', self.remove_scans)
        self.add_button = NXPushButton('Add Scan', self.add_scans)

        self.set_layout(
            self.tabs_widget,
            self.make_layout(NXPushButton('Select All', self.select_all),
                             NXPushButton('Deselect All', self.deselect_all),
                             NXLabel('Name Contains'), self.match_box,
                             align='center'),
            self.make_layout(self.remove_button, self.add_button,
                             align='center'),
            self.close_layout(save=True))
        self.set_title('Select Files')
        self.setMinimumWidth(450)
        self.setMinimumHeight(400)
        self.refresh_tabs()

    @property
    def current_tab(self):
        return SCANS if self.tabs_widget.currentIndex() == 0 else OTHERS

    def refresh_tabs(self):
        """Rebuild the grids of both tabs from the selection."""
        for tab in (SCANS, OTHERS):
            files = self.selection.tabs[tab]
            if files:
                grid = GridParameters()
                for name, checked in files.items():
                    grid.add(name, name, '', checked)
                widget = NXWidget()
                widget.set_layout(self.make_layout(
                    grid.grid(header=None, width=200, spacing=10)))
            else:
                grid = None
                widget = NXWidget()
                widget.set_layout(NXLabel('No files', align='center'))
            self.grids[tab] = grid
            self.areas[tab].setWidget(widget)
        self.tabs_widget.setTabText(
            0, f'Scan Files ({len(self.selection.scans)})')
        self.tabs_widget.setTabText(
            1, f'Other Files ({len(self.selection.others)})')
        self.update_buttons()

    def update_buttons(self, *args):
        """Show the button that moves files from the current tab."""
        self.remove_button.setVisible(self.current_tab == SCANS)
        self.add_button.setVisible(self.current_tab == OTHERS)

    def read_checks(self):
        """Copy the checkboxes of both tabs to the selection."""
        for tab, grid in self.grids.items():
            if grid is not None:
                for name in grid:
                    self.selection.tabs[tab][name] = grid[name].vary

    def show_checks(self, tab):
        """Show the checks of the selection in the checkboxes of a tab."""
        grid = self.grids[tab]
        if grid is not None:
            for name in grid:
                grid[name].vary = self.selection.tabs[tab][name]

    def select_all(self):
        self.selection.set_all(self.current_tab, True)
        self.show_checks(self.current_tab)

    def deselect_all(self):
        self.selection.set_all(self.current_tab, False)
        self.show_checks(self.current_tab)

    def match_files(self):
        self.selection.match(self.current_tab, self.match_box.text())
        self.show_checks(self.current_tab)

    def remove_scans(self):
        self.read_checks()
        self.selection.move(SCANS)
        self.refresh_tabs()

    def add_scans(self):
        self.read_checks()
        self.selection.move(OTHERS)
        self.refresh_tabs()

    def accept(self):
        """Apply the changes to the parent and its scan files.

        Scans moved to Other Files are removed from the parent and files
        moved to Scan Files are added to it, unless they belong to another
        parent that is not to be replaced. The selection of the scans is
        then written to the parent.
        """
        self.read_checks()
        selection = self.selection
        try:
            modified = selection.modified
            if selection.removed:
                self.parent.remove_scans(selection.removed)
            skipped = []
            for name in selection.added:
                if self.parent.is_parent(name):
                    self.parent.add_scan(name, selected=True)
                elif (not self.parent.has_parent(name) or confirm_action(
                        'Overwrite Parent?',
                        f'File {name} already has a parent.')):
                    self.parent.add_scan(name, selected=True)
                else:
                    skipped.append(name)
            if modified:
                self.write_selected(skipped)
            self.parent.reload()
            super().accept()
            ScanDataWorker(self.parent).start()
        except Exception as error:
            report_error("Selecting Scan Files", error)
            self.parent.reload()
            super().reject()

    def write_selected(self, skipped):
        """Write which scans are selected to the parent file."""
        with self.parent.root as root:
            self.parent.refresh()
            scan_info = root[f'{self.parent.entry_path}/nxscans']
            for name, checked in self.selection.scans.items():
                stem = Path(name).stem
                if name not in skipped and stem in self.parent.scans:
                    scan_info['selected'][self.parent.index(stem)] = checked
