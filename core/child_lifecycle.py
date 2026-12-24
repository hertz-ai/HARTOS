"""core.child_lifecycle -- children that die with this process.

WHY THIS EXISTS
---------------
Nunba quits from the tray with ``os._exit(0)``: no atexit, no cleanup.  On
Windows a child outlives its parent, so every llama-server and GPU worker
Nunba had started kept running -- llama-server at 2+ GB and full CPU -- and
the next launch found the old server on :8080 and reused it.  Measured on a
12 GB CPU-only laptop, 2026-10-01: 1.4 GB free, chat at 60-200 s per reply,
the whisper worker never reaching READY.

A Windows Job Object with ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` fixes that
exactly: when this process exits -- tray quit, Task Manager, crash -- the
kernel closes the job handle and kills every process assigned to it.

ONE JOB
-------
The process has a single Job Object, the resource governor's
(``core.resource_governor.ResourceEnforcer``): it carries kill-on-close and
nothing else.  ``bind_to_parent`` assigns the child to it -- creating it
first if the governor has not started yet, which is Nunba's order: the
llama-server thread starts before the governor.  There is no second job
beside it (a second job made the outcome depend on that start order, review
of HARTOS #141).  The job has no memory limit: one would count this process
and every bound child together (review of #141, 20 Nov).

``JobHandle`` is the one Job Object code: the governor's job is a
``JobHandle(silent_breakaway=True)``, and the governor keeps only its lock and
this process joining the job (review of #141, 23 Dec: the governor had its
own copy of create / set the flags / assign).

``bind_to_parent`` does NOT ask for ``CREATE_BREAKAWAY_FROM_JOB``.  A process
that needs a job of its own (hevolveai_supervisor: it also caps the child's
CPU rate job-wide, and its memory at the child's RAM share) creates its own
``JobHandle`` and spawns with ``CREATE_BREAKAWAY_FROM_JOB``.  A
``memory_limit`` on that job holds only the child spawned into it, never this
process.

Windows only.  Elsewhere ``bind_to_parent`` returns False and does nothing.
"""
from __future__ import annotations

import ctypes
import logging
import sys
from typing import Callable, Optional

logger = logging.getLogger(__name__)

JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x0800
JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK = 0x1000
JOB_OBJECT_LIMIT_JOB_MEMORY = 0x0200
JOBOBJECT_EXTENDED_LIMIT_INFO_CLS = 9    # JobObjectExtendedLimitInformation
JOBOBJECT_CPU_RATE_CONTROL_INFO_CLS = 15  # JobObjectCpuRateControlInformation
JOB_OBJECT_CPU_RATE_CONTROL_ENABLE = 0x1
JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP = 0x4
CREATE_BREAKAWAY_FROM_JOB = 0x01000000


# JOBOBJECT_EXTENDED_LIMIT_INFORMATION and the kernel32 prototypes: the one
# copy, used by JobHandle (the governor's job is one too) and by the
# governor's self-join (core.resource_governor), so they never disagree.
class IoCounters(ctypes.Structure):
    _fields_ = [('_' + str(i), ctypes.c_ulonglong) for i in range(6)]


class JobBasicLimitInformation(ctypes.Structure):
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


class JobExtendedLimitInformation(ctypes.Structure):
    _fields_ = [
        ('BasicLimitInformation', JobBasicLimitInformation),
        ('IoInfo', IoCounters),
        ('ProcessMemoryLimit', ctypes.c_size_t),
        ('JobMemoryLimit', ctypes.c_size_t),
        ('PeakProcessMemoryUsed', ctypes.c_size_t),
        ('PeakJobMemoryUsed', ctypes.c_size_t),
    ]


_job_kernel32_cache = None


def job_kernel32():
    """kernel32 with the Job Object prototypes declared (Windows only).

    A private WinDLL, not ctypes.windll.kernel32: setting argtypes/restype on
    the shared one would change every other caller's prototypes.  Without them
    ctypes treats a HANDLE as a 32-bit int and a 64-bit handle is truncated,
    which silently breaks the kill-on-close binding.  use_last_error=True so
    the logged Win32 error code is the failing call's, not a stale one.
    """
    global _job_kernel32_cache
    if _job_kernel32_cache is None:
        k = ctypes.WinDLL('kernel32', use_last_error=True)  # type: ignore[attr-defined]
        k.CreateJobObjectW.restype = ctypes.c_void_p
        k.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        k.SetInformationJobObject.restype = ctypes.c_bool
        k.SetInformationJobObject.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong]
        k.AssignProcessToJobObject.restype = ctypes.c_bool
        k.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k.GetCurrentProcess.restype = ctypes.c_void_p
        _job_kernel32_cache = k
    return _job_kernel32_cache


class JobHandle:
    """Owns a Windows Job Object handle with KILL_ON_JOB_CLOSE set.

    Keep the instance alive for the lifetime of the parent process --
    releasing the last reference closes the handle, which kills every
    assigned process.  That is the intended lifecycle binding.

    ``memory_limit``: a callable giving the job's memory ceiling in bytes,
    read when the limits are set (0, or an error, sets none).  Past it the
    assigned children's own allocations fail instead of the machine's commit
    running out.  ``memory_limit_bytes`` is what was set (0: none).

    ``silent_breakaway``: also set SILENT_BREAKAWAY_OK, so a child this
    process starts is outside the job unless it is assigned.  The governor's
    job asks for it: this process joins that job, and without it every child
    it starts would die with it (core.resource_governor says more).
    """

    def __init__(self, owner: str = 'child_lifecycle',
                 memory_limit: Optional[Callable[[], int]] = None,
                 silent_breakaway: bool = False) -> None:
        self.owner = owner
        self.handle: Optional[int] = None
        self._kernel32 = None
        self._memory_limit = memory_limit
        self._silent_breakaway = silent_breakaway
        # The memory ceiling as set on the job (0: none set).
        self.memory_limit_bytes = 0

    def create(self) -> Optional[int]:
        """Create the Job Object and set the kill-on-close + breakaway-ok
        limit flags.  Returns the handle (a Windows HANDLE as int) or
        None if anything fails -- the caller then spawns without binding.
        """
        if sys.platform != 'win32':
            return None
        try:
            # The shared, prototyped kernel32 (job_kernel32 says why).
            self._kernel32 = job_kernel32()
            self.handle = self._kernel32.CreateJobObjectW(None, None)
            if not self.handle:
                logger.warning(
                    "%s: CreateJobObjectW failed (err=%d); children will NOT "
                    "be killed on parent exit", self.owner,
                    ctypes.get_last_error())
                self.handle = None
                return None
            if not self._set_limits():
                # Leave the handle open; AssignProcessToJobObject still
                # works, just without kill-on-close.
                logger.warning(
                    "%s: SetInformationJobObject failed; Job Object created "
                    "without KILL_ON_JOB_CLOSE", self.owner)
            return self.handle
        except Exception as e:  # pragma: no cover -- defensive
            logger.warning("%s: Job Object setup failed: %s", self.owner, e)
            self.handle = None
            return None

    def _set_limits(self) -> bool:
        """Apply KILL_ON_JOB_CLOSE + BREAKAWAY_OK to the job, SILENT_BREAKAWAY_OK
        when asked, and the ``memory_limit`` ceiling (JOB_MEMORY) when one is
        given.  SetInformationJobObject replaces the flags rather than merging
        them, so this is the one place a job's flags are written."""
        info = JobExtendedLimitInformation()
        info.BasicLimitInformation.LimitFlags = (
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            | JOB_OBJECT_LIMIT_BREAKAWAY_OK
        )
        if self._silent_breakaway:
            info.BasicLimitInformation.LimitFlags |= (
                JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK)
        limit = 0
        if self._memory_limit is not None:
            try:
                limit = int(self._memory_limit() or 0)
            except Exception as e:  # pragma: no cover -- defensive
                limit = 0
                logger.warning("%s: memory ceiling not set: %s", self.owner, e)
        if limit > 0:
            info.BasicLimitInformation.LimitFlags |= JOB_OBJECT_LIMIT_JOB_MEMORY
            info.JobMemoryLimit = limit
            self.memory_limit_bytes = limit
        ok = self._kernel32.SetInformationJobObject(
            self.handle,
            JOBOBJECT_EXTENDED_LIMIT_INFO_CLS,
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
                    "%s: AssignProcessToJobObject failed (err=%d); child "
                    "WILL outlive parent", self.owner, err)
            return bool(ok)
        except Exception as e:  # pragma: no cover
            logger.warning(
                "%s: AssignProcessToJobObject exception: %s", self.owner, e)
            return False

    def set_cpu_rate(self, cpu_fraction: float) -> bool:
        """Live-update the job's CPU rate cap (job-wide).

        ``cpu_fraction`` is a fraction of the WHOLE machine's CPU (CpuRate
        counts cycles per 10,000 across all processors; 0.05 = 5% of the
        machine).  Windows clamps the rate field at 1 (0.01%); we floor at
        100 (1%) so a near-zero cap doesn't starve a child out of even
        emitting its shutdown logs.  Never call this on the process's shared job
        (core.resource_governor): the cap would apply to every child in it.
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
                JOB_OBJECT_CPU_RATE_CONTROL_ENABLE
                | JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP
            )
            info.Value = max(100, int(cpu_fraction * 10000))
            ok = self._kernel32.SetInformationJobObject(
                self.handle,
                JOBOBJECT_CPU_RATE_CONTROL_INFO_CLS,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            return bool(ok)
        except Exception as e:  # pragma: no cover
            logger.debug("%s: SetInformationJobObject CpuRate failed: %s",
                         self.owner, e)
            return False


def bind_to_parent(proc) -> bool:
    """Make ``proc`` (a subprocess.Popen) die when this process exits.

    Call right after Popen returns.  Returns True when the child is bound;
    False off Windows or if the Job Object could not be set up (logged).
    Never raises: a failed binding must not fail the spawn.

    Delegates to the process's one job (``ResourceEnforcer.bind_child``);
    this module keeps no job of its own for it.
    """
    if sys.platform != 'win32' or not getattr(proc, '_handle', None):
        return False
    try:
        from core.resource_governor import get_enforcer
        return get_enforcer().bind_child(proc)
    except Exception as e:  # pragma: no cover -- defensive
        logger.warning("child_lifecycle: could not bind child: %s", e)
        return False
