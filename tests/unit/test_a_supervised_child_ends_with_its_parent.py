"""A child a supervisor starts ends when the process that started it ends.

Live 2026-12-22 (#474 E33/E36, wiring audit): livekit-server (pid 20300,
:7880) and the WhatsApp gateway's node (pid 10468, :3000) were started on
18 Dec by a Nunba (pid 16868) that is gone.  They still hold their ports, so
every later boot skipped its own spawn ("port ... already in use; assuming
an operator-managed ...") and nothing supervises them.  Nunba's own Job
Object (core.resource_governor) carries only a memory limit, so its children
outlive it.

hevolveai_supervisor.JobHandle (KILL_ON_JOB_CLOSE) is the one mechanism that
ties a child to its parent's life.  The kokoro worker's audio.cpp server took
it through a private lazy copy (kokoro_tool._audio_cpp_job); livekit and the
WhatsApp gateway took nothing.  Now one job per process,
hevolveai_supervisor.bind_to_parent_life, for every such child.

Real: livekit_supervisor._Supervisor._on_started,
whatsapp_supervisor._Supervisor._on_started,
kokoro_tool._AudioCppServer._on_started, hevolveai_supervisor's job helper and
JobHandle.assign.  Faked: JobHandle.create (kernel32 calls are recorded,
nothing reaches Windows) and sys.platform.
"""
import os
import sys
import types

import pytest

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from integrations.agent_engine import hevolveai_supervisor as hs  # noqa: E402
from integrations.service_tools import kokoro_tool as kt  # noqa: E402
from integrations.social import livekit_supervisor as ls  # noqa: E402
from integrations.social import whatsapp_supervisor as ws  # noqa: E402

_JOB_HANDLE = 99


class _Kernel32:
    """Records each AssignProcessToJobObject call: (job handle, process handle)."""

    def __init__(self, assigns):
        self.assigns = assigns

    def AssignProcessToJobObject(self, job, proc_handle):
        self.assigns.append((job, proc_handle))
        return True


@pytest.fixture
def windows(monkeypatch):
    """A fresh process on Windows: no job made yet, and JobHandle.create
    records each job it makes instead of calling kernel32."""
    made, assigns = [], []

    def create(self):
        self.handle = _JOB_HANDLE
        self._kernel32 = _Kernel32(assigns)
        made.append(self)
        return self.handle

    monkeypatch.setattr(hs.JobHandle, 'create', create)
    monkeypatch.setattr(hs, '_PARENT_LIFE_JOB', None, raising=False)
    monkeypatch.setattr(sys, 'platform', 'win32')
    return types.SimpleNamespace(made=made, assigns=assigns)


def _proc(handle):
    return types.SimpleNamespace(pid=handle + 1000, _handle=handle)


def test_livekit_server_joins_the_kill_on_close_job(windows):
    ls._Supervisor()._on_started(_proc(7))
    assert windows.assigns == [(_JOB_HANDLE, 7)]


def test_the_whatsapp_gateway_joins_the_kill_on_close_job(windows):
    ws._Supervisor()._on_started(_proc(8))
    assert windows.assigns == [(_JOB_HANDLE, 8)]


def test_the_kokoro_server_joins_the_kill_on_close_job(windows):
    kt._AudioCppServer('server.exe', 'kokoro.gguf', 5000)._on_started(_proc(9))
    assert windows.assigns == [(_JOB_HANDLE, 9)]


def test_every_child_of_one_process_shares_one_job(windows):
    ls._Supervisor()._on_started(_proc(7))
    ws._Supervisor()._on_started(_proc(8))
    kt._AudioCppServer('server.exe', 'kokoro.gguf', 5000)._on_started(_proc(9))
    assert len(windows.made) == 1
    assert windows.assigns == [(_JOB_HANDLE, 7), (_JOB_HANDLE, 8), (_JOB_HANDLE, 9)]


def test_the_job_kills_on_close_without_hevolveais_memory_ceiling(windows):
    """HevolveAI's RAM share is not these children's (the ceiling is job-wide)."""
    ls._Supervisor()._on_started(_proc(7))
    (job,) = windows.made
    assert job.memory_ceiling is False


def test_a_job_that_cannot_be_made_leaves_the_child_running(monkeypatch, windows):
    """CreateJobObjectW failed: the child runs unbound (JobHandle.create has
    already said so at WARNING), and the next start tries again."""
    tries = []

    def create(self):
        tries.append(self)
        return None

    monkeypatch.setattr(hs.JobHandle, 'create', create)
    ls._Supervisor()._on_started(_proc(7))
    ws._Supervisor()._on_started(_proc(8))
    assert windows.assigns == []
    assert len(tries) == 2


def test_off_windows_no_job_is_made(monkeypatch, windows):
    monkeypatch.setattr(sys, 'platform', 'linux')
    ls._Supervisor()._on_started(_proc(7))
    ws._Supervisor()._on_started(_proc(8))
    kt._AudioCppServer('server.exe', 'kokoro.gguf', 5000)._on_started(_proc(9))
    assert windows.made == [] and windows.assigns == []
