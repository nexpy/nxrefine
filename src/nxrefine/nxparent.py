# -----------------------------------------------------------------------------
# Copyright (c) 2026, Argonne National Laboratory.
#
# Distributed under the terms of an Open Source License.
#
# The full license is in the file LICENSE.pdf, distributed with this software.
# -----------------------------------------------------------------------------
import datetime
import logging
import os
import shutil
from pathlib import Path as Path

import numpy as np
from nexusformat.nexus import (NeXusError, NXcollection, NXdata, NXentry,
                               NXfield, NXgroup, NXlink, NXLock, NXnote,
                               NXparameters, NXprocess, NXroot, NXsample,
                               NXsubentry, nxconsolidate, nxopen)
from nexusformat.nexus.tree import natural_sort, string_dtype


def format_scan_prefix(prefix, sample):
    """Return the scan-directory prefix implied by `prefix` for `sample`.

    Scan directories are named without the leading sample name, since
    that is already carried by the scan filename. A prefix of 'sample'
    therefore yields '' (scan directory '300K', file 'sample_300K.nxs'),
    while 'sample_atten' yields 'atten_' (scan directory 'atten_300K',
    file 'sample_atten_300K.nxs').
    """
    prefix = prefix.replace(sample, '').strip('_')
    return f'{prefix}_' if prefix else ''


def settings_equal(stored, value):
    """Return True if a stored setting is equal to a new value."""
    try:
        return bool(np.array_equal(stored, value))
    except Exception:
        return False


def as_list(value):
    """Return a stored scalar or array as a list."""
    if isinstance(value, str) or not hasattr(value, '__iter__'):
        return [value]
    return list(value)


def groups_equal(a, b):
    """Return True if two groups or fields have the same content."""
    if isinstance(a, NXgroup):
        return (isinstance(b, NXgroup) and a.nxclass == b.nxclass
                and set(a.entries) == set(b.entries)
                and attrs_equal(a, b)
                and all(groups_equal(a[name], b[name]) for name in a.entries))
    return (isinstance(b, NXfield) and attrs_equal(a, b)
            and settings_equal(a.nxvalue, b.nxvalue))


def attrs_equal(a, b):
    """Return True if two objects have the same attributes.

    The 'target' attribute is ignored, since it is added to the target of
    a link.
    """
    keys = set(a.attrs) - {'target'}
    return (keys == set(b.attrs) - {'target'}
            and all(settings_equal(a.attrs[k], b.attrs[k]) for k in keys))


def load_file(filename):
    """Load a file into the NeXpy tree and lock it.

    If the file is already in the tree, it is reloaded rather than
    added a second time under a new name.
    """
    from nexpy.gui.utils import get_mainwindow
    tree = get_mainwindow().tree
    node = tree.node_from_file(filename)
    if node:
        root = tree[node]
        root.reload()
    else:
        root = tree.load(filename, 'rw')
    root.lock()
    return root


class NXParent:

    def __init__(self, filename, subentry=None, prefix=None):
        if isinstance(filename, NXroot):
            self.filename = Path(filename.nxfilename).resolve()
            self.root = filename
        elif filename is not None:
            self.filename = Path(filename).resolve()
            if not self.filename.suffix:
                self.filename = self.filename.with_suffix('.nxs')
            if self.filename.is_file():
                self.root = nxopen(self.filename)
            else:
                self.root = NXroot()
        self.is_registry = self.filename.stem.endswith('_scans')
        self._prefix = prefix
        self.name = self.filename.name
        if isinstance(subentry, NXsubentry):
            self._subentry = subentry.nxname
        else:
            self._subentry = subentry or ''

    @property
    def subentry_name(self):
        """String name of the current subentry within '/entry', or ''."""
        return self._subentry

    @property
    def subentry(self):
        """The NXsubentry group within '/entry', or None."""
        if (self._subentry and self.entry is not None
                and self._subentry in self.entry):
            return self.entry[self._subentry]
        return None

    @property
    def entry_path(self):
        """String path to the active entry: '/entry' or '/entry/{subentry}'."""
        return f'/entry/{self._subentry}' if self._subentry else '/entry'

    @property
    def entry(self):
        """NXentry group at '/entry' in the scans file."""
        if 'entry' in self.root:
            return self.root['entry']
        return None

    @entry.setter
    def entry(self, value):
        parts = str(value).strip('/').split('/')
        self._subentry = parts[-1] if len(parts) > 1 else ''

    def __repr__(self):
        return f"NXParent('{self.name}')"

    def __contains__(self, scan):
        return scan in self.scans

    @property
    def scan_entry(self):
        """NXentry or NXsubentry currently being worked on."""
        if self._subentry:
            return self.subentry
        return self.entry

    @scan_entry.setter
    def scan_entry(self, value):
        if 'entry' not in self.root:
            self.root['entry'] = value
        elif self._subentry:
            self.entry[self._subentry] = value
        else:
            self.root['entry'] = value

    @property
    def scan_entries(self):
        return ['/entry'] + [s.nxpath for s in self.root['entry'].NXsubentry]

    @property
    def scan_subentries(self):
        return [s.nxname for s in self.root['entry'].NXsubentry]

    @property
    def scan_info(self):
        if self.scan_entry and 'nxscans' in self.scan_entry:
            return self.scan_entry['nxscans']
        else:
            return None

    @scan_info.setter
    def scan_info(self, value):
        if self.scan_entry:
            self.scan_entry['nxscans'] = value

    @property
    def sample_info(self):
        if self.scan_entry and 'sample' in self.scan_entry:
            return self.scan_entry['sample']
        else:
            return None

    @sample_info.setter
    def sample_info(self, value):
        if self.scan_entry:
            self.scan_entry['sample'] = value

    def require_scan_info(self):
        """Return the ``nxscans`` group, creating it if necessary.

        Both parent registry files and standalone scan files store their
        settings and transform under ``nxscans``; only a registry also
        holds the ``scans``/``selected`` fields.
        """
        if self.scan_info is None:
            if self.scan_entry is None:
                raise NeXusError(
                    f"'{self.entry_path}' does not exist in '{self.name}'")
            self.scan_info = NXprocess()
        return self.scan_info

    @property
    def settings(self):
        if self.scan_info and 'settings' in self.scan_info:
            return self.scan_info['settings']
        return None

    @settings.setter
    def settings(self, value):
        self.require_scan_info()['settings'] = value

    def get_setting(self, name, default=None):
        """Return a single setting from ``nxscans/settings``."""
        if self.settings is not None and name in self.settings:
            return self.settings[name].nxvalue
        return default

    @property
    def reference(self):
        """Reference used to scale sample transmissions between scans.

        The reference is the first entry of one scan. It is stored in
        ``nxscans/settings`` as ``reference_scan`` (the scan name),
        ``reference_level`` (the median of that entry's transmission
        baseline), ``reference_level_monitor`` (the median of the
        baseline divided by the monitor, if the monitor was used),
        ``reference_method`` (the method used to calculate the
        baseline), and the ``reference_monitor`` and ``reference_norm``
        used for the monitor level. The values are read from the file
        so that a reference set by another process is seen.

        Returns
        -------
        dict or None
            Dictionary of the stored reference values, or None if no
            reference has been set.
        """
        names = ('reference_scan', 'reference_level',
                 'reference_level_monitor', 'reference_method',
                 'reference_monitor', 'reference_norm')
        try:
            with nxopen(self.filename, 'r') as root:
                settings = root[self.entry_path]['nxscans/settings']
                values = {name: settings[name].nxvalue
                          for name in names if name in settings}
        except (NeXusError, OSError, KeyError):
            values = {name: self.get_setting(name) for name in names
                      if self.get_setting(name) is not None}
        if not values.get('reference_scan') or 'reference_level' not in values:
            return None
        values['reference_scan'] = str(values['reference_scan'])
        for name in ('reference_level', 'reference_level_monitor'):
            if name in values:
                values[name] = float(values[name])
        return values

    def claim_reference(self, scan, level, monitor, norm, level_monitor=None,
                        method='', force=False):
        """Set the reference scan and level unless one already exists.

        The existing reference is checked and replaced within a single
        write lock, so that scans finishing at the same time cannot
        both claim it. The level of an existing reference is always
        updated if it is the same scan.

        Parameters
        ----------
        scan : str
            Name of the scan, i.e., the stem of its wrapper file.
        level : float
            Median of the first entry's transmission baseline.
        monitor : str
            Monitor used in calculating `level_monitor` ('none' if off).
        norm : float
            Monitor normalization used in calculating `level_monitor`.
        level_monitor : float, optional
            Median of the first entry's transmission baseline divided
            by the monitor, by default None if the monitor is not used.
        method : str, optional
            Method used to calculate the baseline.
        force : bool, optional
            Replace the reference even if it is a different scan.

        Returns
        -------
        bool
            True if this scan is now the reference.
        """
        with nxopen(self.filename, 'rw') as root:
            entry = root[self.entry_path]
            if 'nxscans' not in entry:
                entry['nxscans'] = NXprocess()
            if 'settings' not in entry['nxscans']:
                entry['nxscans']['settings'] = NXparameters()
            settings = entry['nxscans']['settings']
            current = (str(settings['reference_scan'].nxvalue)
                       if 'reference_scan' in settings else '')
            if current and current != scan and not force:
                return False
            settings['reference_scan'] = scan
            settings['reference_level'] = float(level)
            if 'reference_level_monitor' in settings:
                del settings['reference_level_monitor']
            if level_monitor is not None:
                settings['reference_level_monitor'] = float(level_monitor)
            if method:
                settings['reference_method'] = method
            elif 'reference_method' in settings:
                del settings['reference_method']
            settings['reference_monitor'] = monitor
            settings['reference_norm'] = float(norm)
        return True

    def _changed_settings(self, settings):
        """Return the items in a dictionary that differ from the file.

        The stored values are read from the file rather than from the
        open root, which may be out of date. If they cannot be read, every
        item is treated as changed.
        """
        try:
            with nxopen(self.filename, 'r') as root:
                stored = root[self.entry_path]['nxscans/settings']
                return {name: value for name, value in settings.items()
                        if name not in stored
                        or not settings_equal(stored[name].nxvalue, value)}
        except (NeXusError, OSError, KeyError):
            return settings

    def write_settings(self, **kwargs):
        """Write reduction settings to ``nxscans/settings``.

        Only settings whose values differ from those already stored are
        written, so the file is not opened for writing, and its lock is
        not taken, if nothing has changed. Values of None are ignored.
        """
        changes = self._changed_settings(
            {name: value for name, value in kwargs.items()
             if value is not None})
        if not changes:
            return
        with nxopen(self.filename, 'rw') as root:
            entry = root[self.entry_path]
            if 'nxscans' not in entry:
                entry['nxscans'] = NXprocess()
            if 'settings' not in entry['nxscans']:
                entry['nxscans']['settings'] = NXparameters()
            settings = entry['nxscans']['settings']
            for name, value in changes.items():
                settings[name] = value

    @property
    def transform(self):
        if self.scan_info and 'transform' in self.scan_info:
            return self.scan_info['transform']
        return None

    @transform.setter
    def transform(self, value):
        scan_info = self.require_scan_info()
        if 'transform' in scan_info:
            del scan_info['transform']
        scan_info['transform'] = value

    def has_transform_grid(self):
        """True if the transform grid (Qh, Qk, Ql) has been defined."""
        transform = self.transform
        return (transform is not None
                and all(axis in transform for axis in ('Qh', 'Qk', 'Ql')))

    def has_orientation(self, entry_name):
        """True if an orientation matrix is stored for the named entry."""
        try:
            return ('instrument/detector/orientation_matrix'
                    in self.root[entry_name])
        except (NeXusError, KeyError):
            return False

    def missing_setup(self):
        """Return what is missing before this file can be copied elsewhere.

        A parent that is copied to another machine, e.g., to process
        streamed scans, is never updated from the original, so it must
        already contain the transform grid, an orientation matrix for
        every detector position, and the transmission limits (otherwise
        they are derived from the first scan processed and stored only in
        the copy).

        Returns
        -------
        list of str
            Descriptions of the missing items, which is empty if the
            parent is complete.
        """
        missing = []
        if not self.has_transform_grid():
            missing.append("transform grid")
        for name in ('qmin', 'qmax'):
            if self.get_setting(name) in (None, ''):
                missing.append(name)
        entries = [name for name, group in self.root.entries.items()
                   if isinstance(group, NXentry) and name != 'entry'
                   and 'instrument/detector' in group]
        if not entries:
            missing.append("detector entries")
        missing.extend(f"orientation matrix for {name}" for name in entries
                       if not self.has_orientation(name))
        return missing

    @property
    def sample(self):
        return self.filename.parent.parent.name

    @property
    def label(self):
        return self.filename.parent.name

    @property
    def prefix(self):
        return self.filename.stem.replace('scans', '')

    @property
    def directory(self):
        return self.filename.parent

    @property
    def experiment_directory(self):
        return self.filename.parent.parent.parent

    @property
    def task_directory(self):
        return self.experiment_directory / 'tasks'

    @property
    def scans_defined(self):
        """True if this file is a registry holding a list of scans.

        A standalone scan file also has an ``nxscans`` group (for its
        settings and transform), so the presence of the group alone is
        not enough -- the ``scans`` field is what marks a registry.
        """
        return self.scan_info is not None and 'scans' in self.scan_info

    @property
    def _sorted_scans(self):
        if self.scans_defined:
            scans = self.scan_info['scans'].nxvalue
            selected = self.scan_info['selected'].nxvalue
            if isinstance(scans, str):
                scans = [scans]
            if not hasattr(selected, '__iter__'):
                selected = [selected]
            return sorted(zip(scans, selected),
                          key=lambda x: natural_sort(x[0]))
        return []

    @property
    def scans(self):
        scans = self._sorted_scans
        return [f for f, s in scans] if scans else []

    @property
    def selected(self):
        scans = self._sorted_scans
        return [bool(s) for f, s in scans] if scans else []

    def index(self, scan):
        return self.scan_info['scans'].nxvalue.index(scan)

    def scan_file(self, scan):
        p = Path(scan)
        if not p.suffix:
            p = p.with_suffix('.nxs')
        if not p.is_absolute():
            p = self.filename.parent / p
        return p

    def scan_directory(self, scan):
        return scan.replace(self.prefix, "")

    @property
    def scan_files(self):
        return [self.scan_file(f) for f in self.scans]

    @property
    def scan_roots(self):
        return [nxopen(self.scan_file(f)) for f in self.scans]

    @property
    def scan_directories(self):
        return [self.scan_directory(f) for f in self.scans]

    @property
    def selected_scans(self):
        if self.scans and self.selected:
            return [self.scan_file(f) for f, s
                    in zip(self.scans, self.selected) if s]
        else:
            return []

    @property
    def other_scan_files(self):
        """Unregistered scan files in the directory that can be modified.

        Files the user lacks read/write permission on (e.g., those owned
        by another user) are excluded, since they could not be opened or
        registered.
        """
        return sorted([f for f in self.filename.parent.glob("*.nxs")
                       if f.stem not in self.scans
                       and not f.stem.endswith('_scans')
                       and os.access(f, os.R_OK | os.W_OK)],
                       key=natural_sort)

    @property
    def scan_path(self):
        """The path to the scan variable within the scan files."""
        if self.settings and 'scan_path' in self.settings:
            return self.settings['scan_path'].nxvalue
        else:
            return f'{self.entry_path}/sample/temperature'

    @property
    def scan_units(self):
        """The units for the scan variable."""
        if self.settings and 'scan_units' in self.settings:
            return self.settings['scan_units'].nxvalue
        else:
            return 'K'

    @property
    def scan_prefix(self):
        if self._prefix is not None:
            return format_scan_prefix(self._prefix, self.sample)
        if self.filename.name == self.sample + '_scans.nxs':
            return ''
        else:
            return format_scan_prefix(
                self.filename.stem.replace('scans', ''), self.sample)

    def get_scan_directory(self, value):
        try:
            value = float(value)
        except (ValueError, TypeError):
            pass
        if isinstance(value, float):
            prefix = 'm' if value < 0 else ''
            value = abs(value)
            if value.is_integer():
                value_str = str(int(value))
            else:
                value_str = str(value).replace('.', 'p')
            units = self.scan_units
        else:
            prefix = ''
            value_str = str(value)
            units = ''
        return f"{self.scan_prefix}{prefix}{value_str}{units}"

    @property
    def parent_file(self):
        """Path to this file's own parent registry, or None if parentless.

        A scan names its parent at '{entry_path}/nxscans/parent', stored
        as a bare filename in the same directory as the scan itself.
        """
        if self.scan_info is not None and 'parent' in self.scan_info:
            return self.filename.parent / self.scan_info['parent'].nxvalue
        return None

    def is_parent(self, scan):
        if isinstance(scan, NXroot):
            scan = scan.nxfilename
        if self.scan_file(scan).is_file():
            with nxopen(self.scan_file(scan), 'r') as root:
                if f'{self.entry_path}/nxscans/parent' in root:
                    parent = Path(
                        root[f'{self.entry_path}/nxscans/parent'].nxvalue)
                    return self.filename.parent / parent == self.filename
                return False
        else:
            return False

    def has_parent(self, scan):
        if isinstance(scan, NXroot):
            scan = scan.nxfilename
        if self.scan_file(scan).is_file():
            with nxopen(self.scan_file(scan), 'r') as root:
                return f'{self.entry_path}/nxscans/parent' in root
        else:
            return False

    def add_parent(self, scan):
        with nxopen(self.scan_file(scan), 'rw') as root:
            if self._subentry and self._subentry not in root['entry']:
                root['entry'][self._subentry] = NXsubentry()
            if 'nxscans' not in root[self.entry_path]:
                root[f'{self.entry_path}/nxscans'] = NXprocess()
            nxscans = root[f'{self.entry_path}/nxscans']
            for field in ('scans', 'selected'):
                if field in nxscans:
                    del nxscans[field]
            root[f'{self.entry_path}/nxscans/parent'] = self.filename.name
            root[f'{self.entry_path}/nxscans'].set_date()

    def backup_scan(self, scan):
        """Copy scan file to {base_dir}/backup/ before restructuring."""
        src = self.scan_file(scan)
        backup_dir = src.parent / 'backup'
        backup_dir.mkdir(exist_ok=True)
        ts = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
        dst = backup_dir / f'{src.stem}_{ts}.nxs'
        shutil.copy2(src, dst)
        return dst

    def clean_backups(self, days=30):
        """Delete backup files in {base_dir}/backup/ older than `days` days."""
        backup_dir = self.filename.parent / 'backup'
        if not backup_dir.exists():
            return
        cutoff = datetime.datetime.now() - datetime.timedelta(days=days)
        for path in backup_dir.glob('*.nxs'):
            if datetime.datetime.fromtimestamp(path.stat().st_mtime) < cutoff:
                path.unlink()

    def restore_scan(self, scan):
        """Restore the most recent backup of a scan file."""
        dst = self.scan_file(scan)
        backup_dir = dst.parent / 'backup'
        if not backup_dir.exists():
            raise FileNotFoundError(
                f"No backup directory found at '{backup_dir}'")
        backups = sorted(backup_dir.glob(f'{dst.stem}_*.nxs'))
        if not backups:
            raise FileNotFoundError(f"No backups found for '{dst.stem}'")
        shutil.copy(backups[-1], dst)
        return backups[-1]

    def _needs_restructuring(self, root):
        """Return True if the scan file has legacy structure to migrate."""
        for name, group in root.entries.items():
            if not isinstance(group, NXentry):
                continue
            if (name == 'entry' and 'nxreduce' in group
                    and 'deprecated' not in group['nxreduce'].attrs):
                return True
            targets = [group] + [sub for sub in group.entries.values()
                                  if isinstance(sub, NXsubentry)]
            for target in targets:
                if 'nxworkflow' in target:
                    continue
                if any(isinstance(item, NXprocess) and 'program' in item
                       for item in target.entries.values()):
                    return True
        return False

    def restructure_scan(self, scan):
        """Migrate legacy NXprocess groups into nxworkflow."""
        deprecation_msg = (
            "Reduction settings are now read from and written to "
            "the parent file's /entry/nxscans/settings; this group "
            "is retained for backward compatibility but is no "
            "longer consulted.")
        with nxopen(self.scan_file(scan), 'rw') as root:
            for name, group in list(root.entries.items()):
                if not isinstance(group, NXentry):
                    continue
                if (name == 'entry' and 'nxreduce' in group
                        and 'deprecated' not in group['nxreduce'].attrs):
                    group['nxreduce'].attrs['deprecated'] = deprecation_msg
                targets = [group] + [sub for sub in group.entries.values()
                                     if isinstance(sub, NXsubentry)]
                for target in targets:
                    if 'nxworkflow' in target:
                        continue
                    legacy = [n for n, item in target.entries.items()
                              if isinstance(item, NXprocess) and
                              'program' in item]
                    if legacy:
                        target['nxworkflow'] = NXcollection()
                        for n in legacy:
                            target.move(n, target['nxworkflow'])

    def add_scan(self, scan, selected=True):

        scan_file = self.scan_file(scan)
        if not scan_file.is_file():
            raise ValueError(f"File '{scan_file}' does not exist.")
        with self.root:
            # Reread the file under the lock, since another process may
            # have registered a scan since it was opened.
            self.refresh()
            scan_info = self.root[self.scan_info.nxpath]
            if scan_file.stem not in scan_info['scans']:
                current_count = scan_info['scans'].shape[0]
                scan_info['scans'].resize((current_count + 1,))
                scan_info['scans'][current_count] = scan_file.stem
                scan_info['selected'].resize((current_count + 1,))
                scan_info['selected'][current_count] = selected
        self.add_parent(scan)
        with nxopen(scan_file) as root:
            needs = self._needs_restructuring(root)
        if needs:
            self.clean_backups()
            self.backup_scan(scan)
            self.restructure_scan(scan)

    def remove_scans(self, scans):
        """Remove scans from this parent.

        The scans are dropped from the list of scans, and the pointer to
        this parent is deleted from each scan file that names this parent,
        leaving the scan without a parent. Scans that are not registered
        are ignored, and scan files that no longer exist are skipped.
        The consolidated data is not rebuilt.

        Parameters
        ----------
        scans : list of str or Path
            Names or paths of the scans to be removed.

        Returns
        -------
        list of str
            The stems of the scans that were removed.
        """
        stems = {self.scan_file(scan).stem for scan in scans}
        with self.root:
            self.refresh()
            removed = [scan for scan in self.scans if scan in stems]
            if not removed:
                return []
            kept = [(scan, selected) for scan, selected in self._sorted_scans
                    if scan not in stems]
            scan_info = self.root[self.scan_info.nxpath]
            del scan_info['scans']
            del scan_info['selected']
            scan_info['scans'] = NXfield([scan for scan, _ in kept],
                                         dtype=string_dtype, maxshape=(None,))
            scan_info['selected'] = NXfield([bool(s) for _, s in kept],
                                            dtype=bool, maxshape=(None,))
        for scan in removed:
            if self.is_parent(scan):
                with nxopen(self.scan_file(scan), 'rw') as root:
                    nxscans = root[f'{self.entry_path}/nxscans']
                    del nxscans['parent']
                    nxscans.set_date()
        return removed

    def relink_data(self, scan_directory):
        """Rewrite raw-data links to point into a new scan subdirectory.

        Any entry (numbered position entries in a multi-detector scan, or
        the top-level 'entry' itself for a single-detector scan) that has a
        'data/data' link has that link's filename rewritten to be relative
        to ``scan_directory``, leaving the link target unchanged.
        """
        with self.root:
            for name in list(self.root.entries):
                group = self.root[name]
                if 'data/data' in group:
                    data_link = group['data/data']
                    _target, _filename = (data_link._target,
                                          data_link._filename)
                    _filename = Path(scan_directory).joinpath(_filename)
                    del group['data/data']
                    group['data/data'] = NXlink(_target, _filename)

    def add_scans(self, selected=True):
        directory = self.filename.parent
        pattern = self.filename.name.replace('_scans.nxs', '_*.nxs')
        for scan_file in directory.glob(pattern):
            if scan_file.name != self.name:
                self.add_scan(scan_file, selected)

    def sync_scans(self, selected=True):
        """Register scan files in the directory that name this parent.

        Reconciles a parent copied to another disk before its scans were
        registered: each scan file carries a `/entry/nxscans/parent`
        back-pointer, so the parent's scan list can be rebuilt from them.
        Only files whose back-pointer matches this parent (``is_parent``)
        and that are not already listed are added. Returns the list of
        newly added stems.
        """
        if not self.scans_defined:
            return []
        added = []
        for scan_file in self.other_scan_files:
            if self.is_parent(scan_file):
                self.add_scan(scan_file, selected=selected)
                added.append(scan_file.stem)
        return added

    def valid_scans(self, scan_group):
        """Return the selected scan files with data in a group.

        A scan file is not valid if its group cannot be read or if its
        signal is a link to an external file that does not exist, which
        raises an AttributeError when the link is resolved.
        """
        valid_files = []
        for file_path in self.selected_scans:
            try:
                with nxopen(file_path) as root:
                    data = root[self.entry_path][scan_group]
                    if data.nxsignal and data.nxsignal.exists():
                        valid_files.append(file_path)
            except (NeXusError, OSError, AttributeError):
                continue
        return valid_files

    def create_scan_entry(self, entry, description=None):
        """Create a new subentry with its own nxscans group.

        Parameters
        ----------
        entry : str
            Name of the new subentry.
        description : str, optional
            Free-text description, stored as ``nxscans/description``
            (NXnote).
        """
        with self.root:
            if entry not in self.root['entry']:
                self.root['entry'][entry] = NXsubentry()
            root_scans = (self.root['entry/nxscans']
                          if 'nxscans' in self.root['entry'] else None)
            self._subentry = entry
            self.initialize()
            if root_scans is not None:
                for field in ('scans', 'selected', 'parent'):
                    if field in root_scans and field not in self.scan_info:
                        self.scan_info[field] = NXfield(
                            root_scans[field].nxvalue,
                            dtype=root_scans[field].dtype,
                            maxshape=root_scans[field].maxshape)
            if description:
                self.scan_info['description'] = NXnote(entry, description)
            if ('sample' in self.root['entry'] and
                    'sample' not in self.root['entry'][entry]):
                self.root['entry'][entry].makelink(
                    self.root['entry/sample'])

    @property
    def consolidation_lock(self):
        """Lock that serializes the rebuilding of consolidated data.

        This is separate from the file lock on the parent, which is only
        held while the parent is being written, so no scan file is read
        while the parent is locked.
        """
        return NXLock(self.filename.with_name(
            f"{self.filename.stem}_consolidate{self.filename.suffix}"))

    def create_scan_data(self, data_path):
        """Create consolidated scan data.

        Mirrors the NXclass of any intermediate group from the first
        valid scan file so paths like ``entry/frame_sums/summed_data``
        work even when the parent does not yet contain ``frame_sums``.
        Opens a fresh file handle each call so it is safe to call from
        a background thread.

        The list of scans is read from the parent after the consolidation
        lock has been acquired, so scans registered or completed by other
        processes since this instance was created are included, and a
        consolidation that started earlier cannot overwrite a later one
        with a shorter list of scans.
        """
        with self.consolidation_lock:
            self.refresh()
            scan_files = self.valid_scans(data_path)
            if not scan_files:
                return
            scan_data = nxconsolidate(scan_files, data_path,
                                      scan_path=self.scan_path)
            parts = data_path.strip('/').split('/')
            intermediate_types = []
            if len(parts) > 1:
                with nxopen(scan_files[0]) as src:
                    src_cursor = src
                    for name in parts[:-1]:
                        src_cursor = src_cursor[name]
                        intermediate_types.append((name, type(src_cursor)))
            with nxopen(self.filename, 'rw') as root:
                cursor = root
                for name, cls in intermediate_types:
                    if name not in cursor:
                        cursor[name] = cls()
                    cursor = cursor[name]
                if data_path in root:
                    del root[data_path]
                root[data_path] = scan_data

    def refresh(self):
        """Reread the parent file if it has been changed by another process."""
        try:
            self.root.reload()
        except NeXusError:
            pass

    def _data_paths(self):
        """Yield NXdata paths at depth 1 and 2 under entry_path in scan files.

        Opens each selected scan file to discover what groups exist, since
        a scan that has not been completely processed may lack groups that
        others have, then yields only the paths that correspond to NXdata
        groups. Groups named in _skip and NXentry/NXsubentry children are
        excluded from recursion so that raw data and metadata are not
        consolidated. Each scan file is closed before any path is yielded
        so its lock is not held across subsequent consolidation calls.
        """
        _skip = frozenset(
            {'data', 'nxscans', 'nxworkflow', 'nxreduce', 'instrument',
             'sample'})
        paths = []
        for scan_file in self.selected_scans:
            try:
                with nxopen(scan_file) as scan_root:
                    target = scan_root[self.entry_path]
                    for name, child in target.entries.items():
                        if name in _skip:
                            continue
                        path1 = f'{self.entry_path}/{name}'
                        if isinstance(child, NXdata):
                            found = [path1]
                        elif isinstance(child, NXgroup) and not isinstance(
                                child, (NXentry, NXsubentry)):
                            found = [f'{path1}/{name2}' for name2, grandchild
                                     in child.entries.items()
                                     if isinstance(grandchild, NXdata)]
                        else:
                            found = []
                        paths.extend(p for p in found if p not in paths)
            except (NeXusError, OSError, KeyError):
                continue
        yield from paths

    def update_scan_data(self):
        """Consolidate scan data for all discovered NXdata groups."""
        self.refresh()
        for data_path in self._data_paths():
            try:
                self.create_scan_data(data_path)
            except NeXusError:
                pass

    def reload(self):
        try:
            from nexpy.gui.utils import get_mainwindow
        except ImportError:
            return  # Not running in a GUI
        try:
            filenames = self.scan_files + [self.filename]
            mainwindow = get_mainwindow()
            if mainwindow is None:
                return
            for node in [mainwindow.tree.node_from_file(f) for f in filenames]:
                if node:
                    mainwindow.tree[node].reload()
        except Exception:
            logging.exception("NXParent.reload failed")

    def reload_parent(self):
        try:
            from nexpy.gui.utils import get_mainwindow
        except ImportError:
            return  # Not running in a GUI
        try:
            mainwindow = get_mainwindow()
            if mainwindow is None:
                return
            node = mainwindow.tree.node_from_file(self.filename)
            if node:
                mainwindow.tree[node].reload()
        except Exception:
            logging.exception("NXParent.reload_parent failed")

    def copy_file(self, config_file):
        with nxopen(config_file) as root:
            for entry in root.entries:
                if entry not in self.root:
                    self.root[entry] = NXentry()
                if 'instrument' in root[entry]:
                    instrument = root[entry]['instrument']
                    if 'instrument' in self.root[entry]:
                        del self.root[entry]['instrument']
                    self.root[entry]['instrument'] = instrument
                if 'data' in root[entry]:
                    data = root[entry]['data']
                    if 'data' in self.root[entry]:
                        del self.root[entry]['data']
                    self.root[entry]['data'] = data
            if 'sample' in root['entry']:
                if 'sample' in self.root['entry']:
                    del self.root['entry/sample']
                self.sample_info = root['entry/sample']
            if 'nxscans/transform' in root['entry']:
                L, K, H = root['entry/nxscans/transform'].nxaxes
                self.transform = NXdata(axes=(L, K, H))
            elif 'transform' in root['entry']:
                L, K, H = root['entry/transform'].nxaxes
                self.transform = NXdata(axes=(L, K, H))
        self._link_position_samples()

    def merge_authored(self, source, overwrite=False):
        """Merge the content authored by a person from another parent file.

        This adds the scans, the reduction settings, the transform grid,
        the sample, and the instrument of each position entry (which holds
        the orientation matrix) that are missing from this file. By
        default, nothing that is already stored is replaced. The consolidated
        datasets, which are rebuilt from the scan files, are left
        untouched, so this can be used on a parent that is being updated by
        running jobs. The parent is created if it does not exist. The file
        is only opened for writing if something has changed.

        Parameters
        ----------
        source : str or Path
            Parent file to be merged into this one.
        overwrite : bool, optional
            If True, content in the source also replaces differing content
            in this file, including the selection of listed scans. If
            False, only content that is missing from this file is added.
            By default False.

        Returns
        -------
        list of str
            Descriptions of the changes made.
        """
        source = Path(source)
        if not self.filename.is_file():
            self.initialize()
            self.root.save(self.filename, 'w')
            self.root = nxopen(self.filename)
        with nxopen(source) as src, nxopen(self.filename) as dest:
            changes = self._authored_changes(src, dest, overwrite)
        if not changes:
            return []
        with nxopen(source) as src, nxopen(self.filename, 'rw') as dest:
            for description, apply_change, *args in changes:
                apply_change(src, dest, *args)
            self._link_entry_samples(dest)
        self.refresh()
        return [description for description, *_ in changes]

    def _authored_changes(self, src, dest, overwrite):
        """Return the changes needed to merge a source into a destination.

        Each change is a tuple of a description, a method, and the
        arguments, following the source and destination roots, to be
        passed to the method.
        """
        changes = []
        path = self.entry_path
        src_info = src[path]['nxscans'] if 'nxscans' in src[path] else None
        dest_info = dest[path]['nxscans'] if 'nxscans' in dest[path] else None

        if src_info is not None and 'scans' in src_info:
            scans = as_list(src_info['scans'].nxvalue)
            selected = as_list(src_info['selected'].nxvalue)
            if dest_info is not None and 'scans' in dest_info:
                stored = as_list(dest_info['scans'].nxvalue)
                flags = as_list(dest_info['selected'].nxvalue)
                for scan, flag in zip(scans, selected):
                    if scan not in stored:
                        changes.append((f"add scan {scan}",
                                        self._append_scan, scan, bool(flag)))
                    elif overwrite and bool(flag) != bool(
                            flags[stored.index(scan)]):
                        changes.append((f"select scan {scan}",
                                        self._select_scan, scan, bool(flag)))

        if src_info is not None and 'settings' in src_info:
            stored = (dest_info['settings'] if dest_info is not None
                      and 'settings' in dest_info else None)
            for name in src_info['settings'].entries:
                value = src_info['settings'][name].nxvalue
                if (stored is None or name not in stored
                        or (overwrite and not settings_equal(
                            stored[name].nxvalue, value))):
                    changes.append((f"set {name}",
                                    self._set_setting, name, value))

        groups = [f'{path}/nxscans/transform', f'{path}/sample']
        groups += [f'{name}/instrument' for name in src.entries
                   if name != 'entry' and name[-1].isdigit()]
        for group in groups:
            if group in src and (
                    group not in dest or (
                        overwrite
                        and not groups_equal(src[group], dest[group]))):
                changes.append((f"copy {group}", self._copy_group, group))
        return changes

    def _append_scan(self, src, dest, scan, selected):
        info = dest[self.entry_path]['nxscans']
        count = info['scans'].shape[0]
        info['scans'].resize((count + 1,))
        info['scans'][count] = scan
        info['selected'].resize((count + 1,))
        info['selected'][count] = selected

    def _select_scan(self, src, dest, scan, selected):
        info = dest[self.entry_path]['nxscans']
        index = as_list(info['scans'].nxvalue).index(scan)
        info['selected'][index] = selected

    def _set_setting(self, src, dest, name, value):
        info = dest[self.entry_path]['nxscans']
        if 'settings' not in info:
            info['settings'] = NXparameters()
        info['settings'][name] = value

    @staticmethod
    def _copy_group(src, dest, path):
        parent_path, _, name = path.rpartition('/')
        if parent_path and parent_path not in dest:
            dest[parent_path] = NXentry()
        parent = dest[parent_path] if parent_path else dest
        if name in parent:
            del parent[name]
        parent[name] = src[path]

    def _link_position_samples(self):
        """Link /f{n}/sample to /entry/sample for every per-position entry.

        Idempotent: skips entries that already have a sample group so
        this is safe to call from copy_file, add_scan, or any future
        initialization path.
        """
        self._link_entry_samples(self.root)

    @staticmethod
    def _link_entry_samples(root):
        if 'entry' not in root or 'sample' not in root['entry']:
            return
        sample = root['entry/sample']
        for name in list(root.entries):
            if name == 'entry' or not name[-1].isdigit():
                continue
            entry = root[name]
            if 'sample' in entry:
                continue
            entry.makelink(sample)

    def initialize(self):
        with self.root:
            if self.scan_entry is None:
                if self.subentry_name:
                    self.scan_entry = NXsubentry(name=self.subentry_name)
                else:
                    self.scan_entry = NXentry()
            self.require_scan_info()
            if self.settings is None:
                self.settings = NXparameters()
            if self.is_registry and 'scans' not in self.scan_info:
                self.scan_info['scans'] = NXfield([], dtype=string_dtype,
                                                  maxshape=(None,))
                self.scan_info['selected'] = NXfield([], dtype=bool,
                                                     maxshape=(None,))
            if self.sample_info is None:
                self.sample_info = NXsample()
            if 'name' not in self.sample_info:
                self.sample_info['name'] = self.sample
            if 'label' not in self.sample_info:
                self.sample_info['label'] = self.label

