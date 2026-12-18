"""#110: ProcessSupervisor base — the shared spawn/stream/backoff loop the 3
supervisors used to paste. Behavioural: mock subprocess.Popen with a fake child,
drive the real _run loop, and assert it spawns, streams stdout through the hook,
restarts, disables on a circuit-breaker hook, stops, and treats a fatal spawn
error as disabling. No grep tests.
"""
import os
import sys
import threading
import time

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import core.process_supervisor as ps_mod  # noqa: E402
from core.process_supervisor import ProcessSupervisor  # noqa: E402


class FakeProc:
    def __init__(self, lines=(b'hello\n',), rc=0, running=False):
        self.stdout = iter(lines)
        self._rc = rc
        self._running = running
        self.terminated = False
        self.killed = False

    def wait(self, timeout=None):
        self._running = False
        return self._rc

    def poll(self):
        return None if self._running else self._rc

    def terminate(self):
        self.terminated = True
        self._running = False

    def kill(self):
        self.killed = True


def _patch_popen(monkeypatch, factory):
    calls = []

    def fake_popen(cmd, **kw):
        calls.append((cmd, kw))
        return factory()
    monkeypatch.setattr(ps_mod.subprocess, 'Popen', fake_popen)
    return calls


def test_spawns_streams_and_disables_on_hook(monkeypatch):
    seen, started = [], []

    class S(ProcessSupervisor):
        name = 'test'

        def _build_popen(self):
            return (['x'], {})

        def _on_started(self, proc):
            started.append(proc)

        def _format_stdout_line(self, line):
            seen.append(line)

        def _on_child_exit(self, rc, uptime):
            return True   # circuit breaker -> disable after one iteration

    calls = _patch_popen(monkeypatch, lambda: FakeProc((b'one\n', b'two\n')))
    s = S()
    t = threading.Thread(target=s._run)
    t.start()
    t.join(timeout=3)
    assert not t.is_alive()            # loop returned (disabled), no infinite spin
    assert len(calls) == 1             # spawned exactly once
    assert started and seen == ['one', 'two']   # _on_started + stdout streamed


def test_restarts_then_stops(monkeypatch):
    calls = _patch_popen(monkeypatch, lambda: FakeProc((b'x\n',)))

    class S(ProcessSupervisor):
        name = 'test'

        def _build_popen(self):
            return (['x'], {})

    s = S()
    t = threading.Thread(target=s._run)
    t.start()
    time.sleep(0.3)                    # ~1 instant iteration, then into backoff wait
    s.stop_event.set()                # interrupt the backoff wait
    t.join(timeout=3)
    assert not t.is_alive()
    assert len(calls) >= 1 and s.restart_count >= 1


def test_fatal_spawn_error_disables(monkeypatch):
    class S(ProcessSupervisor):
        name = 'test'
        fatal_spawn_errors = (FileNotFoundError,)

        def _build_popen(self):
            raise FileNotFoundError('node missing')

    s = S()
    t = threading.Thread(target=s._run)
    t.start()
    t.join(timeout=3)
    assert not t.is_alive()                       # fatal -> no retry loop
    assert 'fatal spawn error' in (s.last_error or '')


def test_a_child_is_bound_to_die_with_this_process(monkeypatch):
    """Nunba quits with os._exit(0), so no stop() runs.  Measured 2026-11-12:
    after two tray Quits the WhatsApp gateway (node gateway.js, spawned
    through this base) was still running on :3000 while llama-server, which
    model_lifecycle binds, was gone.  The default _on_started binds every
    supervised child to the process job (core.child_lifecycle)."""
    import core.child_lifecycle as cl
    bound = []
    monkeypatch.setattr(cl, 'bind_to_parent', lambda proc: bound.append(proc) or True)
    child = FakeProc((b'up\n',))
    _patch_popen(monkeypatch, lambda: child)

    class S(ProcessSupervisor):
        name = 'test'

        def _build_popen(self):
            return (['x'], {})

        def _on_child_exit(self, rc, uptime):
            return True

    s = S()
    t = threading.Thread(target=s._run, daemon=True)
    try:
        t.start()
        t.join(timeout=3)
    finally:
        s.stop_event.set()
    assert bound == [child]


def test_the_gateway_and_livekit_keep_the_binding_hook():
    """An override that skips super() silently opts out of the binding
    (hevolveai does it on purpose, with its own job).  The two supervisors
    that rely on the default must keep it."""
    from integrations.social import livekit_supervisor, whatsapp_supervisor
    for mod in (whatsapp_supervisor, livekit_supervisor):
        assert mod._Supervisor._on_started is ProcessSupervisor._on_started, mod.__name__


def test_the_kokoro_workers_audio_cpp_server_keeps_the_binding_hook():
    """The kokoro worker's audio.cpp server (kokoro_tool) dies with the worker
    through the default binding: in the worker, the process's one job is the
    worker's own.  Measured on Windows 11 (15 Dec): a worker bound to its
    parent binds a child with bind_to_parent; killing the worker ended the
    child, and the parent's os._exit ended both.  It took a second job class
    for this before (hevolveai_supervisor.JobHandle(memory_ceiling=False))."""
    from integrations.service_tools import kokoro_tool
    assert (kokoro_tool._AudioCppServer._on_started
            is ProcessSupervisor._on_started)


def test_a_failed_binding_does_not_stop_the_spawn(monkeypatch):
    import core.child_lifecycle as cl

    def boom(proc):
        raise OSError('AssignProcessToJobObject failed')
    monkeypatch.setattr(cl, 'bind_to_parent', boom)
    seen = []
    _patch_popen(monkeypatch, lambda: FakeProc((b'still streams\n',)))

    class S(ProcessSupervisor):
        name = 'test'

        def _build_popen(self):
            return (['x'], {})

        def _format_stdout_line(self, line):
            seen.append(line)

        def _on_child_exit(self, rc, uptime):
            return True

    s = S()
    t = threading.Thread(target=s._run, daemon=True)
    try:
        t.start()
        t.join(timeout=3)
    finally:
        s.stop_event.set()
    assert seen == ['still streams']


def test_stop_terminates_running_child():
    proc = FakeProc(running=True)

    class S(ProcessSupervisor):
        name = 'test'

        def _build_popen(self):
            return (['x'], {})

    s = S()
    s.proc = proc
    s.stop()
    assert s.stop_event.is_set()
    assert proc.terminated


if __name__ == '__main__':
    import pytest
    raise SystemExit(pytest.main([__file__, '-q']))
