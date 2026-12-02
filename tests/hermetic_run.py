"""What makes a HARTOS test run hermetic, loaded before anything else in it.

pyproject.toml's addopts loads this module as a pytest plugin
(`-p tests.hermetic_run`), so every pytest run in this tree gets it,
--noconftest runs included.  On 2 Dec 2026 runs made file by file with
--noconftest left seven llama-servers on :8080 and 1.9 GB of weights in the
owner's ~/.trueflow; a guard in tests/conftest.py alone would not have been
loaded by them.  tests/unit/test_a_test_run_starts_no_model_server.py pins
each part.

Loading it does two things, for the whole process:
  - an audit hook, on every event through which Python starts a program
    (subprocess.Popen, _winapi.CreateProcess, os.system, os.startfile,
    os.spawn*, os.posix_spawn, os.exec*), refuses every start of
    llama-server, whichever class, shell or launcher it goes through.  A test
    that checks a start replaces subprocess.Popen with a double, which still
    receives it: the hook sits under the double;
  - a private home.  USERPROFILE and HOME name a folder of this run's in the
    temp folder, so every os.path.expanduser and Path.home in HARTOS (and in
    what it imports) gives that folder: ~/.nunba and ~/.trueflow are never
    the person's, nothing is found in them and nothing downloads into them.
    HARTOS_TEST_HOME keeps "<the person's home><os.pathsep><the private
    home>" for what must still name the person's own (the identity tripwire,
    tests/real_state_guard.py).  The folder is removed when the run exits; a
    folder left by a run that was killed is removed by the next run.

The rule for what starts llama-server is the one Nunba's tests/hermetic_run.py
applies to its own runs, kept here rather than imported: HARTOS does not
import Nunba.

Not covered: a start made through ctypes, and a start made by a child process
(a child inherits the private home, but has no hook unless it is itself a
pytest run of this tree).

Standard library only, so importing this module starts nothing.
"""
import atexit
import os
import re
import stat
import subprocess
import sys
import tempfile


class ModelServerStartRefused(OSError):
    """A test tried to start a real model server.  An OSError, as a start
    that fails anywhere else is, so code that copes with a binary that will
    not run (the watchdog's direct launch) copes with this the same way."""


# ---------------------------------------------------------------------------
# What starts llama-server
# ---------------------------------------------------------------------------

# Tools whose command line may NAME llama-server without starting it: they
# list, find, stop, print or read, or (python) run a script whose text merely
# mentions it.  Every other program that names it is taken to start it
# (start, Start-Process, explorer, wmic, a wrapper nobody listed): a harmless
# stranger refused costs a test one double, a launcher let through costs the
# person their video memory.
_NAMES_WITHOUT_STARTING = frozenset({
    'taskkill', 'tskill', 'tasklist', 'findstr', 'find', 'grep', 'pkill', 'pgrep',
    'killall', 'kill', 'echo', 'where', 'which', 'git', 'get-process',
    'stop-process', 'ps', 'pytest', 'nvidia-smi', 'dir', 'ls', 'type', 'cat',
})
_PYTHON = re.compile(r'python[\d.]*w?|py')
_SWITCH = re.compile(r'-\S*|/[A-Za-z?]{1,4}')      # -c, -Command, /c, /wait
_JOIN = re.compile(r'&&|\|\||[|&;\n]')
_SHELL_NAME = r'(?:cmd|powershell|pwsh|sh|bash|dash|zsh)(?:\.exe)?'
_LEADING_SHELL = re.compile(
    r'\s*(?:"(?:[^"]*[\\/])?' + _SHELL_NAME + r'"|(?:[^"\s]*[\\/])?' + _SHELL_NAME + r')(?=\s|$)'
    r'(?:\s+(?:-\S+|/[A-Za-z?]{1,4})(?=\s|$))*\s*', re.I)
# llama-server as a program: not llama-server-bench, not mock-llama-server,
# not llama-server.log, not a folder named llama-server on the way elsewhere.
_LLAMA_SERVER = re.compile(
    r'(?<![\w.-])llama-server(?:\.(?:exe|cmd|bat|com))?(?=$|[\s"\'&|;()<>,])', re.I)


def _text(command) -> str:
    """A command as one line of text: a string as given, a list joined the
    way Windows joins it (a word with a blank in it goes in quotes)."""
    if isinstance(command, (bytes, bytearray)):
        return bytes(command).decode(errors='replace')
    if isinstance(command, os.PathLike):
        return os.fspath(command)
    if isinstance(command, str):
        return command
    try:
        words = [w.decode(errors='replace') if isinstance(w, (bytes, bytearray))
                 else str(w) for w in command]
    except TypeError:
        return ''
    return ' '.join(f'"{w}"' if (not w or re.search(r'\s', w)) else w for w in words)


def _words(text) -> list:
    """A line's words, quotes dropped, empties dropped."""
    found = re.findall(r'"([^"]*)"|\'([^\']*)\'|([^\s"\']+)', text)
    return [w for w in ((a or b or c).strip() for a, b, c in found) if w]


def _program(word) -> str:
    """The program a word names: no folder, no .exe/.cmd/.bat/.com."""
    name = re.split(r'[\\/]', word)[-1].lower()
    return re.sub(r'\.(exe|cmd|bat|com)$', '', name)


def _commands(command, shell=False):
    """Every command a command line runs, as (first program, text).

    A shell is looked into: `cmd /c a && b` is a and b, `sh -c "x; exec y"`
    is x and y, and so on down; each level is shorter than the one above, so
    the descent ends.  `shell` says the line itself is one a shell reads
    (os.system, Popen(shell=True) on POSIX)."""
    text = _text(command)
    opened = _LEADING_SHELL.match(text)
    if opened and opened.end():
        shell, text = True, text[opened.end():]
    if shell:
        text = text.strip()
        if len(text) > 1 and text[0] == text[-1] and text[0] in '"\'':
            text = text[1:-1]
        for piece in _JOIN.split(text):
            if piece.strip():
                yield from _commands(piece, False)
        return
    words = _words(text)
    while words and _SWITCH.fullmatch(words[0]):
        words.pop(0)
    if words:
        yield _program(words[0]), text


def _only_names(first) -> bool:
    return first in _NAMES_WITHOUT_STARTING or bool(_PYTHON.fullmatch(first))


def _starts_a_model_server(command, shell=False) -> bool:
    """Does this command line run llama-server?  `taskkill /IM
    llama-server.exe` and `tasklist | findstr llama-server` name one and start
    none; anything else that names it is taken to start it."""
    return any(_LLAMA_SERVER.search(text) and not _only_names(first)
               for first, text in _commands(command, shell))


def _lines_of(event, args):
    """The command lines an audit event is about, as (command, is a shell
    line) pairs, or () for an event that starts nothing."""
    if event == 'subprocess.Popen':             # executable, args, cwd, env
        return [(args[1], False)] + ([([args[0]], False)] if args[0] else [])
    if event == '_winapi.CreateProcess':        # application_name, command_line, cwd
        return [(args[1] or '', False)] + ([([args[0]], False)] if args[0] else [])
    if event == 'os.system':                    # command
        return [(args[0], True)]
    if event in ('os.startfile', 'os.startfile/2'):   # path, operation[, arguments, ...]
        extra = args[2] if len(args) > 2 and args[2] else ''
        return [([args[0]], False)] + ([(extra, False)] if extra else [])
    if event in ('os.spawn', 'os.posix_spawn', 'os.exec'):
        path, argv = (args[1], args[2]) if event == 'os.spawn' else (args[0], args[1])
        return [([path], False), (list(argv or []), False)]
    return ()


_EVENTS = frozenset({'subprocess.Popen', '_winapi.CreateProcess', 'os.system',
                     'os.startfile', 'os.startfile/2', 'os.spawn',
                     'os.posix_spawn', 'os.exec'})


def _refuse_a_model_server_start(event, args):
    """Audit hook, on every event through which Python starts a program,
    each raised just before the operating system is asked.  Every other
    event returns at the first line."""
    if event not in _EVENTS:
        return
    lines = _lines_of(event, args)
    if lines and any(_starts_a_model_server(line, shell) for line, shell in lines):
        raise ModelServerStartRefused(
            f'a test run does not start a real model server ({_text(lines[0][0])!r}, '
            f'{event}).  To check a start, replace subprocess.Popen in the test with '
            'a double (unittest.mock.patch) and read its calls.')


# ---------------------------------------------------------------------------
# The run's private home
# ---------------------------------------------------------------------------

HOME_PAIR = 'HARTOS_TEST_HOME'
PRIVATE_HOME_PREFIX = 'hartos_test_home_'
_ALIVE = 'run.alive'


def _same(one, other) -> bool:
    return os.path.normcase(os.path.abspath(one)) == os.path.normcase(os.path.abspath(other))


def home_pair():
    """(the person's home, this run's private home) while this process runs
    on a private home, else (its home, '').  HARTOS_TEST_HOME counts only when
    its private part is the home this process sees: a process given a home of
    its own (a test's stand-in) is not on the run's private home."""
    here = os.path.expanduser('~')
    person, sep, private = os.environ.get(HOME_PAIR, '').rpartition(os.pathsep)
    if sep and person and private and _same(private, here):
        return person, private
    return here, ''


def persons_home() -> str:
    """The person's own home, whether or not this run moved it."""
    return home_pair()[0]


def _hold_while_alive(folder):
    """Open a file in ``folder`` and keep it open (and, off Windows, locked)
    for the life of the process.  The operating system lets go of it when the
    process ends, however it ends, so a later run can tell a folder whose run
    has ended from one whose run still goes, with no clock involved."""
    handle = open(os.path.join(folder, _ALIVE), 'a')
    if os.name != 'nt':
        import fcntl
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return handle


def _run_has_ended(folder) -> bool:
    marker = os.path.join(folder, _ALIVE)
    if not os.path.isfile(marker):
        return False                    # a run still making its folder
    try:
        if os.name == 'nt':
            os.remove(marker)           # refused while its run holds it open
            # Back, closed: if the removal that follows meets a file still
            # open, the folder keeps a marker and the next sweep tries again.
            open(marker, 'a').close()
        else:
            import fcntl
            with open(marker, 'a') as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _a_link(path) -> bool:
    """A symbolic link, or on Windows a junction: removed as itself, never
    followed (os.walk follows a junction)."""
    try:
        facts = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(facts.st_mode) or bool(
        getattr(facts, 'st_file_attributes', 0)
        & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0))


def _remove_one(remove, path):
    try:
        remove(path)
    except FileNotFoundError:
        pass
    except PermissionError:
        try:
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)   # read-only (git objects on Windows)
            remove(path)
        except OSError:
            pass
    except OSError:
        pass


def _remove(folder):
    """Remove ``folder`` and what is in it; a link in it goes, never what it
    points at.  Not shutil.rmtree: in this tree's Windows venv it raises
    AttributeError (its shutil.py is newer than the os module frozen into the
    interpreter), so a cleanup through it would leave the home on every run.
    What cannot go now (a file still open) is left for the next run's sweep,
    and so is the run's marker with it: without one, that sweep would read
    the folder as a run still making it and keep it for good."""
    marker = os.path.join(folder, _ALIVE)
    files, links, folders = [], [], []
    for root, names, filenames in os.walk(folder):
        for name in list(names):
            path = os.path.join(root, name)
            if _a_link(path):
                names.remove(name)
                links.append(path)
            else:
                folders.append(path)
        files += [os.path.join(root, name) for name in filenames]
    for path in files:
        if path != marker:
            _remove_one(os.remove, path)
    for path in links:
        _remove_one(os.rmdir if os.name == 'nt' else os.unlink, path)
    for path in sorted(folders, key=len, reverse=True):
        _remove_one(os.rmdir, path)
    try:
        left = os.listdir(folder)
    except OSError:
        return
    if left == [_ALIVE]:            # the marker goes last, once nothing else is left
        _remove_one(os.remove, marker)
    _remove_one(os.rmdir, folder)


def _remove_private_homes_left_behind(temp_dir):
    """A private home is removed when its run exits.  A run that was killed
    (a pytest timeout; conftest's os._exit for a leaked thread) leaves its
    folder; the next run removes it here, and keeps a folder whose run still
    goes."""
    try:
        names = os.listdir(temp_dir)
    except OSError:
        return
    for name in names:
        folder = os.path.join(temp_dir, name)
        if name.startswith(PRIVATE_HOME_PREFIX) and os.path.isdir(folder) \
                and _run_has_ended(folder):
            _remove(folder)


def _let_go_and_remove(handle, folder):
    handle.close()
    _remove(folder)


def install():
    """Make this process a hermetic test run (see the module docstring).
    Safe to call more than once."""
    if not getattr(subprocess, 'refuses_model_servers', False):
        # An audit hook cannot be taken off again, which is the point; the mark
        # keeps a second load of this file from adding a second one.
        sys.addaudithook(_refuse_a_model_server_start)
        subprocess.refuses_model_servers = True
    if getattr(subprocess, 'hartos_test_home_settled', False) or home_pair()[1]:
        # This process settled its home already (a later call, say inside a
        # test that moved HOME, must not move it again), or it is a child of
        # a run already on its private home and so part of that run.
        subprocess.hartos_test_home_settled = True
        return
    person = os.path.expanduser('~')
    temp_dir = tempfile.gettempdir()
    _remove_private_homes_left_behind(temp_dir)
    folder = tempfile.mkdtemp(prefix=PRIVATE_HOME_PREFIX, dir=temp_dir)
    handle = _hold_while_alive(folder)
    home = os.path.join(folder, 'home')
    os.mkdir(home)
    os.environ['USERPROFILE'] = os.environ['HOME'] = home
    os.environ[HOME_PAIR] = os.pathsep.join([person, home])
    subprocess.hartos_test_home_settled = True
    atexit.register(_let_go_and_remove, handle, folder)


install()
