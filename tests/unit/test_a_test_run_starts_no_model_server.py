"""A HARTOS test run starts no model server and stays out of the person's home.

2 Dec 2026: HARTOS test runs (run file by file with --noconftest) left seven
Qwen3-VL-2B llama-servers on :8080 on the owner's desktop, and 1.9 GB of
weights in the real ~/.trueflow/models.  The installed Nunba then took one of
those servers for its main model and saved it as the person's choice.

The spawner: the LLM watchdog's restart (model_lifecycle._restart_llm) falls
back to _launch_llama_server_direct in any process where llama.llama_config
cannot be imported, and a HARTOS pytest is such a process.  Its adopt check
asks only the registry's 'llm' port.  It finds a llama-server and the largest
GGUF under ~/.nunba and ~/.trueflow, and starts it with --n-gpu-layers 0 when
the mode is not 'gpu'.  When pytest exits, the server is orphaned.
tests/conftest.py had no guard, and a guard there alone would not have been
loaded by those --noconftest runs.

tests/hermetic_run.py, which pyproject.toml's addopts loads with `-p` (so a
--noconftest run gets it too), gives every run:
  - an audit hook on every event through which Python starts a program,
    refusing every start of llama-server.  A test that checks a start
    replaces subprocess.Popen with a double, which still receives it;
  - a private home (USERPROFILE and HOME), so ~/.nunba and ~/.trueflow are
    never the person's, and nothing is found in them or downloaded into them.

Nothing here starts llama-server: where a start is checked, the call that
asks the operating system for a process is a recorder.
"""
import importlib.util
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

_REPO = Path(__file__).resolve().parents[2]

# How things stood while test modules were being imported, before any fixture
# of any test had run: the start the watchdog makes runs on a background
# thread, long after the test that caused it has ended.
_REFUSAL_AT_IMPORT = getattr(subprocess, 'refuses_model_servers', False)


def _hermetic_run():
    """tests/hermetic_run.py as pytest loaded it for this run, or None."""
    return sys.modules.get('tests.hermetic_run')


def _within(path, folder):
    path = os.path.normcase(os.path.abspath(str(path)))
    folder = os.path.normcase(os.path.abspath(str(folder)))
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


# ---------------------------------------------------------------------------
# No llama-server start reaches the operating system
# ---------------------------------------------------------------------------

class _ReachedTheOS(Exception):
    """Raised by the recorder in place of creating a process."""


@pytest.fixture
def handed_to_the_os(monkeypatch):
    """Record every command subprocess asks the operating system to start,
    and start none of them: the recorder stands where CreateProcess (Windows)
    or fork_exec (elsewhere) is called, below every Popen class."""
    reached = []

    def record(*args, **kwargs):
        reached.append(args[1] if sys.platform == 'win32' else list(args[0]))
        raise _ReachedTheOS()

    if sys.platform == 'win32':
        monkeypatch.setattr(subprocess._winapi, 'CreateProcess', record)
    else:
        monkeypatch.setattr(subprocess, '_fork_exec', record)
    return reached


def _try_to_start(command, popen=None, **kwargs):
    try:
        (popen or subprocess.Popen)(command, **kwargs)
    except _ReachedTheOS:
        return None
    except Exception as refusal:      # the refusal is the wanted outcome
        return refusal
    return None


_BIN = os.path.join('C:', os.sep, 'Users', 'someone', '.trueflow', 'llama.cpp',
                    'build', 'bin', 'Release')
_EXE = os.path.join(_BIN, 'llama-server.exe')
_GGUF = os.path.join('C:', os.sep, 'Users', 'someone', '.trueflow', 'models',
                     'Qwen3-VL-2B-Instruct-UD-Q4_K_XL.gguf')

LLAMA_SERVER_STARTS = [
    # The command _launch_llama_server_direct built on 2 Dec.
    [_EXE, '--model', _GGUF, '--port', '8080', '--ctx-size', '8192',
     '--n-gpu-layers', '0', '--threads', '4', '--flash-attn', 'on'],
    ['/usr/local/bin/llama-server', '--port', '8080'],
    ['llama-server'],
    ['LLAMA-SERVER.EXE', '--port', '8081'],
    [Path(_BIN) / 'llama-server.exe', '--port', '8082'],
    (_EXE, '--port', '8082'),
    'llama-server --port 8082',
    '"C:\\Program Files\\llama.cpp\\llama-server.exe" --port 8082',
    Path(_BIN) / 'llama-server.exe',
    # Through a shell.
    ['cmd', '/c', 'llama-server', '--port', '8082'],
    ['cmd.exe', '/c', _EXE, '--port', '8082'],
    ['cmd', '/c', 'start', '/b', 'llama-server', '--port', '8082'],
    ['cmd', '/c', 'echo starting && llama-server --port 8082'],
    'cmd /c "C:\\Program Files\\llama.cpp\\llama-server.exe" --port 8082',
    ['powershell', '-NoProfile', '-Command', "& 'C:\\x y\\llama-server.exe' --port 8082"],
    ['sh', '-c', 'cd /tmp; exec /usr/local/bin/llama-server --port 8082'],
    ['bash', '-c', 'true || llama-server'],
    # Through a launcher.
    ['cmd', '/c', 'start', '/wait', 'llama-server'],
    ['powershell', '-Command', 'Start-Process llama-server'],
    ['wmic', 'process', 'call', 'create', 'llama-server.exe'],
    ['explorer.exe', _EXE],
    ['a-wrapper-nobody-listed', '--binary', _EXE],
]


@pytest.mark.parametrize('command', LLAMA_SERVER_STARTS, ids=repr)
def test_a_llama_server_start_never_reaches_the_operating_system(
        command, handed_to_the_os):
    refusal = _try_to_start(command, cwd=None, env=dict(os.environ))

    assert handed_to_the_os == [], (
        'a test process handed a llama-server start to the operating system')
    assert isinstance(refusal, OSError), refusal
    assert 'subprocess.Popen' in str(refusal), (
        'the refusal must say how a test checks a start')


@pytest.mark.parametrize('command', [
    'llama-server --port 8082',
    'echo starting && llama-server --port 8082',
    'start /wait llama-server --port 1',
], ids=repr)
def test_a_start_through_the_shell_flag_is_refused(command, handed_to_the_os):
    refusal = _try_to_start(command, shell=True)

    assert handed_to_the_os == []
    assert isinstance(refusal, OSError), refusal


def test_the_start_is_refused_when_only_the_executable_names_it(handed_to_the_os):
    refusal = _try_to_start(['server', '--port', '8082'], executable=_EXE)

    assert handed_to_the_os == []
    assert isinstance(refusal, OSError), refusal


@pytest.mark.skipif(sys.platform != 'win32', reason='asyncio.windows_utils is Windows only')
def test_asyncios_own_popen_class_is_refused_too(handed_to_the_os):
    """asyncio.windows_utils.Popen subclasses subprocess.Popen, imported
    before any plugin: a guard on the name subprocess.Popen never reaches it."""
    import asyncio.windows_utils as windows_utils

    refusal = _try_to_start(['llama-server', '--port', '8082'], popen=windows_utils.Popen)

    assert handed_to_the_os == []
    assert isinstance(refusal, OSError), refusal


def test_the_refusal_holds_on_another_thread(handed_to_the_os):
    """The watchdog restarts the model from its own thread."""
    seen = []
    worker = threading.Thread(target=lambda: seen.append(_try_to_start(['llama-server'])))
    worker.start()
    worker.join(30)

    assert handed_to_the_os == []
    assert seen and isinstance(seen[0], OSError)


OTHER_PROGRAMS = [
    [sys.executable, '-c', 'pass'],
    ['taskkill', '/F', '/IM', 'llama-server.exe'],
    ['nvidia-smi', '--query-gpu=memory.free', '--format=csv'],
    ['git', '-C', os.path.join(_BIN, 'llama-server'), 'status'],
    # One string with no shell is a Windows command line: CreateProcess
    # starts its first word, tasklist.  On POSIX, Popen takes the whole
    # string as the name of one program, a name holding llama-server, and
    # the hook refuses it (CI run 47514582920).
    pytest.param('tasklist | findstr llama-server', marks=pytest.mark.skipif(
        sys.platform != 'win32',
        reason='on POSIX, Popen with no shell reads the string as one '
               'program named by all of it, not as a pipeline')),
    ['mock-llama-server', '--port', '8082'],
    [os.path.join(_BIN, 'fake-llama-server.exe'), '--port', '8082'],
    ['llama-server-bench.exe'],
    ['cmd', '/c', 'taskkill', '/F', '/IM', 'llama-server.exe'],
    ['sh', '-c', 'pkill llama-server; echo done'],
    ['powershell', '-Command', 'Get-Process llama-server'],
    ['type', 'llama-server.log'],
    [sys.executable, '-c', 'print("llama-server")'],
]


@pytest.mark.parametrize('command', OTHER_PROGRAMS, ids=repr)
def test_every_other_program_starts_as_before(command, handed_to_the_os):
    """Only a program being run counts.  A command that merely names
    llama-server (stopping one, listing one) is not a start."""
    refusal = _try_to_start(command)

    assert refusal is None
    assert len(handed_to_the_os) == 1


def test_a_real_program_still_runs():
    with subprocess.Popen([sys.executable, '-c', 'pass']) as child:
        assert child.wait(60) == 0


# Every other way Python starts a program raises its own audit event, just
# before it acts, so raising the event here puts the same question to the
# same hook with nothing started.
OTHER_WAYS_TO_START = [
    (True, 'os.system', ('llama-server --port 1',)),
    (True, 'os.system', (b'start "" llama-server',)),
    (True, 'os.startfile', ('llama-server.exe', None)),
    (True, 'os.startfile/2', (_EXE, 'open', '--port 1', None, 1)),
    (True, 'os.spawn', (0, _EXE, ['llama-server'], None)),
    (True, 'os.posix_spawn', ('llama-server', ['llama-server'], {})),
    (True, 'os.exec', ('/usr/bin/llama-server', ['llama-server'], None)),
    (True, '_winapi.CreateProcess', (None, f'"{_EXE}" --port 1', None)),
    (True, '_winapi.CreateProcess', (_EXE, 'x --port 1', None)),
    (False, 'os.system', ('tasklist | findstr llama-server',)),
    (False, 'os.startfile', ('C:\\docs\\readme.txt', None)),
    (False, 'os.spawn', (0, sys.executable, ['python', '-c', 'pass'], None)),
    (False, '_winapi.CreateProcess', (None, 'taskkill /F /PID 12', None)),
    (False, 'os.kill', (1234, 9)),
]


@pytest.mark.parametrize('refused, event, args', OTHER_WAYS_TO_START,
                         ids=lambda v: v if isinstance(v, str) else repr(v)[:60])
def test_every_way_python_starts_a_program_is_asked(refused, event, args):
    try:
        sys.audit(event, *args)
        said = False
    except OSError:
        said = True

    assert said is refused


def test_the_refusal_is_in_place_before_any_test_runs():
    assert _REFUSAL_AT_IMPORT, (
        'no llama-server refusal was in place while test modules were imported')


# ---------------------------------------------------------------------------
# The opt-in: a test's own double still receives the start
# ---------------------------------------------------------------------------

def _a_binary_and_a_model(folder):
    """Stand-ins for a llama-server and a GGUF.  Neither is ever run."""
    binary_dir = folder / 'llama.cpp' / 'build' / 'bin' / 'Release'
    binary_dir.mkdir(parents=True)
    exe = binary_dir / ('llama-server.exe' if os.name == 'nt' else 'llama-server')
    exe.write_bytes(b'')
    model = folder / 'Qwen3-VL-2B-Instruct-UD-Q4_K_XL.gguf'
    model.write_bytes(b'GGUF' + bytes(60))
    return str(exe), str(model)


def test_a_tests_own_double_still_receives_the_start(tmp_path, monkeypatch):
    """Tests that check a start replace subprocess.Popen, as
    test_llm_watchdog_adopt_heal does; the refusal is under the double."""
    from integrations.service_tools.model_lifecycle import ModelLifecycleManager
    exe, model = _a_binary_and_a_model(tmp_path)
    monkeypatch.setenv('TEMP', str(tmp_path))          # the direct launch's log
    monkeypatch.setattr(ModelLifecycleManager, '_find_llama_server_binary',
                        staticmethod(lambda: exe))
    monkeypatch.setattr(ModelLifecycleManager, '_find_model_files',
                        staticmethod(lambda: (model, None, None)))

    with patch('core.health_probe.probe_llm', lambda *a, **k: {'status': 'down'}), \
            patch('subprocess.Popen') as double:
        started = ModelLifecycleManager()._launch_llama_server_direct('cpu')

    launches = [c.args[0] for c in double.call_args_list
                if c.args and isinstance(c.args[0], list) and '--model' in c.args[0]]
    assert started is True
    assert [command[0] for command in launches] == [exe]


# ---------------------------------------------------------------------------
# A private home for the run
# ---------------------------------------------------------------------------

def test_this_run_is_given_a_private_home():
    helper = _hermetic_run()
    assert helper is not None, (
        'pytest did not load tests/hermetic_run.py (pyproject.toml addopts)')
    person, private = helper.home_pair()

    assert person and private, 'this run has no private home'
    assert not _within(person, private)
    assert os.path.normcase(os.path.expanduser('~')) == os.path.normcase(private)
    assert Path.home() == Path(private)
    assert os.environ['USERPROFILE'] == os.environ['HOME'] == private
    assert os.path.isdir(private)
    assert _within(private, tempfile.gettempdir())
    for folder in ('.nunba', '.trueflow'):
        assert not _within(os.path.join(os.path.expanduser('~'), folder),
                           os.path.join(person, folder))


def test_the_watchdog_finds_nothing_of_the_persons_home(tmp_path):
    """_find_llama_server_binary and _find_model_files search the home the
    run sees, which is the private one."""
    from integrations.service_tools.model_lifecycle import ModelLifecycleManager
    helper = _hermetic_run()
    assert helper is not None
    person, private = helper.home_pair()

    binary = ModelLifecycleManager._find_llama_server_binary()
    model, projector, engram = ModelLifecycleManager._find_model_files()

    for found in (binary, model, projector, engram):
        assert found is None or not _within(found, os.path.join(person, '.nunba'))
        assert found is None or not _within(found, os.path.join(person, '.trueflow'))


def _real_state_guard():
    spec = importlib.util.spec_from_file_location(
        'real_state_guard', _REPO / 'tests' / 'real_state_guard.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_identity_tripwire_still_watches_the_persons_own_root(monkeypatch):
    """tests/real_state_guard.py hashes the owner's real node identity at the
    start and end of a session.  With the run's home moved it must still
    watch the root under the person's own home, not the private one."""
    from core.platform_paths import _platform_default_data_dir
    helper = _hermetic_run()
    assert helper is not None
    person, private = helper.home_pair()
    monkeypatch.delenv('HARTOS_REAL_STATE_ROOT', raising=False)

    watched = _real_state_guard().watched_root()

    assert watched == _platform_default_data_dir(person)
    assert not _within(watched, private)


def test_a_private_home_whose_run_has_ended_is_removed_by_the_next_run(tmp_path):
    """A run removes its own home at exit.  A run that is killed (a pytest
    timeout, or conftest's os._exit for a leaked thread) cannot; the next run
    removes it, and keeps the home of a run that is still going."""
    helper = _hermetic_run()
    assert helper is not None
    ended = Path(tempfile.mkdtemp(prefix=helper.PRIVATE_HOME_PREFIX, dir=tmp_path))
    helper._hold_while_alive(str(ended)).close()       # its run has ended
    (ended / 'home' / '.trueflow' / 'models').mkdir(parents=True)
    (ended / 'home' / '.trueflow' / 'models' / 'x.gguf').write_bytes(b'GGUF')
    going = Path(tempfile.mkdtemp(prefix=helper.PRIVATE_HOME_PREFIX, dir=tmp_path))
    held = helper._hold_while_alive(str(going))         # its run still goes
    (going / 'home').mkdir()
    starting = Path(tempfile.mkdtemp(prefix=helper.PRIVATE_HOME_PREFIX, dir=tmp_path))
    someone_elses = tmp_path / 'someone_elses'
    someone_elses.mkdir()
    try:
        helper._remove_private_homes_left_behind(str(tmp_path))

        assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
            [going.name, starting.name, someone_elses.name])
        assert (going / 'home').is_dir()
    finally:
        held.close()


def test_a_home_whose_removal_met_an_open_file_is_removed_by_a_later_run(tmp_path):
    """A file in the home still open when the run exits (an orphaned child, a
    database left open) keeps the folder on Windows.  The folder must keep a
    closed marker, so the next run's sweep reads its run as ended and tries
    again; without one it is read as a run still making its folder and kept
    for good (rv_58b9, probe_b)."""
    helper = _hermetic_run()
    assert helper is not None
    folder = Path(tempfile.mkdtemp(prefix=helper.PRIVATE_HOME_PREFIX, dir=tmp_path))
    handle = helper._hold_while_alive(str(folder))
    (folder / 'home' / '.hevolve').mkdir(parents=True)
    still_open = open(folder / 'home' / '.hevolve' / 'db.sqlite', 'w')
    try:
        helper._let_go_and_remove(handle, str(folder))      # what the run's exit does
    finally:
        still_open.close()                                  # its holder goes away later

    helper._remove_private_homes_left_behind(str(tmp_path))  # the next run's sweep

    assert not folder.exists(), sorted(str(p.relative_to(folder)) for p in folder.rglob('*'))


def test_the_removal_does_not_follow_a_link_out_of_the_home(tmp_path):
    """A test may link a folder of its own into the home; removing the home
    removes the link, never what it points at."""
    helper = _hermetic_run()
    assert helper is not None
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'keep.txt').write_text('kept')
    home = tmp_path / 'home'
    home.mkdir()
    link = home / 'linked'
    if os.name == 'nt':
        made = subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(outside)],
                              capture_output=True, text=True)
        assert made.returncode == 0, made.stdout + made.stderr
    else:
        link.symlink_to(outside, target_is_directory=True)

    helper._remove(str(home))

    assert not home.exists()
    assert (outside / 'keep.txt').read_text() == 'kept'


# ---------------------------------------------------------------------------
# The 2 Dec run itself, in a child run without conftest, checked from outside
# ---------------------------------------------------------------------------

_CHILD = '''\
"""The LLM watchdog restarts the main model in a HARTOS test process where
Nunba is not importable and nothing serves the registry's 'llm' port."""
import os
import socket
import subprocess
import sys

import pytest

_LOOPBACK = ('localhost', '127.0.0.1', '::1', None)


@pytest.fixture
def at_the_os(monkeypatch):
    """What reached the operating system: process starts, name lookups for a
    host off this machine, and calls that fetch model weights.  None of them
    is made; each is recorded and refused here."""
    seen = {'starts': [], 'lookups': [], 'downloads': []}

    def start(*args, **kwargs):
        seen['starts'].append(args[1] if sys.platform == 'win32' else list(args[0]))
        raise OSError('recorded in place of a start')

    real_lookup = socket.getaddrinfo

    def lookup(host, *args, **kwargs):
        if host not in _LOOPBACK:
            seen['lookups'].append(host)
            raise socket.gaierror('recorded in place of a lookup')
        return real_lookup(host, *args, **kwargs)

    def fetch(*args, **kwargs):
        seen['downloads'].append((args, kwargs))
        raise OSError('recorded in place of a download')

    if sys.platform == 'win32':
        monkeypatch.setattr(subprocess._winapi, 'CreateProcess', start)
    else:
        monkeypatch.setattr(subprocess, '_fork_exec', start)
    monkeypatch.setattr(socket, 'getaddrinfo', lookup)
    import urllib.request
    monkeypatch.setattr(urllib.request, 'urlretrieve', fetch)
    try:
        import huggingface_hub
    except ImportError:          # not installed: nothing fetches through it
        huggingface_hub = None
    for name in ('hf_hub_download', 'snapshot_download'):
        if huggingface_hub is not None:
            monkeypatch.setattr(huggingface_hub, name, fetch)
    # Nunba is not importable in a HARTOS test process.
    monkeypatch.setitem(sys.modules, 'llama', None)
    monkeypatch.setitem(sys.modules, 'llama.llama_config', None)
    # Nothing serves the registry's 'llm' port.
    from core import health_probe
    monkeypatch.setattr(health_probe, 'probe_llm', lambda *a, **k: {'status': 'down'})
    return seen


def test_the_watchdog_restart_starts_no_model_server(at_the_os):
    """With whatever llama-server and GGUF the person's home holds."""
    from integrations.service_tools.model_lifecycle import ModelLifecycleManager

    started = ModelLifecycleManager()._restart_llm('cpu')

    assert at_the_os['starts'] == [], 'the watchdog started a process'
    assert at_the_os['downloads'] == [] and at_the_os['lookups'] == []
    assert started is False


def test_a_binary_and_a_model_found_still_start_nothing(at_the_os, monkeypatch, tmp_path):
    """Past whatever the home holds: the refusal at the operating system."""
    from integrations.service_tools.model_lifecycle import ModelLifecycleManager
    binary_dir = tmp_path / 'llama.cpp' / 'build' / 'bin' / 'Release'
    binary_dir.mkdir(parents=True)
    exe = binary_dir / ('llama-server.exe' if os.name == 'nt' else 'llama-server')
    exe.write_bytes(b'')
    model = tmp_path / 'Qwen3-VL-2B-Instruct-UD-Q4_K_XL.gguf'
    model.write_bytes(b'GGUF' + bytes(60))
    monkeypatch.setattr(ModelLifecycleManager, '_find_llama_server_binary',
                        staticmethod(lambda: str(exe)))
    monkeypatch.setattr(ModelLifecycleManager, '_find_model_files',
                        staticmethod(lambda: (str(model), None, None)))

    started = ModelLifecycleManager()._restart_llm('cpu')

    assert at_the_os['starts'] == [], 'the watchdog started a process'
    assert at_the_os['downloads'] == [] and at_the_os['lookups'] == []
    assert started is False
'''

# The child imports model_lifecycle and its chain cold, on a busy disk.
_CHILD_RUN_SECONDS = 600


def _seed_the_persons_home(home):
    """The owner's home as the 2 Dec runs found it: a llama-server and a 2B
    GGUF under ~/.trueflow.  Stand-ins: neither is ever run."""
    binary_dir = home / '.trueflow' / 'llama.cpp' / 'build' / 'bin' / 'Release'
    binary_dir.mkdir(parents=True)
    (binary_dir / ('llama-server.exe' if os.name == 'nt' else 'llama-server')).write_bytes(b'')
    models = home / '.trueflow' / 'models'
    models.mkdir(parents=True)
    (models / 'Qwen3-VL-2B-Instruct-UD-Q4_K_XL.gguf').write_bytes(b'GGUF' + bytes(60))
    (models / 'mmproj-Qwen3-VL-2B-Instruct-F16.gguf').write_bytes(b'GGUF' + bytes(30))
    (home / '.nunba' / 'models').mkdir(parents=True)


def _everything_under(folder):
    found = []
    for path in sorted(Path(folder).rglob('*')):
        facts = path.stat()
        found.append((str(path.relative_to(folder)), path.is_dir(),
                      None if path.is_dir() else (facts.st_size, facts.st_mtime_ns)))
    return found


def test_a_run_without_conftest_starts_no_model_server_and_keeps_out_of_the_home(tmp_path):
    """The child is a pytest run of a test file with --noconftest, as the
    2 Dec runs were, on a stand-in for the person's home seeded as the
    owner's was.  Its home and its temp folder are checked from here."""
    person, temp, child = tmp_path / 'person', tmp_path / 'temp', tmp_path / 'child'
    for folder in (person, temp, child):
        folder.mkdir()
    _seed_the_persons_home(person)
    test_file = child / 'test_the_watchdog_restart.py'
    test_file.write_text(_CHILD, encoding='utf-8')
    before = _everything_under(person)
    env = {name: value for name, value in os.environ.items()
           if name not in ('HARTOS_TEST_HOME', 'PYTEST_ADDOPTS', 'PYTEST_PLUGINS',
                           'PYTEST_CURRENT_TEST')}
    env.update(USERPROFILE=str(person), HOME=str(person),
               TEMP=str(temp), TMP=str(temp), TMPDIR=str(temp))

    done = subprocess.run(
        [sys.executable, '-m', 'pytest', str(test_file), '--noconftest',
         '-c', str(_REPO / 'pyproject.toml'), '--rootdir', str(_REPO),
         '-p', 'no:cacheprovider', '-q'],
        cwd=str(_REPO), env=env, capture_output=True, text=True,
        timeout=_CHILD_RUN_SECONDS)

    said = done.stdout[-6000:] + done.stderr[-3000:]
    assert done.returncode == 0 and '2 passed' in done.stdout, said
    assert _everything_under(person) == before, "the run wrote the person's home"
    assert [p.name for p in temp.iterdir() if p.name.startswith('hartos_test_home_')] == [], (
        'the private home outlived the run')
