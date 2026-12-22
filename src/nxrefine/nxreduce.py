# -----------------------------------------------------------------------------
# Copyright (c) 2022, Argonne National Laboratory.
#
# Distributed under the terms of an Open Source License.
#
# The full license is in the file LICENSE.pdf, distributed with this software.
# -----------------------------------------------------------------------------

import datetime
import logging
import operator
import os
import platform
import shutil
import subprocess
import sys
import time
import timeit
from pathlib import Path

import h5py as h5
import numpy as np
import scipy.fft
from h5py import is_hdf5
from nexusformat.nexus import (NeXusError, NXcollection, NXdata, NXentry,
                               NXfield, NXlink, NXLock, NXnote, NXparameters,
                               NXprocess, NXreflections, NXroot, NXsubentry,
                               nxgetconfig, nxopen, nxsetconfig)
from qtpy import QtCore

from . import __version__
from .nxbeamline import get_beamline
from .nxcatalog import NXCatalog
from .nxdatabase import NXDatabase
from .nxparent import NXParent, settings_equal
from .nxrefine import NXRefine
from .nxserver import NXServer
from .nxsettings import NXSettings
from .nxsymmetry import NXSymmetry
from .nxutils import (annulus_indices, capped_sum, find_maximum_chunk,
                      init_julia, load_julia, mask_volume, peak_search,
                      robust_baseline)

QMIN_PIXEL_FRACTION = 0.3
QMAX_PIXEL_FRACTION = 0.95
PARTIAL_CAP = 2
PARTIAL_METHOD = f'capped_sum_{PARTIAL_CAP}'
BASELINE_KNOT_FRAMES = 120
BASELINE_WEIGHT = 0.2


def auto_transmission_q(refine, shape):
    """Derive (qmin, qmax) in Å⁻¹ from detector geometry.

    Inverts the q→pixel formula used by
    :meth:`NXReduce.transmission_coordinates`, taking the inner and
    outer radii as :data:`QMIN_PIXEL_FRACTION` and
    :data:`QMAX_PIXEL_FRACTION` of the beam-to-far-edge distance in
    the y-direction.

    Parameters
    ----------
    refine : NXRefine
        Refinement object exposing beam center (``yc``), wavelength,
        sample-detector distance, and pixel size, plus its active
        ``scan_entry`` and ``entry`` so the beam-center fields can be
        checked for explicit values.
    shape : tuple or None
        Detector shape ``(nframes, ny, nx)``.

    Returns
    -------
    tuple of (float, float) or (None, None)
        ``(qmin, qmax)``, or ``(None, None)`` if the geometry needed
        for the computation is not available — notably, the entry
        must have explicit ``instrument/detector/beam_center_x`` and
        ``beam_center_y``; NXRefine silently falls back to defaults
        of 256/256 if they are absent, which would otherwise produce
        a wrong-position mask.
    """
    entries = [e for e in (refine.scan_entry, refine.entry)
               if e is not None]
    for path in ('instrument/detector/beam_center_x',
                 'instrument/detector/beam_center_y'):
        if not any(path in e for e in entries):
            return None, None
    if not (refine.yc and refine.wavelength and refine.distance
            and refine.pixel_size and shape):
        return None, None
    max_dist_y = max(refine.yc, shape[1] - 1 - refine.yc)
    pix_to_q = (2 * np.pi * refine.pixel_size
                / (refine.wavelength * refine.distance))
    return (QMIN_PIXEL_FRACTION * max_dist_y * pix_to_q,
            QMAX_PIXEL_FRACTION * max_dist_y * pix_to_q)


class NXReduce(QtCore.QObject):
    """Data reduction workflow for single crystal diffuse x-ray scattering.

    All the components of the workflow required to reduce data from single
    crystals measured with high-energy synchrotron x-rays on a fast-area
    detector are defined as separate functions that start with 'nx'. The class
    is instantiated by the entry in the experimental NeXus file corresponding
    to a single 360° rotation of the crystal.

        Parameters
        ----------
        entry : NXentry or str, optional
            Entry containing the rotation scan, by default None
        directory : str, optional
            Path to the directory containing the raw data, by default None
        parent : str, optional
            File path to the parent NeXus file, by default None
        entries : list of str, optional
            List of all the rotation scan entries in the file, by default None
        threshold : float, optional
            Threshold used to in Bragg peak searches, by default None
        min_pixels : int, optional
            Minimum number of pixels required in Bragg peak searches, by
            default 10
        first : int, optional
            First frame included in the data reduction, by default None
        last : int, optional
            Last frame included in the data reduction, by default None
        polar_max : float, optional
            Maximum polar angle in peak refinements, by default None
        hkl_tolerance : float, optional
            Q-tolerance in Å-1 for including a peak in a refinement,
            by default None
        monitor : str, optional
            Name of monitor used in normalizations, by default None
        norm : float, optional
            Value used to normalize monitor counts, by default None
        sample_transmission : bool, optional
            Whether to include the sample transmission factor when
            computing ``monitor_weight``, by default None (read from
            ``nxscans/settings``).
        polarization : float, optional
            Value of beam polarization, by default None
        qmin : float, optional
            Minimum Q used in calculating transmissions, by default None
        qmax : float, optional
            Maximum Q used in PDF taper function, by default None
        radius : float, optional
            Radius used in punching holes in inverse Angstroms, by default None
        baseline_weight : float, optional
            Relative weight of the frames above the fitted baseline in
            calculating the transmission, by default None (read from the
            parent settings, with a default of 0.2). A value of 1.0 gives
            a symmetric fit.
        mask_parameters : dict, optional
            Thresholds and convolution sizes used to prepare 3D masks, by
            default None.
        Qh : ndarray, optional
            Values of Qh along the H axis of the transform grid, by default
            None. If None, the array is read from the parent file's
            ``nxscans/transform`` group.
        Qk : ndarray, optional
            Values of Qk along the K axis of the transform grid, by default
            None. If None, the array is read from the parent file's
            ``nxscans/transform`` group.
        Ql : ndarray, optional
            Values of Ql along the L axis of the transform grid, by default
            None. If None, the array is read from the parent file's
            ``nxscans/transform`` group.
        load : bool, optional
            Load raw data files, by default False
        link : bool, optional
            Link metadata, by default False
        copy : bool, optional
            Copy refinement and transform parameters, by default False
        maxcount : bool, optional
            Determine maximum counts, by default False
        find : bool, optional
            Find Bragg peaks, by default False
        refine : bool, optional
            Refine lattice parameters and orientation matrix, by default False
        prepare : bool, optional
            Prepare the 3D data mask, by default False
        transform : bool, optional
            Transform the data into Q, by default False
        combine: bool, optional
            Combine transformed data
        pdf: bool, optional
            Create PDF transforms
        lattice : bool, optional
            Refine the lattice parameters, by default False
        mask : bool, optional
            Use mask in performing transforms, by default False
        overwrite : bool, optional
            Overwrite previous analyses, by default False
        monitor_progress : bool, optional
            Monitor progress at the command line, by default False
        gui : bool, optional
            Use PyQt signals to monitor progress, by default False
        server : NXServer
            NXServer instance if available, by default None
        """

    def __init__(
            self, entry=None, subentry='', directory=None,
            parent=None, entries=None,
            threshold=None, min_pixels=None, first=None, last=None,
            polar_max=None, hkl_tolerance=None, monitor=None, norm=None,
            sample_transmission=None,
            polarization=None, qmin=None, qmax=None,
            radius=None, baseline_weight=None, mask_parameters=None,
            Qh=None, Qk=None, Ql=None,
            load=False, link=False,
            maxcount=False, find=False, refine=False, prepare=False,
            transform=False, combine=False, pdf=False,
            lattice=False, regular=False, mask=False, overwrite=False,
            monitor_progress=True, gui=False, server=None):

        super(NXReduce, self).__init__()

        if isinstance(entry, NXentry):
            self.entry_name = entry.nxname
            self.wrapper_file = Path(entry.nxfilename).resolve()
            self.sample = self.wrapper_file.parent.parent.name
            self.label = self.wrapper_file.parent.name
            self.scan = self.wrapper_file.stem.replace(self.sample+'_', '')
            self.directory = self.wrapper_file.parent.joinpath(self.scan)
            self.experiment_directory = self.wrapper_file.parent.parent.parent
            self._root = entry.nxroot
        elif directory is not None:
            self.directory = Path(directory).resolve()
            self.experiment_directory = self.directory.parent.parent.parent
            self.sample = self.directory.parent.parent.name
            self.label = self.directory.parent.name
            self.scan = self.directory.name
            self.wrapper_file = self.directory.parent.joinpath(
                f"{self.sample}_{self.scan}.nxs")
            if entry is None:
                self.entry_name = 'entry'
            else:
                self.entry_name = entry
            self._root = None
        else:
            raise NeXusError('Directory not specified')
        self.base_directory = self.wrapper_file.parent

        self._settings = None
        self._beamline = None
        self._field = None
        self._shape = None
        self._pixel_mask = None
        self._parent = parent
        self._parent_entry = None
        self._parent_values = {}
        self._registered_with_parent = False
        self._entries = entries
        self._subentry = subentry
        self._refine = None
        self._mode = 'r'

        self._threshold = threshold
        self._min_pixels = min_pixels
        self._first = first
        self._last = last
        self._polar_max = polar_max
        self._hkl_tolerance = hkl_tolerance
        self._monitor = monitor
        self._monitor_signal = None
        self._norm = norm
        self._sample_transmission = sample_transmission
        self._polarization = polarization
        self._qmin = qmin
        self._qmax = qmax
        self._radius = radius
        self._baseline_weight = baseline_weight
        self._mask_parameters = mask_parameters

        self._maximum = None
        self.summed_data = None
        self.Qh = Qh
        self.Qk = Qk
        self.Ql = Ql

        self.load = load
        self.link = link
        self.maxcount = maxcount
        self.find = find
        self.refine_lattice = refine
        self.lattice = lattice
        self.prepare = prepare
        self.transform = transform
        self.combine = combine
        self.pdf = pdf
        self.regular = regular
        self.mask = mask
        if not self.mask:
            self.regular = True
        self.overwrite = overwrite
        self.monitor_progress = monitor_progress
        self.gui = gui
        self._server = server
        self.server_settings = NXSettings().settings['server']
        self.log_file = self.task_directory / 'nxlogger.log'

        self.timer = {}
        self.start_time = {}
        self.queue_time = {}

        self.summed_frames = None
        self.partial_frames = None
        self.summed_data = None

        self._stopped = False
        self._process_count = None

        self._default = None
        self._db = None
        self._logger = None
        self._concurrent = None
        self._cctw = None

        nxsetconfig(lock=3600, lockexpiry=28800)

    start = QtCore.Signal(object)
    update = QtCore.Signal(object)
    result = QtCore.Signal(object)
    stop = QtCore.Signal()

    def __repr__(self):
        return f"NXReduce('{self.name}')"

    def __enter__(self):
        self._mode = self.root.nxfilemode
        self.root.reload()
        self.root.unlock()
        return self.root.__enter__()

    def __exit__(self, *args):
        try:
            self.root.__exit__()
        finally:
            if self._mode == 'r':
                try:
                    self.root.lock()
                except Exception:
                    pass

    @property
    def task_directory(self):
        """Directory containing log files and the reduction database."""
        _directory = self.experiment_directory.joinpath('tasks')
        _directory.mkdir(exist_ok=True)
        return _directory

    @property
    def logger(self):
        """Log file handler."""
        if self._logger is None:
            self._logger = logging.getLogger(
                f"{self.label}/{self.sample}_{self.scan}['{self.entry_name}']")
            self._logger.setLevel(logging.DEBUG)
            formatter = logging.Formatter(
                "%(asctime)s %(name)-12s: %(message)s",
                datefmt='%Y-%m-%d %H:%M:%S')
            for handler in self._logger.handlers:
                self._logger.removeHandler(handler)
            fileHandler = logging.FileHandler(self.log_file)
            fileHandler.setFormatter(formatter)
            self._logger.addHandler(fileHandler)
            if not self.gui:
                streamHandler = logging.StreamHandler()
                self._logger.addHandler(streamHandler)
        return self._logger

    def log(self, message):
        """Write a message to the task log file."""
        with NXLock(self.log_file, timeout=60, expiry=60):
            self.logger.info(message)

    @property
    def settings(self):
        """NXSettings object containing the reduction parameters.

        Returns
        -------
        settings : NXSettings
            The reduction parameters.
        """
        if self._settings is None:
            self._settings = NXSettings(self.task_directory).settings
        return self._settings

    @property
    def default(self):
        """Dictionary containing default reduction parameters."""
        if self._default is None:
            try:
                self._default = self.settings['nxreduce']
            except Exception as error:
                self.log(str(error))
        return self._default

    @property
    def server(self):
        """Front-end to interface with the reduction workflow server."""
        if self._server is None:
            try:
                self._server = NXServer()
            except Exception as error:
                self.log(str(error))
        return self._server

    @property
    def db(self):
        """Database for recording the data reduction status."""
        if self._db is None:
            try:
                self._db = NXDatabase(
                    self.task_directory.joinpath('nxdatabase.db'))
            except Exception as error:
                self.log(str(error))
        return self._db

    @property
    def beamline(self):
        """NXBeamLine class for importing data and logs."""
        if self._beamline is None:
            instrument = self.settings['instrument']['instrument']
            self._beamline = get_beamline(instrument=instrument)(reduce=self)
        return self._beamline

    @property
    def root(self):
        """NXroot group containing the complete wrapper file tree."""
        if self._root is None:
            self._root = nxopen(self.wrapper_file, 'r')
        return self._root

    @property
    def entry(self):
        """NXentry group containing the current entry being reduced."""
        if self.entry_name in self.root:
            return self.root[self.entry_name]
        else:
            return None

    @property
    def refine(self):
        """NXRefine object initialized from the current entry and subentry."""
        if self._refine is not None:
            return self._refine
        return NXRefine(self.entry, subentry=self._subentry)

    @refine.setter
    def refine(self, value):
        self._refine = value

    @property
    def entries(self):
        """List of entries in the wrapper file excluding 'entry'."""
        if self._entries:
            return self._entries
        else:
            entries = [entry for entry in self.root.entries
                       if entry[-1].isdigit()]
            try:
                f = self.db.get_file(self.wrapper_file)
                if len(f.get_entries()) != len(entries):
                    f.set_entries(entries)
                    self.db.session.commit()
            except Exception:
                pass
            return entries

    @property
    def first_entry(self):
        """NXentry group containing the first raw data scan.

        The lattice parameters are only refined for the first entry.
        """
        return self.root[self.entries[0]]

    def is_first_entry(self):
        """True if the current entry is the first in the file."""
        return self.entry_name == self.entries[0]

    @property
    def name(self):
        base = f"{self.sample}_{self.scan}/{self.entry_name}"
        return f"{base}/{self._subentry}" if self._subentry else base

    @property
    def subentry(self):
        """NXsubentry group for the current workflow, or None."""
        if (self._subentry and self.entry is not None
                and self._subentry in self.entry):
            return self.entry[self._subentry]
        return None

    @subentry.setter
    def subentry(self, value):
        self._subentry = value or ''

    @property
    def subentry_name(self):
        """String name of the current subentry, or ''."""
        return self._subentry

    @property
    def scan_entry(self):
        """NXentry or NXsubentry for storing workflow results (read-only).

        Returns None if subentry is set but the group has not been created
        yet. Use _get_reduce_target() within a `with self:` context to
        create it on first use.
        """
        if self._subentry:
            if self._subentry in self.entry:
                return self.entry[self._subentry]
            return None
        return self.entry

    @property
    def scan_directory(self):
        """Directory for storing external HDF5 files for this subentry.

        When subentry is set, returns self.directory / subentry, creating
        it if necessary. Otherwise returns self.directory unchanged.
        """
        if self._subentry:
            d = self.directory / self._subentry
            d.mkdir(exist_ok=True)
            return d
        return self.directory

    def _get_reduce_target(self):
        """Return (or create) the target group for storing results.

        Must be called within a `with self:` context (file open for
        writing). Creates the NXsubentry and its mirrored data group on
        first call when subentry is set.
        """
        if self._subentry:
            if self._subentry not in self.entry:
                self.entry[self._subentry] = NXsubentry()
                self._init_subentry_data(self.entry[self._subentry])
            return self.entry[self._subentry]
        return self.entry

    def _init_subentry_data(self, target):
        """Populate target NXsubentry with data group self.entry['data'].

        Copies all field links from self.entry['data'] so the subentry
        has access to the same raw data. data_mask can later be
        overridden independently by nxprepare within the subentry.
        """
        if 'data' not in target and 'data' in self.entry:
            target['data'] = NXdata()
            for name, item in self.entry['data'].entries.items():
                if (hasattr(item, 'nxfilename')
                        and item.nxfilename != str(self.wrapper_file)):
                    target['data'][name] = NXlink(item.nxtarget,
                                                  item.nxfilename)
                else:
                    target['data'][name] = NXlink(item.nxpath)
            if self.entry['data'].nxsignal is not None:
                target['data'].nxsignal = (
                    target['data'][self.entry['data'].nxsignal.nxname])
            if self.entry['data'].nxaxes:
                target['data'].nxaxes = [
                    target['data'][ax.nxname]
                    for ax in self.entry['data'].nxaxes]

    def _get_entry_target(self, entry_name):
        """Return the result group for a named entry.

        If subentry is set and the subentry group exists within the named
        entry, returns that group; otherwise returns the entry itself.
        """
        entry = self.root[entry_name]
        if self._subentry and self._subentry in entry:
            return entry[self._subentry]
        return entry

    def find_group(self, path):
        """Return the group at *path* relative to the active entry.

        When a subentry is set, look in ``self.scan_entry`` first; if
        the path is not found there, fall back to ``self.entry``. This
        mirrors the field-level fallback in
        :meth:`NXRefine.read_parameter` so a subentry can transparently
        reuse artifacts (typically the combined ``transform`` or
        ``masked_transform`` NXdata group) created at the root entry
        level.
        """
        if self.scan_entry is not None and path in self.scan_entry:
            return self.scan_entry[path]
        if self.entry is not None and path in self.entry:
            return self.entry[path]
        return None

    @property
    def data(self):
        """NXdata group containing the raw data for the current entry."""
        if 'data' in self.entry:
            return self.entry['data']
        elif (self.entry_name == 'entry'
              and 'data' in self.root[self.entries[0]]):
            return self.root[self.entries[0]]['data']
        else:
            return None

    @property
    def field(self):
        """NXfield containing the raw data."""
        if self._field is None:
            self._field = self.data.nxsignal
        return self._field

    @property
    def shape(self):
        """Shape of the raw data."""
        if self._shape is None:
            if self.raw_data_exists():
                self._shape = self.field.shape
            else:
                try:
                    self._shape = tuple(
                        [axis.shape[0] for axis in self.data.nxaxes])
                except NeXusError:
                    self._shape = None
        return self._shape

    @property
    def nframes(self):
        """Number of frames stored in the raw data."""
        try:
            return self.entry['data/frame_number'].shape[0]
        except NeXusError:
            return self.shape[0]

    @property
    def raw_file(self):
        """Absolute file path to the externally linked raw data file."""
        return Path(self.entry['data/data'].nxfilename)

    @property
    def raw_path(self):
        """Path to the raw data in the externally linked raw data file."""
        return self.entry['data/data'].nxtarget

    def raw_data_exists(self):
        """True if the externally linked raw data file exists."""
        try:
            return is_hdf5(self.raw_file)
        except Exception:
            return False

    @property
    def pixel_mask(self):
        """Detector pixel mask defined in the current entry."""
        if self._pixel_mask is None:
            try:
                self._pixel_mask = (
                    self.entry['instrument/detector/pixel_mask'].nxvalue)
            except Exception:
                self._pixel_mask = np.zeros((self.shape[1], self.shape[2]),
                                            dtype=np.int8)
        return self._pixel_mask

    @pixel_mask.setter
    def pixel_mask(self, value):
        self._pixel_mask = value

    @property
    def parent(self):
        """Wrapper file selected to be the parent.

        Data reduction parameters are copied from the parent unless they
        are explicitly set as keyword arguments when initializing the
        NXReduce instance.
        """
        if self._parent is None:
            parent_file = self.parent_file
            if parent_file is not None and parent_file.is_file():
                self._parent = NXParent(parent_file,
                                        subentry=self.subentry_name or None)
            else:
                self._parent = None
        return self._parent

    def register_with_parent(self):
        """Ensure this scan is listed in its parent's nxscans registry.

        Handles parents copied to another disk before this scan existed:
        the scan names its parent at /entry/nxscans/parent, so if the
        parent does not yet list this scan, add it. Runs at most once per
        instance and is a no-op for scans with no recorded parent or for
        the parent file itself.
        """
        if self._registered_with_parent:
            return
        self._registered_with_parent = True
        if 'entry/nxscans/parent' not in self.root:
            return
        parent = self.parent
        if parent is None or parent.filename == self.wrapper_file:
            return
        try:
            if self.wrapper_file.stem not in parent.scans:
                parent.add_scan(self.wrapper_file, selected=True)
                parent.reload_parent()
        except Exception as error:
            self.log(str(error))

    @property
    def parent_entry(self):
        """NXentry group of the parent file."""
        if self._parent_entry is None and self.parent:
            self._parent_entry = self.parent.root[self.entry_name]
        return self._parent_entry

    @property
    def parent_file(self):
        """Absolute file path to the parent file, or None if parentless.

        A scan names its parent at /entry/nxscans/parent. A scan that has
        an nxscans group but no such field is deliberately parentless, so
        no parent is inferred. Only a scan with no nxscans group at all
        falls back to guessing the sample's registry file, since that
        predates the back-pointer convention.
        """
        if 'entry/nxscans/parent' in self.root:
            parent = self.root['entry/nxscans/parent'].nxvalue
            return self.base_directory.joinpath(parent)
        elif 'entry/nxscans' in self.root:
            return None
        else:
            return self.base_directory.joinpath(self.sample+'_scans.nxs')

    def get_parameter(self, name, field_name=None):
        """Return the requested data reduction parameter.

        If a parent has been selected, the parameter is read from the
        '/entry/nxscans/settings' group stored in the parent. Otherwise
        it is read from the wrapper file's own '/entry/nxscans/settings',
        falling back to the legacy '/entry/nxreduce' group.

        Parameters
        ----------
        name : str
            Name of the requested parameter.
        field_name : str, optional
            Name of the field containing the requested parameter,
            by default None. In most cases, this is the same as the
            name of the requested parameter.

        Returns
        -------
        int, float, or str
            Value of the requested parameter.
        """
        parameter = self.default.get(name)
        if field_name is None:
            field_name = name
        if self.parent:
            # Parent is canonical when present; do not fall back to the
            # wrapper's /entry/nxreduce (stale legacy state from before
            # the parent existed would otherwise shadow cleared parent
            # settings).
            if (self.parent.settings is not None
                    and field_name in self.parent.settings):
                parameter = self.parent.settings[field_name].nxvalue
                self._parent_values[field_name] = parameter
            elif f'nxscans/settings/{field_name}' in self.parent.entry:
                field = self.parent.entry[f'nxscans/settings/{field_name}']
                parameter = field.nxvalue
                self._parent_values[field_name] = parameter
        elif f'entry/nxscans/settings/{field_name}' in self.root:
            field = self.root[f'entry/nxscans/settings/{field_name}']
            parameter = field.nxvalue
        elif f'entry/nxreduce/{field_name}' in self.root:
            # Legacy location, predating the nxscans convention.
            parameter = self.root[f'entry/nxreduce/{field_name}'].nxvalue
        return parameter

    def write_parameters(self, threshold=None, first=None, last=None,
                         polar_max=None, hkl_tolerance=None,
                         monitor=None, norm=None, sample_transmission=None,
                         qmin=None, qmax=None, radius=None,
                         baseline_weight=None,
                         mask_t1=None, mask_h1=None,
                         mask_t2=None, mask_h2=None):
        """Store the specified data reduction parameters.

        Parameters are written to the parent file's '/entry/nxscans/settings'
        group, except those that have the value originally read from the
        parent. If no parent exists, they are written to the wrapper file's
        own '/entry/nxscans/settings' group.
        """
        params = {}
        if threshold is not None:
            self.threshold = threshold
            params['threshold'] = self.threshold
        if first is not None:
            self.first = first
            params['first_frame'] = self.first
        if last is not None:
            self.last = last
            params['last_frame'] = self.last
        if polar_max is not None:
            self.polar_max = polar_max
            params['polar_max'] = self.polar_max
        if hkl_tolerance is not None:
            self.hkl_tolerance = hkl_tolerance
            params['hkl_tolerance'] = self.hkl_tolerance
        if monitor is not None:
            self.monitor = monitor
            params['monitor'] = self.monitor
        if norm is not None:
            self.norm = norm
            params['norm'] = self.norm
        if sample_transmission is not None:
            self.sample_transmission = sample_transmission
            params['sample_transmission'] = self.sample_transmission
        if qmin is not None:
            self.qmin = qmin
            params['qmin'] = self.qmin
        if qmax is not None:
            self.qmax = qmax
            params['qmax'] = self.qmax
        if radius is not None:
            self.radius = radius
            params['radius'] = self.radius
        if baseline_weight is not None:
            self.baseline_weight = baseline_weight
            params['baseline_weight'] = self.baseline_weight
        if mask_t1 is not None:
            self.mask_parameters['mask_t1'] = float(mask_t1)
            params['mask_t1'] = self.mask_parameters['mask_t1']
        if mask_h1 is not None:
            self.mask_parameters['mask_h1'] = int(mask_h1)
            params['mask_h1'] = self.mask_parameters['mask_h1']
        if mask_t2 is not None:
            self.mask_parameters['mask_t2'] = float(mask_t2)
            params['mask_t2'] = self.mask_parameters['mask_t2']
        if mask_h2 is not None:
            self.mask_parameters['mask_h2'] = int(mask_h2)
            params['mask_h2'] = self.mask_parameters['mask_h2']
        if self.parent:
            # Values read from the parent and not changed since are not
            # written back, so that edits made to the parent while this
            # task was running are not reverted.
            params = {k: v for k, v in params.items()
                      if k not in self._parent_values
                      or not settings_equal(self._parent_values[k], v)}
            self.parent.write_settings(**params)
            self._parent_values.update(params)
        elif params:
            with self:
                entry = self.root['entry']
                if 'nxscans' not in entry:
                    entry['nxscans'] = NXprocess()
                if 'settings' not in entry['nxscans']:
                    entry['nxscans/settings'] = NXparameters()
                for key, value in params.items():
                    entry['nxscans/settings'][key] = value

    def clear_parameters(self, parameters):
        """Remove legacy records of parameters in the 'peaks' group."""
        with self:
            target = self._get_reduce_target()
            parameters.append('width')
            for p in parameters:
                if 'peaks' in target and p in target['peaks'].attrs:
                    del target['peaks'].attrs[p]

    def consolidate(self, groups):
        """Build virtual datasets in the parent for NXdata groups.

        For each group, the parent's `create_scan_data` is invoked with
        the group's NeXus path. Silent no-op when no parent is attached.
        """
        if not self.parent:
            return
        if not isinstance(groups, (list, tuple)):
            groups = [groups]
        for group in groups:
            tic = timeit.default_timer()
            try:
                self.parent.create_scan_data(group.nxpath)
            except NeXusError as error:
                self.log(f"Could not consolidate {group.nxpath}: {error}")
            self.log(f"Consolidated {group.nxpath} "
                     f"({timeit.default_timer()-tic:g} seconds)")

    @property
    def first(self):
        """First frame of the raw data to be used in the reduction."""
        if self._first is None:
            self._first = int(self.get_parameter('first_frame'))
        if self._first is None or self._first < 0:
            self._first = 10
        return self._first

    @first.setter
    def first(self, value):
        try:
            self._first = int(value)
        except ValueError:
            pass

    @property
    def last(self):
        """Last frame of the raw data to be used in the reduction."""
        if self._last is None:
            try:
                self.default['last_frame'] = self.nframes - 10
            except Exception:
                pass
            self._last = int(self.get_parameter('last_frame'))
        if self._last is None or self._last > self.nframes:
            self._last = self.nframes - 10
        return self._last

    @last.setter
    def last(self, value):
        try:
            self._last = int(value)
            if self._last > self.nframes:
                self._last = self.nframes - 10
        except ValueError:
            pass

    @property
    def polar_max(self):
        """Maximum polar angle of peaks to be used in refinements."""
        if self._polar_max is None:
            self._polar_max = float(self.get_parameter('polar_max'))
        return self._polar_max

    @polar_max.setter
    def polar_max(self, value):
        self._polar_max = float(value)

    @property
    def hkl_tolerance(self):
        """Q-tolerance for peaks to be used in refinements."""
        if self._hkl_tolerance is None:
            self._hkl_tolerance = float(self.get_parameter('hkl_tolerance'))
        return self._hkl_tolerance

    @hkl_tolerance.setter
    def hkl_tolerance(self, value):
        self._hkl_tolerance = float(value)

    @property
    def threshold(self):
        """Threshold for selecting peaks for refinements.

        If all the pixels within a peak fall below this threshold, the
        peak will not be used in refinements.
        """
        if self._threshold is None:
            self._threshold = float(self.get_parameter('threshold'))
        return self._threshold

    @threshold.setter
    def threshold(self, value):
        self._threshold = value

    @property
    def min_pixels(self):
        """Minimum number of pixels separating different peaks."""
        if self._min_pixels is None:
            self._min_pixels = int(self.get_parameter('min_pixels'))
        return self._min_pixels

    @min_pixels.setter
    def min_pixels(self, value):
        self._min_pixels = int(value)

    @property
    def monitor(self):
        """Field to be used to correct for the incident flux."""
        if self._monitor is None:
            self._monitor = str(self.get_parameter('monitor'))
        return self._monitor

    @monitor.setter
    def monitor(self, value):
        self._monitor = value
        self._monitor_signal = None

    @property
    def use_monitor(self):
        """Whether the monitor is used in normalizations.

        The monitor is switched off by leaving the ``monitor`` setting
        blank (or setting it to ``None``).
        """
        return (self.monitor or '').strip().lower() not in ('', 'none')

    @property
    def norm(self):
        """Factor used to normalize the monitor counts."""
        if self._norm is None:
            self._norm = float(self.get_parameter('norm'))
        return self._norm

    @norm.setter
    def norm(self, value):
        self._norm = value
        self._monitor_signal = None

    @property
    def sample_transmission(self):
        """Whether to include the sample transmission in monitor_weight."""
        if self._sample_transmission is None:
            val = self.get_parameter('sample_transmission')
            if isinstance(val, str):
                self._sample_transmission = val.strip().lower() in (
                    'true', '1', 'yes', 'on')
            else:
                self._sample_transmission = bool(val)
        return self._sample_transmission

    @sample_transmission.setter
    def sample_transmission(self, value):
        self._sample_transmission = bool(value)

    @property
    def polarization(self):
        """Beam polarization."""
        if self._polarization is None:
            self._polarization = float(self.get_parameter('polarization'))
        return self._polarization

    @polarization.setter
    def polarization(self, value):
        self._polarization = value

    @property
    def qmin(self):
        """Minimum Q used in estimating the sample transmission.

        Returns the value stored in the parent's ``nxscans/settings``
        group if present; otherwise falls back to the geometry-derived
        value from :meth:`_auto_transmission_q`. ``settings.ini`` is
        not consulted for this parameter.
        """
        if self._qmin is None:
            param = self.get_parameter('qmin')
            if param not in (None, ''):
                self._qmin = float(param)
            else:
                q_min, _ = self._auto_transmission_q()
                self._qmin = q_min
        return self._qmin

    @qmin.setter
    def qmin(self, value):
        self._qmin = value

    @property
    def qmax(self):
        """Maximum Q used in the PDF taper function.

        Also used to bound the annulus when estimating the sample
        transmission. Returns the value stored in the parent's
        ``nxscans/settings`` group if present; otherwise falls back
        to the geometry-derived value from
        :meth:`_auto_transmission_q`. ``settings.ini`` is not
        consulted for this parameter.
        """
        if self._qmax is None:
            param = self.get_parameter('qmax')
            if param not in (None, ''):
                self._qmax = float(param)
            else:
                _, q_max = self._auto_transmission_q()
                self._qmax = q_max
        return self._qmax

    @qmax.setter
    def qmax(self, value):
        self._qmax = value

    @property
    def radius(self):
        """Q-radius used to define the punch size."""
        if self._radius is None:
            self._radius = float(self.get_parameter('radius'))
        return self._radius

    @radius.setter
    def radius(self, value):
        self._radius = value

    @property
    def baseline_weight(self):
        """Relative weight of frames above the transmission baseline.

        Bragg peaks only add counts to the background, so by default
        (:data:`BASELINE_WEIGHT`) the frames above the fitted baseline
        count for less than those below it. A value of 1.0 gives a
        symmetric fit, which is appropriate when the background is
        free of Bragg contamination and varies sharply with rotation.
        """
        if self._baseline_weight is None:
            value = self.get_parameter('baseline_weight')
            if value in (None, ''):
                value = BASELINE_WEIGHT
            self._baseline_weight = float(value)
        return self._baseline_weight

    @baseline_weight.setter
    def baseline_weight(self, value):
        self._baseline_weight = float(value)

    @property
    def mask_parameters(self):
        """Thresholds and convolution sizes used to prepare 3D masks."""
        if self._mask_parameters is None:
            self._mask_parameters = {
                'mask_t1': float(self.get_parameter('mask_t1')),
                'mask_h1': int(self.get_parameter('mask_h1')),
                'mask_t2': float(self.get_parameter('mask_t2')),
                'mask_h2': int(self.get_parameter('mask_h2')),
            }
        return self._mask_parameters

    @mask_parameters.setter
    def mask_parameters(self, value):
        self._mask_parameters = dict(value) if value is not None else None

    @property
    def maximum(self):
        """The maximum of the data array.

        This value is used to scale the data if normalization is not
        specified.  It is also used to calculate the sample
        transmission.
        """
        if self._maximum is None:
            if self.data is not None and 'maximum' in self.data.attrs:
                self._maximum = self.data.attrs['maximum']
        return self._maximum

    @maximum.setter
    def maximum(self, value):
        self._maximum = value

    @property
    def concurrent(self):
        """True if the data are to be reduced in parallel.

        The default is `False` unless the 'concurrent' parameter is set
        in the server settings.  If `True`, then the data are reduced in
        parallel using multiple processes spawned using the
        `multiprocessing` module.  If `the parameter is set to `False`,
        then the data are reduced sequentially.  If the parameter is set
        to any other value, then it is interpreted as the type of
        multiprocessing context to use.  Possible values are 'fork',
        'spawn', and 'forkserver'.
        """
        if self._concurrent is None:
            if ('concurrent' in self.server_settings and
                    self.server_settings['concurrent']):
                value = self.server_settings['concurrent']
                if value in ['True', 'true', 'Yes', 'yes', 'Y', 'y']:
                    self._concurrent = 'spawn'
                elif value in ['False', 'false', 'No', 'no', 'N', 'n']:
                    self._concurrent = False
                else:
                    self._concurrent = value
            else:
                self._concurrent = False
        return self._concurrent

    @property
    def cctw(self):
        """Return the command for the CCTW transform.

        The command is retrieved from the server settings if specified;
        otherwise, a default value of 'cctw' is used.
        """

        if self._cctw is None:
            if ('cctw' in self.server_settings and
                    self.server_settings['cctw']):
                self._cctw = self.server_settings['cctw']
            else:
                self._cctw = 'cctw'
        return self._cctw

    def complete(self, task):
        """True if the task for this entry in the wrapper file is done."""
        target = self.scan_entry
        if target is None:
            return False
        if 'nxworkflow' in target:
            return task in target['nxworkflow']
        return task in target

    def all_complete(self, task):
        """True if the task for all entries in this wrapper file are done."""
        for entry in self.entries:
            entry_target = self._get_entry_target(entry)
            if 'nxworkflow' in entry_target:
                if task not in entry_target['nxworkflow']:
                    return False
            elif task not in entry_target:
                return False
        return True

    def not_processed(self, task):
        """True if the NXprocess group for this task has not been created.

        This is used to prevent existing analyses from being
        overwritten, unless `overwrite` is set to True.
        """
        target = self.scan_entry
        if target is None or self.overwrite:
            return True
        if 'nxworkflow' in target:
            return task not in target['nxworkflow']
        return task not in target

    @property
    def oriented(self):
        """True if an orientation matrix has been determined."""
        return ('instrument' in self.entry and
                'detector' in self.entry['instrument'] and
                'orientation_matrix' in self.entry['instrument/detector'])

    def start_progress(self, start, stop):
        """Initialize a counter to monitor progress completing a task.

        Parameters
        ----------
        start : int
            Start value of the counter.
        stop : int
            Stop value of the counter.

        Returns
        -------
        float
            Timer value for calculating the completion time.
        """
        self._start = start
        self._prog_stop = stop
        self._prog_high = start
        if self.gui:
            self._step = (stop - start) / 100
            self._value = int(start)
            self.start.emit((0, 100))
        self.stopped = False
        return timeit.default_timer()

    def update_progress(self, i):
        """Update the progress counter."""
        if self.gui:
            _value = int(i/self._step)
            if _value > self._value:
                self.update.emit(_value)
                self._value = _value
        elif self.monitor_progress and sys.stdout.isatty():
            if i <= self._prog_high:
                return
            self._prog_high = i
            total = self._prog_stop - self._start
            n = len(str(self._prog_stop))
            bar_width = min(
                40, max(10, shutil.get_terminal_size().columns - 2*n - 8))
            filled = int(bar_width * (i - self._start) / max(total, 1))
            bar = '#' * filled + '.' * (bar_width - filled)
            print(f"\r[{bar}] {i:{n}d} / {self._prog_stop}", end='',
                  flush=True)

    def stop_progress(self):
        """Stop the progress counter and return the timer value."""
        if self.monitor_progress and sys.stdout.isatty():
            print('')
        self.stopped = True
        return timeit.default_timer()

    @property
    def stopped(self):
        """True if the progress counter has stopped."""
        return self._stopped

    @stopped.setter
    def stopped(self, value):
        self._stopped = value

    @property
    def process_count(self):
        """Number of CPUs to be used in concurrent tasks."""
        if self._process_count is None:
            try:
                self._process_count = max(
                    int(os.environ['NXREDUCE_PROCESSES']), 1)
                return self._process_count
            except (KeyError, ValueError):
                pass
            try:
                pc = len(os.sched_getaffinity(0))
            except AttributeError:
                pc = os.cpu_count()
            if pc > 8:
                self._process_count = pc // 2
            else:
                self._process_count = 4
        return self._process_count

    def record(self, task, **kwargs):
        """Record the completion of a task in the current entry.

        A NXprocess group is created to record the results of the task,
        along with the reduction parameters.

        Parameters
        ----------
        task : str
            Name of the task.
        kwargs : dict
            Parameters used in the task.
        """
        process = kwargs.pop('process', task)
        parameters = '\n'.join(
            [f"{k.replace('_', ' ').capitalize()}: {v}"
             for (k, v) in kwargs.items()])
        note = NXnote(process, (f"Current machine: {platform.node()}\n" +
                                f"Current directory: {self.directory}\n" +
                                parameters))
        with self:
            target = self._get_reduce_target()
            if 'nxworkflow' not in target:
                target['nxworkflow'] = NXcollection()
                workflow = target['nxworkflow']
                existing = [name for name, item in target.entries.items()
                            if isinstance(item, NXprocess)
                            and 'program' in item]
                for name in existing:
                    target.move(name, workflow)
            else:
                workflow = target['nxworkflow']
            if process in workflow:
                del workflow[process]
            workflow[process] = NXprocess(
                program=f'{process}',
                sequence_index=len(workflow.NXprocess) + 1,
                version='nxrefine v' + __version__, note=note)
            if task in self.queue_time:
                workflow[process]['queue_time'] = (
                    self.queue_time[task].isoformat())
            if task in self.start_time:
                workflow[process]['start_time'] = (
                    self.start_time[task].isoformat())
            workflow[process]['end_time'] = datetime.datetime.now().isoformat()
            workflow[process]['pid'] = os.getpid()
            workflow[process]['parameters'] = NXparameters()
            for key in [k for k in kwargs if k in self.default]:
                workflow[process]['parameters'][key] = kwargs[key]

    def record_start(self, task):
        """Record that a task has started in the database """
        self.register_with_parent()
        try:
            self.db.start_task(self.wrapper_file, task, self.entry_name,
                               subentry=self.subentry_name)
            self.start_time[task] = datetime.datetime.now()
            self.timer[task] = timeit.default_timer()
            self.log(f"{self.name}: '{task}' started")
        except Exception as error:
            self.log(str(error))

    def record_end(self, task):
        """Record that a task has ended in the database """
        try:
            self.db.end_task(self.wrapper_file, task, self.entry_name,
                             subentry=self.subentry_name)
            elapsed_time = timeit.default_timer() - self.timer[task]
            self.log(
                f"{self.name}: '{task}' complete ({elapsed_time:g} seconds)")
        except Exception as error:
            self.log(str(error))
        self.update_catalog()

    def record_fail(self, task):
        """Record that a task has failed in the database """
        try:
            self.db.fail_task(self.wrapper_file, task, self.entry_name,
                              subentry=self.subentry_name)
            elapsed_time = timeit.default_timer() - self.timer[task]
            self.log(f"'{task}' failed ({elapsed_time:g} seconds)")
        except Exception as error:
            self.log(str(error))
        self.update_catalog()

    def update_catalog(self):
        """Refresh the row of this scan file in the catalog.

        Nothing is done if the catalog has not been built. A failure to
        update the catalog is logged and never stops the workflow.
        """
        try:
            catalog = NXCatalog.find()
            if catalog is not None:
                catalog.update_file(self.wrapper_file)
        except Exception as error:
            self.log(f"Catalog not updated: {error}")

    def nxload(self):
        """Perform nxload operation in the workflow.

        This checks for the presence of raw data files and, on some
        beamlines, loads them if necessary.
        """
        if not self.raw_data_exists() or self.overwrite:
            self.record_start('nxload')
            try:
                status = self.beamline.load_data(overwrite=self.overwrite)
                if status:
                    self.log("Raw data file loaded")
                    self.record('nxload', logs='Loaded')
                    self.record_end('nxload')
                else:
                    self.log("Raw data file not loaded")
                    self.record_fail('nxload')
            except Exception as error:
                self.log(str(error))
                self.record_fail('nxload')
                raise
        else:
            self.log("Raw data file already exists")

    def nxlink(self):
        """Perform nxlink operation in the workflow.

        This reads external metadata from the beamline into the current
        entry.
        """
        if self.not_processed('nxlink') and self.link:
            if not self.raw_data_exists():
                self.log("Data file not available")
                return
            self.record_start('nxlink')
            try:
                self.link_data()
                self.log("Entry linked to raw data")
                try:
                    self.beamline.read_logs()
                    self.log("Scan logs imported")
                    if 'monitor' in self.entry:
                        self.consolidate(self.entry['monitor'])
                    self.record('nxlink', logs='Transferred')
                    self.record_end('nxlink')
                except NeXusError as error:
                    self.log(str(error))
                    self.record_fail('nxlink')
            except Exception as error:
                self.log(str(error))
                self.record_fail('nxlink')
                raise
        elif self.link:
            self.log("Data already linked")

    def link_ready(self, quiet_seconds=30):
        """Check whether this entry is ready for the workflow to start.

        The scan is first registered with its parent if necessary, which
        is the only change made to any file. The entry is ready if the
        parent holds an orientation matrix for it and the transform grid,
        the raw data file is complete and has not been modified recently,
        and the beamline log files can be read by nxlink.

        Parameters
        ----------
        quiet_seconds : float, optional
            Minimum time since the last modification of the raw data and
            log files, by default 30.

        Returns
        -------
        tuple of (bool, list of tuple of (str, str))
            Whether the entry is ready and, if it is not, the reasons as
            (kind, message) pairs. The kind is 'data' if the entry is
            waiting for raw data or log files, which will arrive without
            intervention, and 'parent' if it is waiting for the parent
            file to be set up.

        Raises
        ------
        NeXusError
            If the scan file is missing or unreadable, does not contain
            the entry, or the entry is not linked to raw data. The scan
            file is expected to be created before the raw data.
        """
        if not self.wrapper_file.is_file():
            raise NeXusError(f"'{self.wrapper_file.name}' does not exist")
        try:
            if self.entry_name not in self.root:
                raise NeXusError(f"'{self.entry_name}' not in "
                                 f"'{self.wrapper_file.name}'")
            raw_file = self.raw_file
            raw_path = self.raw_path
            frames = None
            try:
                frames = self.entry['data'].nxaxes[0].shape[0]
            except Exception:
                pass
        except NeXusError:
            raise
        except Exception as error:
            raise NeXusError(f"Cannot read entry '{self.entry_name}' in "
                             f"'{self.wrapper_file.name}': {error}")
        reasons = []
        self.register_with_parent()
        if self.parent is None:
            reasons.append(('parent', "parent file not found"))
        else:
            if not self.parent.has_orientation(self.entry_name):
                reasons.append(
                    ('parent', f"no orientation matrix for "
                               f"{self.entry_name} in {self.parent.name}"))
            if not self.parent.has_transform_grid():
                reasons.append(
                    ('parent', f"no transform grid in {self.parent.name}"))
        reasons.extend(
            ('data', reason) for reason in
            self._raw_reasons(raw_file, raw_path, frames, quiet_seconds))
        logs_ready, log_reasons = self.beamline.logs_ready(
            frames=frames, quiet_seconds=quiet_seconds)
        if not logs_ready:
            reasons.extend(('data', reason) for reason in log_reasons)
        return not reasons, reasons

    def _raw_reasons(self, raw_file, raw_path, frames, quiet_seconds):
        """Return reasons why the raw data file is not ready, if any."""
        if not raw_file.is_file():
            return [f"{raw_file.name} not available"]
        try:
            with h5.File(raw_file, 'r') as f:
                raw_frames = f[raw_path].shape[0]
        except Exception as error:
            return [f"cannot read {raw_file.name}: {error}"]
        reasons = []
        if frames is not None and raw_frames != frames:
            reasons.append(f"{raw_file.name} has {raw_frames} frames "
                           f"instead of {frames}")
        age = time.time() - raw_file.stat().st_mtime
        if age < quiet_seconds:
            reasons.append(f"{raw_file.name} modified {age:.0f} s ago")
        return reasons

    def link_data(self):
        """
        Link raw data to the NeXus data group.

        The data is linked in the 'data' group of the entry and the
        frame number axis is created. If the frame number axis already
        exists but has the wrong length, it is replaced.

        If the frame time axis does not exist, it is created with a
        default value of 0.1 seconds per frame.

        The frame time axis is always linked to the frame number axis.

        The data group is given the axes of frame number, y pixel, and x
        pixel.

        If no raw data is available, a message is logged.
        """
        if self.field:
            with self:
                frames = np.arange(self.shape[0], dtype=np.int32)
                if 'instrument/detector/frame_time' in self.entry:
                    frame_time = self.entry['instrument/detector/frame_time']
                else:
                    frame_time = 0.1
                if 'data' not in self.entry:
                    self.entry['data'] = NXdata()
                    self.entry['data/x_pixel'] = np.arange(
                        self.shape[2], dtype=np.int32)
                    self.entry['data/y_pixel'] = np.arange(
                        self.shape[1], dtype=np.int32)
                    self.entry['data/frame_number'] = frames
                    self.entry['data/frame_time'] = frame_time * frames
                    self.entry['data/frame_time'].attrs['units'] = 's'
                    raw_file = self.raw_file.relative_to(
                        self.wrapper_file.parent)
                    self.entry['data/data'] = NXlink(self.raw_path, raw_file)
                    self.data.nxsignal = self.entry['data/data']
                    self.log(
                        'Data group created and linked to external data')
                else:
                    if self.entry['data/frame_number'].shape != self.shape[0]:
                        del self.entry['data/frame_number']
                        self.entry['data/frame_number'] = frames
                        if 'frame_time' in self.data:
                            del self.entry['data/frame_time']
                        self.log("Fixed frame number axis")
                    if 'data/frame_time' not in self.entry:
                        self.entry['data/frame_time'] = frame_time * frames
                        self.entry['data/frame_time'].attrs['units'] = 's'
                self.data.nxaxes = [self.entry['data/frame_number'],
                                             self.entry['data/y_pixel'],
                                             self.entry['data/x_pixel']]
        else:
            self.log("No raw data loaded")

    def nxmax(self):
        """Find the maximum counts in the data."""
        if self.not_processed('nxmax') and self.maxcount:
            if not self.raw_data_exists():
                self.log("Data file not available")
                return
            self.record_start('nxmax')
            try:
                self.ensure_transmission_q()
                result = self.find_maximum()
                if self.gui:
                    if result:
                        self.result.emit(result)
                    self.stop.emit()
                else:
                    self.write_maximum()
                    self.write_parameters(first=self.first, last=self.last)
                    self.record('nxmax', maximum=self.maximum,
                                first_frame=self.first, last_frame=self.last,
                                qmin=self.qmin, qmax=self.qmax)
                    self.record_end('nxmax')
            except Exception as error:
                self.log(str(error))
                self.record_fail('nxmax')
                raise
        elif self.maxcount:
            self.log("Maximum counts already found")

    def find_maximum(self):
        """
        Find the maximum counts in the data.

        This method reads the data file in chunks of a specified size
        (default is 50 frames) and finds the maximum counts in each
        chunk. The chunk with the maximum counts is kept and the process
        is repeated until the maximum counts are found or the end of the
        file is reached. The maximum counts are then written to the
        'maximum' field of the 'data' group in the entry.

        The per-frame background (`partial_frames`) is the sum of the
        counts in a subsample of the pixels in the annulus between
        `qmin` and `qmax`, with the counts in each pixel capped at
        :data:`PARTIAL_CAP` and the sum rescaled to the full annulus.
        Capping limits the contribution of Bragg peaks without a
        threshold that would jump between integer counts, since most
        background pixels have only 0-2 counts. The method, cap and Q
        range that were used are stored as attributes of
        `partial_frames`.

        If the gui flag is set, the result is emitted as a signal.

        A message is logged to indicate that the maximum counts have been
        found.
        """
        self.log("Finding maximum counts")

        chunk_size = self.field.chunks[0]
        if chunk_size < 20:
            chunk_size = 50
        pixel_mask = self.pixel_mask
        with self.field.nxfile:
            data = self.field.nxfile[self.raw_path]
            pixel_max = np.zeros((self.shape[1], self.shape[2]))
            v = data[0:10, :, :]
            for i in range(10):
                pixel_max = np.maximum(v[i, :, :], pixel_max)
            pixel_mean = v.sum(0) / 10.
            mask = np.zeros((self.shape[1], self.shape[2]), dtype=np.int8)
            mask[np.where(pixel_max == pixel_mean)] = 1
            mask[np.where(pixel_mean < 100)] = 0
            pixel_mask = pixel_mask | mask

        transmission_mask = self.transmission_coordinates()
        annulus_flat = annulus_indices(pixel_mask, transmission_mask)
        n_annulus = annulus_flat.size
        if n_annulus == 0:
            raise NeXusError("No pixels in the transmission annulus; "
                             "check qmin and qmax")
        stride = max(1, n_annulus // 50000)
        sub_idx = annulus_flat[::stride]
        scale = n_annulus / sub_idx.size
        cap = PARTIAL_CAP

        fsum = np.zeros(self.nframes, dtype=np.float64)
        psum = np.zeros(self.nframes, dtype=np.float64)
        maximum = 0.0
        vsum = None
        tic = self.start_progress(self.first, self.last)

        if self.concurrent:
            # --- Concurrent branch ---
            from nxrefine.nxutils import NXExecutor, as_completed
            # Use a larger chunk for workers to amortise IPC overhead,
            # especially when the stored HDF5 chunk size is 1 frame.
            worker_chunk_size = max(chunk_size, 100)
            with NXExecutor(max_workers=self.process_count,
                            mp_context=self.concurrent) as executor:
                futures = []
                for i in range(self.first, self.last, worker_chunk_size):
                    k = min(i + worker_chunk_size, self.last)
                    futures.append(executor.submit(
                        find_maximum_chunk,
                        self.field.nxfilename, self.field.nxfilepath,
                        i, i, k,
                        pixel_mask, transmission_mask,
                        sub_idx, cap, scale))
                for future in as_completed(futures):
                    chunk_i, lv, lf, lp, lmax = future.result()
                    vsum = lv if vsum is None else vsum + lv
                    n = lf.shape[0]
                    fsum[chunk_i:chunk_i + n] = lf
                    psum[chunk_i:chunk_i + n] = lp
                    if lmax > maximum:
                        maximum = lmax
                    self.update_progress(chunk_i)
                    futures.remove(future)
        else:
            # --- Sequential branch ---
            with self.field.nxfile:
                data = self.field.nxfile[self.raw_path]
                for i in range(self.first, self.last, chunk_size):
                    if self.stopped:
                        return None
                    self.update_progress(i)
                    try:
                        v_raw = data[i:i+chunk_size, :, :]
                    except IndexError:
                        pass
                    vsum = (v_raw.sum(0, dtype=np.float64) if vsum is None
                            else vsum + v_raw.sum(0))
                    vflat = v_raw.reshape(v_raw.shape[0], -1)
                    sub_vals = vflat[:, sub_idx]
                    psum[i:i+chunk_size] = capped_sum(sub_vals, cap, scale)
                    v = np.ma.masked_array(v_raw)
                    v.mask = pixel_mask
                    fsum[i:i+chunk_size] = v.sum((1, 2))
                    v.mask = pixel_mask | transmission_mask
                    if maximum < v.max():
                        maximum = v.max()
                    del v, v_raw, vflat, sub_vals

        self.pixel_mask = pixel_mask
        vsum = np.ma.masked_array(vsum, mask=pixel_mask)
        self.maximum = maximum
        self.summed_data = NXfield(vsum, name='summed_data')
        self.summed_frames = NXfield(fsum, name='summed_frames')
        self.partial_frames = NXfield(psum, name='partial_frames')
        self.partial_frames.attrs['method'] = PARTIAL_METHOD
        self.partial_frames.attrs['cap'] = cap
        if self.qmin is not None:
            self.partial_frames.attrs['qmin'] = float(self.qmin)
        if self.qmax is not None:
            self.partial_frames.attrs['qmax'] = float(self.qmax)
        toc = self.stop_progress()
        self.log(f"Maximum counts: {maximum} ({(toc-tic):g} seconds)")
        return NXcollection(NXfield(maximum, name='maximum'),
                            self.summed_data, self.summed_frames,
                            self.partial_frames)

    def write_maximum(self, set_reference=None):
        """
        Write the maximum counts and the summed data to the file.

        If the scan has a parent, the median of the first entry's
        transmission may also be saved as the parent's reference for
        normalizing the transmissions of different scans; see
        :meth:`update_reference` for the meaning of `set_reference`.

        Outputs are grouped under a `frame_sums` NXcollection on the
        target group: `summed_data`, `summed_frames` (with the
        `partial_frames` child field), `radial_sum`, and `transmission`.
        Any legacy siblings at the target level are removed so re-running
        `nxmax` on a pre-refactor file leaves a clean structure.

        After writing the data, the parameters that were used to select
        the frames are cleared from the 'peaks' group.
        """
        transmission = self.calculate_transmission()
        with self:
            self.data.attrs['maximum'] = self.maximum
            self.data.attrs['first'] = self.first
            self.data.attrs['last'] = self.last
            self.entry['instrument/detector/pixel_mask'] = self.pixel_mask
            target = self._get_reduce_target()
            if 'frame_sums' in target:
                del target['frame_sums']
            target['frame_sums'] = NXcollection()
            frame_sums = target['frame_sums']
            frame_sums['summed_data'] = NXdata(self.summed_data,
                                               self.data.nxaxes[-2:])
            frame_sums['summed_frames'] = NXdata(self.summed_frames,
                                                 self.data.nxaxes[0])
            frame_sums['summed_frames/partial_frames'] = self.partial_frames
            self.calculate_radial_sums()
            frame_sums['transmission'] = transmission
            for legacy in ('summed_data', 'summed_frames', 'radial_sum'):
                if legacy in target:
                    del target[legacy]
        self.consolidate([frame_sums[name] for name in
                          ('summed_data', 'summed_frames',
                           'radial_sum', 'transmission')
                          if name in frame_sums])
        self.update_reference(transmission, set_reference)
        self.clear_parameters(['first', 'last'])

    def update_reference(self, transmission, set_reference=None):
        """Set or refresh the parent's reference for transmissions.

        The reference level is the median stored with the first entry's
        transmission, so only the first entry of a scan can define it.

        Parameters
        ----------
        transmission : NXdata
            Transmission calculated by :meth:`calculate_transmission`.
        set_reference : bool, optional
            If True, this scan replaces any existing reference. If None,
            it becomes the reference only if there is none. If False, it
            does not become the reference, but the level is still
            refreshed if it already is.
        """
        if not self.parent or not self.is_first_entry():
            return
        signal = transmission.nxsignal
        median = self._transmission_median(signal)
        if median is None:
            return
        median_monitor = self._transmission_attr(signal, 'median_monitor')
        scan = self.wrapper_file.stem
        if set_reference is False:
            reference = self.parent.reference
            if reference is None or reference['reference_scan'] != scan:
                return
        if self.parent.claim_reference(
                scan, median, self.reference_monitor, self.norm,
                level_monitor=median_monitor, method=PARTIAL_METHOD,
                force=bool(set_reference)):
            self.log(f"Reference level for transmissions: {median:g}")

    def write_transmission(self, set_reference=None):
        """
        Write the transmission calculated from the stored partial frames.

        Only ``frame_sums/transmission`` is replaced. The summed data,
        summed frames, partial frames and radial sum, and the maximum,
        are left as they are, so this does not need the raw data to be
        read again. It is used when a setting that only affects the
        transmission, such as :attr:`baseline_weight`, has changed.

        Parameters
        ----------
        set_reference : bool, optional
            Whether this scan becomes the parent's reference; see
            :meth:`update_reference`.

        Raises
        ------
        NeXusError
            If the partial frames have not been saved in the file.
        """
        transmission = self.calculate_transmission()
        with self:
            target = self._get_reduce_target()
            if 'frame_sums' not in target:
                target['frame_sums'] = NXcollection()
            frame_sums = target['frame_sums']
            if 'transmission' in frame_sums:
                del frame_sums['transmission']
            frame_sums['transmission'] = transmission
        self.consolidate([frame_sums['transmission']])
        self.update_reference(transmission, set_reference)

    def calculate_radial_sums(self):
        """
        Calculate the radial sum of the data using pyFAI.

        This takes the two-dimensional data, masks the pixels that are
        outside the detector, and integrates the remaining data over
        the azimuthal angle. The resulting one-dimensional data is
        stored in a new 'radial_sum' group, which includes the
        intensity, polar angle, and scattering vector.

        The detector mask is used to remove pixels that are not part
        of the detector. The pyFAI radial sum includes the solid angle
        correction, and the polarization factor is also applied.
        """
        try:
            from pyFAI.integrator.azimuthal import AzimuthalIntegrator
            parameters = (
                self.entry['instrument/calibration/refinement/parameters'])
            ai = AzimuthalIntegrator(
                dist=parameters['Distance'].nxvalue,
                detector=parameters['Detector'].nxvalue,
                poni1=parameters['Poni1'].nxvalue,
                poni2=parameters['Poni2'].nxvalue,
                rot1=parameters['Rot1'].nxvalue,
                rot2=parameters['Rot2'].nxvalue,
                rot3=parameters['Rot3'].nxvalue,
                pixel1=parameters['PixelSize1'].nxvalue,
                pixel2=parameters['PixelSize2'].nxvalue,
                wavelength=parameters['Wavelength'].nxvalue)
            polarization = ai.polarization(factor=self.polarization)
            counts = (self.summed_data.nxvalue.filled(fill_value=0)
                      / polarization)
            polar_angle, intensity = ai.integrate1d(
                counts, 2048, unit='2th_deg', mask=self.pixel_mask,
                correctSolidAngle=True, method=('no', 'histogram', 'cython'))
            Q = (4 * np.pi * np.sin(np.radians(polar_angle) / 2.0)
                 / (ai.wavelength * 1e10))
            with self:
                target = self._get_reduce_target()
                if 'frame_sums' not in target:
                    target['frame_sums'] = NXcollection()
                frame_sums = target['frame_sums']
                if 'radial_sum' in frame_sums:
                    del frame_sums['radial_sum']
                frame_sums['radial_sum'] = NXdata(
                    NXfield(intensity, name='radial_sum'),
                    NXfield(polar_angle, name='polar_angle', units='degrees'),
                    Q=NXfield(Q, name='Q', units='Ang-1'))
                if 'polarization' in self.entry['instrument/detector']:
                    del self.entry['instrument/detector/polarization']
                self.entry['instrument/detector/polarization'] = polarization
        except Exception as error:
            self.log("Unable to create radial sum")
            self.log(str(error))
            return None

    @staticmethod
    def _find_transmission(group):
        """Return the per-frame transmission field in a group, or None.

        Consolidated transmissions in a parent file have an additional
        scan dimension, so only one-dimensional fields are accepted.
        """
        if group is None:
            return None
        for path in ('frame_sums/transmission',
                     'instrument/sample/transmission'):
            if path in group:
                signal = group[path].nxsignal
                if signal is not None and len(signal.shape) == 1:
                    return signal
        return None

    @staticmethod
    def _transmission_attr(signal, name):
        """Return an attribute stored with a transmission field, or None."""
        if signal is None or name not in signal.attrs:
            return None
        value = signal.attrs[name]
        return getattr(value, 'nxvalue', value)

    @staticmethod
    def _transmission_median(signal):
        """Return the median stored with a transmission field, or None."""
        median = NXReduce._transmission_attr(signal, 'median')
        return None if median is None else float(median)

    @property
    def reference_monitor(self):
        """Name of the monitor recorded with a reference ('none' if off)."""
        return self.monitor.strip() if self.use_monitor else 'none'

    def get_reference_level(self):
        """Return the parent's reference level, if it can be applied.

        The reference is the median of the first entry of the reference
        scan's transmission baseline, which is set by :meth:`nxmax` or
        the Find Maximum dialog. Two levels are stored, one for the
        baseline and one for the baseline divided by the monitor, and
        the one matching the use of the monitor is returned. The
        reference is not used if there is no parent, no reference has
        been set, the reference scan is no longer one of the parent's
        scans, it was calculated with a different method, or, when the
        monitor is used, with a different monitor or normalization.

        Returns
        -------
        float or None
            The reference level, or None if there is no valid reference.
        """
        if not self.parent:
            return None
        reference = self.parent.reference
        if reference is None:
            return None
        if reference['reference_scan'] not in self.parent.scans:
            self.log(f"Reference scan '{reference['reference_scan']}' "
                     "is not in the parent; ignoring the reference")
            return None
        if reference.get('reference_method') != PARTIAL_METHOD:
            self.log("Reference was calculated with a different method; "
                     "rerun nxmax on the reference scan")
            return None
        if not self.use_monitor:
            return reference['reference_level']
        if (str(reference.get('reference_monitor', '')).lower()
                != self.reference_monitor.lower()
                or not np.isclose(reference.get('reference_norm', 0.0),
                                  self.norm)
                or 'reference_level_monitor' not in reference):
            self.log("Reference was calculated with a different monitor "
                     "normalization; ignoring the reference")
            return None
        return reference['reference_level_monitor']

    def get_sample_transmission(self):
        """Estimated sample transmission as a per-frame array.

        The baseline stored in the transmission, in counts, is divided
        by the monitor if the monitor is used. It is then divided by the
        reference level of the parent if there is a valid one (see
        :meth:`get_reference_level`), so that all entries of all scans
        are on the same scale. Otherwise, the first entry of a scan has
        a median of 1.0 and the other entries are scaled to the first
        entry of the same scan.

        A transmission without the ``method`` attribute of the current
        method is returned with a median of 1.0 for the first entry and
        scaled to it for the other entries.
        """
        signal = self._find_transmission(self.scan_entry)
        if signal is None:
            signal = self._find_transmission(self.entry)
        if signal is None and self.parent:
            signal = self._find_transmission(self.parent_entry)
        if signal is None:
            return np.ones(shape=(self.nframes,), dtype=np.float32)
        values = np.array(signal.nxvalue, dtype=float)
        median = self._transmission_median(signal)
        if median is None:
            return values
        first_signal = None
        if not self.is_first_entry():
            first_signal = self._find_transmission(
                self._get_entry_target(self.entries[0]))
        if self._transmission_attr(signal, 'method') != PARTIAL_METHOD:
            first_median = self._transmission_median(first_signal)
            if first_median is not None:
                values *= median / first_median
            return values
        counts = values * median
        level_name = 'median'
        if self.use_monitor:
            counts = counts / self.read_monitor()
            level_name = 'median_monitor'
        level = float(np.median(counts))
        divisor = self.get_reference_level()
        if divisor is None and first_signal is not None:
            divisor = self._transmission_attr(first_signal, level_name)
        if divisor is None:
            divisor = level
        return counts / float(divisor)

    def calculate_transmission(self):
        """Calculate the sample transmission baseline.

        ``partial_frames`` is the per-frame background calculated by
        :meth:`find_maximum`. Bragg peaks only add counts to it, so the
        baseline is fitted with :func:`~nxrefine.nxutils.robust_baseline`,
        a spline with knots every :data:`BASELINE_KNOT_FRAMES` frames
        that is robust to positive outliers. The frames above the
        baseline are weighted by :attr:`baseline_weight`. Only the
        frames in ``[first, last)`` are fitted, and the values outside
        are held at the edge values.

        The fit does not use the monitor, so the result is independent
        of the monitor settings. The monitor is applied when the
        normalization is calculated (see
        :meth:`get_sample_transmission`). The baseline is rescaled to a
        median of 1.0, and the medians are stored as attributes of the
        transmission signal: ``median`` for the baseline, and
        ``median_monitor`` for the baseline divided by the monitor if
        the monitor is used. The ``method`` attribute of
        ``partial_frames`` is copied to the transmission signal.

        Returns
        -------
        NXdata
            Calculated transmission values with frame number as the
            x-axis.
        """
        if self.partial_frames is None:
            target = self.scan_entry or self.entry
            if ('frame_sums/summed_frames/partial_frames' in target):
                partial = target['frame_sums/summed_frames/partial_frames']
            elif ('summed_frames' in target
                    and 'partial_frames' in target['summed_frames']):
                partial = target['summed_frames/partial_frames']
            else:
                raise NeXusError('Partial frames not available')
        else:
            partial = self.partial_frames
        y = np.array(partial.nxvalue, dtype=np.float64)
        first = max(self.first, 0)
        last = min(self.last, self.nframes)
        baseline = np.empty(self.nframes, dtype=np.float64)
        baseline[first:last] = robust_baseline(
            y[first:last], BASELINE_KNOT_FRAMES,
            upper_weight=self.baseline_weight)
        baseline[:first] = baseline[first]
        baseline[last:] = baseline[last - 1]
        median = float(np.median(baseline))
        if median <= 0:
            raise NeXusError('Unable to determine the transmission baseline')
        transmission = NXfield(baseline / median, name='transmission',
                               long_name='Sample Transmission')
        transmission.attrs['median'] = median
        transmission.attrs['baseline_weight'] = self.baseline_weight
        if self.use_monitor:
            transmission.attrs['median_monitor'] = float(
                np.median(baseline / self.read_monitor()))
        if 'method' in partial.attrs:
            method = partial.attrs['method']
            transmission.attrs['method'] = str(
                getattr(method, 'nxvalue', method))
        frames = NXfield(np.arange(self.nframes), name='nframes',
                         long_title='Frame No.')
        return NXdata(transmission, frames, title='Sample Transmission')

    def _auto_transmission_q(self):
        """Derive qmin and qmax from this instance's detector geometry.

        Thin wrapper over :func:`auto_transmission_q`; see that
        function for the calculation and the geometry it requires.
        """
        return auto_transmission_q(self.refine, self.shape)

    def ensure_transmission_q(self):
        """Populate and persist qmin/qmax.

        Any value missing or blank in the parent's ``nxscans/settings``
        group is derived from detector geometry via
        :meth:`_auto_transmission_q`. The current values are then
        written to the parent file's ``nxscans/settings`` (or the local
        wrapper's ``/entry/nxreduce`` if no parent exists) so the
        run-time qmin/qmax are visible to other tools (Edit Parameters
        dialog, PDF taper, CLI). A no-op only when both values are
        ``None`` and the geometry needed to derive them is unavailable.
        The ``settings.ini`` layer is not consulted for these
        parameters.
        """
        qmin_set = self.get_parameter('qmin')
        qmax_set = self.get_parameter('qmax')
        if qmin_set in (None, '') or qmax_set in (None, ''):
            q_min, q_max = self._auto_transmission_q()
            if q_min is None:
                return
            if qmin_set in (None, ''):
                self.qmin = q_min
            if qmax_set in (None, ''):
                self.qmax = q_max
        self.write_parameters(qmin=self.qmin, qmax=self.qmax)
        self._mark_wrapper_nxreduce_deprecated()

    def _mark_wrapper_nxreduce_deprecated(self):
        """Tag the wrapper's legacy /entry/nxreduce group as deprecated.

        When a parent file is configured, reduction parameters are read
        from the parent's ``/entry/nxscans/settings`` and writes go to
        the parent (see :meth:`get_parameter` and
        :meth:`write_parameters`); the wrapper's ``/entry/nxreduce``
        group is retained for backward compatibility but is no longer
        consulted. Set a ``deprecated`` attribute on the group so
        tooling (e.g. NeXpy) can surface it. Idempotent — only writes
        the attribute the first time.
        """
        if not self.parent:
            return
        if 'entry/nxreduce' not in self.root:
            return
        if 'deprecated' in self.root['entry/nxreduce'].attrs:
            return
        with self:
            self.root['entry/nxreduce'].attrs['deprecated'] = (
                "Reduction settings are now read from and written to "
                "the parent file's /entry/nxscans/settings; this group "
                "is retained for backward compatibility but is no "
                "longer consulted.")

    def transmission_coordinates(self):
        """
        Generate a mask array for excluding pixels outside of the
        specified transmission coordinate range.

        Parameters
        ----------
        None

        Returns
        -------
        array-like
            A 2D boolean mask array with the same shape as the data. The
            mask is True for pixels with transmission coordinates
            outside of the specified range and False otherwise.
        """
        refine = self.refine
        min_radius = (self.qmin * refine.wavelength * refine.distance
                      / (2 * np.pi * refine.pixel_size))
        max_radius = (self.qmax * refine.wavelength * refine.distance
                      / (2 * np.pi * refine.pixel_size))
        x = np.arange(self.shape[2])
        y = np.arange(self.shape[1])
        min_mask = ((x[np.newaxis, :]-refine.xc)**2
                    + (y[:, np.newaxis]-refine.yc)**2 < min_radius**2)
        max_mask = ((x[np.newaxis, :]-refine.xc)**2
                    + (y[:, np.newaxis]-refine.yc)**2 > max_radius**2)
        return min_mask | max_mask

    def read_monitor(self):
        """
        Reads the monitor signal from the beamline.

        This function attempts to read the monitor signal using the
        beamline's read_monitor method. If an exception occurs, it
        returns an array of ones with a shape corresponding to the
        number of frames. The result is cached on the NXReduce instance
        and reused on subsequent calls; the cache is invalidated when
        the ``monitor`` or ``norm`` setter is invoked.

        If the monitor has been switched off (see :attr:`use_monitor`),
        an array of ones is returned without consulting the beamline.

        Returns
        -------
        ndarray
            The monitor signal as a numpy array, or an array of ones if
            the monitor is switched off or reading it fails.
        """

        if self._monitor_signal is None:
            if not self.use_monitor:
                self._monitor_signal = np.ones(
                    shape=(self.nframes,), dtype=float)
                return self._monitor_signal
            try:
                self._monitor_signal = self.beamline.read_monitor(self.monitor)
            except Exception:
                self._monitor_signal = np.ones(
                    shape=(self.nframes,), dtype=float)
        return self._monitor_signal

    def nxfind(self):
        """Find the peaks in the data and write them to the output file."""
        if self.not_processed('nxfind') and self.find:
            if not self.raw_data_exists():
                self.log("Data file not available")
                return
            self.record_start('nxfind')
            try:
                peaks = self.find_peaks()
                if self.gui:
                    if peaks:
                        self.result.emit(peaks)
                    self.stop.emit()
                elif peaks:
                    self.write_peaks(peaks)
                    self.write_parameters(threshold=self.threshold,
                                          first=self.first, last=self.last)
                    self.record('nxfind', threshold=self.threshold,
                                first=self.first, last=self.last,
                                peak_number=len(peaks))
                    self.record_end('nxfind')
                else:
                    self.record_fail('nxfind')
            except Exception as error:
                self.log(str(error))
                self.record_fail('nxfind')
                raise
        elif self.find:
            self.log("Peaks already found")

    def find_peaks(self):
        """
        Find peaks in the data.

        This function reads the data file in chunks of 50 frames at a
        time and finds peaks in each chunk. The peaks are stored in a
        list, sorted by frame number.

        If the gui flag is set, the function emits a result signal with
        the list of peaks.

        Returns
        -------
        list
            A list of peaks, sorted by frame number.
        """
        self.log("Finding peaks")
        tic = self.start_progress(self.first, self.last)
        self.blobs = []
        if self.concurrent:
            from nxrefine.nxutils import NXExecutor, as_completed
            with NXExecutor(max_workers=self.process_count,
                            mp_context=self.concurrent) as executor:
                futures = []
                for i in range(self.first, self.last+1, 50):
                    j, k = i - min(5, i), min(i+55, self.last+5, self.nframes)
                    futures.append(executor.submit(
                        peak_search,
                        self.field.nxfilename, self.field.nxfilepath,
                        i, j, k, self.threshold, mask=self.pixel_mask,
                        min_pixels=self.min_pixels))
                for future in as_completed(futures):
                    z, blobs = future.result()
                    self.blobs += [b for b in blobs if b.z >= z
                                   and b.z < min(z+50, self.last)]
                    self.update_progress(z)
                    futures.remove(future)
        else:
            for i in range(self.first, self.last+1, 50):
                j, k = i - min(5, i), min(i+55, self.last+5, self.nframes)
                z, blobs = peak_search(
                    self.field.nxfilename, self.field.nxfilepath,
                    i, j, k, self.threshold, mask=self.pixel_mask,
                    min_pixels=self.min_pixels)
                self.blobs += [b for b in blobs if b.z >= z
                               and b.z < min(z+50, self.last)]
                self.update_progress(z)

        peaks = sorted([b for b in self.blobs], key=operator.attrgetter('z'))

        toc = self.stop_progress()
        self.log(f"{len(peaks)} peaks found ({toc - tic:g} seconds)")
        return peaks

    def write_peaks(self, peaks):
        """
        Writes peak data to the NXreflections group.

        Parameters
        ----------
        peaks : list
            A list of peak objects, each containing intensity, x, y, z,
            sigx, sigy, and sigz attributes.

        Notes
        -----
        - The method creates a new NXreflections group and populates it
          with the peak data.
        - The 'first', 'last', and 'threshold' attributes are set from
          the instance attributes.
        - If a 'peaks' group already exists in the entry, it is deleted
          before adding the new group.
        - The method also calculates polar and azimuthal angles using
          the NXRefine class and writes them.
        - Finally, it clears the 'threshold', 'first', and 'last'
          parameters from the instance.
        """
        group = NXreflections()
        group['intensity'] = NXfield([peak.intensity for peak in peaks],
                                     dtype=float)
        group['x'] = NXfield([peak.x for peak in peaks], dtype=float)
        group['y'] = NXfield([peak.y for peak in peaks], dtype=float)
        group['z'] = NXfield([peak.z for peak in peaks], dtype=float)
        group['sigx'] = NXfield([peak.sigx for peak in peaks], dtype=float)
        group['sigy'] = NXfield([peak.sigy for peak in peaks], dtype=float)
        group['sigz'] = NXfield([peak.sigz for peak in peaks], dtype=float)
        group.attrs['first'] = self.first
        group.attrs['last'] = self.last
        group.attrs['threshold'] = self.threshold
        with self:
            target = self._get_reduce_target()
            if 'peaks' in target:
                del target['peaks']
            target['peaks'] = group
        refine = self.refine
        polar_angles, azimuthal_angles = refine.calculate_angles(refine.xp,
                                                                 refine.yp)
        refine.write_angles(polar_angles, azimuthal_angles,
                            entry=self.scan_entry or self.entry)
        self.clear_parameters(['threshold', 'first', 'last'])

    def warn_missing_normalization(self):
        """Log a warning if nxtransform would normalise with all-ones.

        Monitor data is written by ``nxlink`` (via the beamline
        ``read_logs`` step) and the sample transmission is written by
        ``nxmax``. If a workflow rerun skipped those tasks, the silent
        all-ones fallback in ``get_normalization`` /
        ``get_sample_transmission`` would degrade the transform without
        any user-visible signal.  Surface that here, but continue the
        run so unattended scripts still complete.
        """
        targets = [self.entry]
        if self.parent_entry is not None:
            targets.append(self.parent_entry)
        monitor_missing = not any('monitor' in t for t in targets)
        transmission_missing = not any(
            'frame_sums/transmission' in t
            or 'instrument/sample/transmission' in t
            for t in targets)
        if monitor_missing or transmission_missing:
            self.log(
                "Monitor and/or transmission not found; rerun nxlink and "
                "nxmax before nxtransform for accurate normalization")

    def pull_parent_orientation(self):
        """Copy the parent's orientation matrix into the wrapper file.

        The manual Refine Lattice dialog is the only path that writes
        an orientation matrix back to the parent file, so a matrix at
        ``parent/{entry_name}/instrument/detector/orientation_matrix``
        is always the result of a manual refinement and should win over
        any stale matrix in the wrapper before the automatic refinement
        runs. Silent no-op if no parent is attached or the parent has
        no matrix for this entry.
        """
        if not self.parent or self.entry_name == 'entry':
            return
        try:
            parent_entry = self.parent.root[self.entry_name]
            parent_path = 'instrument/detector/orientation_matrix'
            if parent_path not in parent_entry:
                return
            parent_matrix = parent_entry[parent_path].nxvalue
        except (NeXusError, KeyError):
            return
        with self:
            target = self.entry['instrument/detector']
            if 'orientation_matrix' in target:
                del target['orientation_matrix']
            target['orientation_matrix'] = parent_matrix
            self.log("Orientation matrix copied from parent")

    def pull_parent_sample(self):
        """Copy the parent's crystallographic sample parameters into the file.

        The lattice parameters and space-group information are authored on
        the parent (via the Define Lattice or Refine Lattice dialogs), so
        the parent is canonical. They seed the automatic refinement,
        mirroring ``pull_parent_orientation``. Scan-specific sample metadata
        (name, label, temperature) is left untouched. Silent no-op if no
        parent is attached or it has no sample group.
        """
        if not self.parent:
            return
        fields = ['chemical_formula', 'space_group', 'laue_group',
                  'unit_cell_group', 'lattice_centring',
                  'unitcell_a', 'unitcell_b', 'unitcell_c',
                  'unitcell_alpha', 'unitcell_beta', 'unitcell_gamma']
        # When a subentry is active, prefer the parent's subentry sample
        # group so that subentry-specific lattice parameters are used.
        # Fall back to the parent's root entry sample if the subentry
        # does not contain a sample group.
        try:
            if (self.subentry_name
                    and self.parent.subentry is not None
                    and 'sample' in self.parent.subentry):
                parent_sample = self.parent.subentry['sample']
            else:
                parent_sample = self.parent.root['entry']['sample']
        except (NeXusError, KeyError):
            return
        values = {f: parent_sample[f] for f in fields if f in parent_sample}
        if not values:
            return
        with self:
            if 'sample' not in self.root['entry']:
                return
            sample = self.root['entry']['sample']
            for name, field in values.items():
                if name in sample:
                    del sample[name]
                sample[name] = field
            self.log("Sample parameters copied from parent")

    def nxrefine(self):
        """
        Refines the sample orientation based on the peak search results.

        This method performs the refinement process if the sample has
        not been processed for refinement and the refinement flag is
        set. It ensures that the peak search is completed before
        starting the refinement. The method logs the start and end of
        the refinement process, and records the refinement parameters
        and results.

        If the refinement is successful, it writes the parameters to a
        file and records the refinement details. If the refinement
        fails, it logs the error and records the failure.
        """
        if self.not_processed('nxrefine') and self.refine_lattice:
            if not self.complete('nxfind'):
                self.log(
                    'Cannot refine until peak search is completed')
                return
            self.record_start('nxrefine')
            try:
                self.pull_parent_orientation()
                self.pull_parent_sample()
                self.log("Refining orientation")
                if self.lattice or self.is_first_entry():
                    lattice = True
                else:
                    lattice = False
                refine = self.refine_parameters(lattice=lattice)
                if refine:
                    if not self.gui:
                        refine.write_parameters()
                    if not self.parent:
                        self.write_parameters(polar_max=self.polar_max,
                                              hkl_tolerance=self.hkl_tolerance)
                    self.record('nxrefine', polar_max=self.polar_max,
                                hkl_tolerance=self.hkl_tolerance,
                                fit_report=refine.fit_report)
                    self.record_end('nxrefine')
                else:
                    self.record_fail('nxrefine')
            except Exception as error:
                self.log(str(error))
                self.record_fail('nxrefine')
                raise
        elif self.refine_lattice:
            self.log("HKL values already refined")

    def refine_parameters(self, lattice=False):
        """
        Refines the parameters of the sample orientation.

        This method performs multiple refinement steps on the HKL values
        and the orientation matrix of the NXRefine object. The
        refinement process includes adjusting the chi, omega, and theta
        angles. The fit reports from each refinement step are
        concatenated and stored in the NXRefine object.

        Parameters
        ----------
        lattice : bool, optional
            If True, the lattice parameters will also be refined.

        Returns
        -------
        NXRefine or None
            The refined NXRefine object if the refinement is successful,
            otherwise None.
        """
        refine = self.refine
        refine.polar_max = self.polar_max
        refine.hkl_tolerance = self.hkl_tolerance
        refine.refine_hkls(lattice=lattice, chi=True, omega=True, theta=True)
        fit_report = refine.fit_report
        refine.refine_hkls(chi=True, omega=True, theta=True)
        fit_report = fit_report + '\n' + refine.fit_report
        refine.refine_orientation_matrix()
        fit_report = fit_report + '\n' + refine.fit_report
        if refine.result.success:
            refine.fit_report = fit_report
            self.log("Refined HKL values")
            return refine
        else:
            self.log("HKL refinement not successful")
            return None

    def nxprepare(self):
        if self.not_processed('nxprepare_mask') and self.prepare:
            try:
                self.record_start('nxprepare')
                self.log("Preparing 3D mask")
                self.mask_file = self.scan_directory.joinpath(
                    self.entry_name+'_mask.nxs')
                mask = self.prepare_mask()
                if self.gui:
                    if mask:
                        self.result.emit(mask)
                    self.stop.emit()
                elif mask:
                    self.write_mask(mask)
                    self.write_parameters(
                        first=self.first, last=self.last,
                        mask_t1=self.mask_parameters['mask_t1'],
                        mask_h1=self.mask_parameters['mask_h1'],
                        mask_t2=self.mask_parameters['mask_t2'],
                        mask_h2=self.mask_parameters['mask_h2'])
                    self.record(
                        'nxprepare', masked_file=self.mask_file,
                        first=self.first, last=self.last,
                        mask_t1=self.mask_parameters['mask_t1'],
                        mask_h1=self.mask_parameters['mask_h1'],
                        mask_t2=self.mask_parameters['mask_t2'],
                        mask_h2=self.mask_parameters['mask_h2'],
                        process='nxprepare_mask')
                    self.record_end('nxprepare')
                else:
                    self.record_fail('nxprepare')
            except Exception as error:
                self.log(str(error))
                self.record_fail('nxprepare')
                raise
        elif self.prepare:
            self.log("3D Mask already prepared")

    def prepare_mask(self):
        """Prepare 3D mask

        Raises
        ------
        NeXusError
            If the externally linked raw data file does not exist.
        """
        if not self.raw_data_exists():
            raise NeXusError(f"Raw data file '{self.raw_file}' not found")
        tic = self.start_progress(self.first, self.last)
        t1 = self.mask_parameters['mask_t1']
        h1 = self.mask_parameters['mask_h1']
        t2 = self.mask_parameters['mask_t2']
        h2 = self.mask_parameters['mask_h2']

        mask_root = nxopen(self.mask_file.with_suffix('.h5'), 'w')
        mask_root['entry'] = NXentry()
        mask_root['entry/mask'] = NXfield(shape=self.shape,
                                          dtype=np.int8,
                                          chunks=self.field.chunks,
                                          fillvalue=0)

        if self.concurrent:
            from nxrefine.nxutils import NXExecutor, as_completed
            with NXExecutor(max_workers=self.process_count,
                            mp_context=self.concurrent) as executor:
                futures = []
                for i in range(self.first, self.last+1, 10):
                    j, k = i - min(1, i), min(i+11, self.last+1, self.nframes)
                    futures.append(executor.submit(
                        mask_volume,
                        self.field.nxfilename, self.field.nxfilepath,
                        mask_root.nxfilename, 'entry/mask', i, j, k,
                        self.pixel_mask, t1, h1, t2, h2))
                for future in as_completed(futures):
                    k = future.result()
                    self.update_progress(k)
                    futures.remove(future)
        else:
            for i in range(self.first, self.last+1, 10):
                j, k = i - min(1, i), min(i+11, self.last+1, self.nframes)
                k = mask_volume(self.field.nxfilename, self.field.nxfilepath,
                                mask_root.nxfilename, 'entry/mask', i, j, k,
                                self.pixel_mask, t1, h1, t2, h2)
                self.update_progress(k)

        frame_mask = np.ones(shape=self.shape[1:], dtype=np.int8)
        with mask_root.nxfile:
            mask_root['entry/mask'][:self.first] = frame_mask
            mask_root['entry/mask'][self.last+1:] = frame_mask

        toc = self.stop_progress()

        self.log(f"3D Mask prepared in {toc-tic:g} seconds")

        return mask_root['entry/mask']

    def write_mask(self, mask):
        """Write mask to file."""
        if self.mask_file.exists():
            self.mask_file.unlink()
        shutil.move(mask.nxfilename, str(self.mask_file))
        with self:
            target_data = self._get_reduce_target()['data']
            if ('data_mask' in target_data
                    and target_data['data_mask'].nxfilename
                    != str(self.mask_file)):
                del target_data['data_mask']
            if 'data_mask' not in target_data:
                target_data['data_mask'] = NXlink('entry/mask', self.mask_file)
        self.log(f"3D Mask written to '{self.mask_file}'")

    def nxtransform(self, mask=False):
        if mask:
            task = 'nxmasked_transform'
            task_name = 'Masked transform'
            self.transform_file = self.scan_directory.joinpath(
                self.entry_name+'_masked_transform.nxs')
        else:
            task = 'nxtransform'
            task_name = 'Transform'
            self.transform_file = self.scan_directory.joinpath(
                self.entry_name+'_transform.nxs')
        if self.not_processed(task) and self.transform:
            if not self.oriented:
                self.log(
                    'Cannot transform until the orientation is complete')
                return
            self.warn_missing_normalization()
            self.record_start(task)
            try:
                cctw_command, settings_file = self.prepare_transform(mask=mask)
                if cctw_command:
                    cctw_settings = {}
                    if settings_file and settings_file.exists():
                        with open(settings_file) as f:
                            for line in f:
                                line = line.strip().rstrip(';')
                                if '=' in line:
                                    key, _, value = line.partition('=')
                                    cctw_key = key.strip().replace('.', '_')
                                    cctw_settings[cctw_key] = value.strip()
                    self.log(f"{task_name} process launched")
                    tic = timeit.default_timer()
                    try:
                        with self.field.nxfile:
                            with NXLock(self.transform_file):
                                process = subprocess.run(
                                    cctw_command, shell=True,
                                    stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE)
                    finally:
                        if settings_file and settings_file.exists():
                            settings_file.unlink()
                    cctw_output = process.stdout.decode()
                    cctw_errors = process.stderr.decode()
                    self.log('CCTW Output\n' + cctw_output)
                    if cctw_errors:
                        self.log('CCTW Errors\n' + cctw_errors)
                    toc = timeit.default_timer()
                    if process.returncode == 0:
                        self.log(
                            f"{task_name} completed ({toc - tic:g} seconds)")
                        self.write_parameters(monitor=self.monitor,
                                              norm=self.norm)
                        self.record(task, monitor=self.monitor, norm=self.norm,
                                    command=cctw_command,
                                    output=cctw_output,
                                    errors=cctw_errors)
                        self.record_end(task)
                        if cctw_settings:
                            with self:
                                target = self._get_reduce_target()
                                workflow = target['nxworkflow']
                                nx_settings = NXparameters()
                                for key, value in cctw_settings.items():
                                    nx_settings[key] = value
                                workflow[task]['cctw_settings'] = nx_settings
                        self.clear_parameters(['monitor', 'norm'])
                    else:
                        self.log(
                            f"{task_name} completed - errors reported "
                            f"({(toc-tic):g} seconds)")
                        self.record_fail(task)
                else:
                    self.log("CCTW command invalid")
                    self.record_fail(task)
            except Exception as error:
                self.log(str(error))
                self.record_fail(task)
                raise
        elif self.transform:
            self.log(f"{task_name} already created")

    def scan_file_transform(self):
        """Return the transform grid stored in the scan file, or None.

        A scan without a parent stores its grid at /entry/nxscans/transform,
        or in the active subentry of /entry, whichever entry of the file is
        being reduced.
        """
        for subentry in ([self.subentry_name, None] if self.subentry_name
                         else [None]):
            try:
                transform = NXParent(self.wrapper_file,
                                     subentry=subentry).transform
            except Exception:
                transform = None
            if transform is not None:
                return transform
        return None

    def get_transform_grid(self, mask=False):
        """Set Qh/Qk/Ql from the transform grid defined for this scan.

        The grid comes from the parent's nxscans/transform when this scan
        has a parent, and otherwise from the scan file's own
        nxscans/transform, using the active subentry first. Values
        supplied explicitly on the command line take precedence over
        both.
        """
        if self.Qh is not None and self.Qk is not None and self.Ql is not None:
            return
        transform = None
        if self.parent is not None:
            transform = self.parent.transform
        if transform is None:
            transform = self.scan_file_transform()
        if transform is None:
            return
        try:
            self.Qh = transform['Qh'].nxvalue
            self.Qk = transform['Qk'].nxvalue
            self.Ql = transform['Ql'].nxvalue
        except Exception:
            self.Qh = self.Qk = self.Ql = None

    def get_normalization(self):
        with self:
            try:
                monitor_weight = np.array(self.read_monitor(), dtype=float)
                inst = self.entry['instrument']
                transmission = np.ones(self.nframes, dtype=np.float32)
                try:
                    transmission *= inst['attenuator/attenuator_transmission']
                except Exception:
                    pass
                try:
                    transmission *= inst['filter/transmission'].nxsignal
                except Exception:
                    pass
                if self.sample_transmission:
                    try:
                        transmission *= self.get_sample_transmission()
                    except Exception:
                        pass
                monitor_weight *= transmission
            except Exception:
                self.log('Unable to determine monitor weights')
                monitor_weight = np.ones(self.nframes, dtype=np.float32)
            monitor_weight[:self.first] = 0.0
            monitor_weight[self.last+1:] = 0.0
            if 'monitor_weight' in self.data:
                del self.data['monitor_weight']
            self.data['monitor_weight'] = monitor_weight
            self.data['monitor_weight'].attrs['axes'] = 'frame_number'

    def prepare_transform(self, mask=False):
        settings_file = self.scan_directory.joinpath(
            self.entry_name+'_transform.pars')
        self.get_transform_grid(mask=mask)
        if self.norm or not self.use_monitor:
            if not self.use_monitor and not self.sample_transmission:
                self.log("Monitor and sample transmission are both off; "
                         "the data are not normalized for beam decay")
            self.get_normalization()
        if self.Qh is not None and self.Qk is not None and self.Ql is not None:
            with self:
                reduce_target = self._get_reduce_target()
            data_entry = (reduce_target if 'data' in reduce_target
                          else self.entry)
            refine = self.refine
            refine.read_parameters()
            refine.Qh, refine.Qk, refine.Ql = self.Qh, self.Qk, self.Ql
            refine.define_grid()
            refine.prepare_transform(self.transform_file, mask=mask,
                                     output_entry=reduce_target,
                                     data_entry=data_entry)
            refine.write_settings(settings_file)
            command = refine.cctw_command(mask,
                                          output_link=self.transform_file,
                                          data_entry=data_entry)
            if command and self.transform_file.exists():
                with NXLock(self.transform_file):
                    self.transform_file.unlink()
            command = command.replace('cctw', self.cctw)
            return command, settings_file
        else:
            self.log("Invalid HKL grid")
            return None, None

    def nxsum(self, scan_list, update=False):
        if self.raw_file.exists() and not (self.overwrite or update):
            self.log("Data already summed")
        elif not self.directory.exists():
            self.log("Sum directory not created")
        else:
            self.record_start('nxsum')
            try:
                self.log("Sum files launched")
                tic = timeit.default_timer()
                if not self.check_files(scan_list):
                    self.record_fail('nxsum')
                else:
                    self.log(
                        "All files and metadata have been checked")
                    if not update:
                        self.sum_files(scan_list)
                    self.sum_monitors(scan_list)
                    toc = timeit.default_timer()
                    self.log(f"Sum completed ({toc - tic:g} seconds)")
                    self.record('nxsum', scans=','.join(scan_list))
                    self.record_end('nxsum')
            except Exception as error:
                self.log(str(error))
                self.record_fail('nxsum')
                raise

    def check_sum_files(self, scan_list):
        status = True
        for scan in scan_list:
            reduce = NXReduce(self.entry_name,
                              self.base_directory.joinpath(scan))
            if not reduce.raw_file.exists():
                self.log(f"'{reduce.raw_file}' does not exist")
                status = False
            elif 'monitor' not in reduce.entry:
                self.log(
                    f"Monitor not present in {reduce.wrapper_file}")
                status = False
        return status

    def sum_files(self, scan_list):

        nframes = 3650
        chunk_size = 500
        for i, scan in enumerate(scan_list):
            reduce = NXReduce(self.entry_name,
                              self.base_directory.joinpath(scan))
            self.log(
                f"Summing {self.entry_name} in '{reduce.raw_file}'")
            if i == 0:
                shutil.copyfile(reduce.raw_file, self.raw_file)
                new_file = h5.File(self.raw_file, 'r+')
                new_field = new_file[self.raw_path]
            else:
                scan_file = h5.File(reduce.raw_file, 'r')
                scan_field = scan_file[reduce.raw_path]
                for i in range(0, nframes, chunk_size):
                    new_slab = new_field[i:i+chunk_size, :, :]
                    scan_slab = scan_field[i:i+chunk_size, :, :]
                    new_field[i:i+chunk_size, :, :] = new_slab + scan_slab
        self.log("Raw data files summed")

    def sum_monitors(self, scan_list):

        for i, scan in enumerate(scan_list):
            reduce = NXReduce(self.entry_name,
                              self.base_directory.joinpath(scan))
            self.log(
                f"Adding {self.entry_name} monitors in "
                f"'{reduce.wrapper_file}'")
            monitors = []
            if i == 0:
                for monitor in reduce.entry.NXmonitor:
                    monitors.append(monitor.nxsignal.nxvalue)
                if 'monitor_weight' not in reduce.entry['data']:
                    reduce.get_normalization()
                monitor_weight = reduce.entry['data/monitor_weight'].nxvalue
                if reduce.mask_file.exists():
                    shutil.copyfile(str(reduce.mask_file), str(self.mask_file))
            else:
                for i, monitor in enumerate(reduce.entry.NXmonitor):
                    monitors[i] += monitor.nxsignal.nxvalue
                if 'monitor_weight' not in reduce.entry['data']:
                    reduce.get_normalization()
                monitor_weight += reduce.entry['data/monitor_weight'].nxvalue
        with self:
            for i, monitor in enumerate(self.entry.NXmonitor):
                self.entry[monitor.nxname].nxsignal = monitors[i]
            self.entry['data/monitor_weight'] = monitor_weight

    def nxreduce(self):
        if self.load:
            self.nxload()
        if self.link:
            self.nxlink()
        if self.maxcount:
            self.nxmax()
        if self.find:
            self.nxfind()
        if self.refine_lattice:
            if self.complete('nxfind'):
                self.nxrefine()
            else:
                self.log("Cannot refine orientation matrix")
                self.record_fail('nxrefine')
        if self.prepare:
            self.nxprepare()
        if self.transform:
            if self.oriented:
                if self.regular:
                    self.nxtransform()
                if self.mask:
                    self.nxtransform(mask=True)
            else:
                self.log("Cannot transform without orientation matrix")
                if self.regular:
                    self.record_fail('nxtransform')
                if self.mask:
                    self.record_fail('nxmasked_transform')
        if self.combine or self.pdf:
            reduce = NXMultiReduce(directory=self.directory,
                                   entries=self.entries,
                                   subentry=self.subentry_name,
                                   combine=self.combine, pdf=self.pdf,
                                   regular=self.regular, mask=self.mask,
                                   overwrite=self.overwrite)
            if self.combine:
                if self.regular and self.all_complete('nxtransform'):
                    reduce.nxcombine()
                if self.mask and self.all_complete('nxmasked_transform'):
                    reduce.nxcombine(mask=True)
            if self.pdf:
                if self.regular and self.complete('nxcombine'):
                    reduce.nxpdf()
                if self.mask and self.complete('nxmasked_combine'):
                    reduce.nxpdf(mask=True)

    def queue(self, command, args=None, entries=None):
        """Insert DB rows for this entry's tasks and submit a command."""
        if self.server is None:
            raise NeXusError("NXServer not configured")
        tasks = self.queue_db_rows()
        if not tasks:
            return
        self.submit_command(command, tasks, args=args, entries=entries)

    def queue_db_rows(self):
        """Insert DB rows for enabled tasks; return the task-flag list."""
        tasks = []
        if self.load:
            tasks.append('load')
            self.queue_task('nxload')
        if self.link:
            tasks.append('link')
            self.queue_task('nxlink')
        if self.maxcount:
            tasks.append('max')
            self.queue_task('nxmax')
        if self.find:
            tasks.append('find')
            self.queue_task('nxfind')
        if self.refine_lattice:
            tasks.append('refine')
            self.queue_task('nxrefine')
        if self.prepare:
            tasks.append('prepare')
            self.queue_task('nxprepare')
        if self.transform:
            tasks.append('transform')
            if self.regular:
                self.queue_task('nxtransform')
            if self.mask:
                self.queue_task('nxmasked_transform')
        if self.combine:
            tasks.append('combine')
            if self.regular:
                self.queue_task('nxcombine', entry='entry')
            if self.mask:
                self.queue_task('nxmasked_combine', entry='entry')
        if self.pdf:
            tasks.append('pdf')
            if self.regular:
                self.queue_task('nxpdf', entry='entry')
            if self.mask:
                self.queue_task('nxmasked_pdf', entry='entry')
        return tasks

    def submit_command(self, command, tasks, args=None, entries=None):
        """Build and send a single multi-task command via the server."""
        self.server.add_task(
            self.build_command(command, tasks, args=args, entries=entries))

    def build_command(self, command, tasks, args=None, entries=None):
        """Return a single multi-task command for this scan.

        ``entries``, when supplied, becomes the value of ``--entries``;
        otherwise ``self.entry_name`` is used.
        """
        if set(tasks).intersection(['transform', 'combine', 'pdf']):
            if self.regular:
                tasks.append('regular')
            if self.mask:
                tasks.append('mask')
        if self.overwrite:
            tasks.append('overwrite')

        entries_arg = ' '.join(entries) if entries else self.entry_name

        def switches(args):
            d = vars(args)
            s = [f"--{k} {d[k]}" if d[k] is not True else f"--{k}"
                 for k in d if d[k] and k != 'entries' and k != 'queue']
            s.insert(1, f"--entries {entries_arg}")
            return ' '.join(s)

        if args:
            if 'directory' in args:
                args.directory = str(Path(args.directory).resolve())
            return f"{command} {switches(args)}"
        subentry_arg = (f" --subentry {self.subentry_name}"
                        if self.subentry_name else "")
        return (f"{command} --directory {self.directory} "
                f"--entries {entries_arg}{subentry_arg} "
                f"--{' --'.join(tasks)}")

    def queue_task(self, task, entry=None):
        if entry is None:
            entry = self.entry_name
        if self.not_processed(task):
            self.queue_time[task] = datetime.datetime.now()
            self.db.queue_task(self.wrapper_file, task, entry,
                               queue_time=self.queue_time[task],
                               subentry=self.subentry_name)


class NXMultiReduce(NXReduce):

    def __init__(self, entry=None, subentry='', directory=None,
                 entries=None, combine=False, pdf=False, regular=False,
                 mask=False, laue=None, radius=None, qmax=None,
                 overwrite=False):
        if isinstance(entry, NXroot):
            root = entry
            if subentry and 'entry' in root and subentry in root['entry']:
                entry = root['entry'][subentry]
            else:
                entry = root['entry']
        if isinstance(entry, NXsubentry):
            if not subentry:
                subentry = entry.nxname
            entry = entry.nxgroup
        elif not isinstance(entry, NXentry):
            entry = None
        super().__init__(entry=entry, directory=directory, entries=entries,
                         subentry=subentry, overwrite=overwrite)
        self.refine = NXRefine(self.root, subentry=subentry)

        if laue:
            if laue in self.refine.laue_groups:
                self.refine.laue_group = laue
            else:
                raise NeXusError('Invalid Laue group specified')
        self._radius = radius
        self._qmax = qmax

        self.combine = combine
        self.pdf = pdf
        self.regular = regular
        self.mask = mask
        if not self.mask:
            self.regular = True
        self.julia = None

    def __repr__(self):
        return f"NXMultiReduce('{self.sample}_{self.scan}')"

    def complete(self, task):
        if task in ['nxcombine', 'nxmasked_combine', 'nxpdf', 'nxmasked_pdf']:
            target = self.scan_entry
            if target is None:
                return False
            if 'nxworkflow' in target:
                return task in target['nxworkflow']
            return task in target
        return self.all_complete(task)

    def nxcombine(self, mask=False):
        if mask:
            task = 'nxmasked_combine'
            transform_task = 'nxmasked_transform'
            self.title = 'Masked Combine'
            self.transform_path = 'masked_transform'
            self.transform_file = self.scan_directory.joinpath(
                'masked_transform.nxs')
        else:
            task = 'nxcombine'
            transform_task = 'nxtransform'
            self.title = 'Combine'
            self.transform_path = 'transform'
            self.transform_file = self.scan_directory.joinpath(
                'transform.nxs')
        if self.not_processed(task) and self.combine:
            if not self.complete(transform_task):
                self.log(
                    f"{self.title}: Cannot combine until transforms complete")
                return
            self.record_start(task)
            try:
                cctw_command = self.prepare_combine()
                if cctw_command:
                    if mask:
                        self.log("Combining masked transforms "
                                         f"({', '.join(self.entries)})")
                        transform_data = 'masked_transform/data'
                    else:
                        self.log("Combining transforms "
                                         f"({', '.join(self.entries)})")
                        transform_data = 'transform/data'
                    tic = timeit.default_timer()
                    with NXLock(self.transform_file):
                        if self.transform_file.exists():
                            self.transform_file.unlink()
                        data_lock = {}
                        for entry in self.entries:
                            data_lock[entry] = NXLock(
                                self._get_entry_target(entry)[
                                    transform_data].nxfilename)
                            data_lock[entry].acquire()
                        process = subprocess.run(cctw_command, shell=True,
                                                 stdout=subprocess.PIPE,
                                                 stderr=subprocess.PIPE)
                        for entry in self.entries:
                            data_lock[entry].release()
                    cctw_output = process.stdout.decode()
                    cctw_errors = process.stderr.decode()
                    self.log('CCTW Output\n' + cctw_output)
                    if cctw_errors:
                        self.log('CCTW Errors\n' + cctw_errors)
                    toc = timeit.default_timer()
                    if process.returncode == 0:
                        self.log(
                            f"{self.title} ({', '.join(self.entries)}) "
                            f"completed ({toc-tic:g} seconds)")
                        self.consolidate(
                            self.scan_entry[self.transform_path])
                        self.record(task, command=cctw_command,
                                    output=cctw_output,
                                    errors=cctw_errors)
                        self.record_end(task)
                    else:
                        self.log(
                            f"{self.title} "
                            f"({', '.join(self.entries)}) completed "
                            f"- errors reported ({(toc-tic):g} seconds)")
                        self.record_fail('nxcombine')
                else:
                    self.log("CCTW command invalid")
            except Exception as error:
                self.log(str(error))
                self.record_fail(transform_task)
                raise
        else:
            self.log(f"{self.title}: Data already combined")

    def prepare_combine(self):
        try:
            with self:
                self.refine.read_parameters()
                first_entry = self._get_entry_target(self.entries[0])
                Qh, Qk, Ql = (first_entry[self.transform_path]['Qh'],
                              first_entry[self.transform_path]['Qk'],
                              first_entry[self.transform_path]['Ql'])
                if 'scaling_factor' not in Qh.attrs:
                    Qh.attrs['scaling_factor'] = self.refine.astar
                if 'scaling_factor' not in Qk.attrs:
                    Qk.attrs['scaling_factor'] = self.refine.bstar
                if 'scaling_factor' not in Ql.attrs:
                    Ql.attrs['scaling_factor'] = self.refine.cstar
                data = NXlink('/entry/data/v', self.transform_file,
                              name='data')
                target = self._get_reduce_target()
                if self.transform_path in target:
                    del target[self.transform_path]
                target[self.transform_path] = NXdata(data, [Ql, Qk, Qh])
                target[self.transform_path].attrs['angles'] = (
                    self.refine.gamma_star,
                    self.refine.beta_star,
                    self.refine.alpha_star)
                self.add_title(target[self.transform_path])
                target[self.transform_path].set_default(over=True)
        except Exception as error:
            self.log("Unable to initialize transform group")
            self.log(str(error))
            return None
        input = ' '.join([str(self.scan_directory.joinpath(
            fr'{entry}_{self.transform_path}.nxs\#/entry/data'))
            for entry in self.entries])
        output = str(self.scan_directory.joinpath(
            fr'{self.transform_path}.nxs\#/entry/data/v'))
        return f"{self.cctw} merge {input} --normalization 1 -o {output}"

    def add_title(self, data):
        title = []
        if 'chemical_formula' in self.entry['sample']:
            title.append(str(self.entry['sample/chemical_formula']))
        elif 'name' in self.entry['sample']:
            title.append(str(self.entry['sample/name']))
        else:
            title.append(self.root.nxname)
        if 'temperature' in self.entry['sample']:
            if 'units' in self.entry['sample/temperature'].attrs:
                units = self.entry['sample/temperature'].attrs['units']
                title.append(f"{self.entry['sample/temperature']:g}{units}")
            else:
                title.append('T=' + str(self.entry['sample/temperature']))
        name = data.nxname.replace('symm', 'symmetrized').replace('_', ' ')
        title.append(name.title().replace('Pdf', 'PDF'))
        data['title'] = ' '.join(title)

    def nxpdf(self, mask=False):
        if mask:
            task = 'nxmasked_pdf'
            transform_path = 'masked_transform'
        else:
            task = 'nxpdf'
            transform_path = 'transform'
        if self.not_processed(task) and self.pdf:
            if self.find_group(transform_path) is None:
                location = self.entry_name + (
                    f"/{self._subentry}" if self._subentry else "")
                self.log(
                    f"Cannot calculate {task}: no '{transform_path}' "
                    f"group found in {location} or its root entry")
                return
            if self.refine.laue_group not in self.refine.laue_groups:
                self.log(
                    "Need to define a valid Laue group before PDF calculation")
                return
            if self.julia is None:
                try:
                    self.julia = init_julia()
                except Exception as error:
                    self.log(f"Cannot initialize Julia: {error}")
                    self.julia = None
                    return
            load_julia(['LaplaceInterpolation.jl'])
            self.record_start(task)
            self.ensure_transmission_q()
            self.init_pdf(mask)
            try:
                self.symmetrize_transform()
                self.total_pdf()
                self.punch_and_fill()
                self.delta_pdf()
                self.write_parameters(radius=self.radius, qmax=self.qmax)
                self.record(task, laue=self.refine.laue_group,
                            radius=self.radius, qmax=self.qmax)
                self.record_end(task)
            except Exception as error:
                self.log(str(error))
                self.record_fail(task)
                raise
        else:
            self.log(f"{'Masked PDF' if mask else 'PDF'} already calculated")

    def init_pdf(self, mask=False):
        if mask:
            self.title = 'Masked PDF'
            self.transform_path = 'masked_transform'
            self.symm_data = 'symm_masked_transform'
            self.total_pdf_data = 'total_masked_pdf'
            self.pdf_data = 'masked_pdf'
            self.symm_file = self.scan_directory.joinpath(
                'masked_symm_transform.nxs')
            self.total_pdf_file = self.scan_directory.joinpath(
                'masked_total_pdf.nxs')
            self.pdf_file = self.scan_directory.joinpath('masked_pdf.nxs')
        else:
            self.title = 'PDF'
            self.transform_path = 'transform'
            self.symm_data = 'symm_transform'
            self.total_pdf_data = 'total_pdf'
            self.pdf_data = 'pdf'
            self.symm_file = self.scan_directory.joinpath(
                'symm_transform.nxs')
            self.total_pdf_file = self.scan_directory.joinpath(
                'total_pdf.nxs')
            self.pdf_file = self.scan_directory.joinpath('pdf.nxs')
        transform = self.find_group(self.transform_path)
        self.Qh = transform['Qh']
        self.Qk = transform['Qk']
        self.Ql = transform['Ql']
        total_size = transform.nxsignal.nbytes / 1e6
        if total_size > nxgetconfig('memory'):
            nxsetconfig(memory=total_size+1000)
        self.taper = self.fft_taper()

    def symmetrize_transform(self):
        self.log(f"{self.title}: Transform being symmetrized "
                 f"(cpu_count={os.cpu_count()}, "
                 f"process_count={self.process_count})")
        tic = timeit.default_timer()
        symm_root = nxopen(self.symm_file, 'w')
        symm_root['entry'] = NXentry()
        symm_root['entry/data'] = NXdata()
        transform = self.find_group(self.transform_path)
        symmetry = NXSymmetry(transform,
                              laue_group=self.refine.laue_group,
                              space_group=self.refine.space_group)
        symm_result = symmetry.symmetrize(entries=True)
        self.log(f"{self.title}: Symmetry operations completed "
                 f"({timeit.default_timer()-tic:g} seconds)")
        symm_root['entry/data/data'] = NXfield(
            symm_result, name='data', compression=None, shuffle=False)
        self.log(f"{self.title}: Symmetrized data written "
                 f"({timeit.default_timer()-tic:g} seconds)")
        symm_root['entry/data'].nxsignal = symm_root['entry/data/data']
        symm_root['entry/data'].nxweights = NXfield(
            1.0 / self.taper, name='data_weights',
            compression=None, shuffle=False)
        symm_root['entry/data'].nxaxes = transform.nxaxes
        self.log(f"{self.title}: Weights and axes written "
                 f"({timeit.default_timer()-tic:g} seconds)")
        with self:
            self.log(f"{self.title}: Scan file opened for writing "
                     f"({timeit.default_timer()-tic:g} seconds)")
            write_target = self._get_reduce_target()
            if self.symm_data in write_target:
                del write_target[self.symm_data]
            symm_data = NXlink('/entry/data/data', file=self.symm_file,
                               name='data')
            write_target[self.symm_data] = NXdata(
                symm_data, transform.nxaxes)
            write_target[self.symm_data].nxweights = NXlink(
                '/entry/data/data_weights', file=self.symm_file)
            write_target[self.symm_data].nxauxiliary_signals = ['data_weights']
            self.add_title(write_target[self.symm_data])
            self.log(f"{self.title}: Links created "
                     f"({timeit.default_timer()-tic:g} seconds)")
        self.consolidate(write_target[self.symm_data])
        self.log(f"'{self.symm_data}' added to entry")
        toc = timeit.default_timer()
        self.log(f"{self.title}: Symmetrization completed "
                         f"({toc-tic:g} seconds)")

    def fft_taper(self, qmax=None):
        """Calculate spherical Tukey taper function.

        The taper function values are read from the parent if they are
        available.

        Parameters
        ----------
        qmax : float, optional
            Maximum Q value in Å-1, by default None.

        Returns
        -------
        array-like
            An array containing the 3D taper function values.
        """
        if self.parent:
            entry = self.parent.root['entry']
            weights = None
            if ('symm_transform' in entry
                    and entry['symm_transform'].nxweights):
                weights = entry['symm_transform'].nxweights
            elif ('symm_masked_transform' in entry
                    and entry['symm_masked_transform'].nxweights):
                weights = entry['symm_masked_transform'].nxweights
            if weights is not None:
                weights_mb = weights.nbytes / 1e6
                if weights_mb > nxgetconfig('memory'):
                    nxsetconfig(memory=weights_mb + 1000)
                data = weights.nxvalue
                if data.ndim > 3:
                    data = data[0]
                return 1.0 / data
        self.log(f"{self.title}: Calculating taper function")
        tic = timeit.default_timer()
        if qmax is None:
            qmax = self.qmax
        Z, Y, X = np.meshgrid(self.Ql * self.refine.cstar,
                              self.Qk * self.refine.bstar,
                              self.Qh * self.refine.astar,
                              indexing='ij')
        taper = np.ones(X.shape, dtype=np.float32)
        R = 2 * np.sqrt(X**2 + Y**2 + Z**2) / qmax
        idx = (R > 1.0) & (R < 2.0)
        taper[idx] = 0.5 * (1 - np.cos(R[idx] * np.pi))
        taper[R >= 2.0] = taper.min()
        toc = timeit.default_timer()
        self.log(f"{self.title}: Taper function calculated "
                         f"({toc-tic:g} seconds)")
        return taper

    def total_pdf(self):
        if self.total_pdf_file.exists():
            if self.overwrite:
                self.total_pdf_file.unlink()
            else:
                self.log(
                    f"{self.title}: Total PDF file already exists")
                return
        self.log(f"{self.title}: Calculating total PDF")
        tic = timeit.default_timer()
        target = self.scan_entry or self.entry
        symm_data = target[self.symm_data].nxsignal.nxvalue
        self.log(f"{self.title}: Symmetrized data read "
                 f"({timeit.default_timer()-tic:g} seconds)")
        symm_data *= self.taper
        fft = np.real(scipy.fft.fftshift(
            scipy.fft.fftn(scipy.fft.fftshift(symm_data[:-1, :-1, :-1]),
                           workers=self.process_count)))
        fft *= (1.0 / np.prod(fft.shape))
        self.log(f"{self.title}: FFT completed "
                 f"({timeit.default_timer()-tic:g} seconds)")

        with nxopen(self.total_pdf_file, 'a') as root:
            root['entry'] = NXentry()
            root['entry/pdf'] = NXdata(
            NXfield(fft, name='pdf', compression=None, shuffle=False))
        self.log(f"{self.title}: PDF file written "
                 f"({timeit.default_timer()-tic:g} seconds)")

        with self:
            self.log(f"{self.title}: Scan file opened for writing "
                     f"({timeit.default_timer()-tic:g} seconds)")
            write_target = self._get_reduce_target()
            if self.total_pdf_data in write_target:
                del write_target[self.total_pdf_data]
            pdf = NXlink('/entry/pdf/pdf', file=self.total_pdf_file,
                         name='pdf')

            dl, dk, dh = [(ax[1]-ax[0]).nxvalue
                          for ax in write_target[self.symm_data].nxaxes]
            x = NXfield(scipy.fft.fftshift(scipy.fft.fftfreq(
                fft.shape[2], dh)), name='x', scaling_factor=self.refine.a)
            y = NXfield(scipy.fft.fftshift(scipy.fft.fftfreq(
                fft.shape[1], dk)), name='y', scaling_factor=self.refine.b)
            z = NXfield(scipy.fft.fftshift(scipy.fft.fftfreq(
                fft.shape[0], dl)), name='z', scaling_factor=self.refine.c)
            write_target[self.total_pdf_data] = NXdata(pdf, (z, y, x))
            write_target[self.total_pdf_data].attrs['angles'] = (
                self.refine.lattice_parameters[3:])
            self.add_title(write_target[self.total_pdf_data])
            self.log(f"{self.title}: Links created "
                     f"({timeit.default_timer()-tic:g} seconds)")
        self.consolidate(write_target[self.total_pdf_data])

        self.log(f"'{self.total_pdf_data}' added to entry")
        toc = timeit.default_timer()
        self.log(f"{self.title}: Total PDF calculated "
                         f"({toc - tic:g} seconds)")

    def hole_mask(self):
        symm_group = (self.scan_entry or self.entry)[self.symm_data]
        dl, dk, dh = [(ax[1]-ax[0]).nxvalue for ax in symm_group.nxaxes]
        dhp = np.rint(self.radius / (dh * self.refine.astar))
        dkp = np.rint(self.radius / (dk * self.refine.bstar))
        dlp = np.rint(self.radius / (dl * self.refine.cstar))
        ml, mk, mh = np.ogrid[0:4*int(dlp)+1, 0:4*int(dkp)+1, 0:4*int(dhp)+1]
        mask = ((((ml-2*dlp)/dlp)**2+((mk-2*dkp)/dkp)
                ** 2+((mh-2*dhp)/dhp)**2) <= 1)
        mask_array = np.where(mask == 0, 0, 1)
        mask_indices = [list(idx) for idx in list(np.argwhere(mask == 1))]
        return mask_array, mask_indices

    @property
    def indices(self):
        self.refine.polar_max = max([NXRefine(
            self.root[e], subentry=self._subentry).two_theta_max()
            for e in self.entries])
        if self.refine.laue_group in ['-3', '-3m', '6/m', '6/mmm']:
            _indices = []
            for idx in self.refine.indices:
                _indices += self.refine.indices_hkl(*idx)
            return _indices
        else:
            return self.refine.indices

    def symmetrize(self, data):
        if self.refine.laue_group not in ['-3', '-3m', '6/m', '6/mmm']:
            import tempfile
            with nxopen(tempfile.mkstemp(suffix='.nxs')[1], mode='w') as root:
                root['data'] = NXfield(
                    data, name='data', compression=None, shuffle=False)
                symmetry = NXSymmetry(root['data'],
                                      laue_group=self.refine.laue_group)
            result = symmetry.symmetrize()
            Path(root.nxfilename).unlink()
            return result
        else:
            return data

    def punch_and_fill(self):
        self.log(f"{self.title}: Performing punch-and-fill")

        from juliacall import Main
        LaplaceInterpolation = Main.LaplaceInterpolation

        tic = timeit.default_timer()
        target = self.scan_entry or self.entry
        symm_group = target[self.symm_data]
        Qh, Qk, Ql = (symm_group['Qh'], symm_group['Qk'], symm_group['Ql'])

        symm_root = nxopen(self.symm_file, 'rw')
        symm_data = symm_root['entry/data/data']

        mask, mask_indices = self.hole_mask()
        idx = np.ravel_multi_index(
            np.array(mask_indices).T, mask.shape, order='F').astype(
                np.int64) + 1
        ml = int((mask.shape[0]-1)/2)
        mk = int((mask.shape[1]-1)/2)
        mh = int((mask.shape[2]-1)/2)
        fill_data = np.zeros(shape=symm_data.shape, dtype=symm_data.dtype)
        self.refine.polar_max = max([NXRefine(
            self.root[e], subentry=self._subentry).two_theta_max()
            for e in self.entries])
        indices = self.indices
        self.log(f"{self.title}: Punching {len(indices)} reflections; "
                 f"mask shape {mask.shape}, {len(mask_indices)} interior "
                 f"voxels; cube half-widths (ml,mk,mh)=({ml},{mk},{mh})")
        counts = {'punched': 0, 'off_grid': 0, 'no_signal': 0,
                  'edge': 0, 'matern_failed': 0, 'other': 0}
        examples = {k: [] for k in counts if k != 'punched'}

        def _record(bucket, hkl, msg=None):
            counts[bucket] += 1
            if bucket in examples and len(examples[bucket]) < 3:
                tag = f"({hkl[0]},{hkl[1]},{hkl[2]})"
                if msg:
                    tag += f": {msg}"
                examples[bucket].append(tag)

        for H, K, L in indices:
            ih_hits = np.argwhere(np.isclose(Qh, H))
            ik_hits = np.argwhere(np.isclose(Qk, K))
            il_hits = np.argwhere(np.isclose(Ql, L))
            if not (len(ih_hits) and len(ik_hits) and len(il_hits)):
                _record('off_grid', (H, K, L))
                continue
            ih, ik, il = ih_hits[0][0], ik_hits[0][0], il_hits[0][0]
            lslice = slice(il-ml, il+ml+1)
            kslice = slice(ik-mk, ik+mk+1)
            hslice = slice(ih-mh, ih+mh+1)
            try:
                v = symm_data[(lslice, kslice, hslice)].nxvalue
            except Exception as error:
                _record('other', (H, K, L), f"read failed: {error}")
                continue
            if v.shape != mask.shape:
                _record('edge', (H, K, L), f"cube {v.shape} vs mask "
                                            f"{mask.shape}")
                continue
            if not np.any(v > 0.0):
                _record('no_signal', (H, K, L),
                        f"max={float(np.nanmax(v)):.3g}")
                continue
            try:
                w = LaplaceInterpolation.matern_3d_grid(v, idx)
            except Exception as error:
                _record('matern_failed', (H, K, L), str(error))
                continue
            try:
                fill_data[(lslice, kslice, hslice)] += np.where(mask, w, 0)
            except Exception as error:
                _record('other', (H, K, L), f"assign failed: {error}")
                continue
            counts['punched'] += 1
        self.log(f"{self.title}: Punch outcomes: " +
                 ", ".join(f"{k}={v}" for k, v in counts.items()))
        for bucket, exs in examples.items():
            if exs:
                self.log(f"{self.title}: First {bucket}: "
                         + "; ".join(exs))

        self.log(f"{self.title}: Symmetrizing punch-and-fill")

        fill_data = self.symmetrize(fill_data)
        self.log(f"{self.title}: Punch-and-fill symmetrized "
                 f"({timeit.default_timer()-tic:g} seconds)")
        changed_idx = np.where(fill_data > 0)
        buffer = symm_data.nxvalue
        buffer[changed_idx] = fill_data[changed_idx]
        if 'fill' in symm_root['entry/data']:
            del symm_root['entry/data/fill']
        symm_root['entry/data/fill'] = NXfield(
            buffer, name='fill', compression=None, shuffle=False)
        self.log(f"{self.title}: Filled data written "
                 f"({timeit.default_timer()-tic:g} seconds)")
        with self:
            write_target = self._get_reduce_target()
            if 'filled_data' in write_target[self.symm_data]:
                del write_target[self.symm_data]['filled_data']
            write_target[self.symm_data]['filled_data'] = NXlink(
                '/entry/data/fill', file=self.symm_file)

        buffer[changed_idx] *= 0
        if 'punch' in symm_root['entry/data']:
            del symm_root['entry/data/punch']
        symm_root['entry/data/punch'] = NXfield(
            buffer, name='punch', compression=None, shuffle=False)
        with self:
            write_target = self._get_reduce_target()
            if 'punched_data' in write_target[self.symm_data]:
                del write_target[self.symm_data]['punched_data']
            write_target[self.symm_data]['punched_data'] = NXlink(
                '/entry/data/punch', file=self.symm_file)
            write_target[self.symm_data].nxauxiliary_signals = [
                'data_weights', 'filled_data', 'punched_data']
        self.consolidate(write_target[self.symm_data])

        toc = timeit.default_timer()
        self.log(f"{self.title}: Punch-and-fill completed "
                         f"({toc - tic:g} seconds)")

    def delta_pdf(self):
        self.log(f"{self.title}: Calculating Delta-PDF")
        if self.pdf_file.exists():
            if self.overwrite:
                self.pdf_file.unlink()
            else:
                self.log(
                    f"{self.title}: Delta-PDF file already exists")
                return
        tic = timeit.default_timer()
        target = self.scan_entry or self.entry
        symm_data = target[self.symm_data]['filled_data'].nxvalue
        symm_data *= self.taper
        fft = np.real(scipy.fft.fftshift(
            scipy.fft.fftn(scipy.fft.fftshift(symm_data[:-1, :-1, :-1]),
                           workers=self.process_count)))
        fft *= (1.0 / np.prod(fft.shape))

        root = nxopen(self.pdf_file, 'a')
        root['entry'] = NXentry()
        root['entry/pdf'] = NXdata(
            NXfield(fft, name='pdf', compression=None, shuffle=False))

        with self:
            write_target = self._get_reduce_target()
            if self.pdf_data in write_target:
                del write_target[self.pdf_data]
            pdf = NXlink('/entry/pdf/pdf', file=self.pdf_file, name='pdf')

            dl, dk, dh = [(ax[1]-ax[0]).nxvalue
                          for ax in write_target[self.symm_data].nxaxes]
            x = NXfield(scipy.fft.fftshift(scipy.fft.fftfreq(
                fft.shape[2], dh)), name='x', scaling_factor=self.refine.a)
            y = NXfield(scipy.fft.fftshift(scipy.fft.fftfreq(
                fft.shape[1], dk)), name='y', scaling_factor=self.refine.b)
            z = NXfield(scipy.fft.fftshift(scipy.fft.fftfreq(
                fft.shape[0], dl)), name='z', scaling_factor=self.refine.c)
            write_target[self.pdf_data] = NXdata(pdf, (z, y, x))
            write_target[self.pdf_data].attrs['angles'] = (
                self.refine.lattice_parameters[3:])
            self.add_title(write_target[self.pdf_data])
        self.consolidate((self.scan_entry or self.entry)[self.pdf_data])

        self.log(f"'{self.pdf_data}' added to entry")
        toc = timeit.default_timer()
        self.log(f"{self.title}: Delta-PDF calculated "
                         f"({toc - tic:g} seconds)")

    def nxsum(self, scan_list):
        if not self.wrapper_file.exists() or self.overwrite:
            for e in self.entries:
                reduce = NXReduce(self.root[e])
                status = reduce.check_sum_files(scan_list)
                if not status:
                    return status
            self.directory.mkdir(exist_ok=True)
            self.log("Creating sum file")
            self.configure_sum_file(scan_list)
            self.log("Sum file created")
        else:
            self.log("Sum file already exists")

    def configure_sum_file(self, scan_list):
        shutil.copyfile(str(self.base_directory.joinpath(
            self.sample+'_'+scan_list[0]+'.nxs'), self.wrapper_file))
        with self:
            if 'nxcombine' in self.root['entry']:
                del self.root['entry/nxcombine']
            if 'nxmasked_combine' in self.root['entry']:
                del self.root['entry/nxmasked_combine']
            for e in self.entries:
                entry = self.root[e]
                if 'data' in entry:
                    if 'data' in entry['data']:
                        del entry['data/data']
                    entry['data/data'] = NXlink(
                        '/entry/data/data',
                        self.directory / (entry.nxname + '.h5'))
                    if 'data_mask' in entry['data']:
                        mask_file = self.directory.joinpath(
                            f'{entry.nxname}_mask.h5')
                        del entry['data/data_mask']
                        entry['data/data_mask'] = NXlink('/entry/mask',
                                                         mask_file)
                if 'nxtransform' in entry:
                    del entry['nxtransform']
                if 'nxmasked_transform' in entry:
                    del entry['nxmasked_transform']
        self.db.update_file(self.wrapper_file)

    def nxreduce(self):
        if self.combine:
            if self.regular:
                self.nxcombine()
            if self.mask:
                self.nxcombine(mask=True)
        if self.pdf:
            if self.regular:
                if self.complete('nxcombine'):
                    self.nxpdf()
                else:
                    self.log("Skipping nxpdf: nxcombine has not completed")
            if self.mask:
                if self.complete('nxmasked_combine'):
                    self.nxpdf(mask=True)
                else:
                    self.log(
                        "Skipping nxmasked_pdf: nxmasked_combine has not "
                        "completed")

    def queue(self, command, args=None):
        """ Add tasks to the server's fifo, and log this in the database """
        task = self.build_command(command, args=args)
        if task:
            self.server.add_task(task)

    def queue_db_rows(self):
        """Insert DB rows for the combined tasks; return the task list."""
        tasks = []
        if self.combine:
            tasks.append('combine')
            if self.regular:
                self.queue_task('nxcombine')
            if self.mask:
                self.queue_task('nxmasked_combine')
        if self.pdf:
            tasks.append('pdf')
            if self.regular:
                self.queue_task('nxpdf')
            if self.mask:
                self.queue_task('nxmasked_pdf')
        return tasks

    def build_command(self, command, tasks=None, args=None, entries=None):
        """Return the command for this scan's combine and PDF tasks.

        Unlike the per-entry command, this takes no ``--entries``, since
        the tasks operate on the scan as a whole. Returns None if no
        tasks are selected.
        """
        if tasks is None:
            tasks = self.queue_db_rows()
        if not tasks:
            return None

        if self.regular:
            tasks.append('regular')
        if self.mask:
            tasks.append('mask')
        if self.overwrite:
            tasks.append('overwrite')

        def switches(args):
            d = vars(args)
            s = [f"--{k} {d[k]}" if d[k] is not True else f"--{k}"
                 for k in d if d[k] and k != 'queue']
            return ' '.join(s)

        if args:
            if 'directory' in args:
                args.directory = str(Path(args.directory).resolve())
            return f"{command} {switches(args)}"
        subentry_arg = (f" --subentry {self.subentry_name}"
                        if self.subentry_name else "")
        return (f"{command} --directory {self.directory}{subentry_arg} "
                f"--{' --'.join(tasks)}")
