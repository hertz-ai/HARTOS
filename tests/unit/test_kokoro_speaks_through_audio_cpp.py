"""The kokoro worker speaks through audio.cpp's server when Nunba's auto setup
has named it in the worker's environment (Nunba tts/audio_cpp.py wire_worker;
owner 2026-12-11: "let's quickly wire it similar to how llama.cpp is
autosetup").  The server is the worker's own child; the Python pipeline loads
only when it is not set up or does not answer.

A stand-in server runs in place of audiocpp_server.exe: a small HTTP server
started the way the worker starts the real one (its own process, the same
arguments), answering /health and POST /v1/audio/speech as audio.cpp's API
documents them (app/server/api.md), and keeping each request it was sent.
"""
import json
import os
import subprocess
import sys
import textwrap
import wave

import pytest

from integrations.service_tools import kokoro_tool

_FAKE_SERVER = textwrap.dedent('''
    import io, json, sys, wave
    from http.server import BaseHTTPRequestHandler, HTTPServer
    args = sys.argv[1:]
    import os
    if os.path.exists(args[0] + '.die'):
        sys.exit(3)
    asked = args[0]
    port = int(args[args.index('--port') + 1])

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(200 if self.path == '/health' else 404)
            self.end_headers()

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            with open(asked, 'a') as f:
                f.write(json.dumps({'path': self.path, 'body': body, 'argv': args[1:]}) + '\\n')
            if os.path.exists(asked + '.crash'):
                os.remove(asked + '.crash')
                os._exit(3)
            buf = io.BytesIO()
            with wave.open(buf, 'wb') as w:
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000)
                w.writeframes(b'\\0\\0' * 24000)
            data = buf.getvalue()
            self.send_response(200)
            self.send_header('Content-Type', 'audio/wav')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    HTTPServer(('127.0.0.1', port), H).serve_forever()
''')


@pytest.fixture
def server(tmp_path, monkeypatch):
    """audio.cpp set up: AUDIOCPP_SERVER and AUDIOCPP_MODEL name files on
    disk, and the server process the worker starts is the stand-in."""
    exe = tmp_path / 'audiocpp_server.exe'
    exe.write_bytes(b'MZ')
    gguf = tmp_path / 'kokoro-82m-q8_0.gguf'
    gguf.write_bytes(b'GGUF')
    script = tmp_path / 'fake_server.py'
    script.write_text(_FAKE_SERVER, encoding='utf-8')
    asked = tmp_path / 'asked.jsonl'
    asked.write_text('', encoding='utf-8')
    monkeypatch.setenv('AUDIOCPP_SERVER', str(exe))
    monkeypatch.setenv('AUDIOCPP_MODEL', str(gguf))
    real_popen = subprocess.Popen
    started = []

    def popen(cmd, **kwargs):
        assert cmd[0] == str(exe)
        proc = real_popen([sys.executable, str(script), str(asked)] + cmd[1:], **kwargs)
        started.append(proc)
        return proc

    monkeypatch.setattr(subprocess, 'Popen', popen)

    def requests():
        return [json.loads(line) for line in asked.read_text(encoding='utf-8').splitlines()]

    state = type('Server', (), {})()
    state.exe, state.gguf, state.asked, state.started = exe, gguf, asked, started
    state.requests = requests
    yield state
    for proc in started:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)


def _say(model, tmp_path, **req):
    out = str(tmp_path / 'line.wav')
    return kokoro_tool._synthesize(model, dict({'text': 'Hello there.', 'output_path': out}, **req))


def test_the_worker_loads_the_server_on_the_cpu_and_no_python_pipeline(server, monkeypatch):
    # No kokoro package and no torch here: _load must not reach them.
    monkeypatch.setitem(sys.modules, 'kokoro', None)
    monkeypatch.setitem(sys.modules, 'torch', None)
    model = kokoro_tool._load()
    assert model['server'].startswith('http://127.0.0.1:')
    assert model['device'] == 'cpu'
    port = model['server'].rsplit(':', 1)[1]
    # Half the cores, llamacpp_manager's rule for the local server beside a GPU
    # (as dvitts_tool's CPU voice), never audio.cpp's own fixed 4.
    threads = str(max(1, (os.cpu_count() or 4) // 2))
    assert server.started[0].args[3:] == [
        '--host', '127.0.0.1', '--port', port, '--backend', 'cpu', '--no-ui',
        '--task', 'tts', '--family', 'kokoro_tts', '--mode', 'offline',
        '--model', str(server.gguf), '--model-id', 'kokoro', '--threads', threads]
    # Started and kept by core.process_supervisor's ProcessSupervisor (#110).
    from core.process_supervisor import ProcessSupervisor
    assert isinstance(model['supervisor'], ProcessSupervisor)
    assert model['supervisor'].proc is server.started[0]


@pytest.mark.parametrize('req, voice', [
    ({}, kokoro_tool._DEFAULT_VOICE),
    ({'voice_gender': 'female'}, kokoro_tool._DEFAULT_VOICE),
    ({'voice_gender': 'male'}, kokoro_tool._MALE_VOICE),
    ({'voice': 'bf_emma', 'voice_gender': 'male'}, 'bf_emma'),
], ids=['default', 'female', 'male', 'named'])
def test_a_line_goes_to_the_server_in_the_voice_the_worker_picks(server, tmp_path, req, voice):
    """The voice is picked as for the Python pipeline (#123): a named one, else
    the avatar's gender, else the default; every Kokoro voice is in the GGUF."""
    model = kokoro_tool._load()
    result = _say(model, tmp_path, **req)
    assert 'error' not in result, result
    assert result['device'] == 'cpu' and result['voice'] == voice
    assert result['duration'] == 1.0 and result['sample_rate'] == 24000
    with wave.open(result['path']) as w:
        assert w.getnframes() == 24000
    _warm, sent = server.requests()
    assert sent['path'] == '/v1/audio/speech'
    assert sent['body'] == {'model': 'kokoro', 'input': 'Hello there.', 'voice': voice,
                            'response_format': 'wav', 'speed': 1.0}


def test_the_speed_reaches_the_server(server, tmp_path):
    model = kokoro_tool._load()
    _say(model, tmp_path, speed=0.9)
    assert server.requests()[-1]['body']['speed'] == 0.9


def test_the_start_says_one_line_nobody_hears_before_any_line(server, tmp_path):
    """Owner 2026-12-13: "a warm up during startup to remove the first
    sentence delay".  The server's first request, its cold one, is a short
    line in the default voice, sent inside the worker's start; nothing of it
    is written anywhere a person hears it."""
    model = kokoro_tool._load()
    (warm,) = server.requests()
    assert warm['path'] == '/v1/audio/speech'
    assert warm['body'] == {'model': 'kokoro', 'input': kokoro_tool._AUDIO_CPP_WARM_LINE,
                            'voice': kokoro_tool._DEFAULT_VOICE,
                            'response_format': 'wav', 'speed': 1.0}
    _say(model, tmp_path)
    assert len(server.requests()) == 2  # the warm line is said once per start


def test_a_server_that_ends_on_its_first_line_stays_the_voice_and_starts_again(server, tmp_path):
    """2026-12-11: two first requests ended the server (GGML_ASSERT on an
    allocation that failed); that request is now the warm line.  The start
    keeps the server, and the next line starts it again, as before the warm
    line: the Python pipeline (its venv's CPU torch on the owner's desktop)
    does not take over for the worker's life (review rv_K1213 finding 2)."""
    (server.asked.parent / (server.asked.name + '.crash')).write_text('', encoding='utf-8')
    model = kokoro_tool._load()
    assert model['server'].startswith('http://127.0.0.1:') and model['device'] == 'cpu'
    server.started[0].wait(timeout=10)
    result = _say(model, tmp_path)
    assert 'error' not in result, result
    assert len(server.started) == 2
    warm = kokoro_tool._AUDIO_CPP_WARM_LINE
    assert [r['body']['input'] for r in server.requests()] == [warm, warm, 'Hello there.']


def test_a_server_that_answers_in_the_pass_that_found_no_process_yet(server, monkeypatch):
    """hartos-91, 2026-12-12 11:25Z: on Windows a connect to a port not yet
    listening keeps retrying inside urlopen's 1 s, so /health can answer in the
    same pass that read the supervisor's proc before Popen had run (an
    AttributeError on proc.pid, which escaped the start).  Here Popen is late
    and /health waits for the server, as that connect did."""
    import time
    import urllib.request
    stand_in = subprocess.Popen  # the fixture's

    def late_popen(cmd, **kwargs):
        time.sleep(0.5)
        return stand_in(cmd, **kwargs)

    real_urlopen = urllib.request.urlopen

    def patient_urlopen(url, *args, **kwargs):
        if isinstance(url, str) and url.endswith('/health'):
            end = time.monotonic() + 20
            while True:
                try:
                    return real_urlopen(url, *args, **kwargs)
                except OSError:
                    if time.monotonic() > end:
                        raise
                    time.sleep(0.1)
        return real_urlopen(url, *args, **kwargs)

    monkeypatch.setattr(subprocess, 'Popen', late_popen)
    monkeypatch.setattr(urllib.request, 'urlopen', patient_urlopen)
    model = kokoro_tool._start_audio_cpp()
    assert model is not None
    assert model['supervisor'].proc is server.started[0]


def test_a_server_that_exited_is_started_again(server, tmp_path):
    model = kokoro_tool._load()
    first = model['supervisor']
    server.started[0].kill()
    server.started[0].wait(timeout=10)
    result = _say(model, tmp_path)
    assert 'error' not in result, result
    assert model['supervisor'] is not first and model['supervisor'].is_running()
    assert len(server.started) == 2


def test_an_exited_server_is_not_restarted_by_its_supervisor(server):
    """The one restart is the next line's (_synthesize_on_audio_cpp): the
    supervisor's own respawn loop stops at the first exit."""
    model = kokoro_tool._load()
    server.started[0].kill()
    model['supervisor'].thread.join(timeout=10)
    assert not model['supervisor'].thread.is_alive()
    assert len(server.started) == 1


def test_a_server_that_does_not_answer_leaves_the_python_pipeline(server, monkeypatch):
    (server.asked.parent / (server.asked.name + '.die')).write_text('', encoding='utf-8')
    monkeypatch.setattr(kokoro_tool, '_AUDIO_CPP_START_S', 5.0)
    assert kokoro_tool._start_audio_cpp() is None
    assert server.started[0].poll() is not None


def test_a_server_that_cannot_be_started_leaves_the_python_pipeline(server, monkeypatch):
    """A server file cut short by an extraction that stopped half-way: Popen
    raises OSError (WinError 216 on Windows).  _load still reaches the
    Python pipeline (review rv_K1211 finding 5)."""
    def popen(cmd, **kwargs):
        raise OSError(216, 'This version of %1 is not compatible')

    monkeypatch.setattr(subprocess, 'Popen', popen)
    monkeypatch.setattr(kokoro_tool, '_AUDIO_CPP_START_S', 5.0)
    assert kokoro_tool._start_audio_cpp() is None


@pytest.mark.parametrize('missing', ['AUDIOCPP_SERVER', 'AUDIOCPP_MODEL'])
def test_nothing_set_up_starts_nothing(server, monkeypatch, missing):
    monkeypatch.delenv(missing)
    assert kokoro_tool._start_audio_cpp() is None
    assert server.started == []


def test_a_named_file_that_is_gone_starts_nothing(server):
    os.remove(server.gguf)
    assert kokoro_tool._start_audio_cpp() is None
    assert server.started == []
