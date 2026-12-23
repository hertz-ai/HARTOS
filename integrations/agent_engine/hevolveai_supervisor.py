"""
hevolveai supervisor -- owns the HevolveAI API-server subprocess.

PURPOSE
-------
Nunba (bundled HARTOS) wants to talk to the HevolveAI brain over the
WorldModelBridge.  In bundled mode the bridge can run either:

  (A) in-process -- direct Python calls when an IntegratedRealtimeAgent
      lives in the same interpreter; OR
  (B) HTTP fallback -- when HevolveAI is a separate process exposing the
      OpenAI-compatible API on http://localhost:8000 .

Path (B) is the production shape for end-user installs: heavy ML imports
stay out of the Nunba interpreter, and the bridge stays decoupled from
HevolveAI's startup spike.  This module is the launcher for that
subprocess.

LIFECYCLE BINDING (Windows)
---------------------------
The child MUST die when Nunba dies.  Otherwise a stale uvicorn keeps
port 8000 bound across reboots and the next Nunba startup races against
its own zombie.  We use a Windows Job Object with
``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` (0x2000): when the parent process
exits -- cleanly, via Task Manager, or via crash -- the Job handle is
released by the kernel, which kills every process assigned to the job.

To make this work the child is spawned with ``CREATE_BREAKAWAY_FROM_JOB``
so it doesn't inherit any pre-existing job the parent is in (HARTOS
already assigns the parent to its own resource-governor job for CPU/RAM
caps; nested jobs would otherwise conflict on older Windows).  We then
``AssignProcessToJobObject`` immediately after Popen returns -- small
race window measured in microseconds; if Nunba crashes inside it the
child becomes a one-off orphan but never accumulates.  NOTE: if the Job
Object cannot be created OR the assign call fails, the child is NOT
lifecycle-bound on Windows and relies on the POSIX-style atexit fallback
only -- a hard parent crash in that degraded state can leak one uvicorn.
Both failures are logged at WARNING so the degraded mode is visible.

POSIX FALLBACK
--------------
Linux/macOS use ``start_new_session`` + an atexit terminate hook.  That
is a weaker guarantee than the Windows Job Object (atexit does not run
on SIGKILL), but the primary deployment target is Nunba on Windows,
where Job Object semantics are exact.

RESOURCE GOVERNOR ACCOUNTING
----------------------------
The spawned PID is registered with ``core.resource_governor.get_governor()
.register_subprocess(name='hevolveai', pid=...)`` so HARTOS's monitor
sees it in stats and future mode transitions can broadcast to it.

INTENT
------
This file is the COUNTERPART to ``_init_agent_engine_subsystem`` in
``hartos_bootstrap.py``: spawn HevolveAI BEFORE the WorldModelBridge
eager-init runs, set ``HEVOLVEAI_API_URL`` in the parent env so the
bridge picks up HTTP mode, then let the bridge attach to the WAMP
hivemind 0x05 channel as a federation participant.
"""

from __future__ import annotations

import atexit
import ctypes
import logging
import os
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger('hevolve_agent_engine')


# -- Windows Job Object constants -------------------------------------
# (Mirrors the values used in core/resource_governor.py for the parent
# process's own resource cage.  Defined inline here to avoid coupling
# this module to the governor's private structs.)
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_JOB_OBJECT_LIMIT_BREAKAWAY_OK      = 0x0800
_JOB_OBJECT_LIMIT_JOB_MEMORY        = 0x0200
_JOBOBJECT_EXTENDED_LIMIT_INFO_CLS  = 9    # JobObjectExtendedLimitInformation
_JOBOBJECT_CPU_RATE_CONTROL_INFO_CLS = 15  # JobObjectCpuRateControlInformation
_JOB_OBJECT_CPU_RATE_CONTROL_ENABLE = 0x1
_JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP = 0x4

_CREATE_BREAKAWAY_FROM_JOB = 0x01000000
_CREATE_NO_WINDOW          = 0x08000000

# Governor-mode -> share of the WHOLE machine's CPU the child may use.
# Windows reads a Job Object's CpuRate as cycles per 10,000 across all
# processors (JOBOBJECT_CPU_RATE_CONTROL_INFORMATION), not per core, so
# these are fractions of the machine: the governor's wish per mode, held
# under the owner's ceiling for HevolveAI by _child_cpu_fraction.  Until
# 2026-11-28 idle's 0.50 was meant as "half of one core" and Windows
# applied it as half of all 16 processors.
#   ACTIVE -- user is busy, child stays out of the way
#   IDLE   -- user is away, child trains up to its share
#   SLEEP  -- battery / system pressure, child essentially paused
_MODE_CPU_FRACTION = {
    'active': 0.05,
    'idle':   0.50,
    'sleep':  0.01,
}

# The numeric pools in the child (OpenMP, OpenBLAS, MKL, numexpr, torch's
# intra-op pool) each start one worker per processor for EVERY Python
# thread that runs numeric work, and the child runs each learn on an
# executor thread.  Live 2026-11-27 23:50 IST: the owner's child held
# 14.4 GB of commit with 3.1 GB resident in 223 threads (cc12b886
# measured ~55 MB of commit per thread on this box: 59 threads 3.9 GB,
# 10 threads 1.2 GB).  One worker per pool keeps the commit to what the
# child touches; an operator's value wins, and an empty or blank one counts
# as not set.  This is the one owner of the child's pool sizes (F-D7-4):
# the child's package root reads OMP_NUM_THREADS for torch and writes none.
_CHILD_THREAD_POOL_VARS = (
    'OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS',
    'NUMEXPR_NUM_THREADS',
)


# A child that ran out of its RAM share says so in its last lines (Python's
# MemoryError, numpy's "Unable to allocate", torch's "not enough memory", a
# C++ bad_alloc) or ends with Windows' STATUS_NO_MEMORY.  An allocation
# refused inside native code can end it with no Python traceback at all, so
# both are read.
_OUT_OF_MEMORY_LINE = re.compile(
    r"MemoryError|Unable to allocate|not enough memory|bad_alloc|out of memory"
    r"|WinError 1455|paging file is too small",
    re.IGNORECASE)
# NTSTATUS a native allocation ends a process with: no memory, and the
# commit limit reached (0xC000012D, what a Job's memory ceiling gives).
_STATUS_NO_MEMORY = 0xC0000017
_STATUS_COMMITMENT_LIMIT = 0xC000012D
_NO_MEMORY_EXIT_CODES = frozenset({_STATUS_NO_MEMORY, _STATUS_COMMITMENT_LIMIT})
# Exits at the memory share in a row before the supervisor's long cooldown,
# as the unhealthy-exit breaker does for crashes: a child whose steady need
# is above its share would otherwise be restarted every backoff, forever.
_MEMORY_EXIT_LIMIT = 3


# The memory cooldown doubles each time it is taken again with no ordinary
# exit between, so a child that can never fit is tried less and less often
# (review of cb74bf00b: 1 s, 1 s, 1800 s, repeating for ever).  It stops
# doubling at one try a day: a machine that got more RAM free is found again
# within a day without anyone resetting anything.
_MEMORY_COOLDOWN_MAX_S = 24 * 3600.0


def _memory_cooldown_s(trips: int) -> float:
    """The wait after the ``trips``-th memory cooldown in a row."""
    return min(_breaker_cooldown_s() * (2 ** max(0, trips - 1)),
               max(_breaker_cooldown_s(), _MEMORY_COOLDOWN_MAX_S))


def _breaker_cooldown_s() -> float:
    """The breakers' long cooldown (HEVOLVE_SUPERVISOR_BREAKER_COOLDOWN_S)."""
    try:
        return float(os.environ.get('HEVOLVE_SUPERVISOR_BREAKER_COOLDOWN_S', '1800'))
    except ValueError:
        return 1800.0


def _hevolveai_share():
    """(cpu, ram, free_vram) fractions of the machine HevolveAI may use,
    read from the one place they live (core.resource_governor)."""
    from core.resource_governor import (
        HEVOLVEAI_CPU_FRACTION, HEVOLVEAI_FREE_VRAM_FRACTION,
        HEVOLVEAI_RAM_FRACTION)
    return HEVOLVEAI_CPU_FRACTION, HEVOLVEAI_RAM_FRACTION, HEVOLVEAI_FREE_VRAM_FRACTION


def _child_cpu_fraction(mode: str):
    """The child's CPU cap in governor ``mode``: the mode's wish, never
    above HevolveAI's share of the machine.  None for an unknown mode."""
    wish = _MODE_CPU_FRACTION.get((mode or '').lower())
    if wish is None:
        return None
    cpu_share, _, _ = _hevolveai_share()
    return min(wish, cpu_share)


def _child_cpu_fraction_now() -> float:
    """The CPU cap for a child that starts now: the cap of the governor's
    current mode, so a respawn while the person is at the desk keeps the
    5% it had (review of cb74bf00b: every spawn reset it to the 30% share
    until the next mode change).  The share itself when the mode cannot be
    read."""
    fraction = None
    try:
        from core.resource_governor import get_governor
        fraction = _child_cpu_fraction(get_governor().get_mode())
    except Exception:
        logger.debug("hevolveai child: governor mode not read", exc_info=True)
    return fraction if fraction is not None else _hevolveai_share()[0]


def _hevolveai_ram_limit_bytes() -> int:
    """The child's memory ceiling: its RAM share of this machine's
    physical memory (the governor's own reader of total RAM)."""
    from core.resource_governor import ResourceEnforcer
    _, ram_fraction, _ = _hevolveai_share()
    return int(ResourceEnforcer._get_total_ram_gb() * ram_fraction * (1024 ** 3))


# -- Configuration ----------------------------------------------------
def _hevolveai_api_url() -> str:
    """Default URL the parent bridge will read after we spawn the child.

    An explicit ``HEVOLVEAI_API_URL`` always wins.  Otherwise the URL is
    DERIVED from ``HEVOLVEAI_PORT`` so that overriding only the port
    (e.g. ``HEVOLVEAI_PORT=9000``) keeps the bridge and the spawned child
    in agreement -- a bare ``localhost:8000`` default would otherwise make
    the bridge talk to 8000 while the child binds 9000.
    """
    explicit = os.environ.get('HEVOLVEAI_API_URL')
    if explicit:
        return explicit
    return f'http://localhost:{_hevolveai_port()}'


def _hevolveai_port() -> int:
    """Port the spawned uvicorn binds.  Defaults to 8000."""
    try:
        return int(os.environ.get('HEVOLVEAI_PORT', '8000'))
    except ValueError:
        return 8000


def _hevolveai_available() -> bool:
    """True when the child interpreter will be able to ``import
    hevolveai`` -- either it's importable in THIS process (frozen Nunba
    runs the child under the same python-embed site-packages, so a
    parent find_spec is representative) OR a dev PYTHONPATH resolves to
    the sibling source repo (which we surface to the child).

    This is the missing pre-spawn detection that the sibling
    supervisors already have (LiveKit checks the binary exists,
    WhatsApp breaks on FileNotFoundError).  Without it, on any box
    where hevolveai is not installed AND no dev sibling repo exists,
    the supervisor spawned a child that exits rc=1 in <1s and looped
    at the 60s backoff cap forever (live log: 889 'exited rc=1' lines,
    plus 14 spurious AssignProcessToJobObject err=0 from binding a
    process that already died).
    """
    try:
        import importlib.util as _ilu
        if _ilu.find_spec('hevolveai') is not None:
            return True
    except Exception:
        pass
    # Repo mode: a checkout with run_server.py + its pinned interpreter
    # can boot the brain regardless of what is (or is not) installed.
    if _resolve_repo_root() is not None and _resolve_repo_python() is not None:
        return True
    # Dev fallback: the sibling repo path that gets put on the child's
    # PYTHONPATH so it can import hevolveai even when not pip-installed.
    return _resolve_hevolveai_pythonpath() is not None


def supervisor_should_run() -> bool:
    """Skip the spawn when an operator has opted out OR hevolveai is
    not installed/available on this box.

    Disabled when:
      * ``HEVOLVE_SKIP_HEVOLVEAI_SPAWN=1`` (force the bridge into HTTP
        no-op mode; useful when HevolveAI is hosted on a different box).
      * ``HEVOLVEAI_API_URL`` points to a non-localhost host (we never
        spawn a remote target's server locally).
      * hevolveai is neither importable nor resolvable via a dev
        sibling repo -- spawning would crash-loop (see
        ``_hevolveai_available``).
      * the child interpreter cannot import ``torch`` -- the brain's
        other hard dependency; spawning would crash-loop identically
        (see ``_child_can_import_torch``).
    """
    if os.environ.get('HEVOLVE_SKIP_HEVOLVEAI_SPAWN') == '1':
        return False
    url = os.environ.get('HEVOLVEAI_API_URL', '')
    if url and ('localhost' not in url) and ('127.0.0.1' not in url):
        return False
    if not _hevolveai_available():
        return False
    if not _child_can_import_torch():
        return False
    return True


def _resolve_python_exe() -> str:
    """Pick the interpreter the child should run under.

    ``core.venv_paths.venv_creator_python``, the one answer every worker
    spawn uses (gpu_worker, this supervisor): frozen Nunba's bundled
    python-embed, found beside the resolved app binary; ``sys.executable``
    from source.  Using ``sys.executable`` on a frozen build would launch
    a new Nunba GUI instead of Python, so that is only the last resort
    when no python-embed exists (logged; ``_child_can_import_torch`` then
    keeps a torch-less child from crash-looping).
    """
    from core.venv_paths import python_embed_dir, venv_creator_python
    creator = venv_creator_python()
    if creator:
        return creator
    logger.warning(
        "hevolveai_supervisor: no python interpreter under %s; "
        "falling back to sys.executable", python_embed_dir())
    return sys.executable


def _resolve_hevolveai_pythonpath() -> Optional[str]:
    """Locate the HevolveAI source root for dev-mode spawns.

    In frozen Nunba HevolveAI is installed under
    ``python-embed/Lib/site-packages/hevolveai`` and is importable
    natively -- no PYTHONPATH munging needed.

    In dev mode the sibling repo is at
    ``~/PycharmProjects/Hevolveai/src``; we surface that on PYTHONPATH
    so the spawned interpreter can ``import hevolveai`` even when the
    package is not pip-installed into its venv.  Override via
    ``HEVOLVEAI_HOME``.
    """
    override = os.environ.get('HEVOLVEAI_HOME', '').strip()
    if override:
        candidate = os.path.join(override, 'src')
        if os.path.isdir(os.path.join(candidate, 'hevolveai')):
            return candidate
        if os.path.isdir(os.path.join(override, 'hevolveai')):
            return override

    if getattr(sys, 'frozen', False):
        return None  # bundled -- hevolveai already on sys.path

    # Dev fallback: sibling repo next to hartos.
    here = Path(__file__).resolve()
    # hartos/integrations/agent_engine/hevolveai_supervisor.py -> hartos/
    hartos_root = here.parent.parent.parent
    candidate = hartos_root.parent / 'Hevolveai' / 'src'
    if (candidate / 'hevolveai').is_dir():
        return str(candidate)
    return None


def _resolve_repo_root() -> Optional[Path]:
    """The hevolveai REPO checkout, run via its PRODUCTION entry
    (``run_server.py`` -- start.bat semantics minus the Cython rebuild).

    Preferred over the installed python-embed package whenever both a
    checkout and its pinned interpreter exist, because the checkout is
    the maintained brain: the installed copy on the 2026-08 incident box
    was stale and crash-looped on import (ImportError:
    SafeRotatingFileHandler at api_server.py:65, then a numpy circular
    import), tripping the breaker on every boot while the checkout
    booted fine under C:\\Python310.

    Resolution order (first hit wins, each must contain run_server.py):
      1. ``HEVOLVEAI_HOME`` -- explicit, and honoured EVEN WHEN FROZEN.
         This is the deliberate dev opt-in: point an installed build at a
         checkout to try changes without push+clone.
      2. the sibling checkout next to the HARTOS repo (dev runs only)
      3. ``~/PycharmProjects/hevolveai``, the dev-box convention (dev runs
         only)

    2 and 3 are IMPLICIT discovery and are both gated on ``not sys.frozen``.
    Until 2026-08-20 candidate 3 was NOT gated, and the docstring called
    that deliberate ("reachable from FROZEN Nunba too"). The effect on any
    box with that directory -- measured here -- was that an INSTALLED Nunba
    spawned ``C:\\Python310\\python.exe ~/PycharmProjects/hevolveai/run_server.py``
    instead of the bundle. ``_build_cmd`` returns early in repo mode, so the
    armor hook and every bundled .pyd were skipped, and the app silently ran
    code that is not what ships.

    The wedge candidate 3 was added for is spent: the bundled package now
    imports clean (99/99 hevolveai modules via ArmoredLoader, 2026-08-20).
    Repo mode stays what it was meant to be -- a dev affordance -- and an
    install runs what it shipped.
    """
    candidates = []
    override = os.environ.get('HEVOLVEAI_HOME', '').strip()
    if override:
        candidates.append(Path(override))
    if not getattr(sys, 'frozen', False):
        here = Path(__file__).resolve()
        hartos_root = here.parent.parent.parent
        candidates.append(hartos_root.parent / 'hevolveai')
        candidates.append(Path.home() / 'PycharmProjects' / 'hevolveai')
    for cand in candidates:
        try:
            if (cand / 'run_server.py').is_file():
                return cand
        except OSError:
            continue
    return None


def _resolve_repo_python() -> Optional[str]:
    """Interpreter for the repo-mode child. ``HEVOLVE_PYTHON`` wins;
    default is the repo's own pinned server interpreter
    (``C:\\Python310\\python.exe`` -- the exact exe start.bat hardcodes).
    None when neither exists -> repo mode unavailable, installed-package
    boot is used instead."""
    override = os.environ.get('HEVOLVE_PYTHON', '').strip()
    if override and os.path.isfile(override):
        return override
    pinned = r'C:\Python310\python.exe'
    if os.path.isfile(pinned):
        return pinned
    return None


# Cached verdict of the child-interpreter torch probe (see below).
# None = not yet probed; True/False = the cached result for this process.
_CHILD_TORCH_OK: Optional[bool] = None

# What the probe runs in the child interpreter.  Finding torch is not
# enough: find_spec only sees the directory entry.  Live 2026-09-25 the
# child resolved ~/.nunba/site-packages/torch (first on sys.path via the
# embed's sitecustomize), whose files had an Administrators-only ACL, so
# find_spec passed and the child then died reading torch/__init__.py with
# PermissionError, 5x per breaker window.  Opening the resolved origin is
# the read the child's import does first; it proves that without paying
# for a full torch import.
#
# A torch/ directory with no __init__.py (an empty leftover of an
# uninstall) is a namespace package: find_spec returns it with origin None,
# so there is no file to open, and ``import torch`` yields an empty module
# the brain's first ``torch.<attr>`` dies on -- the same crash loop
# (review of 865130b86).  A real torch is a regular package, so a spec
# without an origin fails the gate.
#
# The probe's exit codes, named; each failing one prints its detail
# (path, errno) for the supervisor's log.
TORCH_PROBE_EXIT_NOT_FOUND = 3       # find_spec('torch') is None
TORCH_PROBE_EXIT_UNREADABLE = 4      # found, torch/__init__.py cannot be read
TORCH_PROBE_EXIT_NOT_A_PACKAGE = 5   # found only as a namespace dir
TORCH_PROBE_EXIT_REASONS = {
    TORCH_PROBE_EXIT_NOT_FOUND: 'not found',
    TORCH_PROBE_EXIT_UNREADABLE: 'not readable',
    TORCH_PROBE_EXIT_NOT_A_PACKAGE: 'not a package',
}
_TORCH_PROBE_SNIPPET = (
    "import importlib.util as u, sys\n"
    "s = u.find_spec('torch')\n"
    "if s is None:\n"
    "    print('torch not found'); sys.exit(%(not_found)d)\n"
    "if not (s.origin and s.has_location):\n"
    "    print('torch at %%s is not a package (no __init__.py)'"
    " %% ', '.join(s.submodule_search_locations or []));"
    " sys.exit(%(not_a_package)d)\n"
    "try:\n"
    "    open(s.origin, 'rb').close()\n"
    "except OSError as e:\n"
    "    print('torch at %%s is not readable: errno %%s %%s'"
    " %% (s.origin, e.errno, e.strerror)); sys.exit(%(unreadable)d)\n"
    "print('torch at %%s' %% s.origin)\n"
) % {'not_found': TORCH_PROBE_EXIT_NOT_FOUND,
     'unreadable': TORCH_PROBE_EXIT_UNREADABLE,
     'not_a_package': TORCH_PROBE_EXIT_NOT_A_PACKAGE}


def _child_can_import_torch() -> bool:
    """True when the CHILD interpreter can resolve ``torch``.

    The brain hard-requires torch: ``hevolveai.server.api_server`` imports
    ``embodied_ai.monitoring.weight_tracker`` at module load, which does
    ``import torch``.  Without it the child exits rc=1 in <1s and the
    supervisor crash-loops -- the SAME failure ``_hevolveai_available``
    guards against for the hevolveai package, but for torch.

    Why probe the CHILD rather than a parent ``find_spec`` (as
    ``_hevolveai_available`` does for hevolveai): the parent's torch is
    NOT representative of the child on macOS/Linux.  There
    ``_resolve_python_exe`` falls back to ``sys.executable`` -- the frozen
    Nunba binary run as ``<exe> -c`` -- whose sys.path is the minimal
    frozen ``library.zip`` + ``lib`` set; torch is not bundled there even
    when the parent process resolved torch from a dev ``.venv``.  On
    Windows the child is ``python-embed/python.exe``, which carries torch
    in its site-packages, so the probe passes and the brain spawns
    normally.  This is a POSITIVE capability gate, not an OS check: the
    brain auto-enables on any box where the child can import torch.

    One short, cached subprocess per process (``_TORCH_PROBE_SNIPPET``:
    find_spec, then open the resolved ``torch/__init__.py`` -- does not
    load torch).  A torch the child finds but cannot read, or finds only
    as an empty namespace dir, fails the gate, and the log names the
    exit code's reason (``TORCH_PROBE_EXIT_REASONS``), the file and errno.  Conservative: any probe failure / timeout ->
    unavailable, so a flaky probe never starts a crash-looping child.
    macOS incident 2026-06-16: the post-build ``Nunba --validate`` smoke
    test spawned this brain, which crash-looped on ``import torch`` (torch
    absent from the frozen ``-c`` child) ~20x and failed DMG packaging.
    See tests/unit/test_supervisor_torch_gate.py.
    """
    global _CHILD_TORCH_OK
    if _CHILD_TORCH_OK is not None:
        return _CHILD_TORCH_OK
    verdict = False
    _probe_exe: Optional[str] = None
    try:
        from core.subprocess_safe import run_bounded
        # Probe the interpreter that will ACTUALLY run the child: the
        # repo's pinned python in repo mode, the embed python otherwise.
        _probe_exe = _resolve_python_exe()
        if _resolve_repo_root() is not None:
            _repo_py = _resolve_repo_python()
            if _repo_py:
                _probe_exe = _repo_py
        res = run_bounded(
            [_probe_exe, '-c', _TORCH_PROBE_SNIPPET],
            timeout=30.0,
        )
        verdict = (res.returncode == 0 and not res.timed_out)
        _detail = (res.stdout or res.stderr or '').strip()[-500:]
        _reason = TORCH_PROBE_EXIT_REASONS.get(res.returncode)
        if not verdict and _reason:
            _detail = f'exit {res.returncode}: {_reason}' + (
                f'; {_detail}' if _detail else '')
    except Exception as e:  # FileNotFoundError / OSError / anything
        logger.warning(
            "hevolveai_supervisor: torch probe failed (%s); treating torch "
            "as unavailable and skipping brain spawn", e)
        verdict = False
        _detail = ''
    if not verdict:
        logger.info(
            "hevolveai_supervisor: child interpreter (%s) cannot import "
            "torch%s; brain spawn disabled (install torch where the child "
            "resolves it, readable by this user, to enable embodied-AI)",
            _probe_exe, f' ({_detail})' if _detail else '')
    _CHILD_TORCH_OK = verdict
    return verdict


# Canonical armored-import snippet for the spawned hevolveai server.
#
# Read the bundle dir + key file that app.py exports (HEVOLVE_ARMORED_DIR /
# HEVOLVE_ARMOR_KEY_FILE) and install the Hevolvearmor import hook BEFORE
# importing hevolveai — so the server loads the encrypted .enc modules instead
# of any (possibly stale) .pyd.
#
# Loader API: ``hevolvearmor._loader.install_loader(dir, raw_key)`` — the
# RAW-KEY entry.  Our producer (scripts/armor_hevolveai.py) encrypts with a
# random 32-byte key stored in _key.bin, so the raw-key loader is the matching
# decryptor.  (The Rust ``hevolvearmor.install`` takes a *passphrase* string, not
# a raw key, so it cannot open these bundles — verified 2026-06-01.)  package
# names auto-detect from the bundle's subdirs (hevolveai, embodied_ai).
#
# ONE mechanism, presence-gated, NO flag: same env vars the in-process loader
# uses, activated purely by the bundle being staged.  When the env vars / bundle
# / hevolvearmor package are absent (dev), it is a silent no-op and the import
# that follows loads the plain on-disk package — byte-identical in effect to the
# pre-armor boot.  test_supervisor_armored_spawn.py pins the env-var contract +
# round-trips the snippet against a real bundle so it cannot silently rot.
_ARMOR_INSTALL_SNIPPET = (
    "import os\n"
    "try:\n"
    "    _ad = os.environ.get('HEVOLVE_ARMORED_DIR', '')\n"
    "    _kf = os.environ.get('HEVOLVE_ARMOR_KEY_FILE', '')\n"
    "    if _ad and os.path.isdir(_ad) and _kf and os.path.isfile(_kf):\n"
    "        from hevolvearmor._loader import install_loader\n"
    # The raw 32-byte key is used whole (build #32's began with 0x0d, which
    # .strip() dropped, 12-06); only a hex key file is stripped.
    "        _raw = open(_kf, 'rb').read()\n"
    "        _k = _raw if len(_raw) == 32 else bytes.fromhex(_raw.strip().decode('ascii'))\n"
    "        install_loader(_ad, _k)\n"
    "except Exception:\n"
    "    pass\n"
)


def _port_in_use(port: int) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.5)
            return s.connect_ex(('127.0.0.1', port)) == 0
    except OSError:
        return False


# -- Job Object helpers -----------------------------------------------
class JobHandle:
    """Owns a Windows Job Object handle with KILL_ON_JOB_CLOSE set.

    Keep one instance alive in module scope for the lifetime of the
    parent process -- releasing the last reference closes the handle,
    which kills every assigned process.  That is the intended lifecycle
    binding; do NOT call ``.close()`` from supervisor restart code.

    ``memory_ceiling`` (on for hevolveai) also holds the child to
    hevolveai's RAM share; every other child tied to its parent's life
    takes the job without it, through bind_to_parent_life.
    """

    def __init__(self, memory_ceiling: bool = True) -> None:
        self.handle: Optional[int] = None
        self._kernel32 = None
        self.memory_ceiling = memory_ceiling
        # The child's memory ceiling as set on the job (0: none set).
        self.memory_limit_bytes = 0

    def create(self) -> Optional[int]:
        """Create the Job Object and set the kill-on-close + breakaway-ok
        limit flags.  Returns the handle (a Windows HANDLE as int) or
        None if anything fails -- caller falls back to no-binding spawn.
        """
        if sys.platform != 'win32':
            return None
        try:
            # use_last_error=True so ctypes captures the per-call Win32
            # error into get_last_error() (windll.kernel32 does NOT, so
            # the error code logged on Assign failure would be stale).
            self._kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)  # type: ignore[attr-defined]
            # Declare argtypes/restype so 64-bit HANDLEs round-trip without
            # truncation. Without this, ctypes treats the HANDLE return as a
            # 32-bit int and a handle above 0x7FFFFFFF gets sign-corrupted,
            # silently breaking the kill-on-close binding this file exists for.
            k = self._kernel32
            k.CreateJobObjectW.restype = ctypes.c_void_p
            k.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
            k.SetInformationJobObject.restype = ctypes.c_bool
            k.SetInformationJobObject.argtypes = [
                ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong]
            k.AssignProcessToJobObject.restype = ctypes.c_bool
            k.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            self.handle = self._kernel32.CreateJobObjectW(None, None)
            if not self.handle:
                logger.warning(
                    "hevolveai_supervisor: CreateJobObjectW failed; "
                    "child will NOT be killed on parent exit")
                self.handle = None
                return None
            if not self._set_limits():
                # SetInformationJobObject failed.  Leave the handle open;
                # AssignProcessToJobObject still works, just no kill-on-close.
                logger.warning(
                    "hevolveai_supervisor: SetInformationJobObject failed; "
                    "Job Object created without KILL_ON_JOB_CLOSE")
            return self.handle
        except Exception as e:  # pragma: no cover -- defensive
            logger.warning(
                "hevolveai_supervisor: Job Object setup failed: %s", e)
            self.handle = None
            return None

    def _set_limits(self) -> bool:
        """Apply KILL_ON_JOB_CLOSE + BREAKAWAY_OK, and the child's memory
        ceiling: its RAM share of the machine (JOB_MEMORY), so past it the
        child's own allocations fail instead of the machine's commit running
        out.  The thread-pool bound in _build_env is what keeps the child
        under it; this is the backstop (an allocation refused inside native
        code can end the child, which the supervisor restarts)."""
        # JOBOBJECT_EXTENDED_LIMIT_INFORMATION (matches resource_governor.py)
        class _IO_COUNTERS(ctypes.Structure):
            _fields_ = [('_' + str(i), ctypes.c_ulonglong) for i in range(6)]

        class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ('PerProcessUserTimeLimit', ctypes.c_longlong),
                ('PerJobUserTimeLimit', ctypes.c_longlong),
                ('LimitFlags', ctypes.c_ulong),
                ('MinimumWorkingSetSize', ctypes.c_size_t),
                ('MaximumWorkingSetSize', ctypes.c_size_t),
                ('ActiveProcessLimit', ctypes.c_ulong),
                ('Affinity', ctypes.c_size_t),
                ('PriorityClass', ctypes.c_ulong),
                ('SchedulingClass', ctypes.c_ulong),
            ]

        class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ('BasicLimitInformation', _JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ('IoInfo', _IO_COUNTERS),
                ('ProcessMemoryLimit', ctypes.c_size_t),
                ('JobMemoryLimit', ctypes.c_size_t),
                ('PeakProcessMemoryUsed', ctypes.c_size_t),
                ('PeakJobMemoryUsed', ctypes.c_size_t),
            ]

        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = (
            _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            | _JOB_OBJECT_LIMIT_BREAKAWAY_OK
        )
        try:
            ram_limit = _hevolveai_ram_limit_bytes() if self.memory_ceiling else 0
        except Exception as e:  # pragma: no cover -- defensive
            ram_limit = 0
            logger.warning(
                "hevolveai_supervisor: child memory ceiling not set: %s", e)
        if ram_limit > 0:
            info.BasicLimitInformation.LimitFlags |= _JOB_OBJECT_LIMIT_JOB_MEMORY
            info.JobMemoryLimit = ram_limit
            self.memory_limit_bytes = ram_limit
        ok = self._kernel32.SetInformationJobObject(
            self.handle,
            _JOBOBJECT_EXTENDED_LIMIT_INFO_CLS,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        return bool(ok)

    def assign(self, proc_handle: int) -> bool:
        """Assign a child process to this job.  proc_handle must be a
        Windows HANDLE (subprocess.Popen._handle is one)."""
        if self.handle is None or self._kernel32 is None:
            return False
        try:
            ok = self._kernel32.AssignProcessToJobObject(
                self.handle, int(proc_handle))
            if not ok:
                err = ctypes.get_last_error()
                logger.warning(
                    "hevolveai_supervisor: AssignProcessToJobObject "
                    "failed (err=%d); child WILL outlive parent on crash",
                    err)
            return bool(ok)
        except Exception as e:  # pragma: no cover
            logger.warning(
                "hevolveai_supervisor: AssignProcessToJobObject "
                "exception: %s", e)
            return False

    def set_cpu_rate(self, cpu_fraction: float) -> bool:
        """Live-update the job's CPU rate cap.

        Reuses the existing Job Object so the running child immediately
        sees the new cap -- no restart required.  ``cpu_fraction`` is a
        fraction of the WHOLE machine's CPU (CpuRate counts cycles per
        10,000 across all processors; 0.05 = 5% of the machine).  Windows
        clamps the rate field at 1 (0.01%); we floor at 100 (1%) so
        SLEEP mode doesn't drop to literal zero and starve the child
        out of even emitting its shutdown logs.
        """
        if self.handle is None or self._kernel32 is None:
            return False
        try:
            class _RATE(ctypes.Structure):
                _fields_ = [
                    ('ControlFlags', ctypes.c_ulong),
                    ('Value', ctypes.c_ulong),
                ]
            info = _RATE()
            info.ControlFlags = (
                _JOB_OBJECT_CPU_RATE_CONTROL_ENABLE
                | _JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP
            )
            info.Value = max(100, int(cpu_fraction * 10000))
            ok = self._kernel32.SetInformationJobObject(
                self.handle,
                _JOBOBJECT_CPU_RATE_CONTROL_INFO_CLS,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            return bool(ok)
        except Exception as e:  # pragma: no cover
            logger.debug(
                "hevolveai_supervisor: SetInformationJobObject "
                "CpuRate failed: %s", e)
            return False


_JOB = JobHandle()

# One job for every other child this process starts (livekit, the WhatsApp
# gateway, the kokoro worker's audio.cpp server), made at the first of them.
_PARENT_LIFE_JOB: Optional[JobHandle] = None
_PARENT_LIFE_JOB_LOCK = threading.Lock()


def bind_to_parent_life(proc) -> bool:
    """End ``proc`` (a Popen) when this process ends, however it ends: on
    Windows it joins one kill-on-close job, without hevolveai's memory
    ceiling.  False off Windows, or when the job could not be made or joined
    (JobHandle has logged why); the child then runs unbound."""
    global _PARENT_LIFE_JOB
    if sys.platform != 'win32':
        return False
    with _PARENT_LIFE_JOB_LOCK:
        if _PARENT_LIFE_JOB is None:
            job = JobHandle(memory_ceiling=False)
            if job.create() is None:
                return False
            _PARENT_LIFE_JOB = job
    return _PARENT_LIFE_JOB.assign(getattr(proc, '_handle', 0))


# -- Supervisor lifecycle ---------------------------------------------
from core.process_supervisor import ProcessSupervisor


def run_learning_yield_loop(gate, post, sleep, stop):
    """Post learning pause/resume to the child on gate TRANSITIONS only.

    #687: the child's synthetic distillation loop pauses only around its
    OWN /v1/chat/completions — Nunba user chat rides llama :8080 directly,
    invisible to it (live 2026-08-23: 108 synthetic teacher queries in
    40 min; an 11:53 user turn starved into the bare-llama fallback).
    This loop bridges the canonical dispatch.should_yield_to_user gate
    across the process boundary to the child's EXISTING pause actuators.

    Failure semantics: a raising gate fails OPEN (not-yielding); a failed
    POST leaves the state unchanged so the next tick retries.
    """
    paused = False
    while not stop():
        try:
            yielding = bool(gate())
        except Exception:
            yielding = False
        try:
            if yielding and not paused:
                post('pause')
                paused = True
            elif not yielding and paused:
                post('resume')
                paused = False
        except Exception:
            pass  # child booting/restarting — retry on the next tick
        sleep()


def run_commit_ceiling_loop(get_commit, recycle, ceiling_bytes, sleep, stop):
    """Recycle the child before its commit leak starves the DISK (#696).

    Measured 2026-08-26, three consecutive child generations: commit grows
    ~31-33GB/h (34.6GB at 66min, 26.9GB at 69min) until Windows expands the
    pagefile into the last free gigabytes (51GB allocation, 0.7GB disk free
    at the worst) — then the child dies anyway and the cycle repeats.  Until
    the accumulator leak is fixed at source, terminate the child once its
    commit charge crosses the ceiling; the existing ProcessSupervisor spawn
    loop respawns it fresh in minutes.  This automates the controlled-kill
    playbook run by hand at 04:19 and 05:26 that night.

    Failure semantics: a raising get_commit is skipped (child mid-restart);
    recycle errors are swallowed so the loop survives to the next tick.
    """
    while not stop():
        try:
            commit = get_commit()
            if commit is not None and commit > ceiling_bytes:
                recycle(commit)
        except Exception:
            pass
        sleep()


def run_goal_seed_loop(get_goals, post_goal, sleep, stop):
    """Re-POST the durable goal set to the child's drain-on-restart queue.

    C166 (hevolveai qwen_distillation_engine.seed_goal) makes the child's
    goal queue deliberately non-persistent: "every producer re-seeds --
    daemons re-POST /v1/goals/seed on their own cadence."  No producer
    existed in any repo -- the 2026-08-26 sawtooth kills wiped the queue
    every ~45min and the child fell back to synthetic self-queries (#687)
    until a human re-seeded by hand.  This loop is that producer: each
    tick posts the active AgentGoal rows; the child's exact-text dedup
    makes re-posting idempotent, and a consumed goal is re-fed at this
    cadence for as long as its row stays active.

    Failure semantics: the first raising call (child down/booting, DB
    busy) abandons the tick -- no per-goal retries -- and the next tick
    starts over.  POST success is the only child-health signal used; the
    supervisor never probes (a probe would kill slow-booting children,
    see the ALIVE-is-healthy note in _on_child_exit).
    """
    while not stop():
        try:
            for text, priority in get_goals():
                post_goal(text, priority)
        except Exception:
            pass
        sleep()


class _Supervisor(ProcessSupervisor):
    """Owns the HevolveAI uvicorn subprocess for the lifetime of HARTOS.

    Daemon thread; the OS-level Job Object KILL_ON_JOB_CLOSE flag is the
    primary kill mechanism on Windows.  ``stop()`` is the graceful
    secondary path for clean HARTOS shutdown.  The spawn/stream/backoff loop
    lives in core.process_supervisor.ProcessSupervisor (#110); the #59
    fast-fail/unhealthy circuit breakers + Windows Job-Object bind + governor
    registration live in the _on_started / _on_child_exit hooks below.
    """

    name = 'hevolveai'
    # #59: reset the backoff after a healthy run so a transient crash after
    # hours of uptime respawns promptly (the base resets at this uptime).
    reset_backoff_after = 60.0
    # The child said it ran out of memory (_OUT_OF_MEMORY_LINE), and how many
    # of its exits in a row were at its memory share.  Class-level starting
    # values, so a supervisor built without __init__ (tests build one with
    # __new__ and set only the breaker state they drive) still has them.
    _ran_out_of_memory = False
    _consecutive_memory_exits = 0
    _memory_cooldown_trips = 0

    def __init__(self) -> None:
        super().__init__()
        self.python_exe: str = _resolve_python_exe()
        self.pythonpath: Optional[str] = _resolve_hevolveai_pythonpath()
        self.port: int = _hevolveai_port()
        self.api_url: str = _hevolveai_api_url()
        # Repo mode: prefer the maintained checkout via its production
        # entry when both pieces exist (see _resolve_repo_root).
        self.repo_root: Optional[Path] = _resolve_repo_root()
        self.repo_python: Optional[str] = (
            _resolve_repo_python() if self.repo_root is not None else None)
        if self.repo_root is not None and self.repo_python is None:
            logger.info(
                "hevolveai_supervisor: checkout found at %s but no repo "
                "interpreter (HEVOLVE_PYTHON / C:\\Python310); using the "
                "installed-package boot", self.repo_root)
            self.repo_root = None
        # Circuit-breaker state — persisted across respawns (see _on_child_exit).
        self._consecutive_fast_fails = 0
        self._consecutive_unhealthy = 0
        self._current_pid: Optional[int] = None

    def start(self) -> Dict[str, Any]:
        """Idempotent -- call once from HARTOS bootstrap."""
        if self.thread is not None and self.thread.is_alive():
            return self.info()

        if _port_in_use(self.port):
            self.last_error = (
                f'port {self.port} already in use; assuming an '
                f'operator-managed hevolveai server is running and '
                f'skipping spawn')
            logger.info("hevolveai_supervisor: %s", self.last_error)
            # Still expose the URL so the bridge picks HTTP mode.
            os.environ['HEVOLVEAI_API_URL'] = self.api_url
            # An operator-managed child grinds the shared llama just the
            # same — arm the learning-yield bridge for it too (#687).
            self._start_learning_yield_poller()
            self._start_commit_ceiling_poller()
            self._start_goal_seed_poller()
            return self.info()

        # Surface the URL to the parent env BEFORE the bridge constructs
        # -- otherwise WorldModelBridge.__init__ sees an empty
        # HEVOLVEAI_API_URL and locks itself into http_disabled=True
        # (see world_model_bridge.py L109-115).
        os.environ['HEVOLVEAI_API_URL'] = self.api_url

        # Prime the Job Object once (idempotent on retries via _JOB
        # being module-scope).  Skipped silently on POSIX.
        if sys.platform == 'win32' and _JOB.handle is None:
            _JOB.create()

        self._spawn_thread()

        # Best-effort atexit terminate so dev-mode (no Job Object) also
        # cleans up.  Windows already has KILL_ON_JOB_CLOSE; the duplicate
        # terminate() is harmless because Popen.poll() will already report
        # the process as gone.
        atexit.register(self._atexit_terminate)

        # Subscribe to governor mode transitions so the child's CPU cap
        # tightens/loosens in lockstep with the parent's resource policy.
        # Best-effort -- never aborts startup if the EventBus isn't up yet
        # (the governor itself starts later in some boot orders).
        self._subscribe_governor_modes()
        self._start_learning_yield_poller()
        self._start_commit_ceiling_poller()
        self._start_goal_seed_poller()
        return self.info()

    def _start_learning_yield_poller(self, poll_seconds: float = 5.0) -> None:
        """Bridge the canonical user-yield gate to the child (#687).

        Polls dispatch.should_yield_to_user (same gate every background
        daemon consults, #505) and posts /v1/learning/pause|resume to the
        child on transitions via run_learning_yield_loop.  Idempotent —
        one poller thread per supervisor lifetime; stops with stop_event.
        """
        existing = getattr(self, '_yield_poller_thread', None)
        if existing is not None and existing.is_alive():
            return

        def _gate() -> bool:
            from .dispatch import should_yield_to_user
            return should_yield_to_user()

        def _post(action: str) -> None:
            import requests
            requests.post(f'{self.api_url}/v1/learning/{action}', timeout=3.0)
            logger.info('hevolveai_supervisor: learning %s posted to child', action)

        def _run() -> None:
            run_learning_yield_loop(
                _gate, _post,
                sleep=lambda: self.stop_event.wait(poll_seconds),
                stop=self.stop_event.is_set)

        t = threading.Thread(target=_run, name='hevolveai-learning-yield',
                             daemon=True)
        self._yield_poller_thread = t
        t.start()

    def _start_commit_ceiling_poller(self, poll_seconds: float = 30.0) -> None:
        """#696 stopgap: recycle the child when its commit charge crosses
        HEVOLVE_CHILD_COMMIT_CEILING_GB (default 20 — the pagefile balloon
        started at child commit ~19-25GB in all three measured generations).
        Idempotent like the yield poller; stops with stop_event."""
        existing = getattr(self, '_ceiling_poller_thread', None)
        if existing is not None and existing.is_alive():
            return
        ceiling_bytes = float(os.environ.get(
            'HEVOLVE_CHILD_COMMIT_CEILING_GB', '20')) * (1024 ** 3)

        def _get_commit():
            import psutil
            proc = self.proc
            if proc is None or proc.poll() is not None:
                return None
            return psutil.Process(proc.pid).memory_info().pagefile

        def _recycle(commit: float) -> None:
            logger.warning(
                'hevolveai_supervisor: child commit %.1fGB > ceiling %.1fGB '
                '— recycling before the pagefile balloons (#696 stopgap)',
                commit / (1024 ** 3), ceiling_bytes / (1024 ** 3))
            self.proc.terminate()

        def _run() -> None:
            run_commit_ceiling_loop(
                _get_commit, _recycle, ceiling_bytes,
                sleep=lambda: self.stop_event.wait(poll_seconds),
                stop=self.stop_event.is_set)

        t = threading.Thread(target=_run, name='hevolveai-commit-ceiling',
                             daemon=True)
        self._ceiling_poller_thread = t
        t.start()

    def _start_goal_seed_poller(self, poll_seconds: float = 300.0) -> None:
        """C166 producer leg: re-seed the child's goal queue (see
        run_goal_seed_loop).  Source of truth mirrors the daemon's own
        dispatch query (agent_daemon L1024): active AgentGoal rows minus
        CODING_GOAL_TYPES -- coding goals are decomposed source files
        (#662), junk as learning queries.  Idempotent like its two
        sibling pollers; stops with stop_event."""
        existing = getattr(self, '_seed_poller_thread', None)
        if existing is not None and existing.is_alive():
            return

        def _get_goals():
            from integrations.social.models import get_db, AgentGoal
            from .goal_manager import CODING_GOAL_TYPES
            db = get_db()
            try:
                rows = (db.query(AgentGoal)
                          .filter(AgentGoal.status == 'active',
                                  ~AgentGoal.goal_type.in_(
                                      CODING_GOAL_TYPES))
                          .all())
                # Floor priority at the GoalSeedRequest default (1) so a
                # DB row (default 0) never ranks below an ad-hoc seed in
                # the engine's drop-lowest-first eviction.
                return [((f'{g.title}: {g.description}' if g.description
                          else g.title or '')[:2000],
                         max(1, int(g.priority or 0))) for g in rows]
            finally:
                db.close()

        def _post_goal(text: str, priority: int) -> None:
            import requests
            requests.post(
                f'{self.api_url}/v1/goals/seed',
                json={'text': text, 'source': 'hartos_agent_goals',
                      'priority': priority},
                timeout=5.0).raise_for_status()

        def _run() -> None:
            run_goal_seed_loop(
                _get_goals, _post_goal,
                sleep=lambda: self.stop_event.wait(poll_seconds),
                stop=self.stop_event.is_set)

        t = threading.Thread(target=_run, name='hevolveai-goal-seed',
                             daemon=True)
        self._seed_poller_thread = t
        t.start()

    def stop(self) -> None:
        """Graceful stop -- used on clean HARTOS shutdown."""
        self.stop_event.set()
        with self.lock:
            proc = self.proc
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        except OSError:
            pass

    def _atexit_terminate(self) -> None:
        """atexit hook -- fallback for POSIX or dev-mode runs where the
        Windows Job Object kill-on-close isn't in effect."""
        try:
            self.stop()
        except Exception:
            pass

    # -- Spawn & supervise loop ----------------------------------------
    def _build_cmd(self) -> list:
        """Launch the API server via an explicit import + uvicorn.run.

        We deliberately do NOT use ``-m hevolveai.server.api_server``.
        In the bundled Nunba build the hevolveai package is Cython-compiled
        and source-stripped (api_server.cp312-win_amd64.pyd, no .py), and
        ``python -m pkg.mod`` fails there with
            "No code object available for hevolveai.server.api_server"
        because runpy needs a code object that a .pyd extension module does
        not expose. Importing the compiled module works (that is the whole
        point of Cython); we then run uvicorn ourselves on HEVOLVEAI_PORT.

        This single command works in BOTH bundled (.pyd) and dev (.py via
        the PYTHONPATH the supervisor exports) -- one launch path, no fork.
        The module's FastAPI lifespan startup (background services, proof
        monitor) still fires when uvicorn starts the app, identical to the
        old ``if __name__ == '__main__'`` path minus the banner.

        ARMORED IMPORT (canonical, presence-gated, NO flag): the boot first runs
        ``_ARMOR_INSTALL_SNIPPET``, which installs the Hevolvearmor import hook
        IFF the bundle + key staged by the build — and exported by app.py via
        HEVOLVE_ARMORED_DIR / HEVOLVE_ARMOR_KEY_FILE — are present.  This is the
        SAME mechanism the in-process loader (security/native_hive_loader) uses,
        so there is ONE armor path, not two.  When the bundle is absent (dev),
        the snippet is a silent no-op and the import below loads the plain
        on-disk package exactly as before — zero behaviour change without a
        bundle, armored .enc (never a stale .pyd) with one.
        """
        # REPO MODE (2026-08-09): when a working checkout + its pinned
        # interpreter exist, run the PRODUCTION entry -- run_server.py
        # under the repo root, exactly start.bat's server line (the bat's
        # Cython rebuild and TensorBoard spawn are dev/observability
        # concerns, not supervision ones). Port still flows via
        # HEVOLVEAI_PORT in _build_env. This is what un-wedged the
        # 2026-08 crash-loop: the installed python-embed package was
        # stale-broken while the checkout booted fine.
        _repo_root = getattr(self, 'repo_root', None)
        _repo_py = getattr(self, 'repo_python', None)
        if _repo_root is not None and _repo_py is not None:
            return [_repo_py, str(_repo_root / 'run_server.py')]
        boot = (
            _ARMOR_INSTALL_SNIPPET +
            "import uvicorn\n"
            "from hevolveai.server.api_server import app\n"
            "uvicorn.run(app, host='0.0.0.0',"
            " port=int(os.environ.get('HEVOLVEAI_PORT', '8000')),"
            " log_level='info')\n"
        )
        return [self.python_exe, '-c', boot]

    def _build_env(self) -> Dict[str, str]:
        env = dict(os.environ)
        env['HEVOLVEAI_API_URL'] = self.api_url
        env['HEVOLVEAI_PORT'] = str(self.port)
        # Tell HevolveAI it is the child of a HARTOS bundle so its own
        # startup can shorten any unnecessary banners / readiness pings.
        env['HEVOLVE_LAUNCHED_BY'] = 'hartos'
        # CPU-only convergence is the unified design; never let the
        # subprocess silently flip to CUDA just because the host has it.
        # (Qwen-VL still uses GPU INTERNALLY via qwen_llamacpp_wrapper's
        # auto-upgrade -- that path is independent of this hint.)
        env.setdefault('HEVOLVE_DEVICE', 'cpu')
        # THE SPOKEN WORD REACHES GROUNDING with no knob to set. This line used to
        # export HEVOLVE_AUDIO_TRANSCRIPT_GROUNDING=1 (hevolveai C265). hevolveai
        # a951136 (C265b) graduated that flag: the child now grounds any delivered
        # transcript unconditionally and no longer reads the variable. Exporting it
        # here was dead, and its comment promised an operator that =0 turns
        # grounding off, which it no longer does. Removed so no one relies on a
        # switch that is not wired (review 2026-09-22, meta_fix-all F4).
        # Hand the child the ONE canonical local-LLM URL (port_registry's 4-tier
        # resolver) so HevolveAI's QwenAutoEncoder reuses HARTOS's existing
        # llama-server instead of spawning a SECOND one on :8080 (#137).  Explicit
        # "not in env" guard preserves an operator override AND avoids invoking the
        # resolver needlessly; best-effort so a resolver hiccup never blocks spawn.
        if 'HEVOLVE_LOCAL_LLM_URL' not in env:
            try:
                from core.port_registry import get_local_llm_url
                _llm_url = get_local_llm_url()
                if _llm_url:
                    env['HEVOLVE_LOCAL_LLM_URL'] = _llm_url
            except Exception:
                pass
        # THE NODE'S HIVE IDENTITY (hevolveai C310). Every hive message the child
        # publishes names a role ("thinking_engine") or its storage namespace
        # ("default" on every unconfigured install), so peers could not tell one
        # node from another. Hand it the ONE canonical node id this node already
        # gossips under (GossipProtocol.node_id, persisted by
        # security.node_integrity). HEVOLVE_NODE_NAME is NOT reused: it names the
        # child's checkpoint folder, and changing it would orphan learned state.
        # Resolved by the SAME helper the distributed stack uses
        # (worker_loop._worker_node_id: SyncEngine.canonical_node_id first, then
        # a configured HEVOLVE_NODE_ID, never a shared placeholder such as
        # 'unknown'), so the child's identity, precedence and placeholder filter
        # match the rest of HARTOS. Best-effort: identity trouble never blocks
        # the spawn. With no identity the variable is REMOVED from the child's
        # env, so an inherited placeholder cannot reach it; the child then sends
        # no node id and behaves exactly as before C310 (no gate).
        _nid = ''
        try:
            from integrations.distributed_agent.worker_loop import _worker_node_id
            _nid = _worker_node_id()
        except Exception:
            logger.debug("hevolveai child: node identity unavailable", exc_info=True)
        if _nid:
            env['HEVOLVE_NODE_ID'] = _nid
        else:
            env.pop('HEVOLVE_NODE_ID', None)
        # ONE WORKER PER NUMERIC POOL (see _CHILD_THREAD_POOL_VARS): set before
        # the child's first import, so numpy/torch size their pools from it.
        # A blank inherited value is replaced: setdefault kept it, and the
        # child's root then wrote its own 2 (F-D7-4 removed that second owner).
        for _var in _CHILD_THREAD_POOL_VARS:
            if not (env.get(_var) or '').strip():
                env[_var] = '1'
        # Said at every spawn: an operator's larger value is kept, and with
        # the RAM ceiling below a child with wide pools reaches it in hours
        # (cc12b886, Master 11.487).
        logger.info("hevolveai child: numeric pools %s",
                    ' '.join(f"{v}={env[v]}" for v in _CHILD_THREAD_POOL_VARS))
        # THE CHILD'S SHARE OF THIS MACHINE (owner 2026-11-27), from the one
        # place it lives: the child keeps its own GPU loads inside the VRAM
        # share and sizes its in-memory buffers from the RAM share (streaming
        # to disk past it); the Job Object holds RAM and CPU from outside.
        # The env contract was agreed with the HevolveAI lane (cc12b886,
        # board 2026-11-27T18:34Z); the child's readers are that lane's.
        try:
            _cpu, _ram, _vram = _hevolveai_share()
            env['HEVOLVE_BUDGET_CPU_FRACTION'] = str(_cpu)
            env['HEVOLVE_BUDGET_RAM_FRACTION'] = str(_ram)
            env['HEVOLVE_BUDGET_FREE_VRAM_FRACTION'] = str(_vram)
        except Exception:
            logger.debug("hevolveai child: budget shares unavailable", exc_info=True)
        # THE GPU FENCE: HevolveAI runs on the CPU by design
        # (hevolveai config._get_default_device; HEVOLVE_ALLOW_CUDA=1 is its
        # one door to the GPU), yet live 2026-11-28 the child held 1939 MB of
        # the 8 GB card beside the 4B's 4974 MB.  Decided from that switch
        # alone, never from an inherited CUDA_VISIBLE_DEVICES (the governor
        # writes and clears that in this process's own environment,
        # core/resource_governor.py): off, the child sees no GPU; on, it keeps
        # a real device id and an inherited empty fence is lifted.  The same
        # fence the GPU worker gives its CPU workers (gpu_worker.py).
        from core.subprocess_safe import NO_GPU
        if env.get('HEVOLVE_ALLOW_CUDA', '').strip() == '1':
            # Only the governor's own empty fence is lifted; a value the
            # person set, '-1' included, is theirs and is kept.
            if env.get('CUDA_VISIBLE_DEVICES') == '':
                env.pop('CUDA_VISIBLE_DEVICES', None)
            logger.info("hevolveai child: GPU allowed (HEVOLVE_ALLOW_CUDA=1), "
                        "CUDA_VISIBLE_DEVICES=%r",
                        env.get('CUDA_VISIBLE_DEVICES', '<all>'))
        else:
            env['CUDA_VISIBLE_DEVICES'] = NO_GPU
            logger.info("hevolveai child: runs on the CPU, no GPU visible "
                        "(HEVOLVE_ALLOW_CUDA=1 gives it the GPU)")
        if self.pythonpath:
            existing = env.get('PYTHONPATH', '')
            env['PYTHONPATH'] = (
                self.pythonpath + os.pathsep + existing if existing
                else self.pythonpath
            )
        return env

    def _popen_kwargs(self) -> Dict[str, Any]:
        kw: Dict[str, Any] = dict(
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        if sys.platform == 'win32':
            # CREATE_BREAKAWAY_FROM_JOB lets the child escape any
            # pre-existing parent Job Object (e.g. the resource-governor
            # cage) so we can attach it to OUR job with the
            # KILL_ON_JOB_CLOSE flag.  Combine with CREATE_NO_WINDOW so
            # no flicker console pops up in bundled GUI mode.
            kw['creationflags'] = (
                _CREATE_BREAKAWAY_FROM_JOB | _CREATE_NO_WINDOW
            )
        else:
            # POSIX: own session group so SIGINT to parent doesn't
            # propagate; atexit() handles graceful stop.
            kw['start_new_session'] = True
        return kw

    def _child_working_dir(self) -> str:
        """Return the one writable working directory for this launch mode.

        Repo mode deliberately runs from the checkout because ``run_server.py``
        and the development checkpoint layout are repo-relative.  The installed
        package command has no such requirement and must never inherit Nunba's
        read-only Program Files directory: several HevolveAI components still
        use relative ``data/``, ``checkpoints/`` and ``proof_reports/`` paths.

        ``get_data_dir`` preserves the existing ``NUNBA_DATA_DIR`` /
        ``HARTOS_DATA_DIR`` operator overrides.  Directory creation is allowed
        to fail loudly here; starting the brain in a known read-only directory
        and then reporting a partially initialized service is worse than a
        visible supervisor spawn failure.
        """
        if (getattr(self, 'repo_root', None) is not None
                and getattr(self, 'repo_python', None) is not None):
            return str(self.repo_root)

        from core.platform_paths import get_data_dir
        data_root = os.path.abspath(get_data_dir())
        os.makedirs(data_root, exist_ok=True)
        return data_root

    def _register_with_governor(self, pid: int) -> None:
        """Notify the resource governor about the new managed PID so it
        appears in monitor stats.  Best-effort -- never aborts spawn."""
        try:
            from core.resource_governor import get_governor
            governor = get_governor()
            register = getattr(governor, 'register_subprocess', None)
            if callable(register):
                register('hevolveai', pid)
                logger.info(
                    "hevolveai_supervisor: registered pid=%d with "
                    "ResourceGovernor", pid)
            else:
                logger.debug(
                    "hevolveai_supervisor: ResourceGovernor lacks "
                    "register_subprocess; skipping PID tracking")
        except Exception as e:
            logger.debug(
                "hevolveai_supervisor: governor registration "
                "skipped: %s", e)

    def _unregister_from_governor(self, pid: int) -> None:
        try:
            from core.resource_governor import get_governor
            governor = get_governor()
            unregister = getattr(governor, 'unregister_subprocess', None)
            if callable(unregister):
                unregister('hevolveai', pid)
        except Exception:
            pass

    # -- Mode-following: child CPU cap tracks governor mode -----------
    def _subscribe_governor_modes(self) -> None:
        """Subscribe to ``resource.mode_changed`` on the platform
        EventBus so the child's Job Object CPU cap follows the parent's
        governor mode (ACTIVE/IDLE/SLEEP).

        Best-effort -- the EventBus is registry-backed and may not yet
        exist during early bootstrap; the governor will re-emit on the
        next mode transition.
        """
        if sys.platform != 'win32' or _JOB.handle is None:
            return
        try:
            from core.platform.registry import get_registry
            registry = get_registry()
            if not registry.has('events'):
                logger.debug(
                    "hevolveai_supervisor: EventBus not yet registered; "
                    "child CPU cap will sync on next mode transition")
                return
            bus = registry.get('events')
            bus.on('resource.mode_changed', self._on_governor_mode_changed)
            logger.info(
                "hevolveai_supervisor: subscribed to "
                "resource.mode_changed")
        except Exception as e:
            logger.debug(
                "hevolveai_supervisor: governor mode subscription "
                "skipped: %s", e)

    def _on_governor_mode_changed(self, topic: str, data: Any) -> None:
        """Apply the governor's new mode to the child's Job Object.

        This is the symmetric tightening: governor caps the PARENT via
        its own job, here we cap the CHILD via ours.  Without this hook
        a SLEEP transition would leave the hevolveai subprocess running
        at full speed even though the parent throttled to near-zero.
        """
        try:
            new_mode = (data or {}).get('new_mode', '').lower()
            fraction = _child_cpu_fraction(new_mode)
            if fraction is None:
                return
            ok = _JOB.set_cpu_rate(fraction)
            if ok:
                logger.info(
                    "hevolveai_supervisor: child CPU cap -> %.1f%% "
                    "(governor mode=%s)", fraction * 100, new_mode)
            else:
                logger.debug(
                    "hevolveai_supervisor: failed to apply CPU cap "
                    "for mode=%s", new_mode)
        except Exception as e:
            logger.debug(
                "hevolveai_supervisor: mode-changed handler error: %s", e)

    def _build_popen(self):
        cmd = self._build_cmd()
        kw = self._popen_kwargs()
        kw['env'] = self._build_env()
        # Always choose the working directory explicitly.  In installed mode
        # inheriting Nunba's Program Files cwd makes HevolveAI's remaining
        # relative state paths unwritable.  Repo mode retains its established
        # checkout cwd through the same resolver.
        kw['cwd'] = self._child_working_dir()
        return cmd, kw

    def _on_started(self, proc) -> None:
        self._current_pid = proc.pid
        # Bind to the Job Object FIRST -- even a few ms of unbound runtime is
        # enough for a Nunba crash to orphan the child.  proc._handle is the
        # canonical Windows process HANDLE AssignProcessToJobObject needs.
        if sys.platform == 'win32' and _JOB.handle is not None:
            _JOB.assign(getattr(proc, '_handle', 0))
            # The child's CPU is held to its share from the start: the cap
            # used to be set only by the next governor mode change, so until
            # then the child ran with no CPU cap at all.  It starts at the
            # cap of the mode the governor is in now; a mode change then
            # moves it (_child_cpu_fraction).
            try:
                _JOB.set_cpu_rate(_child_cpu_fraction_now())
            except Exception:
                logger.debug("hevolveai child: initial CPU cap not set", exc_info=True)
        self._register_with_governor(self._current_pid)

    def _format_stdout_line(self, line: str) -> None:
        logger.info('hevolveai: %s', line)
        if _OUT_OF_MEMORY_LINE.search(line or ''):
            self._ran_out_of_memory = True

    def _on_child_exit(self, rc, uptime) -> bool:
        """#59 circuit breakers. The pre-spawn _hevolveai_available check is the
        primary guard; these catch a child that imports fine but crashes on
        every start. FAST: exits faster than _FAST_FAIL_S = instant misconfig.
        SLOW: a child that loads its model (eating VRAM), runs 10-30s, then
        crashes every time churns VRAM/CPU without tripping the fast breaker
        (live 2026-06-01: 14-22s uptime, 8x, free VRAM 7.8->3.0GB starved the
        flywheel). (The backoff reset after a healthy run is the base's
        reset_backoff_after=60.)

        COOL-DOWN-AND-REARM (2026-08-09, supersedes the terminal disable):
        the old `return True` ended the supervise thread PERMANENTLY --
        after the 2026-08-06 trip the brain never respawned for 30+ hours
        while nothing re-armed it (only a fresh bootstrap could). A latched
        breaker on a self-healing target (a stale install replaced, disk
        freed, a port released) is worse than a bounded retry: now a trip
        RESETS the counters and requests one LONG cooldown wait from the
        base loop (extra_wait_once), so a genuinely broken child costs at
        most ~6 spawn attempts per cooldown window instead of either a hot
        60s crash-loop or an eternal outage. Override the window via
        HEVOLVE_SUPERVISOR_BREAKER_COOLDOWN_S (default 1800).

        NOTE ON HEALTH SEMANTICS: liveness is exit-code only -- there is NO
        HTTP probe here BY DESIGN. The brain's import phase alone can take
        tens of minutes (measured 35 min under a traced build) during which
        /health does not answer; a probing supervisor would kill a healthy
        child. A child that stays ALIVE is healthy by definition; only
        sub-60s DEATHS count as unhealthy.
        """
        if self._current_pid is not None:
            self._unregister_from_governor(self._current_pid)
        # AT ITS MEMORY SHARE: named in the log at every such exit, and after
        # _MEMORY_EXIT_LIMIT in a row the long cooldown, said once, instead of
        # a restart every backoff (a child can hit its share minutes or hours
        # after a start, so the uptime breakers below never see it).
        memory_exit = (self._ran_out_of_memory
                       or (rc is not None
                           and (rc & 0xFFFFFFFF) in _NO_MEMORY_EXIT_CODES))
        self._ran_out_of_memory = False
        if memory_exit:
            self._consecutive_memory_exits += 1
            logger.warning(
                "hevolveai_supervisor: the child ended at its memory share "
                "(%.1f GB of this machine's RAM) rc=%s after %.0fs; %d in a row",
                _JOB.memory_limit_bytes / (1024 ** 3), rc, uptime,
                self._consecutive_memory_exits)
            if self._consecutive_memory_exits >= _MEMORY_EXIT_LIMIT:
                self._memory_cooldown_trips += 1
                _cooldown = _memory_cooldown_s(self._memory_cooldown_trips)
                self.last_error = (
                    f'hevolveai ended at its memory share '
                    f'{self._consecutive_memory_exits}x in a row -- cooling '
                    f'down {_cooldown:.0f}s, then re-arming (its steady need '
                    f'is above its share: see its numeric pools and buffers).')
                logger.error("hevolveai_supervisor: %s", self.last_error)
                self._consecutive_memory_exits = 0
                self._consecutive_fast_fails = 0
                self._consecutive_unhealthy = 0
                self.extra_wait_once = _cooldown
                return False
        else:
            self._consecutive_memory_exits = 0
            self._memory_cooldown_trips = 0
        _FAST_FAIL_S, _FAST_FAIL_LIMIT = 5.0, 5
        _UNHEALTHY_S, _UNHEALTHY_LIMIT = 60.0, 6
        if uptime < _FAST_FAIL_S:
            self._consecutive_fast_fails += 1
        else:
            self._consecutive_fast_fails = 0
        if uptime < _UNHEALTHY_S:
            self._consecutive_unhealthy += 1
        else:
            self._consecutive_unhealthy = 0
        if (self._consecutive_fast_fails >= _FAST_FAIL_LIMIT
                or self._consecutive_unhealthy >= _UNHEALTHY_LIMIT):
            _n = max(self._consecutive_fast_fails, self._consecutive_unhealthy)
            _window = (_FAST_FAIL_S
                       if self._consecutive_fast_fails >= _FAST_FAIL_LIMIT
                       else _UNHEALTHY_S)
            _cooldown = _breaker_cooldown_s()
            self.last_error = (
                f'hevolveai exited rc={rc} unhealthily {_n}x in a row '
                f'(uptime <{_window:.0f}s each) -- breaker tripped: '
                f'cooling down {_cooldown:.0f}s, then re-arming '
                f'(broken install / crashing child / missing weights).')
            logger.error("hevolveai_supervisor: %s", self.last_error)
            self._consecutive_fast_fails = 0
            self._consecutive_unhealthy = 0
            self.extra_wait_once = _cooldown
            return False
        return False

    def info(self) -> Dict[str, Any]:
        running = (
            self.proc is not None
            and self.proc.poll() is None
            and self.thread is not None
            and self.thread.is_alive()
        )
        return {
            'should_run': supervisor_should_run(),
            'python_exe': self.python_exe,
            'pythonpath': self.pythonpath,
            'port': self.port,
            'api_url': self.api_url,
            'running': running,
            'pid': self.proc.pid if (self.proc and running) else None,
            'restart_count': self.restart_count,
            'last_started': self.last_started,
            'last_error': self.last_error,
            'job_object_bound': bool(_JOB.handle),
        }


_INSTANCE: Optional[_Supervisor] = None
_INSTANCE_LOCK = threading.Lock()


def start_supervisor() -> Dict[str, Any]:
    """Idempotent entrypoint -- called from hartos_bootstrap.

    No-op when ``HEVOLVE_SKIP_HEVOLVEAI_SPAWN=1`` or when
    ``HEVOLVEAI_API_URL`` points to a remote host.
    """
    global _INSTANCE
    if not supervisor_should_run():
        # Distinguish the skip reasons so operators know whether it was
        # opt-out, a remote target, or hevolveai simply not installed.
        if os.environ.get('HEVOLVE_SKIP_HEVOLVEAI_SPAWN') == '1':
            _reason = 'HEVOLVE_SKIP_HEVOLVEAI_SPAWN=1 -- opted out'
        elif not _hevolveai_available():
            _reason = ('hevolveai not installed/importable and no dev '
                       'sibling repo found -- supervisor disabled (set '
                       'HEVOLVEAI_HOME or pip install hevolveai to enable)')
        elif not _child_can_import_torch():
            _reason = ('child interpreter cannot import torch -- supervisor '
                       'disabled to avoid a crash-loop (install torch where '
                       'the child resolves it to enable embodied-AI)')
        else:
            _reason = 'remote HEVOLVEAI_API_URL -- supervisor not started'
        return {'should_run': False, 'reason': _reason}
    with _INSTANCE_LOCK:
        if _INSTANCE is None:
            _INSTANCE = _Supervisor()
        return _INSTANCE.start()


def stop_supervisor() -> None:
    """Process-shutdown hook.  Safe to call when supervisor never ran."""
    global _INSTANCE
    with _INSTANCE_LOCK:
        if _INSTANCE is not None:
            _INSTANCE.stop()
            _INSTANCE = None


def supervisor_info() -> Dict[str, Any]:
    """Read-only state -- useful for /health, debug pages, tests."""
    with _INSTANCE_LOCK:
        if _INSTANCE is None:
            return {
                'should_run': supervisor_should_run(),
                'running': False,
            }
        return _INSTANCE.info()
