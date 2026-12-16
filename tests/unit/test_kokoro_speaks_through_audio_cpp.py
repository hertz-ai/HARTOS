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
    backend = args[args.index('--backend') + 1] if '--backend' in args else 'cuda'
    if '--list-devices' in args:   # the devices file is the machine's
        listed = args[0] + '.devices'
        print(open(listed).read() if os.path.exists(listed) else '{"devices": []}')
        sys.exit(0)
    if backend != 'cpu' and os.path.exists(args[0] + '.nogpu'):
        sys.exit(4)   # a GPU build that cannot start on this card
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
    monkeypatch.delenv('AUDIOCPP_BACKEND', raising=False)       # the CPU build, as before
    monkeypatch.delenv('CUDA_VISIBLE_DEVICES', raising=False)   # the worker is not off the GPU
    monkeypatch.setattr(kokoro_tool, '_GPU_START_FAILED', False, raising=False)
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
        '--model', str(server.gguf), '--model-id', 'kokoro', '--threads', threads,
        # The predictor arenas sized for the CPU build (#305, rv_jvtts F9).
        '--session-option', 'kokoro_tts.predictor_duration_graph_arena_mb=96',
        '--session-option', 'kokoro_tts.predictor_text_graph_arena_mb=64',
        '--session-option', 'kokoro_tts.predictor_tail_graph_arena_mb=160']
    # Started and kept by core.process_supervisor's ProcessSupervisor (#110).
    from core.process_supervisor import ProcessSupervisor
    assert isinstance(model['supervisor'], ProcessSupervisor)
    assert model['supervisor'].proc is server.started[0]


@pytest.mark.parametrize('backend, device', [('cpu', None), ('cuda', None)])
def test_a_long_line_has_room_on_every_backend(backend, device):
    """The three predictor arenas go to every start, the GPU's and the CPU
    retry's alike: one size measured on both builds (rv_jvtts F8).  The
    weights arena is never set: audio.cpp takes it only when the GGUF's
    contract lists it, and a refused option would leave the worker on the
    Python pipeline for its whole life (rv_jvtts F7)."""
    cmd, _ = kokoro_tool._AudioCppServer('srv.exe', 'kokoro.gguf', 1, backend, device)._build_popen()
    options = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == '--session-option']
    assert options == ['kokoro_tts.predictor_duration_graph_arena_mb=96',
                       'kokoro_tts.predictor_text_graph_arena_mb=64',
                       'kokoro_tts.predictor_tail_graph_arena_mb=160']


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


# ── The build Nunba installed, and where the worker was placed ──────
# Owner 2026-12-14 approved audio.cpp's GPU builds ("not bespoke, shd work in
# a brand new installation of nunba in different machine").  Nunba names the
# installed build (AUDIOCPP_BACKEND); the worker starts the server on it
# unless the placement put the worker off the GPU (CUDA_VISIBLE_DEVICES=-1,
# gpu_worker's NO_GPU), and a GPU server that does not start is started once
# on the CPU, which every later start then uses.  audiocpp_server's own
# --backend default is cuda, so the backend is always passed.

def _backend_of(proc):
    argv = proc.args
    return argv[argv.index('--backend') + 1]


def test_the_server_starts_on_the_gpu_build_nunba_installed(server, tmp_path, monkeypatch):
    monkeypatch.setenv('AUDIOCPP_BACKEND', 'cuda')
    model = kokoro_tool._load()
    assert _backend_of(server.started[-1]) == 'cuda'
    assert model['device'] == 'cuda'
    assert _say(model, tmp_path)['device'] == 'cuda'   # the answer names where it spoke


def test_a_worker_put_off_the_gpu_starts_the_server_on_the_cpu(server, monkeypatch):
    monkeypatch.setenv('AUDIOCPP_BACKEND', 'cuda')
    monkeypatch.setenv('CUDA_VISIBLE_DEVICES', '-1')
    model = kokoro_tool._load()
    assert [_backend_of(p) for p in server.started] == ['cpu']
    assert model['device'] == 'cpu'


def test_a_gpu_server_that_does_not_start_is_started_once_on_the_cpu(server, monkeypatch):
    monkeypatch.setenv('AUDIOCPP_BACKEND', 'cuda')
    (server.asked.parent / (server.asked.name + '.nogpu')).write_text('')
    model = kokoro_tool._load()
    assert [_backend_of(p) for p in server.started] == ['cuda', 'cpu']
    assert model['device'] == 'cpu'
    # The worker's later starts go to the CPU at once.
    model['supervisor'].stop()
    kokoro_tool._start_audio_cpp()
    assert [_backend_of(p) for p in server.started] == ['cuda', 'cpu', 'cpu']


def test_the_device_listing_a_gpu_start_and_its_cpu_retry_fit_the_workers_start_window(monkeypatch):
    """rv_67f6 F8: the listing runs inside the start, before the GPU try and
    the CPU retry; at 30 s the three came to 115 s against the worker's 100."""
    import subprocess
    asked = {}

    def run(argv, **kw):
        asked['timeout'] = kw.get('timeout')
        raise subprocess.TimeoutExpired(argv, kw.get('timeout'))
    monkeypatch.setattr(subprocess, 'run', run)
    assert kokoro_tool._discrete_device('server.exe', 'vulkan') is None
    assert asked['timeout'] + kokoro_tool._AUDIO_CPP_GPU_START_S \
        + kokoro_tool._AUDIO_CPP_START_S < kokoro_tool._tool.startup_timeout


def _devices(server, devices):
    (server.asked.parent / (server.asked.name + '.devices')).write_text(
        json.dumps({'schema_version': 1, 'devices': devices}))


_IGPU = {'backend': 'vulkan', 'name': 'Vulkan0', 'type': 'igpu', 'memory': None}
_DGPU = {'backend': 'vulkan', 'name': 'Vulkan1', 'type': 'gpu',
         'memory': {'free_bytes': 6 << 30, 'total_bytes': 8 << 30}}
_CPU = {'backend': 'cpu', 'name': 'CPU', 'type': 'cpu', 'memory': None}


def test_a_vulkan_build_runs_on_the_discrete_gpu_not_device_0(server, monkeypatch):
    """On a laptop Vulkan device 0 is the integrated GPU (measured 14 Dec: the
    RTX 3070 laptop's Intel UHD, 1.39x slower than real time)."""
    monkeypatch.setenv('AUDIOCPP_BACKEND', 'vulkan')
    _devices(server, [_IGPU, _DGPU, _CPU])
    kokoro_tool._load()
    argv = server.started[-1].args
    assert _backend_of(server.started[-1]) == 'vulkan'
    assert argv[argv.index('--device-name') + 1] == 'Vulkan1'


def test_a_vulkan_build_with_only_an_integrated_gpu_runs_on_the_cpu(server, monkeypatch):
    monkeypatch.setenv('AUDIOCPP_BACKEND', 'vulkan')
    _devices(server, [_IGPU, _CPU])
    model = kokoro_tool._load()
    assert _backend_of(server.started[-1]) == 'cpu'
    assert model['device'] == 'cpu'


@pytest.mark.parametrize('devices', [['Vulkan1'],
                                     [dict(_DGPU, memory='8 GB')]],
                         ids=['names-only', 'memory-as-text'])
def test_a_device_list_in_another_shape_is_no_discrete_gpu_never_a_failed_start(
        server, monkeypatch, devices):
    """rv_67f6 F8: an entry read outside the listing's own guard stopped the
    start."""
    monkeypatch.setenv('AUDIOCPP_BACKEND', 'vulkan')
    _devices(server, devices)
    model = kokoro_tool._load()
    assert _backend_of(server.started[-1]) == 'cpu'
    assert model['device'] == 'cpu'


# ── Placed by the VRAM book's own fit test before the worker starts ───

@pytest.fixture
def placing(monkeypatch):
    """The parent side: the worker not running, its synthesize recording the
    run_mode it would start with, and the real VRAM book on a card whose
    reading is the test's (only detect_gpu stubbed, as rv_67f6's probe)."""
    import importlib
    vm = importlib.import_module('integrations.service_tools.vram_manager')   # the module, not the package's instance
    seen = []
    asked = []
    monkeypatch.setattr(kokoro_tool._tool, 'run_mode', None)
    monkeypatch.setattr(kokoro_tool._tool, 'is_alive', lambda: False)
    monkeypatch.setattr(kokoro_tool._tool, 'synthesize',
                        lambda **kw: seen.append(kokoro_tool._tool.run_mode) or '{}')

    def card(free_gb, cuda=True):
        monkeypatch.setattr(vm.vram_manager, 'detect_gpu', lambda: {
            'name': 'a test card', 'total_gb': 8.0, 'free_gb': free_gb,
            'cuda_available': cuda})
        monkeypatch.setattr(vm.vram_manager, 'llm_reserve_gb', lambda: 0.0)
        monkeypatch.setattr(vm.vram_manager, '_allocations', {})
        real = vm.vram_manager.can_fit

        def can_fit(key):
            asked.append(key)
            return real(key)
        monkeypatch.setattr(vm.vram_manager, 'can_fit', can_fit)

    def env(**names):
        monkeypatch.setattr(kokoro_tool._tool, 'env', dict(names))

    return type('Placing', (), {'seen': seen, 'asked': asked, 'card': staticmethod(card),
                                'env': staticmethod(env), 'vm': vm})


@pytest.mark.parametrize('free_gb, place', [(0.3, 'cpu'), (0.76, 'cpu'), (0.99, 'cpu'),
                                            (1.2, 'cpu'), (2.0, 'gpu')])
def test_a_gpu_build_starts_on_the_gpu_only_when_the_card_has_its_room(placing, free_gb, place):
    """rv_67f6 F1: the ladder read this row's 0.2 GB model_size, so 0.3-0.99 GB
    free placed it on the GPU while its 1.0 GB booking was refused and the CUDA
    server started anyway.  0.76 GB is what the owner's desktop read on 14 Dec.
    1.2 GB held the 941 MB of 14 Dec but not the 1439 MB peak of 15 Dec (#305)."""
    placing.env(AUDIOCPP_SERVER='server.exe', AUDIOCPP_BACKEND='cuda')
    placing.card(free_gb)
    kokoro_tool.kokoro_synthesize('Hello.')
    assert placing.seen == [place]
    assert placing.asked == ['tts_kokoro']
    # The place and the booking cannot disagree.
    assert (place == 'gpu') == placing.vm.vram_manager.allocate('tts_kokoro')


def test_a_gpu_build_on_a_machine_without_cuda_or_metal_starts_on_the_cpu(placing):
    placing.env(AUDIOCPP_SERVER='server.exe', AUDIOCPP_BACKEND='vulkan')
    placing.card(4.0, cuda=False)
    kokoro_tool.kokoro_synthesize('Hello.')
    assert placing.seen == ['cpu']


@pytest.mark.parametrize('names', [{'AUDIOCPP_SERVER': 'server.exe', 'AUDIOCPP_BACKEND': 'cpu'},
                                   {'AUDIOCPP_SERVER': 'server.exe'}],
                         ids=['cpu-build', 'no-record'])
def test_the_cpu_build_starts_off_the_gpu_without_asking(placing, names):
    """rv_daf4 S6: the CPU build's worker started as a GPU worker, booking
    GPU room it never uses and stopping idle GPU workers on a full card."""
    placing.env(**names)
    placing.card(4.0)
    kokoro_tool.kokoro_synthesize('Hello.')
    assert placing.seen == ['cpu'] and placing.asked == []


def test_the_python_pipeline_is_placed_as_before(placing):
    placing.env()
    placing.card(0.5)
    kokoro_tool.kokoro_synthesize('Hello.')
    assert placing.seen == [None] and placing.asked == []


# ── One answer to "where does the worker run", Nunba's voice order asks it too ──

@pytest.mark.parametrize('free_gb, place', [(0.76, 'cpu'), (1.2, 'cpu'), (2.0, 'gpu')])
def test_a_worker_not_running_is_placed_by_the_room_now(placing, free_gb, place):
    """conf_1215 F-PLACE: Nunba's English order re-derived this rule (can_fit,
    then the live worker's run_mode) and the copy drifted twice in one night
    (rv_471c A, rv_bea1 A2).  The rule is public, the one both sides ask."""
    placing.env(AUDIOCPP_SERVER='server.exe', AUDIOCPP_BACKEND='cuda')
    placing.card(free_gb)
    assert kokoro_tool.kokoro_placement() == place
    assert placing.asked == ['tts_kokoro']


@pytest.mark.parametrize('free_gb', [0.3, 4.0], ids=['full-card', 'room-now'])
@pytest.mark.parametrize('run_mode', ['cpu', 'gpu'])
def test_a_running_worker_is_where_it_was_placed_whatever_the_room_now(
        placing, monkeypatch, run_mode, free_gb):
    """A worker is placed at its start and keeps that place for its life
    (kokoro_synthesize places only a worker that is not running): one on the
    CPU stays behind playback when the card frees up (rv_bea1 A2), and one on
    the GPU holds its own booking whatever the card reads now."""
    placing.env(AUDIOCPP_SERVER='server.exe', AUDIOCPP_BACKEND='cuda')
    placing.card(free_gb)
    monkeypatch.setattr(kokoro_tool._tool, 'is_alive', lambda: True)
    monkeypatch.setattr(kokoro_tool._tool, 'run_mode', run_mode)
    assert kokoro_tool.kokoro_placement() == run_mode
    assert placing.asked == []


def test_the_voice_registry_names_kokoros_placement_and_no_other():
    """conf_1215 F-PLACE: Nunba's voice order finds where a voice's worker
    runs through the voice's registry spec (tool_placement, a function on its
    tool_module), as it finds the worker itself (tool_worker_attr), so the
    order names no engine.  Only Kokoro has a placement today."""
    import importlib
    from integrations.channels.media.tts_router import ENGINE_REGISTRY
    spec = ENGINE_REGISTRY['kokoro']
    assert getattr(importlib.import_module(spec.tool_module),
                   spec.tool_placement) is kokoro_tool.kokoro_placement
    assert [e for e, s in ENGINE_REGISTRY.items() if e != 'kokoro' and s.tool_placement] == []


@pytest.mark.parametrize('said, mode, given_back', [('cpu', 'cpu', 1), ('cuda', 'gpu', 0)])
def test_a_gpu_worker_speaking_on_the_cpu_gives_its_booking_back(placing, monkeypatch,
                                                                  said, mode, given_back):
    """rv_67f6 F6: a GPU start that fell back to the CPU kept run_mode 'gpu'
    and its 1 GB booking, an eviction candidate holding nothing.  As
    phonetic_tool's load: the booking goes back and a restart books none."""
    placing.env(AUDIOCPP_SERVER='server.exe', AUDIOCPP_BACKEND='cuda')
    placing.card(2.0)
    gave = []
    monkeypatch.setattr(kokoro_tool._tool, 'synthesize',
                        lambda **kw: json.dumps({'device': said, 'path': 'x.wav'}))
    # Through the VRAM book's public release, as phonetic_tool's load gives
    # its booking back (conf_1215 N5: not ToolWorker's private _release_vram).
    monkeypatch.setattr(placing.vm.vram_manager, 'release', lambda key: gave.append(key))
    out = json.loads(kokoro_tool.kokoro_synthesize('Hello.'))
    assert out['device'] == said
    assert kokoro_tool._tool.run_mode == mode
    assert gave == ['tts_kokoro'] * given_back


def test_kokoros_gpu_budget_is_what_its_gpu_server_measured():
    """Whole-process peak 1439 MB, held 8-79 s after READY while it spoke
    (audio.cpp CUDA 12.4, RTX 3070 Laptop, PDH sampler 15 Dec 11:50:19-11:51:30;
    #305).  The 941 MB of 14 Dec was one sample while speaking.  Over the
    owner's 1 GB per voice goal (#226), which the booking must not hide."""
    from integrations.service_tools.vram_manager import VRAM_BUDGETS
    assert VRAM_BUDGETS['tts_kokoro'] == (1.74, 1.44)
