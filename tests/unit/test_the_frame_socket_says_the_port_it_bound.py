"""The vision frame socket says which port it is listening on, or None.

F-D6-8 (plan_1202 fold row): the page and the camera hook dial a fixed
5460 while VisionService binds whatever port it was given
(VISION_WS_PORT, get_port('websocket'), 546 on HART OS).  Nunba's
/vision/stream-port route will answer the port the running service bound,
so the clients dial that instead.  The route needs a reading that is None
whenever no socket listens (before the bind, after it closes, a bind that
failed, a start that binds no socket), and that asks no model: get_status()
probes MiniCPM (3 s, and it moves the circuit breaker).  bound_ws_port() is
that reading, in the shape of whisper_tool.get_stt_stream_port().

The socket tests bind real sockets on free ports, as
test_listener_bind_host does.

    python -m pytest tests/unit/test_the_frame_socket_says_the_port_it_bound.py -q
"""
import asyncio
import os
import socket
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))


def _frame_socket_only(port):
    """A VisionService with only what _ws_serve reads: no sidecar, no
    backend, no database (the constructor reads saved consent)."""
    from integrations.vision.vision_service import VisionService
    svc = VisionService.__new__(VisionService)
    svc._ws_port = port
    svc._running = True
    return svc


def _loopback_bind():
    # bind_host() is loopback on a bundled desktop.
    return patch('core.config_cache.is_bundled', return_value=True)


@pytest.mark.asyncio
async def test_the_bound_port_is_the_real_port_while_it_listens_and_none_around_it():
    import websockets
    svc = _frame_socket_only(0)          # a free port: the desktop holds 5460
    assert svc.bound_ws_port() is None, 'a port before any bind'
    with _loopback_bind(), \
            patch('integrations.vision.vision_service.pooled_get') as probe:
        task = asyncio.create_task(svc._ws_serve())
        try:
            for _ in range(300):
                if svc.bound_ws_port():
                    break
                await asyncio.sleep(0.01)
            port = svc.bound_ws_port()
            assert port, 'the frame socket never said its port'
            async with websockets.connect(f'ws://127.0.0.1:{port}',
                                          open_timeout=5):
                pass
        finally:
            svc._running = False
            await asyncio.wait_for(task, 5)
        assert probe.call_count == 0, 'reading the port asked MiniCPM'
    assert svc.bound_ws_port() is None, 'a port after the socket closed'


@pytest.mark.asyncio
async def test_a_taken_port_is_left_and_a_free_one_is_bound():
    """Owner 2026-12-23: "the main way shd ideally not fail ever".  A taken
    port ended the socket until the service was started again; the page dials
    the port bound_ws_port() names, so any free one serves it."""
    import websockets
    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    holder.bind(('127.0.0.1', 0))
    holder.listen(1)
    taken = holder.getsockname()[1]
    svc = _frame_socket_only(taken)
    try:
        with _loopback_bind():
            task = asyncio.create_task(svc._ws_serve())
            try:
                for _ in range(300):
                    if svc.bound_ws_port() or task.done():
                        break
                    await asyncio.sleep(0.01)
                port = svc.bound_ws_port()
                assert port and port != taken, 'no socket beside the taken port'
                async with websockets.connect(f'ws://127.0.0.1:{port}',
                                              open_timeout=5):
                    pass
            finally:
                svc._running = False
                await asyncio.wait_for(
                    asyncio.gather(task, return_exceptions=True), 5)
    finally:
        holder.close()


async def _bound_once(svc):
    """The port one start of the service binds; the socket is closed again."""
    svc._running = True
    task = asyncio.create_task(svc._ws_serve())
    try:
        for _ in range(300):
            if svc.bound_ws_port() or task.done():
                break
            await asyncio.sleep(0.01)
        return svc.bound_ws_port()
    finally:
        svc._running = False
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)


@pytest.mark.asyncio
async def test_a_service_that_moved_takes_its_own_port_again_once_it_is_free():
    """rv_0e71 F1: the moved port replaced the configured one, so camera off
    and on stayed away from the port the page dials."""
    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    holder.bind(('127.0.0.1', 0))
    holder.listen(1)
    own = holder.getsockname()[1]
    svc = _frame_socket_only(own)
    with _loopback_bind():
        try:
            moved = await _bound_once(svc)
        finally:
            holder.close()
        assert moved and moved != own
        assert await _bound_once(svc) == own


@pytest.mark.parametrize('bound, said', [(61234, 61234), (None, 5460)])
def test_the_status_names_the_bound_port_and_else_the_configured_one(bound, said):
    from integrations.vision.vision_service import VisionService
    svc = MagicMock(_ws_port=5460, _bound_ws_port=bound)
    assert VisionService.get_status(svc)['ws_port'] == said


@pytest.mark.asyncio
async def test_a_bind_that_fails_everywhere_leaves_no_port():
    asked = []

    async def refuse(_handler, _host, port):
        asked.append(port)
        raise OSError('no socket')
    svc = _frame_socket_only(5460)
    with _loopback_bind(), patch('websockets.serve', refuse):
        with pytest.raises(OSError):
            await svc._ws_serve()
    assert asked == [5460, 0], 'its own port, then a free one'
    assert svc.bound_ws_port() is None, 'a port for a socket that never bound'
