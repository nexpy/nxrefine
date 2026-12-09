from nxrefine.nxserver import workflow_command

PY = '/opt/anaconda3/envs/nxrefine/bin/python3.12'
BIN = '/opt/anaconda3/envs/nxrefine/bin'
REDUCE = ['--directory', '/amp/s2/180K', '--entries', 'f1', 'f2', 'f3',
          '--prepare', '--transform']


def test_nxreduce_listed():
    command = workflow_command([PY, f'{BIN}/nxreduce'] + REDUCE)
    assert command == 'nxreduce ' + ' '.join(REDUCE)


def test_bare_commands_listed():
    assert workflow_command([f'{BIN}/nxlink', '-d', 'x']) == 'nxlink -d x'
    assert workflow_command([PY, f'{BIN}/nxfind', '-d', 'x']) == 'nxfind -d x'


def test_noise_excluded():
    for cmdline in (
            [PY, f'{BIN}/nexpy'],
            [PY, f'{BIN}/nexpy', '-r'],
            [PY, f'{BIN}/nxserver', 'start'],
            ['bash', '-c', 'nxrefine && conda remove -n nxrefine julia'],
            [PY, '-c', 'from multiprocessing.spawn import spawn_main'],
            [], None):
        assert workflow_command(cmdline) is None
