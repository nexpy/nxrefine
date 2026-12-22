# -----------------------------------------------------------------------------
# Copyright (c) 2021-2026, Argonne National Laboratory.
#
# Distributed under the terms of an Open Source License.
#
# The full license is in the file LICENSE.pdf, distributed with this software.
# -----------------------------------------------------------------------------

import tempfile
from functools import partial
from pathlib import Path

import gemmi
import numpy as np
from nexusformat.nexus import NXdata, NXfield, nxopen, nxsetconfig

from .nxutils import NXExecutor, as_completed


def triclinic(data):
    """Laue group: -1"""
    outarr = np.nan_to_num(data)
    outarr += np.flip(outarr)
    return outarr


def monoclinic(data):
    """Laue group: 2/m"""
    outarr = np.nan_to_num(data)
    outarr += np.rot90(outarr, 2, (0, 2))
    outarr += np.flip(outarr, 1)
    return outarr


def orthorhombic(data):
    """Laue group: mmm"""
    outarr = np.nan_to_num(data)
    outarr += np.flip(outarr, 0)
    outarr += np.flip(outarr, 1)
    outarr += np.flip(outarr, 2)
    return outarr


def tetragonal1(data):
    """Laue group: 4/m"""
    outarr = np.nan_to_num(data)
    outarr += np.rot90(outarr, 1, (1, 2))
    outarr += np.rot90(outarr, 2, (1, 2))
    outarr += np.flip(outarr, 0)
    return outarr


def tetragonal2(data):
    """Laue group: 4/mmm"""
    outarr = np.nan_to_num(data)
    outarr += np.rot90(outarr, 1, (1, 2))
    outarr += np.rot90(outarr, 2, (1, 2))
    outarr += np.rot90(outarr, 2, (0, 1))
    outarr += np.flip(outarr, 0)
    return outarr


def _cyclic_sum(data):
    """Sum the three cyclic permutations of the original array once each."""
    if len(set(data.shape)) != 1:
        raise ValueError("Cyclic axis permutations require equal grid sizes")
    base = np.nan_to_num(data)
    result = base + base.transpose(1, 2, 0)
    result += base.transpose(2, 0, 1)
    return result


def _hk_operations(group):
    """Return distinct (h, k) maps preserving l, including Friedel mates."""
    # Ignore translations and centring. Each rotation and its negative
    # have the same representative after choosing the sign that fixes l.
    maps = set()
    for op in group.operations().sym_ops:
        sign = op.apply_to_hkl([0, 0, 1])[2]
        a, c, _ = op.apply_to_hkl([1, 0, 0])
        b, d, _ = op.apply_to_hkl([0, 1, 0])
        maps.add((sign*a, sign*b, sign*c, sign*d))
    return sorted(maps)


def hexagonal(data, space_group='P 6/m'):
    """Laue sum for trigonal and hexagonal data stored in (l, k, h) order.

    On hexagonal axes a rotation mixes h and k. The rectangular window
    need not cover an entire orbit. Gather only in-bounds samples of the
    original grid, so missing values contribute neither signal nor weight.
    """
    group = gemmi.SpaceGroup(space_group)
    if group.ext == 'R':
        # Primitive rhombohedral axes use cyclic h, k, l permutations.
        result = _cyclic_sum(data)
        if group.laue_str() == '-3m':
            result += result.swapaxes(1, 2)
        result += np.flip(result)
        return result

    _, nk, nh = data.shape
    if nk % 2 == 0 or nh % 2 == 0:
        raise ValueError("Hexagonal axes require a grid point at h = k = 0")
    base = np.nan_to_num(data)
    result = np.zeros_like(base)
    k, h = np.ogrid[:nk, :nh]
    k, h = k - nk//2, h - nh//2
    for a, b, c, d in _hk_operations(group):
        hi = a*h + b*k + nh//2
        ki = c*h + d*k + nk//2
        valid = (hi >= 0) & (hi < nh) & (ki >= 0) & (ki < nk)
        # One index map per hk plane, never a 3D table of voxel indices.
        source = np.where(valid, ki*nh + hi, 0)
        for plane, dest in zip(base, result):
            np.add(dest, np.take(plane, source), out=dest, where=valid)
    result += np.flip(result)
    return result


def cubic1(data):
    """Laue group: m-3 (three cyclic permutations and eight sign choices)."""
    outarr = _cyclic_sum(data)
    outarr += np.flip(outarr, 0)
    outarr += np.flip(outarr, 1)
    outarr += np.flip(outarr, 2)
    return outarr


def cubic2(data):
    """Laue group: m-3m (six permutations and eight sign choices)."""
    outarr = _cyclic_sum(data)
    outarr += outarr.swapaxes(1, 2)
    outarr += np.flip(outarr, 0)
    outarr += np.flip(outarr, 1)
    outarr += np.flip(outarr, 2)
    return outarr


def symmetrize_entries(symm_function, data_type, data_file, data_path):
    nxsetconfig(lock=3600, lockexpiry=28800)
    with nxopen(data_file, 'r') as data_root:
        data_path = Path(data_path).name
        for i, entry in enumerate([e for e in data_root if e[-1].isdigit()]):
            group = data_root[entry][data_path]
            data_size = int(group.nxsignal.nbytes / 1e6) + 1000
            nxsetconfig(memory=data_size)
            if data_type == 'signal':
                values = group.nxsignal.nxvalue
            elif group.nxweights is not None:
                values = group.nxweights.nxvalue
            else:
                # Every unweighted entry contributes to the denominator.
                values = (group.nxsignal.nxvalue > 0).astype(group.nxsignal.dtype)
            if i == 0:
                data = values
            else:
                data += values
            del values
    result = symm_function(data)
    with nxopen(tempfile.mkstemp(suffix='.nxs')[1], mode='w') as root:
        root['data'] = NXfield(
            result, name='data', compression=None, shuffle=False)
    return data_type, root.nxfilename


def symmetrize_data(symm_function, data_type, data_file, data_path):
    nxsetconfig(lock=3600, lockexpiry=28800)
    with nxopen(data_file, 'r') as data_root:
        data_size = int(data_root[data_path].nbytes / 1e6) + 1000
        nxsetconfig(memory=data_size)
        if data_type == 'signal':
            data = data_root[data_path].nxvalue
        else:
            signal = data_root[data_path].nxvalue
            data = np.zeros(signal.shape, signal.dtype)
            data[np.where(signal > 0)] = 1
    result = symm_function(data)
    with nxopen(tempfile.mkstemp(suffix='.nxs')[1], mode='w') as root:
        root['data'] = NXfield(
            result, name='data', compression=None, shuffle=False)
    return data_type, root.nxfilename


laue_functions = {'-1': triclinic,
                  '2/m': monoclinic,
                  'mmm': orthorhombic,
                  '4/m': tetragonal1,
                  '4/mmm': tetragonal2,
                  '-3': partial(hexagonal, space_group='P -3'),
                  '-3m': partial(hexagonal, space_group='P -3 m 1'),
                  '6/m': hexagonal,
                  '6/mmm': partial(hexagonal, space_group='P 6/m m m'),
                  'm-3': cubic1,
                  'm-3m': cubic2}


def _check_grid(data, rhombohedral):
    """Validate the sampling when NeXus reciprocal axes are available."""
    if not isinstance(data, NXdata):
        return
    names = ('Qh', 'Qk', 'Ql')
    if not all(name in data for name in names):
        return
    steps = []
    for name in names:
        axis = np.asarray(data[name].nxvalue, dtype=float)
        if len(axis) < 2:
            if name == 'Ql' and not rhombohedral and np.allclose(axis, 0):
                continue
            raise ValueError(f"Cannot determine sampling of {name}")
        step = (axis[-1] - axis[0]) / (len(axis) - 1)
        expected = np.linspace(-axis[-1], axis[-1], len(axis))
        if step == 0 or not np.allclose(axis, expected, atol=abs(step)*1e-4):
            raise ValueError(f"{name} must be regular and centred on zero")
        if name != 'Ql' or rhombohedral:
            steps.append(step)
    if not np.allclose(steps, steps[0], atol=0):
        raise ValueError("Axes mixed by symmetry must have equal grid steps")


class NXSymmetry:

    def __init__(self, data, laue_group=None, space_group=None):
        self.symm_function = laue_functions.get(laue_group, triclinic)
        if laue_group in ('-3', '-3m', '6/m', '6/mmm'):
            # A Laue symbol alone cannot distinguish -31m from -3m1.
            group = gemmi.SpaceGroup(space_group) if space_group else None
            if group and group.laue_str() == laue_group:
                self.symm_function = partial(hexagonal, space_group=group.xhm())
            elif laue_group == '-3m':
                raise ValueError("Specify a matching space group for -3m "
                                 "to determine the mirror setting")
            _check_grid(data, group is not None and group.ext == 'R')
        self.data_file = data.nxfilename
        self.data_path = data.nxpath

    def symmetrize(self, entries=False):
        if entries:
            symmetrize = symmetrize_entries
        else:
            symmetrize = symmetrize_data
        with NXExecutor(max_workers=2) as executor:
            futures = []
            for data_type in ['signal', 'weights']:
                futures.append(executor.submit(
                    symmetrize, self.symm_function, data_type,
                    self.data_file, self.data_path))
        for future in as_completed(futures):
            data_type, result_file = future.result()
            with nxopen(result_file, 'r') as result_root:
                if data_type == 'signal':
                    signal = result_root['data'].nxvalue
                else:
                    weights = result_root['data'].nxvalue
            Path(result_file).unlink()
        with np.errstate(divide='ignore', invalid='ignore'):
            result = np.where(weights > 0, signal / weights, 0.0)
        return result
