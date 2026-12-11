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

SELECTED = 'selected'
UNSELECTED = 'unselected'
OTHERS = 'others'
TABS = (SELECTED, UNSELECTED, OTHERS)
TAB_LABELS = {SELECTED: 'Selected', UNSELECTED: 'Unselected',
              OTHERS: 'Other Files'}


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
    """The files in the Selected, Unselected and Other Files tabs.

    Each tab is a dictionary of file names, in natural order, whose values
    are whether the file is checked. The tab that contains a file is its
    state: the Selected and Unselected tabs contain the scans that are
    registered in the parent, and the Other Files tab contains the other
    scan files in the directory. A check only marks a file to be moved to
    another tab. Files are moved without changing any file until the
    changes are applied.

    Parameters
    ----------
    selected : dict
        File names of the scans in the parent that are selected, and
        whether each is checked.
    unselected : dict
        File names of the scans in the parent that are not selected, and
        whether each is checked.
    others : dict
        File names of the other files, and whether each is checked.
    """

    def __init__(self, selected, unselected, others):
        self.original = {name: True for name in selected}
        self.original.update({name: False for name in unselected})
        self.tabs = {SELECTED: dict(selected), UNSELECTED: dict(unselected),
                     OTHERS: dict(others)}

    @property
    def selected(self):
        return self.tabs[SELECTED]

    @property
    def unselected(self):
        return self.tabs[UNSELECTED]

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

    def move(self, source, target):
        """Move the checked files of a tab to another tab.

        The moved files are unchecked, so that they are not moved again.

        Returns
        -------
        list of str
            The names of the files that were moved.
        """
        moved = [name for name, checked in self.tabs[source].items()
                 if checked]
        for name in moved:
            del self.tabs[source][name]
            self.tabs[target][name] = False
        self.tabs[target] = dict(sorted(self.tabs[target].items(),
                                        key=lambda item: natural_sort(item[0])))
        return moved

    @property
    def removed(self):
        """Names of the scans that are now in the Other Files tab."""
        return [name for name in self.original
                if name not in self.selected and name not in self.unselected]

    @property
    def added(self):
        """Names of the other files that are now in the parent."""
        return [name for name in (*self.selected, *self.unselected)
                if name not in self.original]

    @property
    def modified(self):
        """True if a file has been moved to or from the parent."""
        return bool(self.removed or self.added or any(
            (name in self.selected) != selected
            for name, selected in self.original.items()
            if name in self.selected or name in self.unselected))

    @property
    def needs_confirmation(self):
        """True if scans are to be added or removed or none are selected."""
        return bool(self.removed or self.added
                    or (self.unselected and not self.selected))

    def summary(self):
        """Return a description of the changes to be saved."""
        message = (f"{len(self.selected)} scans selected, "
                   f"{len(self.unselected)} unselected")
        if self.removed:
            message += f"; removing {len(self.removed)}"
        if self.added:
            message += f"; adding {len(self.added)}"
        if not self.selected:
            message += "\nNo scans are selected."
        return message


class FilesDialog(NXDialog):
    """Choose the scans of a parent file and which of them are selected.

    The Selected and Unselected tabs list the scans that are registered
    in the parent and the Other Files tab lists the other scan files in
    the directory. The checked files of a tab are moved to another tab by
    its buttons. Nothing is changed until the dialog is saved.
    """

    def __init__(self, scans_file, subentry=None):
        super().__init__()
        self.parent = NXParent(scans_file, subentry=subentry)
        self.parent.sync_scans()   # register copied scans that name this parent

        selected, unselected = {}, {}
        for scan, is_selected in zip(self.parent.scans, self.parent.selected):
            files = selected if is_selected else unselected
            files[self.parent.scan_file(scan).name] = False
        default = not (selected or unselected)
        others = {filename.name: default
                  for filename in self.parent.other_scan_files}
        self.selection = ScanSelection(selected, unselected, others)

        self.areas = {tab: NXScrollArea() for tab in TABS}
        self.grids = {}
        self.tabs_widget = QtWidgets.QTabWidget()
        for tab in TABS:
            self.tabs_widget.addTab(self.areas[tab], TAB_LABELS[tab])
        self.tabs_widget.currentChanged.connect(self.update_buttons)

        self.match_box = NXLineEdit()
        self.match_box.setPlaceholderText('e.g., atten')
        self.match_box.setToolTip(
            'Check the files in this tab with names containing this text')
        self.match_box.textChanged.connect(self.match_files)
        self.buttons = {
            'deselect': NXPushButton(
                'Deselect Scan',
                lambda: self.move_files(SELECTED, UNSELECTED)),
            'select': NXPushButton(
                'Select Scan',
                lambda: self.move_files(UNSELECTED, SELECTED)),
            'remove': NXPushButton('Remove Scan', self.remove_scans),
            'add': NXPushButton(
                'Add Scan', lambda: self.move_files(OTHERS, SELECTED))}

        self.set_layout(
            self.tabs_widget,
            self.make_layout(NXPushButton('Check All', self.check_all),
                             NXPushButton('Uncheck All', self.uncheck_all),
                             NXLabel('Name Contains'), self.match_box,
                             align='center'),
            self.make_layout(*self.buttons.values(), align='center'),
            self.close_layout(save=True))
        self.set_title('Select Files')
        self.setMinimumWidth(450)
        self.setMinimumHeight(400)
        self.refresh_tabs()

    @property
    def current_tab(self):
        return TABS[self.tabs_widget.currentIndex()]

    def refresh_tabs(self):
        """Rebuild the grids of all the tabs from the selection."""
        for tab in TABS:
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
        for index, tab in enumerate(TABS):
            self.tabs_widget.setTabText(
                index, f'{TAB_LABELS[tab]} ({len(self.selection.tabs[tab])})')
        self.update_buttons()

    def update_buttons(self, *args):
        """Show the buttons that move the checked files of the current tab."""
        visible = {SELECTED: ('deselect', 'remove'),
                   UNSELECTED: ('select', 'remove'),
                   OTHERS: ('add',)}[self.current_tab]
        for key, button in self.buttons.items():
            button.setVisible(key in visible)

    def read_checks(self):
        """Copy the checkboxes of all the tabs to the selection."""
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

    def check_all(self):
        self.selection.set_all(self.current_tab, True)
        self.show_checks(self.current_tab)

    def uncheck_all(self):
        self.selection.set_all(self.current_tab, False)
        self.show_checks(self.current_tab)

    def match_files(self):
        self.selection.match(self.current_tab, self.match_box.text())
        self.show_checks(self.current_tab)

    def move_files(self, source, target):
        """Move the checked files of one tab to another."""
        self.read_checks()
        self.selection.move(source, target)
        self.refresh_tabs()

    def remove_scans(self):
        """Move the checked scans of the current tab to Other Files."""
        self.move_files(self.current_tab, OTHERS)

    def accept(self):
        """Apply the changes to the parent and its scan files.

        If scans are to be added or removed, or none are selected, the
        changes are summarized and confirmed first. Scans moved to Other
        Files are removed from the parent and files moved from it are
        added to it, unless they belong to another parent that is not to
        be replaced. The scans in the Selected tab are then selected in
        the parent and those in the Unselected tab are not.
        """
        self.read_checks()
        selection = self.selection
        if selection.needs_confirmation and not confirm_action(
                'Save Changes?', selection.summary()):
            return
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
            for tab in (SELECTED, UNSELECTED):
                for name in self.selection.tabs[tab]:
                    stem = Path(name).stem
                    if name not in skipped and stem in self.parent.scans:
                        scan_info['selected'][self.parent.index(stem)] = (
                            tab == SELECTED)
