# -----------------------------------------------------------------------------
# Copyright (c) 2018-2026, Argonne National Laboratory.
#
# Distributed under the terms of an Open Source License.
#
# The full license is in the file LICENSE.pdf, distributed with this software.
# -----------------------------------------------------------------------------

"""Simple sqlite-based logging for NXrefine.

The database file is located by default at GUP-xxx/tasks/nxdatabase.db.
It contains two tables:
    1. Files: Meant for quickly checking the completion status of scans.
        For each task, records if it is not started, queued but not yet
        running, in progress (started for at least one entry), or done
        (finished for all entries).
    2. Tasks: Detailed information about all tasks. Records queue time
        (when it was placed in the NXserver's fifo, or null if it was
        run from the command line), start time, end time, the task's
        PID, the wrapper file and entry it is working on, and its
        status.

Example
-------
Before any other calls, use init() to establish a connection to the
database

    >>> from nxrefine.nxdatabase import NXDatabase
    >>> nxdb = NXDatabase('relative/path/to/database/file')

Use sync_db() to scan the sample directory and update the database to
match the contents of the wrapper files. This only needs to be run if
there are changes to the files outside of NXrefine code (eg manually
deleting an entry or adding a new .nxs files). Other changes are tracked
automatically.

NXDatabase assumes that no identical tasks (i.e., same task, entry, and
wrapper file) will be queued or running at the same time
"""

import datetime
import os
from pathlib import Path

from nexusformat.nexus import NeXusError, NXLock, nxload
from sqlalchemy import (Column, ForeignKey, Integer, String, create_engine,
                        inspect, text)
from sqlalchemy.dialects import mysql
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import relationship, sessionmaker

Base = declarative_base()
# Records files that have: not been processed, queued on the NXserver
# but not started, started processing, finished processing
_prog = {'not started': 0, 'queued': 1, 'in progress': 2, 'done': 3}
NOT_STARTED, QUEUED, IN_PROGRESS, DONE, FAILED = 0, 1, 2, 3, -1


class File(Base):
    __tablename__ = 'files'

    filename = Column(String(255), nullable=False, primary_key=True)
    entries = Column(String(128), nullable=True)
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
        return f"File(filename='{self.filename}')"

    def get_entries(self):
        if self.entries:
            return self.entries.split('|')
        else:
            return []

    def set_entries(self, entries):
        self.entries = '|'.join(entries)


class Task(Base):
    __tablename__ = 'tasks'

    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    entry = Column(String, default='')
    subentry = Column(String, default='')
    status = Column(Integer, default=QUEUED)
    entries = Column(Integer, default=NOT_STARTED)
    # Timestamps with microsecond precision
    queue_time = Column(mysql.TIMESTAMP(fsp=6))
    start_time = Column(mysql.TIMESTAMP(fsp=6))
    end_time = Column(mysql.TIMESTAMP(fsp=6))
    pid = Column(Integer)
    filename = Column(String(255), ForeignKey('files.filename'),
                      nullable=False)

    file = relationship('File', back_populates='tasks')

    def __repr__(self):
        return (f"Task('{self.name}', filename='{self.filename}', "
                f"entry='{self.entry}', subentry='{self.subentry}', "
                f"pid={self.pid})")


File.tasks = relationship('Task', back_populates='file', order_by=Task.id)


class NXDatabase:

    task_names = ('nxload', 'nxlink', 'nxmax', 'nxfind', 'nxrefine',
                  'nxprepare', 'nxtransform', 'nxmasked_transform',
                  'nxcombine', 'nxmasked_combine', 'nxpdf', 'nxmasked_pdf')
    subentry_task_names = ('nxmax', 'nxfind', 'nxrefine', 'nxprepare',
                           'nxtransform', 'nxmasked_transform',
                           'nxcombine', 'nxmasked_combine',
                           'nxpdf', 'nxmasked_pdf')
    NOT_STARTED, QUEUED, IN_PROGRESS, DONE, FAILED = 0, 1, 2, 3, -1

    def __init__(self, db_file, echo=False):
        """Connect to the database, creating tables if necessary.

        Parameters
        ----------
        db_file : str or Path
            Path to the database file
        echo : bool, optional
            True if SQL statements are echoed to `stdout`, by default False.
        """
        if Path(db_file).resolve().parent.name != 'tasks':
            raise NeXusError("Database should be in 'tasks' subdirectory")
        db_file = str(db_file)
        with NXLock(db_file):
            connection = 'sqlite:///' + db_file
            self.engine = create_engine(connection, echo=echo)
            Base.metadata.create_all(self.engine)
        self.database = Path(self.engine.url.database).resolve()
        self.check_tasks()
        self.experiment_directory = self.database.parent.parent
        try:
            self.database.chmod(0o775)
        except Exception:
            pass
        self._session = None

    def __repr__(self):
        return f"NXDatabase('{self.database}')"

    @property
    def session(self):
        if self._session is None:
            self._session = sessionmaker(bind=self.engine)()
        return self._session

    def get_filepath(self, filename):
        """Return the absolute path of the requested filename."""
        if Path(filename).is_absolute():
            return Path(filename)
        else:
            return self.experiment_directory / Path(filename)

    def get_filename(self, filename):
        """Return the relative path of the requested filename."""
        return str(self.get_filepath(filename).relative_to(
            self.experiment_directory))

    def get_file(self, filename):
        """Return the File object (and associated tasks) matching filename.

        Parameters
        ----------
        filename : str or Path
            Path of wrapper file.

        Returns
        -------
        File
            File object.
        """
        filepath = self.get_filepath(filename)
        filename = self.get_filename(filename)
        f = self.query(filename)

        if f is None:
            if not filepath.is_file():
                raise NeXusError(f"'{filepath}' does not exist")
            self.session.add(File(filename=filename))
            self.session.commit()
            f = self.sync_file(filename)
        else:
            if (f.entries is None or f.entries == ''
                    or isinstance(f.entries, int)):
                root = nxload(filepath)
                f.set_entries([e for e in root.entries if e[-1].isdigit()])
            f = self.sync_data(filename)
        return f

    def query(self, filename):
        return self.session.query(File) \
            .filter(File.filename == self.get_filename(filename)) \
            .one_or_none()

    def unfinished_tasks(self, filename):
        """Return the tasks of a file that are queued, running or failed.

        These are the statuses that 'sync_file' recalculates from the
        contents of the NeXus file, so they may change when it is synced.

        Parameters
        ----------
        filename : str or Path
            Path of wrapper file.

        Returns
        -------
        dict
            Status of each task that is queued, in progress or failed.
        """
        f = self.query(filename)
        if f is None:
            return {}
        unfinished = (QUEUED, IN_PROGRESS, FAILED)
        return {task: getattr(f, task) for task in self.task_names
                if getattr(f, task) in unfinished}

    @classmethod
    def get_root_status(cls, root, scan_files=()):
        """Return the status of each task recorded in a wrapper file.

        The status is derived entirely from the NXprocess groups in the
        file, so it does not depend on a database.

        Parameters
        ----------
        root : NXroot
            Open wrapper file.
        scan_files : iterable, optional
            Paths or names of the contents of the directory containing the
            raw scan data.

        Returns
        -------
        tuple
            Dictionary of the status of each task (NOT_STARTED,
            IN_PROGRESS or DONE) and the list of entries in the file.
        """
        entries = [e for e in root.entries if e[-1].isdigit()]
        tasks = {t: 0 for t in cls.task_names}
        in_group = cls._task_in_group
        scan_files = {Path(f).name for f in scan_files}
        for e in entries:
            nxentry = root[e]
            if e in root and 'data' in nxentry and 'instrument' in nxentry:
                if in_group(nxentry, 'nxload'):
                    tasks['nxload'] += 1
                elif e+'.h5' in scan_files or e+'.nxs' in scan_files:
                    tasks['nxload'] += 1
                if in_group(nxentry, 'nxlink'):
                    tasks['nxlink'] += 1
                if in_group(nxentry, 'nxmax'):
                    tasks['nxmax'] += 1
                if in_group(nxentry, 'nxfind'):
                    tasks['nxfind'] += 1
                if in_group(nxentry, 'nxrefine'):
                    tasks['nxrefine'] += 1
                if in_group(nxentry, 'nxprepare_mask'):
                    tasks['nxprepare'] += 1
                if in_group(nxentry, 'nxtransform'):
                    tasks['nxtransform'] += 1
                if (in_group(nxentry, 'nxmasked_transform')
                        or in_group(nxentry, 'nxmask')):
                    tasks['nxmasked_transform'] += 1
        for task in ('nxcombine', 'nxmasked_combine', 'nxpdf',
                     'nxmasked_pdf'):
            if in_group(root['entry'], task):
                tasks[task] = len(entries)
        status = {}
        for task, value in tasks.items():
            if value == 0:
                status[task] = NOT_STARTED
            elif value == len(entries):
                status[task] = DONE
            else:
                status[task] = IN_PROGRESS
        return status, entries

    @staticmethod
    def _task_in_group(group, task_name):
        """True if a task NXprocess exists in a group or its nxworkflow child."""
        if 'nxworkflow' in group:
            return task_name in group['nxworkflow']
        return task_name in group

    def _get_nxprocess(self, group, task_name):
        """Return the NXprocess for a task within a group, or None."""
        if 'nxworkflow' in group and task_name in group['nxworkflow']:
            return group['nxworkflow'][task_name]
        if task_name in group:
            return group[task_name]
        return None

    def _append_task_from_group(self, f, group, task, entry, subentry=''):
        """Create and append a DONE Task from an NXprocess group if not already present.

        Returns True if a new task was added, False otherwise.
        """
        if not self._task_in_group(group, task):
            return False
        if any(t.name == task and t.entry == entry and
               (t.subentry or '') == subentry and t.status == DONE
               for t in f.tasks):
            return False
        nxprocess = self._get_nxprocess(group, task)
        t = Task(name=task, entry=entry, subentry=subentry, status=DONE,
                 filename=f.filename)
        if nxprocess is not None:
            for field in ('queue_time', 'start_time', 'end_time'):
                if field in nxprocess:
                    try:
                        setattr(t, field,
                                datetime.datetime.fromisoformat(
                                    str(nxprocess[field])))
                    except ValueError:
                        pass
            if 'pid' in nxprocess:
                t.pid = int(nxprocess['pid'])
        f.tasks.append(t)
        return True

    def sync_file(self, filename):
        """Synchronize the NeXus file contents to the database.

        Parameters
        ----------
        filename : str
            Path of wrapper file relative to GUP directory.

        Returns
        -------
        File
            Updated File object.
        """
        f = self.get_file(filename)
        filepath = self.get_filepath(filename)
        if f:
            scan_dir = self.get_directory(filename)
            if scan_dir and scan_dir.is_dir():
                scan_files = scan_dir.iterdir()
            else:
                scan_files = []
            root = nxload(filepath)
            status, entries = self.get_root_status(root, scan_files)
            for task, value in status.items():
                setattr(f, task, value)
            f.set_entries(entries)
            self.session.commit()
            self.sync_subentries(filename, root=root, f=f)
        return f

    def sync_data(self, filename):
        """Update status of raw data linked from File.

        Parameters
        ----------
        filename : str
            Path of wrapper file relative to GUP directory.

        Returns
        -------
        File
            Updated File object.
        """
        f = self.query(filename)
        if f:
            scan_dir = self.get_directory(filename)
            entries = f.get_entries()
            data = 0
            if 'nxload' in [t.name for t in f.tasks]:
                self.update_status(f, 'nxload')
            else:
                for e in entries:
                    if scan_dir.joinpath(e+'.h5').is_file():
                        data += 1
                if data == 0:
                    f.nxload = NOT_STARTED
                elif data == len(entries):
                    f.nxload = DONE
                else:
                    f.nxload = IN_PROGRESS
            self.session.commit()
        return f

    def sync_subentries(self, filename, root=None, f=None):
        """Synchronize subentry task records from NeXus file to tasks table.

        For each subentry found in the NeXus file, creates Task records for
        completed tasks, reading timing information from the NXprocess groups
        written by NXReduce.record().

        Parameters
        ----------
        filename : str
            Path of wrapper file relative to GUP directory.
        root : NXroot, optional
            Already-open NeXus root object (avoids a redundant file open).
        f : File, optional
            Already-fetched File ORM object.
        """
        if f is None:
            f = self.query(self.get_filename(filename))
        if f is None:
            return
        if root is None:
            root = nxload(self.get_filepath(filename))
        entries = f.get_entries()
        combine_tasks = ('nxcombine', 'nxmasked_combine', 'nxpdf', 'nxmasked_pdf')
        changed = False
        for e in entries:
            if e not in root:
                continue
            nxentry = root[e]
            for sub in nxentry.NXsubentry:
                subentry_name = sub.nxname
                for task in self.subentry_task_names:
                    if task in combine_tasks:
                        check_entry = 'entry'
                        group = (root['entry'][subentry_name]
                                 if subentry_name in root['entry'] else None)
                    else:
                        check_entry = e
                        group = (nxentry[subentry_name]
                                 if subentry_name in nxentry else None)
                    if group is None:
                        continue
                    if self._append_task_from_group(
                            f, group, task, check_entry, subentry_name):
                        changed = True
            for task in self.task_names:
                if task in combine_tasks:
                    continue
                if self._append_task_from_group(f, nxentry, task, e):
                    changed = True
        if 'entry' in root:
            for task in combine_tasks:
                if self._append_task_from_group(f, root['entry'], task, 'entry'):
                    changed = True
        if changed:
            self.session.commit()

    def get_task(self, f, task, entry, subentry=''):
        """Return the latest database entry for the specified task.

        This creates a new task if one does not exist.

        Parameters
        ----------
        file : File
            File object.
        task : str
            Task being checked.
        entry : str
            Entry of NeXus file being checked.
        subentry : str, optional
            Subentry name, by default '' (entry-level task).
        """
        for t in reversed(f.tasks):
            if (t.name == task and t.entry == entry and
                    (t.subentry or '') == subentry):
                break
        else:
            # This task was started from command line
            t = Task(name=task, entry=entry, subentry=subentry)
            f.tasks.append(t)
        return t

    def task_status(self, filename, task, entry=None, subentry=''):
        """Return the status of the task.

        Parameters
        ----------
        filename : str
            Path of wrapper file.
        task : str
            Task being checked.
        entry : str
            Entry of NeXus file being checked.
        subentry : str, optional
            Subentry name, by default '' (entry-level task).
        """
        with NXLock(self.database):
            f = self.get_file(filename)
            if entry:
                for t in reversed(f.tasks):
                    if (t.name == task and t.entry == entry and
                            (t.subentry or '') == subentry):
                        status = t.status
                        break
                else:
                    status = NOT_STARTED
            else:
                status = getattr(f, task)
        return status

    def task_complete(self, filename, task, entry=None):
        return self.task_status(filename, task, entry) == DONE

    def queue_task(self, filename, task, entry, queue_time=None, subentry=''):
        """Update a file to 'queued' status and create a matching task.

        Parameters
        ----------
        filename : str
            Path of wrapper file relative to GUP directory.
        task : str
            Task being updated.
        entry : str
            Entry of NeXus file being updated.
        subentry : str, optional
            Subentry name, by default '' (entry-level task).
        """
        with NXLock(self.database):
            f = self.get_file(filename)
            t = self.get_task(f, task, entry, subentry)
            t.status = QUEUED
            if queue_time:
                t.queue_time = queue_time
            else:
                t.queue_time = datetime.datetime.now()
            t.start_time = t.end_time = None
            self.update_status(f, task, subentry)

    def start_task(self, filename, task, entry, start_time=None, subentry=''):
        """Record that a task has begun execution.

        Parameters
        ----------
        filename : str
            Path of wrapper file relative to GUP directory.
        task : str
            Task being updated.
        entry : str
            Entry of NeXus file being updated.
        subentry : str, optional
            Subentry name, by default '' (entry-level task).
        """
        with NXLock(self.database):
            f = self.get_file(filename)
            t = self.get_task(f, task, entry, subentry)
            t.status = IN_PROGRESS
            if start_time:
                t.start_time = start_time
            else:
                t.start_time = datetime.datetime.now()
            t.pid = os.getpid()
            t.end_time = None
            self.update_status(f, task, subentry)

    def end_task(self, filename, task, entry, end_time=None, subentry=''):
        """Record that a task finished execution.

        Update the task's database entry, and set the matching column in
        files to DONE if it's the last task to finish

        Parameters
        ----------
        filename : str
            Path of wrapper file relative to GUP directory.
        task : str
            Task being updated.
        entry : str
            Entry of NeXus file being updated.
        subentry : str, optional
            Subentry name, by default '' (entry-level task).
        """
        with NXLock(self.database):
            f = self.get_file(filename)
            t = self.get_task(f, task, entry, subentry)
            t.status = DONE
            if end_time:
                t.end_time = end_time
            else:
                t.end_time = datetime.datetime.now()
            self.update_status(f, task, subentry)

    def fail_task(self, filename, task, entry, subentry=''):
        """Record that a task failed during execution.

        Parameters
        ----------
        filename : str
            Path of wrapper file relative to GUP directory.
        task : str
            Task being updated.
        entry : str
            Entry of NeXus file being updated.
        subentry : str, optional
            Subentry name, by default '' (entry-level task).
        """
        with NXLock(self.database):
            f = self.get_file(filename)
            for t in reversed(f.tasks):
                if (t.name == task and t.entry == entry and
                        (t.subentry or '') == subentry):
                    break
            else:
                # No task recorded
                return
            t.status = FAILED
            t.queue_time = None
            t.start_time = None
            t.end_time = None
            self.update_status(f, task, subentry)

    def update_status(self, f, task, subentry=''):
        """Update the File object with the status of the specified task.

        Subentry tasks are recorded in the Tasks table only; the Files table
        columns reflect entry-level task status exclusively.

        Parameters
        ----------
        f : File
            File table being updated
        task : str
            Task being updated.
        subentry : str, optional
            Subentry name. When non-empty, skips updating the File columns.
        """
        if subentry:
            self.session.commit()
            return
        status = {}
        if (task == 'nxcombine' or task == 'nxmasked_combine' or
                task == 'nxpdf' or task == 'nxmasked_pdf'):
            entries = ['entry']
        else:
            entries = f.get_entries()
        for e in entries:
            for t in reversed(f.tasks):
                if t.name == task and t.entry == e and not (t.subentry or ''):
                    status[e] = t.status
                    break
            else:
                status[e] = NOT_STARTED
        if all(s == DONE for s in status.values()):
            setattr(f, task, DONE)
        elif FAILED in status.values():
            setattr(f, task, FAILED)
        elif IN_PROGRESS in status.values():
            setattr(f, task, IN_PROGRESS)
        elif QUEUED in status.values():
            if DONE in status.values():
                setattr(f, task, IN_PROGRESS)
            else:
                setattr(f, task, QUEUED)
        elif DONE in status.values():
            setattr(f, task, IN_PROGRESS)
        else:
            setattr(f, task, NOT_STARTED)
        self.session.commit()

    def get_subentries(self, filename):
        """Return a sorted list of subentry names recorded for this file.

        Parameters
        ----------
        filename : str or Path
            Path of wrapper file.
        """
        f = self.query(self.get_filename(filename))
        if f is None:
            return []
        return sorted({t.subentry for t in f.tasks if t.subentry})

    def get_subentry_status(self, filename, subentry):
        """Return aggregated task status for a subentry across all entries.

        Parameters
        ----------
        filename : str or Path
            Path of wrapper file.
        subentry : str
            Subentry name.

        Returns
        -------
        dict
            Mapping of task name (nx-prefixed) to status integer.
        """
        with NXLock(self.database):
            f = self.query(self.get_filename(filename))
            if f is None:
                return {}
            entries = f.get_entries()
            result = {}
            for task in self.subentry_task_names:
                if task in ('nxcombine', 'nxmasked_combine',
                            'nxpdf', 'nxmasked_pdf'):
                    check_entries = ['entry']
                else:
                    check_entries = entries
                status = {}
                for e in check_entries:
                    for t in reversed(f.tasks):
                        if (t.name == task and t.entry == e and
                                (t.subentry or '') == subentry):
                            status[e] = t.status
                            break
                    else:
                        status[e] = NOT_STARTED
                if not status or all(s == NOT_STARTED for s in status.values()):
                    result[task] = NOT_STARTED
                elif all(s == DONE for s in status.values()):
                    result[task] = DONE
                elif FAILED in status.values():
                    result[task] = FAILED
                elif IN_PROGRESS in status.values():
                    result[task] = IN_PROGRESS
                elif QUEUED in status.values():
                    result[task] = (IN_PROGRESS if DONE in status.values()
                                    else QUEUED)
                elif DONE in status.values():
                    result[task] = IN_PROGRESS
                else:
                    result[task] = NOT_STARTED
            return result

    def update_file(self, filename):
        """Update the File object for the specified file.

        This is just a wrapper for 'sync_file' that includes database file
        locking.

        Parameters
        ----------
        filename : str
            Path of wrapper file relative to GUP directory.
        """
        with NXLock(self.database):
            self.sync_file(filename)

    def sync_db(self, sample_dir):
        """ Populate the database based on local files.

        Parameters
        ----------
        sample_dir : str or Path
            Directory containing the NeXus wrapper files.
        """
        sample_dir = Path(sample_dir)
        wrapper_files = [
            sample_dir / filename for filename in sample_dir.glob('*.nxs')
            if 'scans' not in filename.name and 'mask' not in filename.name]
        with NXLock(self.database):
            for wrapper_file in wrapper_files:
                self.sync_file(self.get_file(wrapper_file))
            tracked_files = list(self.session.query(File).all())
            for f in tracked_files:
                if f.filename not in [
                        self.get_filename(w) for w in wrapper_files]:
                    self.session.delete(f)
            self.session.commit()

    def check_tasks(self):
        """Check that all tasks are present, adding a column if necessary."""
        inspector = inspect(self.engine)
        file_columns = [col['name'] for col in inspector.get_columns('files')]
        if 'data' in file_columns:
            self.rename_column('data', 'nxload')
            file_columns[file_columns.index('data')] = 'nxload'
        for task in self.task_names:
            if task not in file_columns:
                self.add_column(task)
        if 'entries' not in file_columns:
            self.add_column('entries', data_type=String)
        task_columns = [col['name'] for col in inspector.get_columns('tasks')]
        if 'subentry' not in task_columns:
            self.add_column('subentry', table_name='tasks', data_type=String)

    def add_column(self, column_name, table_name='files',
                   data_type=Integer, default=None):
        """Add a missing column to the database."""
        ret = False
        if default is not None:
            try:
                command = (f"ALTER TABLE '{table_name}' "
                           f"ADD COLUMN '{column_name}' "
                           f"'{data_type.__name__}' "
                           f"DEFAULT {default}")
            except Exception:
                command = (f"ALTER TABLE '{table_name}' "
                           f"ADD COLUMN '{column_name}' "
                           f"'{data_type.__name__}' "
                           f"DEFAULT '{default}'")
        else:
            command = (f"ALTER TABLE '{table_name}' "
                       f"ADD column '{column_name}' '{data_type.__name__}'")
        try:
            connection = self.engine.connect()
            connection.execute(text(command))
            connection.close()
            ret = True
        except Exception as e:
            print(e)
            ret = False
        return ret

    def rename_column(self, old_column_name, new_column_name,
                      table_name='files'):
        command = (f"ALTER TABLE {table_name} RENAME {old_column_name} TO "
                   f"{new_column_name};")
        try:
            connection = self.engine.connect()
            connection.execute(text(command))
            connection.close()
            ret = True
        except Exception as e:
            print(e)
            ret = False
        return ret

    def get_directory(self, filename):
        """Return the directory path containing the raw data."""
        filepath = self.get_filepath(filename)
        sample_dir = filepath.parent
        sample = sample_dir.parent.name
        scan_label = filepath.stem.replace(sample+'_', '')
        return sample_dir / scan_label
