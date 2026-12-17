# -----------------------------------------------------------------------------
# Copyright (c) 2026, Argonne National Laboratory.
#
# Distributed under the terms of an Open Source License.
#
# The full license is in the file LICENSE.pdf, distributed with this software.
# -----------------------------------------------------------------------------

import re
from pathlib import Path

from nexpy.gui.pyqt import QtCore, QtGui, QtWidgets
from nexpy.gui.utils import report_error
from nexpy.gui.widgets import NXDialog, NXLabel, NXLineEdit, NXPushButton
from nexusformat.nexus import NeXusError
from nexusformat.nexus.tree import natural_sort

from nxrefine.nxcatalog import CATALOG_FILE, NXCatalog, file_summary
from nxrefine.nxdatabase import DONE, IN_PROGRESS, NOT_STARTED, NXDatabase
from nxrefine.nxparent import NXParent
from nxrefine.nxsettings import NXSettings
from nxrefine.plugins.experiment.new_scan import create_parent_from_scan
from nxrefine.plugins.refine import initialize_scans
from nxrefine.plugins.refine.select_files import FilesDialog

from . import manage_workflows

COLUMNS = (('Experiment', 'experiment'), ('Sample', 'sample'),
           ('Label', 'label'), ('Scan', 'scan'),
           ('Variable', 'scan_label'), ('Value', 'scan_value'),
           ('Formula', 'chemical_formula'),
           ('Space Group', 'space_group'), ('Parent', 'parent_file'),
           ('Selected', 'parent_n_selected'))
TASK_COLUMNS = tuple((task[2:].replace('_', ' '), task)
                     for task in NXDatabase.task_names)
PARENT_COLUMNS = (('Experiment', 'experiment'), ('Sample', 'sample'),
                  ('Label', 'label'), ('File', 'file'),
                  ('Subentries', 'subentries'), ('Scans', 'n_scans'),
                  ('Selected', 'n_selected'), ('Linked', 'n_linked'),
                  ('Space Group', 'space_group'),
                  ('a', 'unitcell_a'), ('b', 'unitcell_b'),
                  ('c', 'unitcell_c'), ('alpha', 'unitcell_alpha'),
                  ('beta', 'unitcell_beta'), ('gamma', 'unitcell_gamma'))

DONE_COLOR = QtGui.QColor(190, 235, 190)
IN_PROGRESS_COLOR = QtGui.QColor(255, 235, 160)
PARTIAL_COLOR = QtGui.QColor(255, 205, 150)
MISSING_COLOR = QtGui.QColor(245, 175, 175)


def show_dialog():
    try:
        dialog = CatalogDialog()
        dialog.show()
    except NeXusError as error:
        report_error("Viewing the Catalog", error)


def workflow_path(row):
    """Return the relative path of the file that Manage Workflows opens.

    A parent file opens itself. A scan opens its parent file if it has
    one, since a registered scan is managed through its parent, and
    otherwise opens the scan file.
    """
    return row.get('parent_path') or row['path']


def can_create_parent(row):
    """Return True if a row of the scans table has no parent file."""
    return row is not None and 'parent_path' in row and not row['parent_path']


class ParentNameDialog(NXDialog):
    """Choose the prefix of a new parent file.

    The parent file is named ``<prefix>_scans.nxs``. The prefix is the
    sample name by default, as in the New Scan dialog.
    """

    def __init__(self, sample, parent=None):
        super().__init__(parent)
        self.chosen = None
        self.prefix_box = NXLineEdit(sample, parent=self)
        self.prefix_box.textChanged.connect(self.update_name)
        self.name_label = NXLabel()
        self.set_layout(
            self.make_layout(NXLabel('Prefix'), self.prefix_box),
            self.make_layout(NXLabel('Parent File'), self.name_label),
            self.close_layout(save=True))
        self.set_title('Create Parent')
        self.update_name()

    @property
    def prefix(self):
        return self.prefix_box.text().strip()

    @property
    def file_name(self):
        return f'{self.chosen}_scans.nxs'

    def update_name(self):
        self.name_label.setText(f'{self.prefix}_scans.nxs'
                                if self.prefix else '')

    def accept(self):
        """Store the prefix, since the widgets are deleted on closing."""
        if self.prefix:
            self.chosen = self.prefix
            super().accept()


class CatalogModel(QtCore.QAbstractTableModel):
    """Table of catalog rows, e.g., one row per scan file."""

    def __init__(self, rows=None, columns=COLUMNS + TASK_COLUMNS,
                 parent=None):
        super().__init__(parent)
        self.columns = columns
        self.rows = rows or []

    def set_rows(self, rows):
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    def rowCount(self, parent=QtCore.QModelIndex()):
        return len(self.rows)

    def columnCount(self, parent=QtCore.QModelIndex()):
        return len(self.columns)

    def headerData(self, section, orientation, role=QtCore.Qt.DisplayRole):
        if (orientation == QtCore.Qt.Horizontal
                and role == QtCore.Qt.DisplayRole):
            return self.columns[section][0]

    @staticmethod
    def file_color(status, present, missing):
        """Return the background color for the external files of a task.

        The color is green if all the files are present, orange if some
        are missing and red if none are present but the task has been
        started. A task that has not been started and has no files has no
        color.
        """
        if present and not missing:
            return DONE_COLOR
        elif present:
            return PARTIAL_COLOR
        elif status != NOT_STARTED:
            return MISSING_COLOR
        return None

    @staticmethod
    def file_tooltip(present, missing):
        """Return the tooltip listing the external files of a task."""
        if not present:
            return 'No external files found'
        total = len(present) + len(missing)
        tooltip = f"Present ({len(present)} of {total}): {', '.join(present)}"
        if missing and len(missing) <= 3:
            tooltip += f"\nMissing: {', '.join(missing)}"
        return tooltip

    def data(self, index, role=QtCore.Qt.DisplayRole):
        if not index.isValid():
            return None
        key = self.columns[index.column()][1]
        value = self.rows[index.row()][key]
        if key in NXDatabase.task_names:
            files = file_summary(self.rows[index.row()].get('files'), key)
            if role == QtCore.Qt.DisplayRole:
                return {DONE: '✓', IN_PROGRESS: '◐'}.get(value, '')
            elif role == QtCore.Qt.BackgroundRole:
                if files is not None:
                    return self.file_color(value, *files)
                return {DONE: DONE_COLOR,
                        IN_PROGRESS: IN_PROGRESS_COLOR}.get(value)
            elif role == QtCore.Qt.ToolTipRole:
                if files is not None:
                    return self.file_tooltip(*files)
                return None
            elif role == QtCore.Qt.TextAlignmentRole:
                return QtCore.Qt.AlignCenter
            elif role == QtCore.Qt.UserRole:
                return value
            return None
        if role == QtCore.Qt.DisplayRole:
            if value is None:
                return ''
            elif isinstance(value, float):
                return f'{value:g}'
            return str(value)
        elif role == QtCore.Qt.UserRole:
            return value
        elif role == QtCore.Qt.ToolTipRole:
            return self.rows[index.row()].get('error')


def parse_query(text):
    """Return the alternatives of a search string.

    Words are combined with AND, which may be omitted, and alternatives are
    separated by OR, which binds more weakly. A word starting with a minus
    sign must be absent, and a phrase in double quotes is a single word,
    e.g., ``cno AND bg_1 -highres OR "F d -3 m"``. The operators must be in
    capitals. Spaces and case are ignored when matching, so ``Fm-3m``
    and ``"F m -3 m"`` are equivalent.

    Returns
    -------
    list
        One list of (excluded, term) pairs for each alternative, with the
        terms in lower case and without spaces.
    """
    alternatives = [[]]
    for token in re.findall(r'-?"[^"]*"|\S+', text):
        if token == 'OR':
            alternatives.append([])
        elif token != 'AND':
            excluded = token.startswith('-') and len(token) > 1
            term = token[1:] if excluded else token
            term = ''.join(term.strip('"').lower().split())
            if term:
                alternatives[-1].append((excluded, term))
    return [alternative for alternative in alternatives if alternative]


def query_matches(alternatives, fields):
    """Return True if a parsed search is satisfied by the fields of a row.

    Parameters
    ----------
    alternatives : list
        The result of `parse_query`.
    fields : list of str
        The text of each column, in lower case and without spaces. A term
        must be within a single field.
    """
    if not alternatives:
        return True
    return any(all(any(term in field for field in fields) != excluded
                   for excluded, term in alternative)
               for alternative in alternatives)


class CatalogFilter(QtCore.QSortFilterProxyModel):
    """Filter catalog rows by text, experiment and task status.

    The text must match the displayed columns other than the task status,
    using the search syntax described in `parse_query`.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setSortRole(QtCore.Qt.UserRole)
        self.text = ''
        self.experiment = None
        self.task = None
        self.state = 'Any'

    def set_filters(self, **filters):
        for key, value in filters.items():
            setattr(self, key, value)
        self.invalidateFilter()

    def lessThan(self, left, right):
        """Return True if the left item sorts before the right item.

        Strings are compared in natural order, so that numbers within them
        are ordered by value, e.g., '30K' sorts before '300K' and 'bg_2'
        before 'bg_10'. All other values, including empty ones, are
        compared by the default method of the proxy model.
        """
        left_value = left.data(self.sortRole())
        right_value = right.data(self.sortRole())
        if isinstance(left_value, str) and isinstance(right_value, str):
            return natural_sort(left_value) < natural_sort(right_value)
        return super().lessThan(left, right)

    def filterAcceptsRow(self, row, parent):
        data = self.sourceModel().rows[row]
        if self.experiment and data['experiment'] != self.experiment:
            return False
        if self.task and self.state != 'Any':
            done = data[self.task] == DONE
            if (self.state == 'Done') != done:
                return False
        if self.text:
            fields = [''.join(str(data[key]).lower().split())
                      for _, key in self.sourceModel().columns
                      if key not in NXDatabase.task_names
                      and data[key] is not None]
            return query_matches(parse_query(self.text), fields)
        return True


class CatalogWorker(QtCore.QObject):
    """Populate the catalog in a separate thread."""

    progress = QtCore.Signal(int, int, str)
    finished = QtCore.Signal(object)

    def __init__(self, catalog, update=True):
        super().__init__()
        self.catalog = catalog
        self.update = update
        self.stopped = False

    def run(self):
        try:
            counts = self.catalog.scan_tree(
                update=self.update, progress=self.progress.emit,
                cancel=lambda: self.stopped)
        except Exception as error:
            counts = error
        self.finished.emit(counts)


class CatalogDialog(NXDialog):

    def __init__(self, parent=None):
        super().__init__(parent)
        self.catalog = NXCatalog(NXSettings().directory / CATALOG_FILE)
        self.worker = None
        self.count_message = ''
        self.scan_message = ''
        self.denied = []

        self.set_layout(self.roots_layout(),
                        self.action_buttons(('Update', self.update_catalog),
                                            ('Rebuild', self.rebuild_catalog),
                                            ('Cancel', self.cancel_scan)),
                        self.filter_layout(),
                        self.table_widget(),
                        self.action_buttons(
                            ('Manage Workflows', self.manage_workflows),
                            ('Create Parent', self.create_parent),
                            ('Initialize Scans', self.initialize_scans),
                            ('Open File', self.open_selected),
                            ('Refresh', self.load_rows)),
                        self.close_layout(close=True, progress=True))
        self.pushbutton['Cancel'].setEnabled(False)
        for table_view in (self.table_view, self.parent_view):
            table_view.selectionModel().selectionChanged.connect(
                self.update_buttons)
        self.tabs.currentChanged.connect(self.update_buttons)
        self.update_buttons()
        self.set_title('Experiment Catalog')
        self.setMinimumSize(1100, 600)
        self.load_roots()
        self.load_rows()

    def __repr__(self):
        return f"CatalogDialog('{self.catalog.database}')"

    def roots_layout(self):
        """Layout of the list of root directories and its buttons."""
        self.root_box = self.select_box([])
        self.root_box.setMinimumWidth(300)
        return self.make_layout(
            NXLabel('Root Directories:'), self.root_box,
            NXPushButton('Add Root', self.add_root),
            NXPushButton('Remove Root', self.remove_root),
            align='left', spacing=10)

    def load_roots(self, selected=None):
        """Fill the menu of roots, selecting the given root if present."""
        self.root_box.clear()
        self.root_box.addItems([str(root) for root in self.catalog.roots])
        if selected is not None:
            self.root_box.setCurrentText(str(selected))

    def add_root(self):
        directory = QtWidgets.QFileDialog.getExistingDirectory(
            self, 'Choose Root Directory', str(self.get_default_directory()),
            QtWidgets.QFileDialog.Option.ShowDirsOnly)
        if not directory:
            return
        try:
            self.catalog.add_root(directory)
        except NeXusError as error:
            report_error("Adding a Root Directory", error)
            return
        self.set_default_directory(directory)
        self.load_roots(selected=Path(directory).resolve())

    def remove_root(self):
        root = self.root_box.currentText()
        if not root:
            return
        if self.confirm_action(f"Remove '{root}' and its experiments "
                               "from the catalog?"):
            self.catalog.remove_root(root)
            self.load_roots()
            self.load_rows()

    def filter_layout(self):
        self.search_text = NXLineEdit(parent=self)
        self.search_text.setPlaceholderText(
            'Search sample, label, formula, space group...')
        self.search_text.setToolTip(
            'Words are combined with AND (optional). Use OR for '
            'alternatives, -word to exclude a word and "double quotes" for '
            'a phrase,\ne.g., cno AND bg_1 -highres OR "F d -3 m"\n'
            'Case and spaces are ignored, so Fm-3m matches F m -3 m.')
        self.search_text.textChanged.connect(self.apply_filters)
        self.experiment_box = self.select_box(['All Experiments'],
                                              slot=self.apply_filters)
        self.task_box = self.select_box(
            ['Any Task'] + [label for label, _ in TASK_COLUMNS],
            slot=self.apply_filters)
        self.state_box = self.select_box(['Any', 'Done', 'Not Done'],
                                         slot=self.apply_filters)
        return self.make_layout(self.search_text, self.experiment_box,
                                self.task_box, self.state_box,
                                align='left', spacing=10)

    def table_widget(self):
        """Return the tabs containing the scan and parent tables."""
        self.model = CatalogModel(parent=self)
        self.proxy = CatalogFilter(self)
        self.proxy.setSourceModel(self.model)
        self.table_view = self.make_table(self.proxy)
        self.parent_model = CatalogModel(columns=PARENT_COLUMNS, parent=self)
        self.parent_proxy = CatalogFilter(self)
        self.parent_proxy.setSourceModel(self.parent_model)
        self.parent_view = self.make_table(self.parent_proxy)
        self.tabs = QtWidgets.QTabWidget()
        self.tabs.addTab(self.table_view, 'Scans')
        self.tabs.addTab(self.parent_view, 'Parents')
        self.tabs.currentChanged.connect(self.apply_filters)
        return self.tabs

    def make_table(self, proxy):
        table_view = QtWidgets.QTableView()
        table_view.setModel(proxy)
        table_view.setSortingEnabled(True)
        table_view.setSelectionBehavior(
            QtWidgets.QAbstractItemView.SelectRows)
        table_view.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        table_view.verticalHeader().setVisible(False)
        table_view.doubleClicked.connect(self.open_file)
        table_view.setContextMenuPolicy(QtCore.Qt.CustomContextMenu)
        table_view.customContextMenuRequested.connect(self.show_menu)
        return table_view

    def load_rows(self):
        """Fill the scan and parent tables from the catalog."""
        rows = self.catalog.get_scans()
        parents = self.catalog.get_parents()
        self.model.set_rows(rows)
        self.parent_model.set_rows(parents)
        experiments = sorted({row['experiment'] for row in rows + parents})
        current = self.experiment_box.currentText()
        self.experiment_box.blockSignals(True)
        self.experiment_box.clear()
        self.experiment_box.addItems(['All Experiments'] + experiments)
        if current in experiments:
            self.experiment_box.setCurrentText(current)
        self.experiment_box.blockSignals(False)
        self.table_view.resizeColumnsToContents()
        self.parent_view.resizeColumnsToContents()
        for column in range(len(COLUMNS), self.model.columnCount()):
            self.table_view.setColumnWidth(column, 65)
        self.apply_filters()

    def apply_filters(self, *args):
        experiment = self.experiment_box.currentText()
        experiment = None if experiment == 'All Experiments' else experiment
        text = self.search_text.text().strip()
        tasks = dict(TASK_COLUMNS)
        self.proxy.set_filters(
            text=text, experiment=experiment,
            task=tasks.get(self.task_box.currentText()),
            state=self.state_box.currentText().replace('Not Done', 'Not'))
        self.parent_proxy.set_filters(text=text, experiment=experiment)
        if self.tabs.currentWidget() is self.parent_view:
            proxy, model, name = (self.parent_proxy, self.parent_model,
                                  'parent files')
        else:
            proxy, model, name = self.proxy, self.model, 'scans'
        self.count_message = f'{proxy.rowCount()} of {model.rowCount()} {name}'
        self.update_status()

    def update_status(self):
        """Show the number of rows and the file path of the selected row.

        The result of the last scan of the files is shown if no row is
        selected.
        """
        row = self.selected_row()
        message = self.count_message
        if row is not None:
            filepath = self.catalog.get_filepath(row['root'], row['path'])
            message += f' - {filepath}'
        elif self.scan_message:
            message += f' - {self.scan_message}'
        self.status_message.setText(message)
        if self.denied and row is None:
            message += '\n\nFolders that cannot be read:\n' + '\n'.join(
                self.denied)
        self.status_message.setToolTip(message)

    def update_catalog(self):
        self.start_scan(update=True)

    def rebuild_catalog(self):
        if self.confirm_action("Rebuild the catalog from scratch?"):
            self.start_scan(update=False)

    def start_scan(self, update):
        if not self.catalog.roots:
            report_error("Viewing the Catalog", NeXusError(
                "Add at least one root directory"))
            return
        self.scan_message = ''
        self.denied = []
        self.start_thread()
        self.worker = CatalogWorker(self.catalog, update=update)
        self.worker.moveToThread(self.thread)
        self.worker.progress.connect(self.show_progress)
        self.worker.finished.connect(self.finish_scan)
        self.thread.started.connect(self.worker.run)
        for button in ('Update', 'Rebuild'):
            self.pushbutton[button].setEnabled(False)
        self.pushbutton['Cancel'].setEnabled(True)
        self.start_progress((0, 100))
        self.thread.start()

    def show_progress(self, value, total, message):
        self.progress_bar.setRange(0, max(total, 1))
        self.update_progress(value)
        self.progress_bar.setFormat(f'{message}  %v / %m')

    def cancel_scan(self):
        if self.worker:
            self.worker.stopped = True

    def finish_scan(self, counts):
        self.stop_progress()
        self.stop_thread()
        self.worker = None
        for button in ('Update', 'Rebuild'):
            self.pushbutton[button].setEnabled(True)
        self.pushbutton['Cancel'].setEnabled(False)
        if isinstance(counts, Exception):
            report_error("Updating the Catalog", counts)
        self.load_rows()
        if not isinstance(counts, Exception):
            message = (f"{counts['read']} files read, "
                       f"{counts['unchanged']} unchanged")
            if counts['failed']:
                message += f", {counts['failed']} unreadable"
            if counts['missing']:
                message += (", not reachable: "
                            + ', '.join(counts['missing']))
            self.denied = counts['denied']
            if self.denied:
                message += (f", {len(self.denied)} folders cannot be read "
                            "(skipped)")
            if counts['stopped']:
                message += " (cancelled)"
            self.scan_message = message
            self.update_status()

    def open_file(self, index):
        """Open a file in the tree.

        A row of the parents table opens the parent file. A row of the scans
        table opens the scan file, or the parent file if the parent column
        is chosen.
        """
        row = self.get_row(index)
        key = (None if self.tabs.currentWidget() is self.parent_view
               else self.model.columns[index.column()][1])
        self.load_in_tree(
            row, row['parent_path'] if key == 'parent_file' else row['path'])

    def open_selected(self):
        """Open the file of the selected row in the tree.

        This is the parent file in the parents table and the scan file in
        the scans table.
        """
        row = self.selected_row()
        if row is not None:
            self.load_in_tree(row, row['path'])

    def load_in_tree(self, row, path):
        """Load a file of a catalog row into the NeXpy tree."""
        filepath = self.get_filepath(row, path)
        if filepath is None:
            return
        tree = self.mainwindow.tree
        node = tree.node_from_file(str(filepath))
        if node is None:
            tree.load(str(filepath))

    def get_row(self, index):
        """Return the catalog row of an index in the current table."""
        if self.tabs.currentWidget() is self.parent_view:
            return self.parent_model.rows[
                self.parent_proxy.mapToSource(index).row()]
        return self.model.rows[self.proxy.mapToSource(index).row()]

    def selected_row(self):
        """Return the selected row of the current table, or None."""
        selection = self.tabs.currentWidget().selectionModel()
        indexes = selection.selectedRows()
        return self.get_row(indexes[0]) if indexes else None

    def update_buttons(self, *args):
        """Enable the buttons that act on a row only if one is selected.

        Create Parent is only enabled for a scan that has no parent.
        """
        row = self.selected_row()
        for button in ('Manage Workflows', 'Initialize Scans', 'Open File'):
            self.pushbutton[button].setEnabled(row is not None)
        self.pushbutton['Create Parent'].setEnabled(can_create_parent(row))
        self.update_status()

    def get_filepath(self, row, path):
        """Return the existing file of a catalog row, or None.

        An error is reported if the file no longer exists.
        """
        if not path:
            return None
        filepath = Path(self.catalog.get_filepath(row['root'], path))
        if not filepath.is_file():
            report_error("Opening File", NeXusError(
                f"'{filepath}' does not exist"))
            return None
        return filepath

    def show_menu(self, position):
        """Show the menu of actions for the row under the cursor."""
        table_view = self.tabs.currentWidget()
        index = table_view.indexAt(position)
        menu = QtWidgets.QMenu(self)
        if index.isValid():
            table_view.selectRow(index.row())
            menu.addAction('Manage Workflows', self.manage_workflows)
            create = menu.addAction('Create Parent', self.create_parent)
            create.setEnabled(can_create_parent(self.selected_row()))
            menu.addAction('Initialize Scans', self.initialize_scans)
            menu.addAction('Open File', self.open_selected)
        menu.addAction('Refresh', self.load_rows)
        menu.exec(table_view.viewport().mapToGlobal(position))

    def create_parent(self):
        """Create a parent file from the selected scan, which has none.

        The parent is initialized from the scan file, which is registered
        in it, as in New Scan when there is no configuration file. The
        Select Files dialog is then opened to add other scans of the
        sample to the parent, which is intended for files created before
        parent files were introduced.
        """
        row = self.selected_row()
        if not can_create_parent(row):
            return
        filepath = self.get_filepath(row, row['path'])
        if filepath is None:
            return
        name_dialog = ParentNameDialog(filepath.parent.parent.name, self)
        if not name_dialog.exec():
            return
        parent_file = filepath.parent / name_dialog.file_name
        if parent_file.is_file():
            if not self.confirm_action(
                    f"'{parent_file.name}' already exists. Overwrite it?"):
                return
            parent_file.unlink()
        try:
            parent_file = create_parent_from_scan(
                filepath, prefix=name_dialog.chosen)
            self.files_dialog = FilesDialog(parent_file)
        except Exception as error:
            report_error("Creating Parent", error)
            return
        self.update_parent_files(parent_file, [filepath])
        self.files_dialog.finished.connect(
            lambda: self.update_parent_files(parent_file))
        self.files_dialog.show()

    def update_parent_files(self, parent_file, scan_files=None):
        """Update the catalog rows of a parent file and its scans.

        Only these files are read, which is much quicker than updating
        the whole catalog. The scans are those registered in the parent
        file unless given.
        """
        try:
            if scan_files is None:
                scan_files = NXParent(parent_file).scan_files
            for filepath in (parent_file, *scan_files):
                self.catalog.update_file(filepath)
        except Exception as error:
            report_error("Updating the Catalog", error)
        self.load_rows()

    def initialize_scans(self):
        """Open Initialize Scans on the file of the selected row.

        A scan that has a parent file is redirected to the parent by the
        dialog. The catalog rows of the parent and its scans are updated
        when the dialog is closed.
        """
        row = self.selected_row()
        if row is None:
            return
        filepath = self.get_filepath(row, row['path'])
        if filepath is None:
            return
        self.initialize_dialog = initialize_scans.show_dialog(filepath)
        if self.initialize_dialog is not None:
            self.initialize_dialog.finished.connect(self.update_initialized)

    def update_initialized(self):
        """Update the catalog rows of the file set up by Initialize Scans."""
        parent = getattr(self.initialize_dialog, 'parent', None)
        if isinstance(parent, NXParent):
            self.update_parent_files(parent.filename)

    def manage_workflows(self):
        """Open Manage Workflows on the parent file of the selected row.

        A scan without a parent file is opened itself.
        """
        row = self.selected_row()
        if row is None:
            return
        path = workflow_path(row)
        filepath = self.get_filepath(row, path)
        if filepath is None:
            return
        dialog = manage_workflows.show_dialog(filepath)
        if dialog is not None:
            dialog.finished.connect(self.load_rows)
