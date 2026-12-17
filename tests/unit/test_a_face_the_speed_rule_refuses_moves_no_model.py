"""A live face the speed rule will refuse moves no other model out of its way (#319).

Desktop build #54, 17 Dec 2026 (gui_app.log): at 11:42:08 the chat model stepped down to make
room for the face, at 11:42:09 the face's start was refused ("no mode of avatarforcing can run":
its kept runs were under real time), and the swap was undone; the chat model was down 36 s for
nothing, and again 27 s at 11:54.  Room was made by memory alone; the speed was asked only at
the start.  Now load() asks the same speed rule first, for a row whose tool takes live turns,
and makes no room, by the step or by a swap, when no CUDA mode of it can keep real time
(design read hartos-91, rv_319).

The orchestrator, the catalog and the speed rule are real; the chat model's step, the
lifecycle's swap and the loader are recorded.
"""
import os
import sys
import time
import types

import pytest

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

os.environ.setdefault('HEVOLVE_DB_PATH', ':memory:')

import importlib  # noqa: E402

from integrations.service_tools import model_catalog as mc  # noqa: E402
from integrations.service_tools.model_catalog import ModelCatalog, ModelEntry  # noqa: E402

vm_mod = importlib.import_module('integrations.service_tools.vram_manager')
ml = importlib.import_module('integrations.service_tools.model_lifecycle')

FACE = 'video_gen-avatarforcing'
TOOL = 'avatarforcing'
#: The card short for the face (fit 'impossible'), and roomy (fit 'gpu').
SHORT = {'vram_free_gb': 0.5, 'ram_free_gb': 16.0, 'gpu_available': True}
ROOMY = {'vram_free_gb': 4.0, 'ram_free_gb': 16.0, 'gpu_available': True}


def _face_row():
    # As media_agent.populate_videogen_catalog makes it: GPU only.
    return ModelEntry(id=FACE, name='AvatarForcing live face', model_type='video_gen',
                      backend='sidecar', supports_gpu=True, supports_cpu=False,
                      supports_cpu_offload=False, vram_gb=1.0, ram_gb=4.0)


class _Lifecycle:
    """The lifecycle's room makers, recorded.  The swap frees nothing."""

    def __init__(self):
        self.steps, self.swaps, self.undos = [], [], []

    def step_chat_model_down(self, **kw):
        self.steps.append(kw['for_id'])
        return False

    def request_swap(self, **kw):
        self.swaps.append(kw.get('needed_model'))
        return False

    def undo_swap(self, evicted_for):
        self.undos.append(evicted_for)
        return []

    def load_crosses_vram_line(self, name, need_gb):
        return True

    def __getattr__(self, name):            # anything else the load asks: a quiet no-op
        return lambda *a, **k: None


class _Loader:
    def __init__(self):
        self.modes = []

    def load(self, entry, run_mode):
        self.modes.append(run_mode)
        return True

    def is_loaded(self, entry):
        return False


@pytest.fixture
def setup(monkeypatch, tmp_path):
    monkeypatch.setattr(mc, '_BUILD', ['build-A'])
    import hartos.ai_key_vault as akv
    monkeypatch.setattr(akv, 'get_ai_key_vault',
                        lambda: types.SimpleNamespace(get_tool_key=lambda key: None))
    monkeypatch.setattr(vm_mod.VRAMManager, '_resolve_measured_path',
                        staticmethod(lambda: tmp_path / 'vram_measured.json'))
    vram = vm_mod.VRAMManager()
    monkeypatch.setattr(vram, 'detect_gpu', lambda: {'cuda_available': True, 'free_gb': 4.0,
                                                    'total_gb': 8.0, 'name': 'test'})
    monkeypatch.setattr(vram, 'refresh_gpu_info', lambda *a, **k: None)
    monkeypatch.setattr(vm_mod, 'vram_manager', vram)
    life = _Lifecycle()
    monkeypatch.setattr(ml, 'get_model_lifecycle_manager', lambda: life)

    from integrations.service_tools.model_orchestrator import ModelOrchestrator
    cat = ModelCatalog(catalog_path=str(tmp_path / 'c.json'))
    cat.register(_face_row())
    orch = ModelOrchestrator(catalog=cat)
    loader = _Loader()
    orch.register_loader('video_gen', loader)
    state = {'cs': dict(SHORT)}
    monkeypatch.setattr(orch, '_get_compute_state', lambda: dict(state['cs']))
    return types.SimpleNamespace(orch=orch, vram=vram, life=life, loader=loader, state=state,
                                 cat=cat)


def _runs(s, mode, rtfs):
    for r in rtfs:
        s.vram.record_mode_measurement(TOOL, mode, peak_gb=0.525, rtf=r)


def _retry_used(s, mode='gpu'):
    """The hourly retry of ``mode`` was opened and its window has passed."""
    s.vram._speed_probes = {(TOOL, mode): time.time() - vm_mod.SPEED_PROBE_WINDOW_S - 1}


def test_a_short_card_and_a_slow_face_move_no_model(setup):
    _runs(setup, 'gpu', (0.5, 0.6, 0.7, 0.8, 0.9))
    _retry_used(setup)
    assert setup.orch.load(FACE) is None
    assert (setup.life.steps, setup.life.swaps, setup.life.undos) == ([], [], [])
    assert 'real time' in (setup.cat.get(FACE).error or '')


def test_a_roomy_card_and_a_slow_face_step_nothing_down(setup):
    setup.state['cs'] = dict(ROOMY)
    _runs(setup, 'gpu', (0.5, 0.6, 0.7, 0.8, 0.9))
    _retry_used(setup)
    setup.orch.load(FACE)
    assert setup.life.steps == []
    assert setup.loader.modes == ['gpu']            # a face that fits the card still loads


def test_a_face_that_kept_real_time_twice_still_gets_its_room(setup):
    _runs(setup, 'gpu', (0.5, 0.6, 0.7, 1.1, 1.2))
    _retry_used(setup)
    setup.orch.load(FACE)
    assert setup.life.steps == [FACE]
    assert setup.life.swaps == [FACE]


def test_a_slow_gpu_with_a_real_time_offload_mode_still_gets_room(setup):
    _runs(setup, 'gpu', (0.5, 0.6, 0.7, 0.8, 0.9))
    _runs(setup, 'cpu_audio', (1.1, 1.2, 1.3))
    _retry_used(setup)
    setup.orch.load(FACE)
    assert setup.life.steps == [FACE]


def test_when_the_hourly_retry_is_due_room_is_made_and_the_retry_is_not_used_up(setup):
    _runs(setup, 'gpu', (0.5, 0.6, 0.7, 0.8, 0.9))
    setup.vram._speed_probes = {}
    setup.orch.load(FACE)
    assert setup.life.steps == [FACE]
    assert setup.vram._speed_probes == {}           # the start opens it, not the room's ask


def test_an_unmeasured_face_gets_its_room(setup):
    setup.orch.load(FACE)
    assert setup.life.steps == [FACE]


def test_a_row_that_takes_no_live_turns_is_not_asked(setup, monkeypatch):
    from integrations.service_tools import runtime_manager as rm
    monkeypatch.setitem(rm.TOOL_CONFIGS, TOOL, {**rm.TOOL_CONFIGS[TOOL], 'offload_need': None})
    _runs(setup, 'gpu', (0.5, 0.6, 0.7, 0.8, 0.9))
    _retry_used(setup)
    setup.orch.load(FACE)
    assert setup.life.steps == [FACE]


def test_the_start_still_picks_the_same_mode(setup):
    """The speed half moved into one method; the advisor's answers are as before."""
    _runs(setup, 'gpu', (0.5, 0.6, 0.7, 1.1, 1.2))
    assert setup.vram.suggest_offload_mode(TOOL, need='live') == 'gpu'
    setup.vram._modes.clear()
    _runs(setup, 'gpu', (0.5, 0.6, 0.7, 0.8, 0.9))
    _runs(setup, 'cpu_audio', (1.1, 1.2, 1.3))
    _retry_used(setup)
    assert setup.vram.suggest_offload_mode(TOOL, need='live') == 'cpu_audio'
