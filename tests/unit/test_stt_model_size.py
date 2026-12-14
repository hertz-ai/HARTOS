"""The faster-whisper model size follows the catalog (2026-09-16 RCA).

Owner: "STT works but it's not accurate and does not work for all
languages".  Measured on an RTX 3070 box: the engine that runs
(faster-whisper) loaded 'base' on CPU int8 on every boot.  The size came from
``HEVOLVE_STT_MODEL_SIZE`` with default 'base'; the comment beside it said the
admin Model Management UI sets that env, but nothing in either repo ever did,
no STT loader is registered with the orchestrator, and the catalog's own pick
for the box (``select_whisper_model()`` -> whisper medium) was consulted only
by the sherpa-onnx leg, which never runs while faster-whisper imports.

The rule now: ``faster_whisper_model_size()`` is the ONE resolver -- the env
override when an admin set it, else the catalog's best faster-whisper entry
for this hardware (``ModelOrchestrator.select_best('stt')`` with the
sherpa-onnx ids excluded, mapped through ``_CATALOG_ID_TO_FASTER_WHISPER_SIZE``),
else the CPU default.  The parent decides once per worker life -- at the
request that (re)spawns the worker -- aligns the worker's VRAM budget key to
that size, and stamps ``model_size`` on every request, so the worker never
flips sizes mid-life as free VRAM moves (a flip = a reload, and for a size
never fetched a download inside the request window, #677).

Behavioural where it can be: the real resolver against a fake orchestrator,
the real ``_stt_call`` against a fake ToolWorker, the real worker dispatch
against a fake engine.

    python -m pytest tests/unit/test_stt_model_size.py --noconftest -q
"""
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import integrations.service_tools.whisper_tool as wt


def _orch(pick_id):
    """A fake orchestrator whose select_best records its arguments."""
    calls = []

    class _Orch:
        def select_best(self, model_type, **kw):
            calls.append((model_type, kw))
            return SimpleNamespace(id=pick_id) if pick_id else None
    return _Orch(), calls


@pytest.fixture(autouse=True)
def _no_env_override(monkeypatch):
    monkeypatch.delenv('HEVOLVE_STT_MODEL_SIZE', raising=False)


# ── the resolver ───────────────────────────────────────────────────────────

def test_size_is_the_catalogs_best_faster_whisper_entry():
    orch, calls = _orch('stt-faster-whisper-medium')
    with patch('integrations.service_tools.model_orchestrator.get_orchestrator',
               return_value=orch), \
         patch.object(wt, '_faster_whisper_model_cached', return_value=True):
        assert wt.faster_whisper_model_size() == 'medium'
    (model_type, kw), = calls
    assert model_type == 'stt'
    # The sherpa-onnx entries are another engine's namespace: excluded so the
    # catalog answers with a size THIS engine can load.
    assert set(kw['exclude']) == set(wt._CATALOG_ID_TO_SHERPA)


def test_env_override_wins_and_skips_the_catalog():
    orch, calls = _orch('stt-faster-whisper-medium')
    with patch.dict('os.environ', {'HEVOLVE_STT_MODEL_SIZE': 'large-v3'}), \
         patch('integrations.service_tools.model_orchestrator.get_orchestrator',
               return_value=orch):
        assert wt.faster_whisper_model_size() == 'large-v3'
    assert calls == []


@pytest.fixture(autouse=True)
def _no_real_fetch(monkeypatch):
    """The floor is fetched in the background when it is not on disk; a test
    must never start that real download."""
    fetched = []
    monkeypatch.setattr(wt, '_download_in_background',
                        lambda name: fetched.append(name) or True)
    return fetched


def test_the_catalog_cannot_downgrade_below_the_shipped_default(_no_real_fetch):
    """Measured 2026-09-16 on the owner's RTX 3070 box: with the main LLM
    resident the catalog's budget is 0.00 GB (its 4.3 GB reserve is taken
    again) and a zero-VRAM entry scores as a GPU fit, so the catalog answers
    'tiny' -- worse than the 'base' every box ran until now.  A 'tiny' pick
    is lifted to the floor ('small', owner 2026-11-24); while the floor is
    not on disk the worker stays on 'base', never 'tiny'."""
    orch, _ = _orch('stt-faster-whisper-tiny')
    with patch('integrations.service_tools.model_orchestrator.get_orchestrator',
               return_value=orch), \
         patch.object(wt, '_faster_whisper_model_cached', return_value=False):
        assert wt.faster_whisper_model_size() == wt.STT_CPU_MODEL_SIZE
    assert _no_real_fetch == ['faster-whisper:small']
    with patch('integrations.service_tools.model_orchestrator.get_orchestrator',
               return_value=orch), \
         patch.object(wt, '_faster_whisper_model_cached', return_value=True):
        assert wt.faster_whisper_model_size() == wt.STT_MULTILINGUAL_MODEL_SIZE


def test_an_upgrade_is_taken_only_when_its_model_is_already_on_disk():
    """A size never fetched would be downloaded inside the 180 s request
    window (#677: 1.6 GB, killed and restarted every request)."""
    orch, _ = _orch('stt-faster-whisper-medium')
    with patch('integrations.service_tools.model_orchestrator.get_orchestrator',
               return_value=orch), \
         patch.object(wt, '_faster_whisper_model_cached', return_value=False):
        assert wt.faster_whisper_model_size() == wt.STT_CPU_MODEL_SIZE
    with patch('integrations.service_tools.model_orchestrator.get_orchestrator',
               return_value=orch), \
         patch.object(wt, '_faster_whisper_model_cached', return_value=True):
        assert wt.faster_whisper_model_size() == 'medium'


def test_no_fitting_entry_or_a_broken_catalog_gives_the_cpu_default():
    """No pick (or no catalog) and the floor not on disk: 'base' for this
    worker life, the floor fetched in the background."""
    orch, _ = _orch(None)
    with patch('integrations.service_tools.model_orchestrator.get_orchestrator',
               return_value=orch), \
         patch.object(wt, '_faster_whisper_model_cached', return_value=False):
        assert wt.faster_whisper_model_size() == wt.STT_CPU_MODEL_SIZE
    with patch('integrations.service_tools.model_orchestrator.get_orchestrator',
               side_effect=RuntimeError('catalog unreadable')), \
         patch.object(wt, '_faster_whisper_model_cached', return_value=False):
        assert wt.faster_whisper_model_size() == wt.STT_CPU_MODEL_SIZE


def test_every_catalog_size_has_a_vram_budget_key():
    """The parent books VRAM under a key that matches the size it will load
    (was: 'whisper_base' for every size -- 0.2 GB booked for a 1.5 GB medium)."""
    from integrations.service_tools.vram_manager import VRAM_BUDGETS
    for size in wt._CATALOG_ID_TO_FASTER_WHISPER_SIZE.values():
        key = wt._vram_key_for_size(size)
        assert key in VRAM_BUDGETS, (size, key)
    assert wt._vram_key_for_size('base') == 'whisper_base'
    assert wt._vram_key_for_size('medium') == 'whisper_medium'
    assert wt._vram_key_for_size('large-v3') == 'whisper_large'
    # An admin-typed size the catalog does not know books the CPU default.
    assert wt._vram_key_for_size('distil-large-v3') == 'whisper_base'


def test_turbo_books_its_own_budget_and_has_a_ladder_row():
    """#358 (owner 12-07, large-v3-turbo through the registry): turbo at 8-bit
    is about 1.2 GB, so it books its own budget, not large-v3's 3 GB and not
    the CPU default, and the placement ladder knows its key."""
    from integrations.service_tools.vram_manager import MODE_LADDER, VRAM_BUDGETS
    key = wt._vram_key_for_size('large-v3-turbo')
    assert key == 'whisper_large_turbo'
    assert key in VRAM_BUDGETS and key in MODE_LADDER


# ── the parent's one call site ─────────────────────────────────────────────

class _FakeTool:
    """ToolWorker double: alive-ness is scripted, requests are recorded.  It
    carries ToolWorker's run_mode (where the next start runs) and stop(), so a
    test sees where the parent placed it and whether the parent stopped it."""

    def __init__(self, alive, run_mode=None):
        self._alive = list(alive)
        self.vram_budget = 'whisper_base'
        self.requests = []
        self.run_mode = run_mode
        self.stops = 0

    def is_alive(self):
        return self._alive.pop(0) if self._alive else True

    def stop(self):
        self.stops += 1

    def call(self, req):
        self.requests.append(dict(req))
        return {'raw_json': json.dumps({'text': 'ok', 'language': 'en'}),
                'text': 'ok', 'language': 'en'}


def test_size_is_decided_at_spawn_and_stamped_on_every_request(monkeypatch):
    tool = _FakeTool(alive=[False, True, True])
    monkeypatch.setattr(wt, '_stt_tool', tool)
    monkeypatch.setattr(wt, '_stt_worker_size', None)
    sizes = iter(['medium', 'small', 'small'])
    monkeypatch.setattr(wt, 'faster_whisper_model_size', lambda: next(sizes))

    wt._stt_call({'op': 'transcribe', 'audio_path': 'a.wav', 'language': None})
    wt._stt_call({'op': 'detect_language', 'audio_path': 'b.wav'})
    wt._stt_call({'op': 'transcribe', 'audio_path': 'c.wav', 'language': 'ta'})

    # Decided once (the worker was down for the first call only) ...
    assert [r['model_size'] for r in tool.requests] == ['medium', 'medium', 'medium']
    # ... and the VRAM booking key follows that decision.
    assert tool.vram_budget == 'whisper_medium'


def test_a_respawn_decides_again(monkeypatch):
    tool = _FakeTool(alive=[False, False])
    monkeypatch.setattr(wt, '_stt_tool', tool)
    monkeypatch.setattr(wt, '_stt_worker_size', None)
    sizes = iter(['medium', 'small'])
    monkeypatch.setattr(wt, 'faster_whisper_model_size', lambda: next(sizes))

    wt._stt_call({'op': 'transcribe', 'audio_path': 'a.wav'})
    wt._stt_call({'op': 'transcribe', 'audio_path': 'b.wav'})
    assert [r['model_size'] for r in tool.requests] == ['medium', 'small']
    assert tool.vram_budget == 'whisper_small'


# ── a worker on the CPU goes back to the GPU when room returns (#333) ───────
# Build #36, 8 Dec: free VRAM fell to 0.7 GB at 10:17 IST, the worker
# restarted at 10:18:59 on the CPU, and it stayed there until 16:56 (decode p50
# 5.3-21.8 s against 0.4-0.8 s on the GPU).  The ladder was asked only when the
# worker was not alive, and the open mic kept it alive all day.  _stt_call now
# asks the ladder on every request while the worker runs on the CPU, and on a
# 'gpu' answer only sets run_mode: the worker's own lock decides the restart
# (gpu_worker.ToolWorker._get_or_start; design rev 3, R1).

@pytest.fixture
def ladder(monkeypatch):
    """The one placement ladder (vram_manager.suggest_offload_mode, which
    _stt_placement asks), answering what the test sets; every ask is kept, so
    a test sees whether the parent asked.  The card is never read."""
    import importlib
    vm = importlib.import_module('integrations.service_tools.vram_manager').vram_manager
    state = {'answer': 'cpu', 'asked': []}

    def _ask(tool_name, need=None, running=False, below=None, leave_gb=0.0):
        state['asked'].append((tool_name, need))
        if isinstance(state['answer'], Exception):
            raise state['answer']
        return state['answer']
    monkeypatch.setattr(vm, 'suggest_offload_mode', _ask)
    return state


def _live_worker(monkeypatch, run_mode):
    """A worker that is running, spawned at 'small', placed in ``run_mode``."""
    tool = _FakeTool(alive=[], run_mode=run_mode)
    tool.vram_budget = 'whisper_small'
    monkeypatch.setattr(wt, '_stt_tool', tool)
    monkeypatch.setattr(wt, '_stt_worker_size', 'small')
    monkeypatch.setattr(wt, '_stt_worker_cannot_start', None)
    return tool


def test_a_worker_on_the_cpu_is_sent_to_the_gpu_when_the_ladder_says_gpu(monkeypatch, ladder):
    """T1: the parent asks once and only sets run_mode; it never stops the
    worker itself (two requests in flight would both stop it, rv_333 R1)."""
    tool = _live_worker(monkeypatch, 'cpu')
    ladder['answer'] = 'gpu'
    out = wt._stt_call({'op': 'transcribe', 'audio_path': 'a.wav'})
    assert tool.run_mode == 'gpu', 'the worker stays on the CPU with room on the card'
    assert tool.stops == 0, 'the parent stopped the worker outside its lock'
    assert ladder['asked'] == [('whisper_small', 'live')]
    assert out['text'] == 'ok' and len(tool.requests) == 1


@pytest.mark.parametrize('answer', ['cpu', 'cpu_only', RuntimeError('ladder unreadable')],
                         ids=['cpu', 'cpu_only', 'ladder_raises'])
def test_a_worker_on_the_cpu_stays_there_while_the_ladder_says_cpu(monkeypatch, ladder, answer):
    """T3: no churn.  A 'cpu' answer, or no answer at all, changes nothing
    across five requests."""
    tool = _live_worker(monkeypatch, 'cpu')
    ladder['answer'] = answer
    for n in range(5):
        wt._stt_call({'op': 'transcribe', 'audio_path': f'{n}.wav'})
        assert tool.run_mode == 'cpu', n
    assert tool.stops == 0 and len(tool.requests) == 5


@pytest.mark.parametrize('run_mode', ['gpu', None])
def test_a_worker_not_on_the_cpu_never_asks_the_ladder(monkeypatch, ladder, run_mode):
    """T4: the ask runs only while the worker is on the CPU.  A worker on the
    GPU, or one started before the ladder could be asked, is left alone."""
    tool = _live_worker(monkeypatch, run_mode)
    ladder['answer'] = 'cpu'
    wt._stt_call({'op': 'transcribe', 'audio_path': 'a.wav'})
    wt._stt_call({'op': 'transcribe', 'audio_path': 'b.wav'})
    assert ladder['asked'] == []
    assert tool.run_mode == run_mode and tool.stops == 0


def test_all_three_public_producers_go_through_stt_call(monkeypatch):
    """whisper_transcribe, whisper_detect_language and the streaming buffer
    are the only producers of STT requests; each must carry the size."""
    tool = _FakeTool(alive=[False])
    monkeypatch.setattr(wt, '_stt_tool', tool)
    monkeypatch.setattr(wt, '_stt_worker_size', None)
    monkeypatch.setattr(wt, 'faster_whisper_model_size', lambda: 'small')

    wt.whisper_transcribe('a.wav', 'en')
    wt.whisper_detect_language('a.wav')
    import io
    buf = io.BytesIO(b'\x00\x01' * wt.STREAM_SAMPLE_RATE * 2)   # 2 s of audio
    wt._transcribe_buffer(buf, language=None)

    assert [r['op'] for r in tool.requests] == ['transcribe', 'detect_language', 'transcribe']
    assert all(r['model_size'] == 'small' for r in tool.requests)


def test_one_catalog_query_for_stt():
    """AST guard: ``select_best(`` appears exactly once in the module, inside
    ``_catalog_stt_entry`` -- select_whisper_model and
    faster_whisper_model_size are two namespace mappers over ONE query, not
    two selectors."""
    import ast
    import inspect
    src = inspect.getsource(wt)
    tree = ast.parse(src)
    sites = [node.lineno for node in ast.walk(tree)
             if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
             and node.func.attr == 'select_best']
    assert len(sites) == 1, sites
    lines = src.splitlines()
    start = next(i for i, line in enumerate(lines, 1) if line.startswith('def _catalog_stt_entry('))
    end = next(i for i, line in enumerate(lines, 1) if i > start and line.startswith('def '))
    assert start < sites[0] < end


def test_no_other_direct_caller_of_the_worker():
    """AST guard: ``_stt_tool.call(`` appears exactly once in the module -- inside
    ``_stt_call``.  A second direct caller would ship a request with no size."""
    import ast
    import inspect
    tree = ast.parse(inspect.getsource(wt))
    sites = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == 'call'
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == '_stt_tool'):
            sites.append(node.lineno)
    assert len(sites) == 1, sites
    src_lines = inspect.getsource(wt).splitlines()
    # The one site lives inside _stt_call.
    start = next(i for i, line in enumerate(src_lines, 1)
                 if line.startswith('def _stt_call('))
    assert sites[0] > start


# ── the worker side ────────────────────────────────────────────────────────

def test_worker_dispatch_hands_the_stamped_size_to_the_engine(monkeypatch):
    seen = {}

    def _impl(audio_path, language=None, model_size=None, closed=False, languages=None):
        seen['transcribe'] = (audio_path, language, model_size)
        return json.dumps({'text': 'hi', 'language': 'en'})

    def _detect(audio_path, model_size=None):
        seen['detect'] = (audio_path, model_size)
        return json.dumps({'language': 'ta', 'probability': 0.9})

    monkeypatch.setattr(wt, '_transcribe_impl', _impl)
    monkeypatch.setattr(wt, '_detect_language_impl', _detect)
    wt._synthesize(None, {'op': 'transcribe', 'audio_path': 'a.wav',
                          'language': None, 'model_size': 'medium'})
    wt._synthesize(None, {'op': 'detect_language', 'audio_path': 'b.wav',
                          'model_size': 'medium'})
    assert seen['transcribe'] == ('a.wav', None, 'medium')
    assert seen['detect'] == ('b.wav', 'medium')


def test_engine_loads_the_stamped_size_and_resolves_when_unstamped(monkeypatch):
    loads = []

    class _Model:
        def transcribe(self, path, **kw):
            return iter([]), SimpleNamespace(language='en')

    def _get(model_size):
        loads.append(model_size)
        return _Model()

    monkeypatch.setattr(wt, '_get_faster_whisper_model', _get)
    monkeypatch.setattr(wt, '_whisper_load_breaker', None)
    monkeypatch.setattr(wt, 'faster_whisper_model_size', lambda: 'small')
    wt._faster_whisper_transcribe('a.wav', None, model_size='medium')
    wt._faster_whisper_transcribe('a.wav', None)          # a legacy caller
    assert loads == ['medium', 'small']


# ── the bigger pick is fetched, and a fetch answers from the disk ──────────
# Owner 2026-11-29, live: Tamil "nan pesurathu kekutha" came back from
# 'small' as English ("I will basically take it out.").  large-v3 could not
# reach this machine: the model page's download fetched no weights, and
# this resolver fetched only the floor.

def test_a_bigger_pick_that_is_not_on_disk_is_fetched_in_the_background(_no_real_fetch):
    orch, _ = _orch('stt-faster-whisper-large')
    on_disk = {'small'}
    with patch('integrations.service_tools.model_orchestrator.get_orchestrator',
               return_value=orch), \
         patch.object(wt, '_faster_whisper_model_cached',
                      side_effect=lambda size: size in on_disk):
        assert wt.faster_whisper_model_size() == 'small', \
            'this worker life stays on what is on disk'
        assert _no_real_fetch == ['faster-whisper:large-v3'], \
            'the pick was never fetched: the node stays on the floor for good'
        on_disk.add('large-v3')
        assert wt.faster_whisper_model_size() == 'large-v3'


def test_a_pick_at_the_floor_starts_no_second_fetch(_no_real_fetch):
    orch, _ = _orch('stt-faster-whisper-small')
    with patch('integrations.service_tools.model_orchestrator.get_orchestrator',
               return_value=orch), \
         patch.object(wt, '_faster_whisper_model_cached', return_value=True):
        assert wt.faster_whisper_model_size() == 'small'
    assert _no_real_fetch == []


def test_a_fetch_answers_from_the_disk_not_from_the_call_returning(monkeypatch):
    import huggingface_hub
    asked = []
    monkeypatch.setattr(huggingface_hub, 'snapshot_download',
                        lambda repo_id, **k: asked.append(repo_id))
    monkeypatch.setattr(wt, '_faster_whisper_model_cached', lambda size: False)
    assert wt.fetch_faster_whisper('large-v3') is False, \
        'a fetch that left nothing on disk was called a success'
    monkeypatch.setattr(wt, '_faster_whisper_model_cached', lambda size: True)
    assert wt.fetch_faster_whisper('large-v3') is True
    assert asked == ['Systran/faster-whisper-large-v3'] * 2


# ── large-v3-turbo comes from its own repo (#358) ──────────────────────────
# Owner 12-07: "yes" to large-v3-turbo, fetched through the registry (owner
# 11-29: no hand download, not even to try a candidate).  Systran never
# published turbo; faster-whisper's own map names
# mobiuslabsgmbh/faster-whisper-large-v3-turbo, the repo WhisperModel loads
# 'large-v3-turbo' from.  The one fetch and the on-disk check must look
# there, and every other size keeps its Systran repo.

TURBO_REPO = 'mobiuslabsgmbh/faster-whisper-large-v3-turbo'


def test_turbo_is_fetched_from_its_own_repo(monkeypatch):
    import huggingface_hub
    asked = []
    monkeypatch.setattr(huggingface_hub, 'snapshot_download',
                        lambda repo_id, **k: asked.append(repo_id))
    monkeypatch.setattr(wt, '_faster_whisper_model_cached', lambda size: True)
    assert wt.fetch_faster_whisper('large-v3-turbo') is True
    assert asked == [TURBO_REPO], 'the fetch asked a repo that does not exist'


def test_turbo_is_looked_for_in_its_own_repo(monkeypatch):
    import huggingface_hub
    looked = []
    monkeypatch.setattr(huggingface_hub, 'try_to_load_from_cache',
                        lambda repo_id, filename, **k: looked.append((repo_id, filename)))
    assert wt._faster_whisper_model_cached('large-v3-turbo') is False
    assert looked == [(TURBO_REPO, 'model.bin')]


def test_every_other_size_keeps_its_systran_repo(monkeypatch):
    import huggingface_hub
    asked = []
    monkeypatch.setattr(huggingface_hub, 'snapshot_download',
                        lambda repo_id, **k: asked.append(repo_id))
    monkeypatch.setattr(wt, '_faster_whisper_model_cached', lambda size: True)
    sizes = [s for s in wt._CATALOG_ID_TO_FASTER_WHISPER_SIZE.values()
             if s != 'large-v3-turbo']
    for size in sizes:
        wt.fetch_faster_whisper(size)
    assert asked == [f'Systran/faster-whisper-{s}' for s in sizes]
