"""Check Laue sums against explicit reciprocal-space orbits."""

from pathlib import Path
from types import SimpleNamespace

import gemmi
import numpy as np
import pytest
from nexusformat.nexus import NXdata, NXentry, NXfield, nxopen

from nxrefine.nxsymmetry import NXSymmetry, laue_functions, symmetrize_entries


def expected(shape, hkl, symbol):
    """Scatter one unit per operation, retaining special-position multiplicity."""
    group = gemmi.SpaceGroup(symbol).operations()
    counts = np.zeros(shape)
    for op in group.sym_ops:
        target = np.array(op.apply_to_hkl(hkl))
        for sign in ([1] if group.is_centrosymmetric() else [1, -1]):
            index = np.array(shape)//2 + sign*target[::-1]
            if np.all(index >= 0) and np.all(index < shape):
                counts[tuple(index)] += 1
    return counts


def peak(hkl, shape=(13, 13, 13)):
    data = np.zeros(shape, dtype=np.float32)
    data[tuple(np.array(shape)//2 + np.array(hkl[::-1]))] = 1
    return data


@pytest.mark.parametrize('symbol', [
    'P -1', 'P 1 2/m 1', 'P m m m', 'P 4/m', 'P 4/m m m',
    'P -3', 'P -3 m 1', 'P 6/m', 'P 6/m m m', 'P m -3', 'P m -3 m',
])
@pytest.mark.parametrize('hkl', [(1, 3, 5), (0, 0, 2), (0, 0, 0)])
def test_laue_sum(symbol, hkl):
    data = peak(hkl)
    operation = laue_functions[gemmi.SpaceGroup(symbol).laue_str()]
    result = operation(data)
    np.testing.assert_array_equal(result, expected(data.shape, hkl, symbol))
    np.testing.assert_array_equal(data, peak(hkl))
    assert result.dtype == data.dtype


@pytest.mark.parametrize('symbol', [
    'P 3 1 m', 'P 3 m 1', 'P 31 2 1', 'P 63 m c',
    'R 3:H', 'R 3:R', 'R -3 m:H', 'R -3 m:R',
])
def test_setting_and_friedel_mates(symbol):
    data = peak((1, 3, 5))
    meta = SimpleNamespace(nxfilename='', nxpath='')
    laue = gemmi.SpaceGroup(symbol).laue_str()
    operation = NXSymmetry(meta, laue, space_group=symbol).symm_function
    result = operation(data)
    np.testing.assert_array_equal(result, expected(data.shape, (1, 3, 5), symbol))


@pytest.mark.parametrize('laue', ['m-3', 'm-3m', '-3', '-3m', '6/m', '6/mmm'])
def test_weighted_mean(laue):
    b = (3, 5, 1) if laue.startswith('m') else (3, -4, 5)
    first, second = peak((1, 3, 5)), peak(b)
    operation = laue_functions[laue]
    signal = operation(10*first + 80*second)
    weights = operation(first + 2*second)
    valid = weights > 0
    assert valid[first.astype(bool)].all() and valid[second.astype(bool)].all()
    np.testing.assert_allclose(signal[valid] / weights[valid], 30)


def test_rectangular_window_does_not_wrap():
    # The h+k coordinate of some mates is outside this sampled hk plane.
    hkl = (4, 2, 1)
    data = peak(hkl, (5, 7, 11))
    data[0, 0, 0] = np.nan
    result = laue_functions['6/mmm'](data)
    np.testing.assert_array_equal(result, expected(data.shape, hkl, 'P 6/m m m'))


def test_grid_and_setting_checks():
    axes = [NXfield(np.arange(-3, 4)*step, name=name)
            for name, step in [('Ql', .2), ('Qk', .1), ('Qh', .05)]]
    data = NXdata(NXfield(np.zeros((7, 7, 7)), name='v'), axes)
    with pytest.raises(ValueError, match='equal grid steps'):
        NXSymmetry(data, '6/m')
    with pytest.raises(ValueError, match='mirror setting'):
        NXSymmetry(data, '-3m')


@pytest.mark.parametrize('weights, mean', [
    ((None, None), 45), ((1, 2), 30), ((2, None), 30), ((None, 2), 30),
])
def test_multiple_entries(tmp_path, weights, mean):
    path = tmp_path / 'scans.nxs'
    with nxopen(path, 'w') as root:
        for name, hkl, y, w in [('f1', (1, 3, 5), 10, weights[0]),
                               ('f2', (3, 5, 1), 80, weights[1])]:
            root[name] = NXentry()
            group = NXdata(NXfield(y*peak(hkl), name='v'))
            if w is not None:
                group.nxweights = NXfield(w*peak(hkl), name='n')
            root[name]['transform'] = group

    results = {}
    for kind in ('signal', 'weights'):
        _, filename = symmetrize_entries(laue_functions['m-3'], kind, path,
                                         '/f1/transform')
        try:
            with nxopen(filename, 'r') as root:
                results[kind] = root['data'].nxvalue
        finally:
            Path(filename).unlink()
    valid = results['weights'] > 0
    assert valid.sum() == 24
    np.testing.assert_allclose(results['signal'][valid] / results['weights'][valid],
                               mean)
