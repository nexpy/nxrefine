# -----------------------------------------------------------------------------
# Copyright (c) 2026, Argonne National Laboratory.
#
# Distributed under the terms of an Open Source License.
#
# The full license is in the file LICENSE.pdf, distributed with this software.
# -----------------------------------------------------------------------------

"""Searchable catalog of the NXrefine experiments below one or more roots.

The catalog is a single SQLite file, normally ``nxcatalog.db`` in the
NXserver directory. It is a relational database with four tables:

    1. roots: One row per root directory. The experiments are located one
        level below a root, so data spread over several disks are
        catalogued by adding the top-level directory of each disk.
    2. experiments: One row per experiment directory, i.e., a directory
        containing a ``tasks`` or ``configurations`` subdirectory.
    3. parents: One row per parent file (``<sample>_scans.nxs``).
    4. scans: One row per scan file (``<sample>_<scan>.nxs``), with its
        sample metadata and the status of each workflow task. Each scan
        refers to its parent file, if it has one, through ``parent_id``.

The paths of experiments and files are stored relative to their root
directory, so the catalog remains valid if a disk is mounted elsewhere
and only the path of its root needs to change. Workflow status is always
read from the contents of the scan files and the catalog never writes into
an experiment tree.

Each scan also records which of the external files written by the
``nxload``, ``nxprepare``, transform, combine and PDF tasks are present in its scan
directory. The directory listing is refreshed on every update, even if the
scan file is unchanged, since files may be copied in later. The files of
scans with subentries are not checked.

Example
-------
    >>> from nxrefine.nxcatalog import NXCatalog
    >>> catalog = NXCatalog('/path/to/nxserver/nxcatalog.db')
    >>> catalog.add_root('/disk1')
    >>> catalog.add_root('/disk2')
    >>> catalog.scan_tree()
    >>> rows = catalog.get_scans()

A single file is refreshed with `NXCatalog.update_file`, which is called
whenever a workflow task ends. `NXCatalog.find` returns None, so that
nothing is updated, if the catalog has not been built.
"""

import datetime
import json
import os
import stat
from pathlib import Path

from nexusformat.nexus import NeXusError, NXLock, nxload
from nexusformat.nexus.tree import natural_sort
from sqlalchemy import (Boolean, Column, Float, ForeignKey, Integer, String,
                        Text, UniqueConstraint, create_engine, func, inspect,
                        text)
from sqlalchemy.orm import declarative_base, sessionmaker

from .nxdatabase import NOT_STARTED, NXDatabase
from .nxsettings import NXSettings

Base = declarative_base()
CATALOG_FILE = 'nxcatalog.db'

EXPERIMENT_MARKERS = ('tasks', 'configurations')
LATTICE_PARAMETERS = ('a', 'b', 'c', 'alpha', 'beta', 'gamma')
DEFAULT_SCAN_PATH = '/entry/sample/temperature'
DEFAULT_SCAN_UNITS = 'K'

# External files written by the workflow tasks in the scan directory. Each
# name is formatted with the entry name for the files of every entry, and
# is used as it is for the files that combine the entries.
ENTRY_FILES = {'nxprepare': ('{entry}_mask.nxs',),
               'nxtransform': ('{entry}_transform.nxs',),
               'nxmasked_transform': ('{entry}_masked_transform.nxs',)}
SCAN_FILES = {'nxcombine': ('transform.nxs',),
              'nxmasked_combine': ('masked_transform.nxs',),
              'nxpdf': ('symm_transform.nxs', 'total_pdf.nxs', 'pdf.nxs'),
              'nxmasked_pdf': ('masked_symm_transform.nxs',
                               'masked_total_pdf.nxs', 'masked_pdf.nxs')}
FILE_TASKS = ('nxload',) + tuple(ENTRY_FILES) + tuple(SCAN_FILES)


class Root(Base):
    __tablename__ = 'roots'

    id = Column(Integer, primary_key=True)
    path = Column(String(1024), nullable=False, unique=True)

    def __repr__(self):
        return f"Root('{self.path}')"


class Experiment(Base):
    __tablename__ = 'experiments'
    __table_args__ = (UniqueConstraint('root_id', 'path'),)

    id = Column(Integer, primary_key=True)
    root_id = Column(Integer, ForeignKey('roots.id'), nullable=False)
    name = Column(String(255), nullable=False)
    path = Column(String(1024), nullable=False)
    has_tasks_dir = Column(Boolean, default=False)
    source = Column(String(255))
    instrument = Column(String(255))
    n_samples = Column(Integer, default=0)
    n_scans = Column(Integer, default=0)
    last_scanned = Column(String(32))

    def __repr__(self):
        return f"Experiment('{self.path}')"


class Parent(Base):
    __tablename__ = 'parents'
    __table_args__ = (UniqueConstraint('experiment_id', 'path'),)

    id = Column(Integer, primary_key=True)
    experiment_id = Column(Integer, ForeignKey('experiments.id'),
                           nullable=False)
    path = Column(String(1024), nullable=False)
    sample = Column(String(255))
    label = Column(String(255))
    subentries = Column(String(1024))
    n_scans = Column(Integer)
    n_selected = Column(Integer)
    space_group = Column(String(64))
    unitcell_a = Column(Float)
    unitcell_b = Column(Float)
    unitcell_c = Column(Float)
    unitcell_alpha = Column(Float)
    unitcell_beta = Column(Float)
    unitcell_gamma = Column(Float)
    mtime = Column(Float)
    size = Column(Integer)
    error = Column(Text)

    def __repr__(self):
        return f"Parent('{self.path}')"


class Scan(Base):
    __tablename__ = 'scans'
    __table_args__ = (UniqueConstraint('experiment_id', 'path'),)

    id = Column(Integer, primary_key=True)
    experiment_id = Column(Integer, ForeignKey('experiments.id'),
                           nullable=False)
    parent_id = Column(Integer, ForeignKey('parents.id'), nullable=True)
    path = Column(String(1024), nullable=False)
    parent_path = Column(String(1024))
    sample = Column(String(255))
    label = Column(String(255))
    scan = Column(String(255))
    n_entries = Column(Integer)
    chemical_formula = Column(String(255))
    space_group = Column(String(64))
    unitcell_a = Column(Float)
    unitcell_b = Column(Float)
    unitcell_c = Column(Float)
    unitcell_alpha = Column(Float)
    unitcell_beta = Column(Float)
    unitcell_gamma = Column(Float)
    temperature = Column(Float)
    scan_variable = Column(String(255))
    scan_value = Column(Float)
    scan_units = Column(String(32))
    detector = Column(String(255))
    distance = Column(Float)
    wavelength = Column(Float)
    energy = Column(Float)
    file_time = Column(String(32))
    mtime = Column(Float)
    size = Column(Integer)
    error = Column(Text)
    files = Column(Text)
    nxload = Column(Integer, default=NOT_STARTED)
    nxlink = Column(Integer, default=NOT_STARTED)
    nxmax = Column(Integer, default=NOT_STARTED)
    nxfind = Column(Integer, default=NOT_STARTED)
    nxrefine = Column(Integer, default=NOT_STARTED)
    nxprepare = Column(Integer, default=NOT_STARTED)
    nxtransform = Column(Integer, default=NOT_STARTED)
    nxmasked_transform = Column(Integer, default=NOT_STARTED)
    nxcombine = Column(Integer, default=NOT_STARTED)
    nxmasked_combine = Column(Integer, default=NOT_STARTED)
    nxpdf = Column(Integer, default=NOT_STARTED)
    nxmasked_pdf = Column(Integer, default=NOT_STARTED)

    def __repr__(self):
        return f"Scan('{self.path}')"


def list_files(scan_directory, entries):
    """Return the external files of each task that are in a scan directory.

    Parameters
    ----------
    scan_directory : Path
        Directory containing the external files of a scan.
    entries : list of str
        Names of the entries in the scan file, e.g., ``['f1', 'f2', 'f3']``.

    Returns
    -------
    str
        JSON object with the entry names under ``entries`` and, under
        ``tasks``, a pair of lists of the names of the files present and
        missing for each task in `FILE_TASKS`. The ``nxload`` files are
        ``<entry>.h5`` or ``<entry>.nxs``.
    """
    try:
        names = {f.name for f in Path(scan_directory).iterdir()}
    except OSError:
        names = set()
    tasks = {}
    for task in FILE_TASKS:
        if task == 'nxload':
            expected = [next((n for n in (e + '.h5', e + '.nxs')
                              if n in names), e + '.h5') for e in entries]
        elif task in ENTRY_FILES:
            expected = [name.format(entry=e) for e in entries
                        for name in ENTRY_FILES[task]]
        else:
            expected = list(SCAN_FILES[task])
        tasks[task] = [[n for n in expected if n in names],
                       [n for n in expected if n not in names]]
    return json.dumps({'entries': list(entries), 'tasks': tasks})


def list_directory(directory, denied):
    """Return the sorted contents of a directory, or an empty list.

    A directory that cannot be read, e.g., because of its permissions, is
    appended to `denied`.
    """
    try:
        return sorted(Path(directory).iterdir())
    except OSError:
        denied.append(Path(directory))
        return []


def is_directory(path, denied):
    """Return True if a path is a directory that can be examined.

    A path whose status cannot be read is appended to `denied`.
    """
    try:
        return stat.S_ISDIR(os.stat(path).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        denied.append(Path(path))
        return False


def file_summary(files, task):
    """Return the files of a task that are present and missing.

    Parameters
    ----------
    files : str or None
        Contents of the ``files`` column of a scan, as returned by
        `list_files`.
    task : str
        Name of the task, which must be in `FILE_TASKS`.

    Returns
    -------
    tuple or None
        Lists of the names of the files that are present and missing, or
        None if the files of the scan were not checked.
    """
    if not files or task not in FILE_TASKS:
        return None
    try:
        present, missing = json.loads(files)['tasks'][task]
    except (KeyError, ValueError):
        return None
    return present, missing


def read_value(root, path):
    """Return the value of a field as a Python object, or None.

    Parameters
    ----------
    root : NXgroup
        Group containing the field.
    path : str
        Path of the field relative to `root`.
    """
    try:
        if path not in root:
            return None
        value = root[path].nxvalue
    except Exception:
        return None
    if hasattr(value, 'tolist'):
        value = value.tolist()
    if isinstance(value, bytes):
        value = value.decode()
    if isinstance(value, list):
        value = value[0] if len(value) == 1 else None
    return value


def read_float(root, path):
    """Return the value of a numeric field as a float, or None."""
    value = read_value(root, path)
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def read_string(root, path):
    """Return the value of a field as a string, or None."""
    value = read_value(root, path)
    return None if value is None else str(value)


def read_sample(root, group='entry'):
    """Return the sample metadata stored in a group of a wrapper file."""
    metadata = {'chemical_formula': None, 'space_group': None}
    for lattice in LATTICE_PARAMETERS:
        metadata[f'unitcell_{lattice}'] = None
    path = f'{group}/sample'
    if path not in root:
        return metadata
    sample = root[path]
    metadata['chemical_formula'] = read_string(sample, 'chemical_formula')
    metadata['space_group'] = read_string(sample, 'space_group')
    for lattice in LATTICE_PARAMETERS:
        metadata[f'unitcell_{lattice}'] = read_float(
            sample, f'unitcell_{lattice}')
    return metadata


def file_stamp(filepath):
    """Return the modification time and size used to detect changes."""
    stat = filepath.stat()
    return stat.st_mtime, stat.st_size


class NXCatalog:
    """Searchable catalog of experiments, parent files and scan files."""

    task_names = NXDatabase.task_names

    def __init__(self, db_file, echo=False):
        """Connect to the catalog, creating the tables if necessary.

        Parameters
        ----------
        db_file : str or Path
            Path to the catalog database file.
        echo : bool, optional
            True if SQL statements are echoed to `stdout`, by default False.
        """
        self.database = Path(db_file).resolve()
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with NXLock(self.database):
            self.engine = create_engine('sqlite:///' + str(self.database),
                                        echo=echo)
            self._check_schema()
            Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self._scan_settings = {}

    def __repr__(self):
        return f"NXCatalog('{self.database}')"

    def _check_schema(self):
        """Discard the tables of a catalog created with an older schema.

        The catalog only holds information read from the data files, so it
        is rebuilt by the next scan. The root directories are kept if
        their table is up to date.
        """
        inspector = inspect(self.engine)
        tables = inspector.get_table_names()

        def is_current(table):
            if table.name not in tables:
                return False
            columns = {c['name'] for c in inspector.get_columns(table.name)}
            return {c.name for c in table.columns} <= columns

        if not tables or all(is_current(t)
                             for t in Base.metadata.tables.values()):
            return
        keep = 'roots' if is_current(Root.__table__) else None
        with self.engine.begin() as connection:
            for table in tables:
                if table != keep:
                    connection.execute(text(f'DROP TABLE "{table}"'))

    @property
    def roots(self):
        """Root directories of the catalogued data trees."""
        with self.Session() as session:
            return [Path(root.path) for root in
                    session.query(Root).order_by(Root.path)]

    def add_root(self, directory):
        """Add a root directory, whose subdirectories are experiments.

        Parameters
        ----------
        directory : str or Path
            Directory containing the experiment directories, e.g., the
            top level of a disk.
        """
        directory = Path(directory).resolve()
        if not directory.is_dir():
            raise NeXusError(f"'{directory}' is not a directory")
        with NXLock(self.database), self.Session() as session:
            if session.query(Root).filter_by(path=str(directory)).first():
                return
            session.add(Root(path=str(directory)))
            session.commit()

    def remove_root(self, directory):
        """Remove a root directory and everything catalogued below it."""
        with NXLock(self.database), self.Session() as session:
            root = session.query(Root).filter_by(
                path=str(Path(directory).resolve())).first()
            if root is None:
                return
            self._clear_root(session, root)
            session.delete(root)
            session.commit()

    def clear(self):
        """Remove all experiments, parents and scans from the catalog."""
        with NXLock(self.database), self.Session() as session:
            for root in session.query(Root):
                self._clear_root(session, root)
            session.commit()

    @staticmethod
    def _clear_root(session, root):
        """Remove the experiments, parents and scans below a root."""
        for experiment in session.query(Experiment).filter_by(
                root_id=root.id):
            session.query(Scan).filter_by(experiment_id=experiment.id).delete()
            session.query(Parent).filter_by(
                experiment_id=experiment.id).delete()
            session.delete(experiment)

    @staticmethod
    def get_filepath(root, path):
        """Return the absolute path of a catalogued file."""
        return Path(root) / path

    @staticmethod
    def relative_path(filepath):
        """Return the path of a file relative to its root directory.

        Parent and scan files are located at
        ``<root>/<experiment>/<sample>/<label>/<file>``, so the relative
        path consists of the last four components.
        """
        return str(Path(*Path(filepath).parts[-4:]))

    @staticmethod
    def find_experiments(root, denied=None):
        """Return the experiment directories one level below a root.

        A directory is an experiment if it contains a ``tasks`` or
        ``configurations`` subdirectory.

        Parameters
        ----------
        root : Path
            Root directory.
        denied : list, optional
            Directories that cannot be read are appended to this list and
            are otherwise ignored.

        Returns
        -------
        list of Path
            Experiment directories in alphabetical order.
        """
        denied = [] if denied is None else denied
        experiments = []
        for directory in list_directory(root, denied):
            if (directory.name.startswith('.')
                    or not is_directory(directory, denied)):
                continue
            unreadable = []
            if any(is_directory(directory / marker, unreadable)
                   for marker in EXPERIMENT_MARKERS):
                experiments.append(directory)
            elif unreadable:
                denied.append(directory)
        return experiments

    @staticmethod
    def find_files(experiment_directory, denied=None):
        """Return the parent and scan files of an experiment.

        Scan files are located at ``<sample>/<label>/<sample>_<scan>.nxs``.
        Parent files are the ``*_scans.nxs`` files in the same directories.

        Parameters
        ----------
        experiment_directory : Path
            Experiment directory.
        denied : list, optional
            Directories that cannot be read are appended to this list and
            are otherwise ignored.

        Returns
        -------
        tuple of lists
            Parent files and scan files.
        """
        denied = [] if denied is None else denied
        parents, scans = [], []
        for sample_directory in list_directory(experiment_directory, denied):
            if (sample_directory.name in EXPERIMENT_MARKERS
                    or not is_directory(sample_directory, denied)):
                continue
            for label_directory in list_directory(sample_directory, denied):
                if not is_directory(label_directory, denied):
                    continue
                for filepath in list_directory(label_directory, denied):
                    if filepath.suffix != '.nxs':
                        continue
                    file_type = NXCatalog.file_type(filepath)
                    if file_type == 'parent':
                        parents.append(filepath)
                    elif file_type == 'scan':
                        scans.append(filepath)
        return parents, scans

    @staticmethod
    def file_type(filepath):
        """Return whether a file is a 'parent' file, a 'scan' file or None.

        The file must be named ``<sample>_*.nxs``, where `sample` is the
        name of the directory two levels above it. Masks and transforms
        are not scan files.
        """
        filepath = Path(filepath)
        name = filepath.stem
        if (filepath.suffix != '.nxs'
                or not name.startswith(filepath.parent.parent.name + '_')):
            return None
        elif name.endswith('_scans'):
            return 'parent'
        elif 'mask' in name or name.endswith('transform'):
            return None
        else:
            return 'scan'

    @classmethod
    def find(cls):
        """Return the catalog in the server directory, or None.

        The catalog is never created. None is returned if there are no
        server settings, no catalog file or no root directories, so that
        callers can skip updating a catalog that has not been built.
        """
        try:
            database = NXSettings().directory / CATALOG_FILE
            if not database.is_file():
                return None
            catalog = cls(database)
        except Exception:
            return None
        return catalog if catalog.roots else None

    def find_root(self, filepath):
        """Return the innermost root directory containing a file, or None."""
        roots = [root for root in self.roots if root in Path(filepath).parents]
        return max(roots, key=lambda root: len(root.parts), default=None)

    def update_file(self, filepath):
        """Update the catalog rows of a single parent or scan file.

        This is a no-op, returning False, if the file is not a parent or
        scan file of an experiment below one of the root directories. If
        the file no longer exists, its row is removed.

        Parameters
        ----------
        filepath : str or Path
            Path of the file to update.

        Returns
        -------
        bool
            True if the catalog was updated.
        """
        filepath = Path(filepath).resolve()
        root = self.find_root(filepath)
        if root is None:
            return False
        parts = filepath.relative_to(root).parts
        file_type = self.file_type(filepath)
        experiment_directory = root / parts[0]
        if (len(parts) != 4 or file_type is None
                or not any((experiment_directory / marker).is_dir()
                           for marker in EXPERIMENT_MARKERS)):
            return False
        path = self.relative_path(filepath)
        counts = {'read': 0, 'unchanged': 0, 'failed': 0}
        with NXLock(self.database), self.Session() as session:
            root_row = session.query(Root).filter_by(path=str(root)).one()
            experiment = self._update_experiment(
                session, root_row, experiment_directory)
            linked = session.query(Scan).filter_by(
                experiment_id=experiment.id, parent_path=path)
            if not filepath.is_file():
                table = Parent if file_type == 'parent' else Scan
                linked.update({'parent_id': None})
                session.query(table).filter_by(
                    experiment_id=experiment.id, path=path).delete()
            elif file_type == 'parent':
                parent = self._update_parent(session, experiment, filepath,
                                             counts)
                linked.update({'parent_id': parent.id})
            else:
                parents = {p.path: p for p in session.query(Parent).filter_by(
                    experiment_id=experiment.id)}
                scan = self._update_scan(session, experiment, filepath,
                                         parents, counts)
                parent_file = (self.get_filepath(root, scan.parent_path)
                               if scan.parent_path else None)
                if (scan.parent_id is None and parent_file is not None
                        and parent_file.is_file()):
                    scan.parent_id = self._update_parent(
                        session, experiment, parent_file, counts).id
            session.flush()
            experiment.n_scans = session.query(Scan).filter_by(
                experiment_id=experiment.id).count()
            experiment.n_samples = session.query(Scan.sample).filter_by(
                experiment_id=experiment.id).distinct().count()
            session.commit()
        return True

    def scan_tree(self, update=True, progress=None, cancel=None):
        """Populate the catalog from the files below the root directories.

        A root directory that cannot be reached, e.g., a disk that is not
        mounted, is skipped and its catalogued experiments are kept.

        Parameters
        ----------
        update : bool, optional
            If True, files whose modification time and size are unchanged
            are not reopened. If False, the catalog is rebuilt from
            scratch. By default True.
        progress : callable, optional
            Called as ``progress(value, maximum, message)`` after each file.
        cancel : callable, optional
            Called between files. The scan stops if it returns True.

        Returns
        -------
        dict
            Number of experiments, parents and scans that were read,
            skipped as unchanged or failed, the root directories that
            could not be reached, and the directories that were skipped
            because they cannot be read. The catalog rows below a skipped
            directory are kept.
        """
        with self.Session() as session:
            roots = [(root.id, Path(root.path)) for root in session.query(Root)]
        if not roots:
            raise NeXusError("No root directories have been defined")
        denied = []
        reachable = [(i, path) for i, path in roots
                     if is_directory(path, denied)]
        missing = [str(path) for i, path in roots
                   if (i, path) not in reachable]
        if not reachable:
            raise NeXusError("None of the root directories can be reached")
        if not update:
            with NXLock(self.database), self.Session() as session:
                for root_id, _ in reachable:
                    self._clear_root(session, session.get(Root, root_id))
                session.commit()
        experiments = [(root_id, directory,
                        *self.find_files(directory, denied))
                       for root_id, root in reachable
                       for directory in self.find_experiments(root, denied)]
        total = sum(len(p) + len(s) for _, _, p, s in experiments)
        counts = {'experiments': len(experiments), 'read': 0,
                  'unchanged': 0, 'failed': 0, 'missing': missing}
        done = 0
        stopped = False
        with NXLock(self.database), self.Session() as session:
            for root_id, directory, parent_files, scan_files in experiments:
                experiment = self._update_experiment(
                    session, session.get(Root, root_id), directory)
                parents = {}
                for filepath in parent_files:
                    if cancel and cancel():
                        stopped = True
                        break
                    parent = self._update_parent(
                        session, experiment, filepath, counts)
                    parents[parent.path] = parent
                    done += 1
                    if progress:
                        progress(done, total, filepath.name)
                for filepath in scan_files:
                    if stopped or (cancel and cancel()):
                        stopped = True
                        break
                    self._update_scan(session, experiment, filepath, parents,
                                      counts)
                    done += 1
                    if progress:
                        progress(done, total, filepath.name)
                if stopped:
                    session.commit()
                    break
                self._remove_vanished(session, experiment, directory,
                                      parent_files, scan_files, denied)
                experiment.n_scans = len(scan_files)
                experiment.n_samples = len(
                    {f.parent.parent.name for f in scan_files})
                experiment.last_scanned = datetime.datetime.now().isoformat(
                    timespec='seconds')
                session.commit()
            if not stopped:
                self._remove_vanished_experiments(
                    session, [i for i, _ in reachable], experiments, denied)
                session.commit()
        counts['denied'] = sorted({str(d) for d in denied})
        counts['stopped'] = stopped
        return counts

    @staticmethod
    def _update_experiment(session, root, directory):
        """Return the Experiment row for a directory, creating it if needed."""
        experiment = session.query(Experiment).filter_by(
            root_id=root.id, path=directory.name).first()
        if experiment is None:
            experiment = Experiment(root_id=root.id, path=directory.name)
            session.add(experiment)
        experiment.name = directory.name
        experiment.has_tasks_dir = (directory / 'tasks').is_dir()
        experiment.source, experiment.instrument = (
            NXCatalog._read_instrument(directory))
        session.flush()
        return experiment

    @staticmethod
    def _read_instrument(directory):
        """Return the source and instrument in an experiment's settings."""
        settings_file = directory / 'tasks' / 'settings.ini'
        if not settings_file.is_file():
            return None, None
        from configparser import ConfigParser
        settings = ConfigParser()
        try:
            settings.read(settings_file)
            return (settings.get('instrument', 'source', fallback=None),
                    settings.get('instrument', 'instrument', fallback=None))
        except Exception:
            return None, None

    def _update_parent(self, session, experiment, filepath, counts):
        """Add or update the row of a parent file."""
        path = self.relative_path(filepath)
        parent = session.query(Parent).filter_by(
            experiment_id=experiment.id, path=path).first()
        mtime, size = file_stamp(filepath)
        if (parent is not None and parent.mtime == mtime
                and parent.size == size and not parent.error):
            counts['unchanged'] += 1
            return parent
        if parent is None:
            parent = Parent(path=path)
            session.add(parent)
        parent.experiment_id = experiment.id
        parent.mtime, parent.size = mtime, size
        parent.sample = filepath.parent.parent.name
        parent.label = filepath.parent.name
        try:
            self._read_parent(filepath, parent)
            parent.error = None
            counts['read'] += 1
        except Exception as error:
            parent.error = str(error)
            counts['failed'] += 1
        session.flush()
        return parent

    @staticmethod
    def _read_parent(filepath, parent):
        """Read the registry of scans and lattice of a parent file."""
        root = nxload(filepath)
        entry = root['entry']
        subentries = [s.nxname for s in entry.NXsubentry
                      if 'nxscans' in s]
        parent.subentries = '|'.join(subentries)
        registry = None
        if 'nxscans' in entry:
            registry = entry['nxscans']
        elif subentries:
            registry = entry[subentries[0]]['nxscans']
        parent.n_scans = parent.n_selected = None
        if registry is not None and 'scans' in registry:
            scans = registry['scans'].nxvalue
            parent.n_scans = 1 if isinstance(scans, (str, bytes)) else len(
                scans)
            if 'selected' in registry:
                selected = registry['selected'].nxvalue
                parent.n_selected = int(selected.sum()) if hasattr(
                    selected, 'sum') else int(bool(selected))
        group = 'entry'
        if 'sample' not in entry and subentries:
            group = f'entry/{subentries[0]}'
        sample = read_sample(root, group)
        parent.space_group = sample['space_group']
        for lattice in LATTICE_PARAMETERS:
            setattr(parent, f'unitcell_{lattice}',
                    sample[f'unitcell_{lattice}'])

    def _update_scan(self, session, experiment, filepath, parents, counts):
        """Add or update the row of a scan file."""
        path = self.relative_path(filepath)
        scan = session.query(Scan).filter_by(
            experiment_id=experiment.id, path=path).first()
        mtime, size = file_stamp(filepath)
        if (scan is not None and scan.mtime == mtime and scan.size == size
                and not scan.error):
            counts['unchanged'] += 1
            if scan.files is not None:
                scan.files = list_files(
                    filepath.parent / scan.scan,
                    json.loads(scan.files)['entries'])
        else:
            if scan is None:
                scan = Scan(path=path)
                session.add(scan)
            scan.experiment_id = experiment.id
            scan.mtime, scan.size = mtime, size
            scan.sample = filepath.parent.parent.name
            scan.label = filepath.parent.name
            scan.scan = filepath.stem.replace(scan.sample + '_', '', 1)
            try:
                self._read_scan(filepath, scan)
                scan.error = None
                counts['read'] += 1
            except Exception as error:
                scan.error = str(error)
                counts['failed'] += 1
        parent = parents.get(scan.parent_path)
        scan.parent_id = parent.id if parent is not None else None
        session.flush()
        return scan

    def _read_scan(self, filepath, scan):
        """Read the metadata and workflow status of a scan file."""
        root = nxload(filepath)
        scan.parent_path = self._parent_path(root, filepath)
        scan_directory = filepath.parent / scan.scan
        scan_files = scan_directory.iterdir() if scan_directory.is_dir() else []
        status, entries = NXDatabase.get_root_status(root, scan_files)
        has_subentries = 'entry' in root and any(root['entry'].NXsubentry)
        scan.files = (None if has_subentries
                      else list_files(scan_directory, entries))
        for task, value in status.items():
            setattr(scan, task, value)
        scan.n_entries = len(entries)
        sample = read_sample(root)
        for key, value in sample.items():
            setattr(scan, key, value)
        scan.temperature = read_float(root, 'entry/sample/temperature')
        self._read_scan_variable(root, filepath, scan)
        scan.detector = read_string(
            root, 'entry/instrument/detector/description')
        scan.distance = read_float(root, 'entry/instrument/detector/distance')
        scan.wavelength = read_float(
            root, 'entry/instrument/monochromator/wavelength')
        scan.energy = read_float(
            root, 'entry/instrument/monochromator/energy')
        file_time = root.attrs.get('file_time')
        scan.file_time = None if file_time is None else str(
            getattr(file_time, 'nxvalue', file_time))

    def _read_scan_variable(self, root, filepath, scan):
        """Read the variable that is scanned, e.g., temperature.

        The path and units of the scan variable are the ``scan_path`` and
        ``scan_units`` settings, which are stored with the parent file or,
        if there is none, with the scan file itself. The temperature and
        kelvin are assumed if they are not defined.
        """
        if scan.parent_path:
            path, units = self._parent_scan_settings(
                filepath.parents[3] / scan.parent_path)
        else:
            path, units = self._read_scan_settings(root)
        if path is None:
            path, units = DEFAULT_SCAN_PATH, DEFAULT_SCAN_UNITS
        scan.scan_variable = Path(path).name
        scan.scan_units = units
        scan.scan_value = read_float(root, path.lstrip('/'))

    @staticmethod
    def _read_scan_settings(root):
        """Return the scan path and units stored in a file, or None."""
        groups = []
        if 'entry' in root:
            groups = [root['entry']] + list(root['entry'].NXsubentry)
        path = units = None
        for group in groups:
            for settings in ('nxscans/settings', 'nxreduce'):
                if settings in group:
                    path = path or read_string(group[settings], 'scan_path')
                    units = units or read_string(group[settings], 'scan_units')
        return path, units

    def _parent_scan_settings(self, parent_file):
        """Return the scan path and units of a parent file, or None.

        The settings are cached while the parent file is unchanged, since
        they are needed by every scan with the same parent.
        """
        key = (parent_file, parent_file.stat().st_mtime)
        if key not in self._scan_settings:
            try:
                self._scan_settings[key] = self._read_scan_settings(
                    nxload(parent_file))
            except Exception:
                self._scan_settings[key] = (None, None)
        return self._scan_settings[key]

    def _parent_path(self, root, filepath):
        """Return the relative path of the parent file of a scan, or None.

        A scan names its parent at ``/entry/nxscans/parent``. A scan with
        an ``nxscans`` group but no such field is deliberately parentless.
        A scan without an ``nxscans`` group has the sample's ``_scans.nxs``
        file as its parent if it exists. This is the same rule used by
        NXReduce.
        """
        if 'entry/nxscans/parent' in root:
            parent_file = filepath.parent / root['entry/nxscans/parent'].nxvalue
        elif 'entry/nxscans' in root:
            return None
        else:
            parent_file = filepath.parent / (filepath.parent.parent.name
                                             + '_scans.nxs')
        parent_file = Path(os.path.normpath(parent_file))
        if parent_file.is_file() and filepath.parents[3] in parent_file.parents:
            return self.relative_path(parent_file)
        return None

    def _remove_vanished(self, session, experiment, directory, parent_files,
                         scan_files, denied):
        """Delete rows of an experiment whose files no longer exist.

        Rows are kept if their file is in a directory that cannot be read.
        """
        scan_paths = {self.relative_path(f) for f in scan_files}
        parent_paths = {self.relative_path(f) for f in parent_files}

        def unreadable(row):
            filepath = Path(directory, *Path(row.path).parts[1:])
            return any(d == filepath or d in filepath.parents
                       for d in denied)

        for scan in session.query(Scan).filter_by(
                experiment_id=experiment.id):
            if scan.path not in scan_paths and not unreadable(scan):
                session.delete(scan)
        session.flush()
        for parent in session.query(Parent).filter_by(
                experiment_id=experiment.id):
            if parent.path not in parent_paths and not unreadable(parent):
                session.delete(parent)
        session.flush()

    @staticmethod
    def _remove_vanished_experiments(session, root_ids, experiments, denied):
        """Delete experiments that are no longer below their root.

        Experiments are kept if their directory cannot be read.
        """
        found = {(root_id, directory.name)
                 for root_id, directory, _, _ in experiments}
        roots = {root.id: Path(root.path) for root in session.query(Root)}
        for experiment in session.query(Experiment).filter(
                Experiment.root_id.in_(root_ids)):
            directory = roots[experiment.root_id] / experiment.path
            if ((experiment.root_id, experiment.path) in found
                    or any(d == directory or d in directory.parents
                           for d in denied)):
                continue
            session.query(Scan).filter_by(experiment_id=experiment.id).delete()
            session.query(Parent).filter_by(
                experiment_id=experiment.id).delete()
            session.delete(experiment)

    def get_scans(self):
        """Return one dictionary per scan, with its experiment and parent.

        The parent columns are prefixed with ``parent_`` and are None for a
        scan that has no parent. The rows are in natural order of the
        experiment, sample, label and scan, so that, for example, '30K'
        precedes '300K'.
        """
        rows = []
        with self.Session() as session:
            query = (session.query(Scan, Experiment, Root, Parent)
                     .join(Experiment, Scan.experiment_id == Experiment.id)
                     .join(Root, Experiment.root_id == Root.id)
                     .outerjoin(Parent, Scan.parent_id == Parent.id))
            for scan, experiment, root, parent in query:
                row = {c.name: getattr(scan, c.name)
                       for c in Scan.__table__.columns}
                row['experiment'] = experiment.name
                row['root'] = root.path
                row['scan_label'] = (
                    None if scan.scan_variable is None else
                    scan.scan_variable + (f' ({scan.scan_units})'
                                          if scan.scan_units else ''))
                row['parent_file'] = (os.path.basename(parent.path)
                                      if parent is not None else None)
                for column in ('subentries', 'n_scans', 'n_selected',
                               'space_group'):
                    row['parent_' + column] = (
                        getattr(parent, column) if parent is not None
                        else None)
                rows.append(row)
        return sorted(rows, key=lambda row: tuple(
            natural_sort(row[key] or '')
            for key in ('experiment', 'sample', 'label', 'scan')))

    def get_experiments(self):
        """Return the experiments in the catalog."""
        with self.Session() as session:
            return [{c.name: getattr(e, c.name)
                     for c in Experiment.__table__.columns}
                    for e in session.query(Experiment).order_by(
                        Experiment.name, Experiment.root_id)]

    def get_parents(self):
        """Return the parent files in the catalog.

        Each dictionary also contains the name of the experiment, the
        root directory, the file name and the number of scans that refer
        to the parent.
        """
        with self.Session() as session:
            counts = dict(session.query(Scan.parent_id, func.count(Scan.id))
                          .filter(Scan.parent_id.isnot(None))
                          .group_by(Scan.parent_id))
            query = (session.query(Parent, Experiment, Root)
                     .join(Experiment, Parent.experiment_id == Experiment.id)
                     .join(Root, Experiment.root_id == Root.id))
            rows = []
            for parent, experiment, root in query:
                row = {c.name: getattr(parent, c.name)
                       for c in Parent.__table__.columns}
                row['experiment'] = experiment.name
                row['root'] = root.path
                row['file'] = os.path.basename(parent.path)
                row['n_linked'] = counts.get(parent.id, 0)
                rows.append(row)
            return sorted(rows, key=lambda row: (
                natural_sort(row['experiment']), natural_sort(row['path'])))
