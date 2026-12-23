"""One VisionService in the process, and one set of loops in it.

integrations.vision.get_vision_service() exists "so we never end up with two
VisionService instances", yet boot built its own beside it: camera off and on
then started a second service with its own FrameStore, and pictures put in
the first were never described (review rv_0e71, 2026-12-23).  With one object
an off and on restarts it in place, where each loop asked only "is the service
running": after a quick off and on the old loops saw yes and stayed.

    python -m pytest tests/unit/test_one_camera_service_runs_once.py -q
"""
import os
import socket
import sys
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

import integrations.vision as vision_pkg  # noqa: E402
from integrations.vision.vision_service import VisionService  # noqa: E402


def _until(true, seconds=8.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if true():
            return True
        time.sleep(0.02)
    return bool(true())


@pytest.fixture
def service():
    """A service with only what start(), stop() and the two loops read, on a
    port of its own.  The constructor reads saved consent, so it is not run."""
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        own = s.getsockname()[1]
    svc = VisionService.__new__(VisionService)
    svc.store = MagicMock()
    svc.store.active_users.return_value = []
    svc._ws_port = own
    svc._running = svc._circuit_open = False
    svc._configured_interval = svc._description_interval = 0.1
    svc._user_intervals = {}
    svc._vision_backend = svc._minicpm_process = None
    svc._ws_thread = svc._desc_thread = None
    svc._frames_described = svc._frames_skipped = 0
    with patch('core.config_cache.is_bundled', return_value=True), \
            patch('integrations.vision.vision_service.get_vision_backend'), \
            patch('integrations.service_tools.model_orchestrator.get_orchestrator'), \
            patch.object(VisionService, '_start_screen_capture'):
        yield svc
        svc.stop()
        for t in (svc._ws_thread, svc._desc_thread):
            if t is not None:
                t.join(8)


def test_off_and_on_at_once_leaves_one_caption_loop_and_one_socket(service):
    own = service._ws_port
    service.start(mode='full')
    assert _until(service.bound_ws_port)
    first = (service._ws_thread, service._desc_thread)

    service.stop()
    began = time.monotonic()
    service.start(mode='full')
    assert time.monotonic() - began < 1.0, 'start() waited for the old loops'

    assert _until(lambda: not any(t.is_alive() for t in first)), \
        'a loop of the first start still runs beside the second'
    assert _until(service.bound_ws_port)
    assert service.bound_ws_port() == own, 'moved away from its own old socket'
    socket.create_connection(('127.0.0.1', own), 5).close()
    time.sleep(1.5)
    assert service.bound_ws_port() == own, 'the old socket cleared the new port'
    assert service._ws_thread.is_alive() and service._desc_thread.is_alive()


@pytest.mark.parametrize('ends_on', [True, False])
def test_a_start_that_is_over_before_its_turn_binds_nothing(service, ends_on):
    """Off/on/off/on, or an off while the new socket still waits for the old
    one: only a start that is still the newest, and still on, may bind."""
    import websockets
    own = service._ws_port
    asked = []
    real = websockets.serve

    def serve(handler, host, port, **kw):
        asked.append(port)
        return real(handler, host, port, **kw)
    with patch('websockets.serve', serve):
        service.start(mode='full')
        assert _until(service.bound_ws_port)
        threads = [service._ws_thread, service._desc_thread]
        for _ in range(2):
            service.stop()
            service.start(mode='full')
            threads += [service._ws_thread, service._desc_thread]
        if not ends_on:
            service.stop()
        over = threads[:-2] if ends_on else threads
        assert _until(lambda: not any(t.is_alive() for t in over))
        if ends_on:
            assert _until(service.bound_ws_port)
            assert service.bound_ws_port() == own
        else:
            assert service.bound_ws_port() is None
        assert asked == [own] * (2 if ends_on else 1), 'a start that was over bound a socket'


def test_two_first_callers_get_one_service(monkeypatch):
    made = []

    class Slow:
        def __init__(self):
            time.sleep(0.05)
            made.append(self)
    monkeypatch.setattr(vision_pkg, 'VisionService', Slow)
    monkeypatch.setattr(vision_pkg, '_vision_service_singleton', None)
    gate = threading.Barrier(6)
    got = []

    def ask():
        gate.wait()
        got.append(vision_pkg.get_vision_service())
    threads = [threading.Thread(target=ask) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert len(made) == 1 and len(got) == 6
    assert all(s is made[0] for s in got)


def test_the_standalone_boot_starts_the_shared_service(monkeypatch):
    import hart_intelligence_entry as hie
    shared = MagicMock()
    monkeypatch.setattr(vision_pkg, 'VisionService', MagicMock())
    monkeypatch.setattr(vision_pkg, '_vision_service_singleton', shared)
    monkeypatch.setattr(hie, '_is_bundled', lambda: False)
    monkeypatch.setattr(hie, '_vision_service', None)
    hie._init_vision_service()
    assert hie._vision_service is shared
    shared.start.assert_called_once_with()
