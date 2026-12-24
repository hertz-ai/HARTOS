"""A child a supervisor starts ends when the process that started it ends.

Live 2026-12-22 (#474 E33/E36, wiring audit): livekit-server (pid 20300,
:7880) and the WhatsApp gateway's node (pid 10468, :3000) were started on
18 Dec by a Nunba (pid 16868) that is gone.  They still hold their ports, so
every later boot skipped its own spawn ("port ... already in use; assuming
an operator-managed ...") and nothing supervises them.

9147c620 tied them, and the kokoro worker's audio.cpp server, to the process
through hevolveai_supervisor.bind_to_parent_life, a second kill-on-close job.
HARTOS #141 already binds every child a ProcessSupervisor starts, in its
default _on_started, to the process's one job (core.child_lifecycle
.bind_to_parent -> core.resource_governor ResourceEnforcer.bind_child), so on
merging main the second job and the three overrides went (review of #141,
22 Dec: "ours will fold into bind_to_parent").  These tests keep 9147c620's
cases on that one path.

Real: livekit_supervisor._Supervisor, whatsapp_supervisor._Supervisor and
kokoro_tool._AudioCppServer, each through ProcessSupervisor._on_started, and
core.child_lifecycle.bind_to_parent.  Faked: the process's enforcer (its
bind_child records what it was given; nothing reaches Windows) and
sys.platform.  The job itself is tested against real processes in
test_child_lifecycle.py.
"""
import os
import sys
import types

import pytest

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import core.resource_governor as rg  # noqa: E402
from integrations.agent_engine import hevolveai_supervisor as hs  # noqa: E402
from integrations.service_tools import kokoro_tool as kt  # noqa: E402
from integrations.social import livekit_supervisor as ls  # noqa: E402
from integrations.social import whatsapp_supervisor as ws  # noqa: E402


class _Enforcer:
    """The process's one job: records each child bound to it."""

    def __init__(self, answer=True):
        self.bound = []
        self.answer = answer

    def bind_child(self, proc):
        self.bound.append(proc._handle)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture
def windows(monkeypatch):
    enforcer = _Enforcer()
    monkeypatch.setattr(rg, 'get_enforcer', lambda: enforcer)
    monkeypatch.setattr(sys, 'platform', 'win32')
    return enforcer


def _proc(handle):
    return types.SimpleNamespace(pid=handle + 1000, _handle=handle)


def _start_all_three():
    ls._Supervisor()._on_started(_proc(7))
    ws._Supervisor()._on_started(_proc(8))
    kt._AudioCppServer('server.exe', 'kokoro.gguf', 5000)._on_started(_proc(9))


def test_livekit_server_joins_the_processs_job(windows):
    ls._Supervisor()._on_started(_proc(7))
    assert windows.bound == [7]


def test_the_whatsapp_gateway_joins_the_processs_job(windows):
    ws._Supervisor()._on_started(_proc(8))
    assert windows.bound == [8]


def test_the_kokoro_server_joins_the_processs_job(windows):
    kt._AudioCppServer('server.exe', 'kokoro.gguf', 5000)._on_started(_proc(9))
    assert windows.bound == [9]


def test_every_child_joins_the_one_job_and_none_takes_hevolveais(monkeypatch, windows):
    """HevolveAI's job carries its RAM share and CPU cap job-wide; another
    child in it would be held to them.  These three join the process's job."""
    hevolveai_job = []
    monkeypatch.setattr(hs._JOB, 'assign', lambda handle: hevolveai_job.append(handle))
    _start_all_three()
    assert windows.bound == [7, 8, 9]
    assert hevolveai_job == []


@pytest.mark.parametrize('answer', [False, OSError('AssignProcessToJobObject failed')])
def test_a_child_that_cannot_join_keeps_running(monkeypatch, windows, answer):
    """A failed binding is logged and never fails the start: the child runs
    unbound, and the next start tries again."""
    windows.answer = answer
    _start_all_three()
    assert windows.bound == [7, 8, 9]


def test_off_windows_nothing_is_bound(monkeypatch, windows):
    monkeypatch.setattr(sys, 'platform', 'linux')
    _start_all_three()
    assert windows.bound == []
