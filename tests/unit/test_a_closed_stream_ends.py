"""A stream whose client has gone ends, and its cleanup runs.

Measured on the desktop, 16 Dec 2026 (build #52): Nunba's live-update list held 86
streams all day while the OS had 13 sockets.  Each of the others kept one of the
server's 128 worker threads and a slot every broadcast was copied to.  A generator
learns its client left by being closed, and hypercorn never closed it: a write to a
dead socket is swallowed in its TCP server, and the http.disconnect it queues is read
by nobody once the request body is in (hypercorn 0.17.3, tcp_server.py, http_stream.py,
app_wrappers.WSGIWrapper.handle_http).

The first two cases run the real server on a real socket; nothing is mocked.
"""
import asyncio
import socket
import threading
import time

import pytest

pytest.importorskip('hypercorn')


class _Stream:
    """A Flask app with one endless stream, which records when it is closed."""

    def __init__(self):
        from flask import Flask, Response
        self.closed = threading.Event()
        self.stop = threading.Event()   # the test's own end: a stream left running outlives pytest
        self.sent = 0
        self.app = Flask(__name__)

        @self.app.route('/stream')
        def stream():
            def pieces():
                try:
                    while not self.stop.wait(0.05):
                        self.sent += 1
                        yield f'data: {self.sent}\n\n'
                finally:
                    self.closed.set()
            return Response(pieces(), mimetype='text/event-stream')


class _Server:
    """core.serve's ASGI app on hypercorn, on a free loopback port."""

    def __init__(self, wsgi_app):
        from hypercorn.asyncio import serve

        from core.serve import build_asgi_app, make_hypercorn_config
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            self.port = probe.getsockname()[1]
        self._loop = asyncio.new_event_loop()
        self._stop = asyncio.Event()

        async def run():
            await serve(build_asgi_app(wsgi_app),
                        make_hypercorn_config([f'127.0.0.1:{self.port}']),
                        shutdown_trigger=self._stop.wait)

        self._thread = threading.Thread(
            target=lambda: self._loop.run_until_complete(run()), daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 20
        while True:
            try:
                socket.create_connection(('127.0.0.1', self.port), 1).close()
                return
            except OSError:
                assert time.monotonic() < deadline, 'the server did not start'
                time.sleep(0.05)

    def open_stream(self):
        client = socket.create_connection(('127.0.0.1', self.port), 5)
        client.settimeout(5)
        client.sendall(f'GET /stream HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n\r\n'.encode())
        got = b''
        while b'data: 1\n\n' not in got:
            got += client.recv(4096)
        return client

    def close(self):
        self._loop.call_soon_threadsafe(self._stop.set)
        self._thread.join(10)


@pytest.fixture
def served():
    stream = _Stream()
    server = _Server(stream.app)
    yield stream, server
    stream.stop.set()
    server.close()


def test_the_stream_of_a_client_that_left_is_closed(served):
    stream, server = served
    server.open_stream().close()
    assert stream.closed.wait(5), f'still running after {stream.sent} pieces'


def test_the_stream_of_a_client_still_reading_is_not_cut(served):
    stream, server = served
    client = server.open_stream()
    try:
        got = b''
        while b'data: 40\n\n' not in got:
            piece = client.recv(4096)
            assert piece, 'the server ended a live stream'
            got += piece
        assert not stream.closed.is_set()
    finally:
        client.close()


def test_a_reply_in_one_piece_is_sent_whole_though_the_client_has_gone():
    """Nothing is left running for a one-piece reply, so it is answered as before."""
    from flask import Flask

    from core.serve import build_asgi_app
    app = Flask(__name__)
    app.add_url_rule('/one', view_func=lambda: 'whole')
    request = [{'type': 'http.request', 'body': b'', 'more_body': False}]
    sent = []

    async def receive():
        return request.pop(0) if request else {'type': 'http.disconnect'}

    async def send(message):
        await asyncio.sleep(0.05)
        sent.append(message)

    asyncio.run(build_asgi_app(app)({
        'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1', 'method': 'GET',
        'scheme': 'http', 'path': '/one', 'raw_path': b'/one', 'query_string': b'', 'root_path': '',
        'headers': [(b'host', b'127.0.0.1:5000')], 'client': ('127.0.0.1', 50000),
        'server': ('127.0.0.1', 5000)}, receive, send))
    assert b''.join(m.get('body', b'') for m in sent) == b'whole'
    assert sent[-1] == {'type': 'http.response.body', 'body': b'', 'more_body': False}
