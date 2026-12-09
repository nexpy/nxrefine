# -----------------------------------------------------------------------------
# Copyright (c) 2018-2026, Argonne National Laboratory.
#
# Distributed under the terms of an Open Source License.
#
# The full license is in the file LICENSE.pdf, distributed with this software.
# -----------------------------------------------------------------------------

"""Server that dispatches NXRefine workflow tasks through Parsl.

Tasks are shell commands, normally one `nxreduce` invocation covering
every entry in a scan. They are submitted either one at a time with
`NXServer.add_task` or as a batch with `NXServer.submit_batch`, which
records the size of the batch so that the dispatcher can choose an
appropriate allocation for it.

Three server types are supported. In `direct` mode, commands run in
this process as they are submitted. In `multicore` and `multinode`
modes, they are written to a file queue and dispatched by a daemon,
which is what allows a task to be queued while the server is down.

The Parsl configuration itself lives in `nxrefine.parsl`, or in the
site-specific module named by the `config` setting in the `[parsl]`
section.
"""

import os
import re
import shutil
import sqlite3
import time
import uuid
from configparser import ConfigParser
from datetime import datetime
from pathlib import Path
from queue import Empty, Queue

import psutil
from nexusformat.nexus import NeXusError, NXLock
from persistqueue import Queue as FileQueue
from persistqueue.exceptions import Empty as FileEmpty
from persistqueue.serializers import json

from .nxdaemon import NXDaemon
from .parsl import import_config
from .nxsettings import NXSettings

POLL_INTERVAL = 5
LOCK_TIMEOUT = 10
LOCK_EXPIRY = 60
STATUS_INTERVAL = 600
CONTROL_COMMANDS = ('stop', 'resume', 'abort')
WORKFLOW_COMMANDS = ('nxcombine', 'nxfind', 'nxlink', 'nxload', 'nxmax',
                     'nxparent', 'nxpdf', 'nxprepare', 'nxready', 'nxreduce',
                     'nxrefine', 'nxsum', 'nxtransform')


def workflow_command(cmdline):
    """Return a workflow command line as a string, or None.

    A process is a workflow command only if the program it runs, or the
    script passed to a Python interpreter, is named exactly as one of
    WORKFLOW_COMMANDS. Matching on the executable rather than on the whole
    command line excludes shells, conda and nexpy processes whose paths or
    arguments merely contain a command name. The returned string starts at
    the command name, with any interpreter or directory prefix removed.
    """
    if not cmdline:
        return None
    program = Path(cmdline[0]).name
    if program.startswith('python') and len(cmdline) > 1:
        name = Path(cmdline[1]).name
        arguments = cmdline[2:]
    else:
        name = program
        arguments = cmdline[1:]
    if name in WORKFLOW_COMMANDS:
        return ' '.join([name] + list(arguments))
    return None


def workflow_processes():
    """Return the sorted command lines of the running workflow commands."""
    commands = set()
    for process in psutil.process_iter(['cmdline']):
        command = workflow_command(process.info['cmdline'])
        if command:
            commands.add(command)
    return sorted(commands)


def task_matches(name, sample, label, scan):
    """Return True if a task log name belongs to a scan.

    Task logs are named '<sample>_<label>_<scan>_<command>_<entries>' with
    a timestamp. Older logs are named '<command>_<label>_<scan>_<entries>'
    and do not contain the sample.

    Parameters
    ----------
    name : str
        Name of the task log, without its extension.
    sample : str
        Name of the sample.
    label : str
        Name of the sample label.
    scan : str
        Name of the scan directory.
    """
    if name.startswith(f"{sample}_{label}_{scan}_"):
        return True
    return bool(re.match(rf"nx[a-z]+_{re.escape(label)}_{re.escape(scan)}_",
                         name))


def get_servers():
    """Return a list of available server types

    Returns
    -------
    list of str
        Names of valid server types
    """
    return ['direct', 'multicore', 'multinode']


class NXFileQueue(FileQueue):
    """A file-based queue with locked access.

    Items are stored as dictionaries carrying the command and, when the
    command was submitted as part of a batch, the identity and size of
    that batch. Bare strings written by an earlier version are still
    read correctly.
    """

    def __init__(self, directory, autosave=False):
        """
        Create a file-based queue with locked access.

        Parameters
        ----------
        directory : str or Path
            Path to the directory for the queue.
        autosave : bool, optional
            Autosave the queue after every put or get operation, by
            default False
        """
        self.directory = Path(directory)
        self.directory.mkdir(mode=0o777, exist_ok=True)
        tempdir = self.directory / 'tempdir'
        tempdir.mkdir(mode=0o777, exist_ok=True)
        self.lock = NXLock(self.directory / 'filequeue', timeout=LOCK_TIMEOUT,
                           expiry=LOCK_EXPIRY)
        with self.lock:
            super().__init__(directory, serializer=json, autosave=autosave,
                             tempdir=tempdir)
            self.fix_access()

    def __repr__(self):
        return f"NXFileQueue('{self.directory}')"

    def __enter__(self):
        self.lock.acquire()
        self.info = self._loadinfo()
        self.reopen()

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.fix_access()
        self.lock.release()

    def reopen(self):
        """Reopen the chunk files described by the queue information.

        The base class opens the head and tail files once and reads from
        the handles it kept, so a queue that another process has cleared
        or replaced leaves this one reading a file that is no longer the
        queue. Reading the information back from disk is not enough on
        its own; the handles have to be moved to match it.
        """
        head = self.info['head'][0]
        tail, _, offset = self.info['tail']
        self.headf.close()
        self.tailf.close()
        self.headf = self._openchunk(head, 'ab+')
        self.tailf = self._openchunk(tail)
        self.tailf.seek(offset)

    def put(self, item, block=True, timeout=None):
        """Add an NXTask, or a bare command, to the queue."""
        if isinstance(item, NXTask):
            item = item.payload()
        elif not isinstance(item, dict):
            item = {'command': str(item)}
        with self:
            super().put(item, block=block, timeout=timeout)

    def get(self, block=True, timeout=None):
        """Return the next item in the queue as an NXTask."""
        with self:
            item = super().get(block=block, timeout=timeout)
        return NXTask.from_payload(item)

    def queued_tasks(self):
        """Return the NXTasks still remaining in the queue."""
        with self:
            tasks = []
            while self.qsize() > 0:
                tasks.append(NXTask.from_payload(super().get(timeout=0)))
        return tasks

    def fix_access(self):
        """Ensure that the file queue pointer is readable."""
        for f in [f for f in self.directory.iterdir() if f.is_file()]:
            try:
                self.directory.joinpath(f).chmod(0o666)
            except Exception:
                pass
        for f in [f for f in self.directory.iterdir() if f.is_dir()]:
            try:
                self.directory.joinpath(f).chmod(0o777)
            except Exception:
                pass


class NXTask:
    """A command waiting to be dispatched.

    Attributes
    ----------
    command : str
        The shell command to be run.
    batch_id : str or None
        Identifies the batch the command was submitted with, so that
        the grouping survives a restart of the server.
    batch_size : int
        Number of commands in that batch, used to choose the executor.
    """

    def __init__(self, command, batch_id=None, batch_size=1):
        self.command = str(command)
        self.name = self.command.split()[0] if self.command else ''
        self.batch_id = batch_id
        self.batch_size = batch_size

    def __repr__(self):
        return f"NXTask('{self.name}')"

    @classmethod
    def from_payload(cls, payload):
        """Return an NXTask read from a queue entry."""
        if isinstance(payload, dict):
            return cls(payload.get('command', ''),
                       batch_id=payload.get('batch_id'),
                       batch_size=payload.get('batch_size', 1))
        return cls(payload)

    def payload(self):
        """Return this task as a queue entry."""
        return {'command': self.command, 'batch_id': self.batch_id,
                'batch_size': self.batch_size}

    def argument(self, switches):
        """Return the values following the first switch that is present.

        Parameters
        ----------
        switches : list of str
            Equivalent spellings of the switch, such as
            `['--directory', '-d']`.

        Returns
        -------
        list of str
            Words between the switch and the next one, which is empty
            if the switch does not appear in the command.
        """
        words = self.command.split()
        for switch in switches:
            if switch in words[:-1]:
                values = []
                for word in words[words.index(switch)+1:]:
                    if word.startswith('-'):
                        break
                    values.append(word)
                return values
        return []

    @property
    def label(self):
        """Return a name identifying this task in its log files.

        The name is ordered from most to least specific:
        sample, scan label, scan name, command, entries. Putting the
        sample first makes a list of log names scannable by experiment.
        Entries are appended so that per-entry commands dispatched for
        the same scan produce distinct names.
        """
        parts = []
        directory = self.argument(['--directory', '-d'])
        if directory:
            dir_parts = Path(directory[0]).parts
            # Take up to three trailing components: sample (-3), scan
            # label (-2), and scan name (-1). Fall back gracefully when
            # the path is shallower than three levels.
            parts.extend(dir_parts[max(-3, -len(dir_parts)):])
        parts.append(self.name)
        parts.extend(self.argument(['--entries', '-e']))
        return '_'.join(parts)


class NXServer(NXDaemon):

    def __init__(self, directory=None, server_type=None):
        self.pid_name = 'nxserver'
        self.initialize(directory, server_type)
        self._task_queue = None
        self._config = None
        self._module = None
        self._apps = None
        self.tasks = {}
        self.prefixes = set()
        if self.server_type != 'direct':
            super(NXServer, self).__init__(self.pid_name, self.pid_file)

    def __repr__(self):
        return f"NXServer(directory='{self.directory}')"

    def get_directory(self):
        home_settings_file = Path.home() / '.nxserver' / 'settings.ini'
        if 'NX_SERVER' in os.environ:
            return Path(os.environ['NX_SERVER'])
        elif home_settings_file.exists():
            home_settings = ConfigParser()
            home_settings.read(home_settings_file)
            if home_settings.has_option('setup', 'directory'):
                return Path(home_settings.get('setup', 'directory'))
        else:
            return None

    def save_directory(self):
        Path.home().joinpath('.nxserver').mkdir(exist_ok=True)
        home_settings_file = Path.home() / '.nxserver' / 'settings.ini'
        home_settings = ConfigParser()
        if home_settings_file.exists():
            home_settings.read(home_settings_file)
        if 'setup' not in home_settings.sections():
            home_settings.add_section('setup')
        home_settings.set('setup', 'directory', str(self.directory))
        with open(home_settings_file, 'w') as f:
            home_settings.write(f)

    def log_setting(self, option, default):
        """Return a non-negative number from the server settings."""
        try:
            value = float(self.settings.get('server', option))
        except Exception:
            return default
        return value if value >= 0 else default

    def initialize(self, directory, server_type):
        if directory is None:
            self.settings = NXSettings(directory=self.get_directory())
            self.directory = self.settings.directory
        else:
            self.settings = NXSettings(directory=directory)
            self.directory = self.settings.directory
            self.save_directory()
        if server_type:
            if server_type == 'None' or server_type == 'none':
                server_type = 'direct'
            self.server_type = server_type
            self.settings.set('server', 'type', server_type)
            self.settings.save()
        elif self.settings.has_option('server', 'type'):
            self.server_type = self.settings.get('server', 'type')
            if self.server_type == 'None' or self.server_type == 'none':
                self.server_type = 'direct'
        else:
            self.server_type = 'direct'
        if self.server_type == 'multinode':
            self.cpus = []
        else:
            if self.settings.has_option('server', 'cores'):
                cpu_count = int(self.settings.get('server', 'cores'))
                if cpu_count > psutil.cpu_count():
                    cpu_count = psutil.cpu_count()
            else:
                cpu_count = psutil.cpu_count()
            self.cpus = ['cpu'+str(cpu) for cpu in range(1, cpu_count+1)]
        self.concurrent = self.settings.get('server', 'concurrent')
        self.log_limit = self.log_setting('log_limit', 50)
        self.log_days = self.log_setting('log_days', 0)
        self.server_log = self.directory / 'nxserver.log'
        self.pid_file = self.directory / 'nxserver.pid'
        self.queue_directory = self.directory / 'task_list'
        self.parsl_directory = self.directory / 'parsl'
        self.log_directory = self.parsl_directory / 'task_logs'
        self.monitoring_db = self.parsl_directory / 'monitoring.db'

    @property
    def task_queue(self):
        if self._task_queue is None:
            if self.server_type == 'direct':
                self._task_queue = Queue()
            else:
                self._task_queue = NXFileQueue(self.queue_directory,
                                               autosave=True)
        return self._task_queue

    @property
    def parsl_options(self):
        """Settings passed to the Parsl configuration functions."""
        options = {}
        if 'parsl' in self.settings.sections():
            options = {option: self.settings.get('parsl', option)
                       for option in self.settings.options('parsl')}
        options['server_type'] = self.server_type
        options['cores'] = len(self.cpus) or 1
        options['directory'] = str(self.directory)
        options['log'] = self.log
        return options

    def set_cores(self, cpu_count):
        """Select number of cores"""
        try:
            cpu_count = int(cpu_count)
        except ValueError:
            raise NeXusError('Number of cores must be a valid integer')
        self.settings.set('server', 'cores', cpu_count)
        self.settings.save()
        self.cpus = ['cpu'+str(cpu) for cpu in range(1, cpu_count+1)]

    def log(self, message):
        with NXLock(self.server_log, timeout=60, expiry=60):
            with open(self.server_log, 'a') as f:
                f.write(datetime.now().strftime("%Y-%m-%d %H:%M:%S") + ' ' +
                        str(message) + '\n')

    def build_config(self):
        """Return the Parsl configuration and the module defining it.

        Building the configuration reads every `[parsl]` setting but
        starts nothing, so it is both what finds an unusable setting and
        safe to call before the server is daemonized.

        Returns
        -------
        tuple of (module, parsl.config.Config)
        """
        module = import_config(self.settings.get('parsl', 'config')
                               if self.settings.has_option('parsl', 'config')
                               else None, self.directory)
        return module, module.get_config(self.parsl_options,
                                         self.parsl_directory)

    def check_config(self):
        """Check that this server can be run as a daemon.

        Daemonizing replaces stdout and stderr with `/dev/null`, so a
        configuration error found after that point can only reach the
        server log, and `run` deletes the pid file on its way out. The
        result is a `start` that reports nothing and leaves nothing
        behind. Building the configuration first means the error is
        raised while there is still a terminal to raise it to.
        """
        if self.server_type == 'direct':
            raise NeXusError("A 'direct' server runs commands as they are "
                             "submitted and has no daemon to start")
        try:
            self.build_config()
        except Exception as error:
            raise NeXusError(f"Could not configure Parsl: {error}")

    def load_parsl(self):
        """Load Parsl and define one bash app per executor.

        Parsl binds an app to its executors when the app is defined, so
        routing a command to a chosen allocation means holding a
        separate app for each executor label.
        """
        if self._apps is not None:
            return
        import parsl

        self._module, self._config = self.build_config()
        parsl.load(self._config)
        self._apps = {}
        for label in [executor.label for executor in self._config.executors]:
            self._apps[label] = self.define_app(label)
        self.log(f"Loaded Parsl with executors: {', '.join(self._apps)}")

    @staticmethod
    def define_app(label):
        """Return a bash app that runs a command on the named executor."""
        from parsl.app.app import bash_app

        @bash_app(executors=[label])
        def run_command(command, stdout=None, stderr=None):
            return command
        return run_command

    def add_executor(self, label):
        """Add an executor that the configuration did not declare.

        The configuration module makes the executor with its optional
        `large_executor` function, which is how a large batch is run in
        blocks sized to fit it. Nothing is added if the module has no
        such function or does not recognize the label.

        Parameters
        ----------
        label : str
            Label returned by the module's `select_executor`.
        """
        factory = getattr(self._module, 'large_executor', None)
        if factory is None:
            return
        try:
            executor = factory(self.parsl_options, label)
            if executor is None:
                return
            import parsl
            parsl.dfk().add_executors([executor])
            self._apps[label] = self.define_app(label)
            self.log(f"Added executor '{label}'")
        except Exception as error:
            self.log(f"Could not add executor '{label}': {error}")

    def dispatch(self, task):
        """Submit a task to the executor chosen for its batch."""
        self.load_parsl()
        label = self._module.select_executor(self.parsl_options,
                                             task.batch_size)
        if label not in self._apps:
            self.add_executor(label)
        if label not in self._apps:
            self.log(f"No executor '{label}'; using '{list(self._apps)[0]}'")
            label = list(self._apps)[0]
        self.log(f"Submitting '{task.command}' to {label}")
        prefix = self.log_prefix(task)
        self.tasks[self._apps[label](task.command,
                                     stdout=str(prefix) + '.out',
                                     stderr=str(prefix) + '.err')] = task

    def log_prefix(self, task):
        """Return a path stem no other task's log files are using.

        The whole queue is normally dispatched within a single tick, so
        the timestamp alone does not separate one task's logs from the
        next one's. A task's output file also identifies it in the
        monitoring database, where a shared name would hide every row
        but the last.
        """
        stem = task.label + datetime.now().strftime('_%Y%m%d_%H%M%S')
        prefix = self.log_directory / stem
        count = 0
        while (prefix in self.prefixes
               or Path(str(prefix) + '.out').exists()):
            count += 1
            prefix = self.log_directory / f'{stem}_{count}'
        self.prefixes.add(prefix)
        return prefix

    def reap(self):
        """Log the outcome of any tasks that have finished."""
        for future in [f for f in self.tasks if f.done()]:
            task = self.tasks.pop(future)
            try:
                future.result()
                self.log(f"Completed '{task.command}'")
            except Exception as error:
                self.log(f"Failed '{task.command}': {error}")

    def task_status(self):
        """Return what Parsl monitoring records about each task.

        The records are keyed on the task's standard output file, which
        is the only field the monitoring database and the log directory
        have in common. An empty dictionary is returned when monitoring
        is disabled, which it is for the `direct` server type.

        Returns
        -------
        dict
            Executor, status and timestamps, keyed on output file.
        """
        if not self.monitoring_db.exists():
            return {}
        query = """
            SELECT task_stdout AS log,
                   task_time_invoked AS invoked,
                   task_time_returned AS returned,
                   (SELECT task_executor FROM try
                     WHERE try.run_id = task.run_id
                       AND try.task_id = task.task_id
                     ORDER BY try.try_id DESC LIMIT 1) AS executor,
                   (SELECT task_status_name FROM status
                     WHERE status.run_id = task.run_id
                       AND status.task_id = task.task_id
                     ORDER BY status.timestamp DESC LIMIT 1) AS status
            FROM task WHERE task_stdout IS NOT NULL
        """
        try:
            with sqlite3.connect(f'file:{self.monitoring_db}?mode=ro',
                                 uri=True) as db:
                db.row_factory = sqlite3.Row
                return {row['log']: {key: row[key] for key in row.keys()
                                     if key != 'log'}
                        for row in db.execute(query)}
        except sqlite3.Error:
            return {}

    def task_records(self, limit=None, days=None, match=None):
        """Return a summary of recently dispatched tasks, newest first.

        The tasks are listed from their log files, which are written
        whatever the server type, and annotated with what the Parsl
        monitoring database knows about them when it is available.

        Parameters
        ----------
        limit : int, optional
            Maximum number of tasks to list. By default, the 'log_limit'
            server setting is used. A value of 0 means no limit.
        days : float, optional
            Only list tasks whose logs were written within this number of
            days. By default, the 'log_days' server setting is used. A
            value of 0 means no age limit.
        match : callable, optional
            Function that takes the name of a task and returns True if it
            is to be listed, by default None.
        """
        if limit is None:
            limit = self.log_limit
        if days is None:
            days = self.log_days
        if not self.log_directory.exists():
            return []
        try:
            entries = list(self.log_directory.iterdir())
        except Exception:
            return []
        logs = sorted([f for f in entries if f.suffix == '.out'],
                      key=lambda f: f.stat().st_mtime, reverse=True)
        if days:
            cutoff = time.time() - days * 86400
            logs = [f for f in logs if f.stat().st_mtime >= cutoff]
        if match:
            logs = [f for f in logs if match(f.stem)]
        if limit:
            logs = logs[:int(limit)]
        status = self.task_status() if logs else {}
        records = []
        for log in logs:
            record = {'name': log.stem, 'stdout': log,
                      'stderr': log.with_suffix('.err')}
            record.update(status.get(str(log), {}))
            records.append(record)
        return records

    def task_names(self, match=None):
        """List the names of recently dispatched tasks, newest first.

        Parameters
        ----------
        match : callable, optional
            Function that takes the name of a task and returns True if it
            is to be listed, by default None.
        """
        return [record['name'] for record in self.task_records(match=match)]

    def task_output(self, name):
        """Return the output of a dispatched task.

        Parameters
        ----------
        name : str
            Name of the task, as listed by `task_names`.
        """
        record = next((record for record in self.task_records(limit=0, days=0)
                       if record['name'] == name), None)
        if record is None:
            return f"No output for '{name}'"
        text = [' '.join(str(record[key]) for key in
                         ['executor', 'status', 'invoked', 'returned']
                         if record.get(key))]
        for key in ['stdout', 'stderr']:
            path = record[key]
            if path.exists() and path.stat().st_size:
                text.append(f'--- {path.name} ---')
                text.append(path.read_text())
        return '\n'.join(t for t in text if t) or f"No output for '{name}'"

    def run(self):
        """Dispatch commands read from the task queue.

        Any commands left in the queue when the server last stopped are
        resubmitted first, preserving their batch grouping. The loop
        then dispatches new commands until a 'stop' or 'abort' command
        is read. The server then waits for submitted tasks to finish,
        during which a 'resume' command returns it to normal operation.
        """
        self.log(f'Starting server (pid={os.getpid()})')
        try:
            self.load_parsl()
        except Exception as error:
            self.log(f"Could not configure Parsl: {error}")
            super(NXServer, self).stop()
            return
        stopped = False
        abort = False
        while True:
            time.sleep(POLL_INTERVAL)
            while True:
                task = self.read_task()
                if task is None:
                    break
                elif task.command in ('stop', 'abort'):
                    stopped = True
                    abort = task.command == 'abort'
                    break
                elif task.command == 'resume':
                    self.log("Ignoring 'resume': the server is not stopping")
                    continue
                self.submit(task)
            self.reap()
            if stopped:
                if self.drain(abort):
                    break
                stopped = abort = False
        self.log("Stopping server")
        super(NXServer, self).stop()

    def submit(self, task):
        """Dispatch a task, logging rather than raising any failure."""
        try:
            self.dispatch(task)
        except Exception as error:
            self.log(f"Could not submit '{task.command}': {error}")

    def drain(self, abort=False):
        """Wait for submitted tasks to finish, then unload Parsl.

        The queue is still read while waiting, because a task that
        has been submitted to a scheduler can wait indefinitely for
        its allocation, and the server would otherwise be unable to
        receive any instruction in the meantime. A 'resume' command
        ends the wait and leaves Parsl, and any allocation still queued
        with the scheduler, as it was. An 'abort' command cancels
        the allocations and returns the unfinished tasks to the queue.
        Anything else is dispatched as usual.

        Parameters
        ----------
        abort : bool, optional
            Cancel the allocations instead of waiting, by default False.

        Returns
        -------
        bool
            True if Parsl was unloaded, False if the server resumed.
        """
        self.log("Waiting for submitted tasks to finish")
        last_status = time.time()
        while self.tasks and not abort:
            time.sleep(POLL_INTERVAL)
            while True:
                task = self.read_task()
                if task is None:
                    break
                elif task.command == 'resume':
                    self.log("Resuming server")
                    return False
                elif task.command == 'abort':
                    abort = True
                    break
                elif task.command == 'stop':
                    continue
                self.submit(task)
            self.reap()
            if time.time() - last_status >= STATUS_INTERVAL:
                self.log(f"Still waiting for {len(self.tasks)} tasks")
                last_status = time.time()
        if abort:
            self.cancel_blocks()
        self.shutdown(wait=not abort)
        return True

    def cancel_blocks(self):
        """Cancel every allocation and return unfinished tasks to the queue.

        Tasks that were already running are lost with their allocation,
        so they are queued to run again. This is safe because each step
        of a workflow skips whatever has already been processed.
        """
        self.log("Aborting: cancelling allocations")
        try:
            import parsl
            for executor in parsl.dfk().executors.values():
                blocks = getattr(executor, 'blocks_to_job_id', None)
                if blocks:
                    executor.scale_in_facade(len(blocks))
        except Exception as error:
            self.log(f"Could not cancel allocations: {error}")
        unfinished = list(self.tasks.values())
        self.tasks.clear()
        for task in unfinished:
            self.add_task(task.command, batch_id=task.batch_id,
                          batch_size=task.batch_size)
        self.log(f"Returned {len(unfinished)} tasks to the queue")

    def start(self):
        """Check the Parsl configuration, then start the daemon."""
        self.check_config()
        super(NXServer, self).start()

    def run_foreground(self):
        """Run the server in this terminal instead of as a daemon.

        The pid file is still written, so a server run this way is
        visible to `status` and can be stopped in the usual way.
        """
        self.check_config()
        with open(self.pid_file, 'w') as f:
            f.write(f'{os.getpid()}\n{self.pid_node}\n')
        try:
            self.run()
        finally:
            self.pid_file.unlink(missing_ok=True)

    def add_task(self, tasks, batch_id=None, batch_size=1):
        """Add one or more commands to the server queue.

        Parameters
        ----------
        tasks : str or list of str
            Commands to be queued, either as a list or separated by
            newlines.
        batch_id : str, optional
            Identifier shared by every command in a batch.
        batch_size : int, optional
            Number of commands in that batch, by default 1.
        """
        if isinstance(tasks, str):
            tasks = tasks.split('\n')
        queued = self.queued_tasks()
        for command in [task for task in tasks if task]:
            if command not in CONTROL_COMMANDS and command in queued:
                continue
            task = NXTask(command, batch_id=batch_id, batch_size=batch_size)
            if (self.server_type == 'direct'
                    and command not in CONTROL_COMMANDS):
                self.dispatch(task)
            else:
                self.task_queue.put(task)
            queued.append(command)

    def submit_batch(self, commands):
        """Submit a group of commands to be run in one allocation.

        Recording the size of the batch is what allows the dispatcher
        to pick an allocation that fits it, so this should be preferred
        to calling `add_task` for each command in turn.

        Parameters
        ----------
        commands : list of str
            Commands to be queued, normally one per scan.

        Returns
        -------
        str or None
            The batch identifier, or None if there was nothing to do.
        """
        commands = [command for command in commands if command]
        if not commands:
            return None
        batch_id = uuid.uuid4().hex[:8]
        self.add_task(commands, batch_id=batch_id, batch_size=len(commands))
        return batch_id

    def read_task(self):
        """Read the next task from the server queue.

        The queue is discarded after an unexpected error so that the
        next poll builds it again from disk. Without that, one unreadable
        entry would be met on every poll from then on, and the server
        could no longer read anything, including its own stop command.
        """
        try:
            return self.task_queue.get(block=False)
        except (FileEmpty, Empty):
            return None
        except Exception as error:
            self.log(str(error))
            self._task_queue = None
            return None

    def remove_task(self, task):
        """Remove task from the server queue."""
        tasks = [t for t in self.pending_tasks() if t.command != task]
        self.clear()
        for t in tasks:
            self.add_task(t.command, batch_id=t.batch_id,
                          batch_size=t.batch_size)

    def pending_tasks(self):
        """List the NXTasks remaining on the server queue."""
        if self.server_type == 'direct':
            return list(self.task_queue.queue)
        queue = NXFileQueue(self.queue_directory, autosave=False)
        return queue.queued_tasks()

    def queued_tasks(self):
        """List the commands remaining on the server queue."""
        return [task.command for task in self.pending_tasks()]

    def status(self):
        if self.server_type == 'direct':
            return "Server is configured to run commands directly"
        else:
            return super(NXServer, self).status()

    def is_running(self):
        """
        Check if the server is running.

        If the server is running in direct mode, this is done by
        checking if Parsl has been loaded in this process. Otherwise, it
        is done by calling the NXDaemon class method.
        """
        if self.server_type == 'direct':
            return self._apps is not None
        else:
            return super(NXServer, self).is_running()

    def stop(self):
        """Stop the server when active tasks are completed.

        The stop command is queued whenever a server process is
        recorded, whichever node it was started on. A cluster normally
        has several login nodes, and `is_running` is false on all but
        the one holding the server, so testing it here would make `stop`
        do nothing unless it happened to be called from that node. The
        file queue is shared, so the daemon reads the command wherever
        it is running.
        """
        if self.server_type == 'direct':
            if self.is_running():
                self.shutdown()
        elif self.get_process()[0]:
            self.add_task('stop')

    def abort(self):
        """Stop the server, cancelling its allocations without waiting.

        Allocations that have been submitted to the scheduler are
        cancelled, and unfinished tasks are returned to the queue. This
        is also the way out of a stop that is waiting for an allocation
        the scheduler has not yet started.
        """
        if self.server_type == 'direct':
            if self.is_running():
                self.cancel_blocks()
                self.shutdown(wait=False)
        elif self.get_process()[0]:
            self.add_task('abort')

    def resume(self):
        """Cancel a pending stop, leaving queued allocations in place."""
        if self.server_type != 'direct' and self.get_process()[0]:
            self.add_task('resume')

    def shutdown(self, wait=True):
        """Unload Parsl, first waiting for tasks running in this process.

        Parameters
        ----------
        wait : bool, optional
            Wait for tasks to finish, by default True. It is False after
            their allocations have been cancelled, when waiting would
            never end.
        """
        if self._apps is None:
            return
        try:
            import parsl
            if wait:
                parsl.dfk().wait_for_current_tasks()
            self.reap()
            parsl.dfk().cleanup()
        except Exception as error:
            self.log(str(error))
        self._apps = None
        self._config = None

    def clear(self):
        """Clear the server queue.

        The queue is discarded rather than replaced here, so that it is
        built again by `task_queue` and cannot end up with different
        settings from the one it replaces.
        """
        if self.server_type == 'direct':
            self._task_queue = Queue()
        else:
            with self.task_queue.lock:
                if self.queue_directory.exists():
                    shutil.rmtree(self.queue_directory, ignore_errors=True)
            self._task_queue = None

    def kill(self):
        """Kill the server process.

        This provides a backup mechanism for terminating the server if
        adding 'stop' to the task list does not work.
        """
        if self.server_type != 'direct':
            super(NXServer, self).stop()
