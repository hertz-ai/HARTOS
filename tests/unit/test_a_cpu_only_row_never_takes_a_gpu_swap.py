"""A model row that cannot use the GPU is loaded, recorded and tracked as a CPU model, so no GPU
swap evicts it for room it never held; and a load that keeps failing leaves one give-back on the
swap queue, not one per try (#102 B1, owner 12 Dec "root cause em all").

Live 12 Dec 2026 on the owner's desktop (gui_app.log 14:57-15:28 IST): three loads of the face
each made room by evicting 'speaker-campplus-zh-en', the speaker voiceprint.  Its catalog row is
CPU-only (ONNX, provider cpu; supports_gpu=False, vram_gb=0.0), so the eviction freed no GPU
memory (the card read 7736 MiB before and after), every load was still refused, and the voiceprint
stayed down: its give-back was queued again on every failed undo, three copies restoring every two
minutes.  ModelEntry.matches_compute answers 'gpu' for such a row (its GPU arm never asks
supports_gpu); that answer still ranks the rows in select_best and is kept (review rv_102b1 F1:
changing it re-ranks 17 rows, among them the Indic voices); only the load corrects it.
"""
import os
import sys
import types

import pytest

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

os.environ.setdefault('HEVOLVE_DB_PATH', ':memory:')

from integrations.service_tools import model_catalog as mc  # noqa: E402
from integrations.service_tools import model_lifecycle as ml  # noqa: E402
from integrations.service_tools.model_catalog import ModelCatalog, ModelEntry  # noqa: E402

FACE = 'video_gen-avatarforcing'
VOICEPRINT = 'speaker-campplus-zh-en'
#: A machine with a GPU and room everywhere: the GPU arm of matches_compute fits any 0 GB row.
ROOMY = {'vram_free_gb': 8.0, 'ram_free_gb': 8.0, 'gpu_available': True}


def _voiceprint_row():
    # As the live row (model_catalog.py, the speaker voiceprint populator).
    return ModelEntry(id=VOICEPRINT, name='Speaker voiceprint (CAM++ zh/en)', model_type='speaker',
                      backend='onnx', supports_gpu=False, supports_cpu=True,
                      vram_gb=0.0, ram_gb=0.2)


@pytest.fixture
def mgr(monkeypatch, tmp_path):
    monkeypatch.setattr(ml, 'LIFECYCLE_STATE_FILE', tmp_path / 'lifecycle_state.json')
    m = ml.ModelLifecycleManager()
    m._models.clear()
    m._persisted_hints.clear()
    m._swap_queue.clear()
    monkeypatch.setattr(ml, '_lifecycle_manager', m)
    return m


@pytest.fixture
def quiet_catalog(monkeypatch):
    monkeypatch.setattr(mc, '_BUILD', ['build-A'])
    import hartos.ai_key_vault as akv
    vault = types.SimpleNamespace(get_tool_key=lambda key: None)
    monkeypatch.setattr(akv, 'get_ai_key_vault', lambda: vault)


class _Loader:
    def __init__(self):
        self.modes = []

    def load(self, entry, run_mode):
        self.modes.append(run_mode)
        return True

    def is_loaded(self, entry):
        return False


def _load_voiceprint(tmp_path, monkeypatch):
    from integrations.service_tools.model_orchestrator import ModelOrchestrator
    cat = ModelCatalog(catalog_path=str(tmp_path / 'c.json'))
    cat.register(_voiceprint_row())
    orch = ModelOrchestrator(catalog=cat)
    loader = _Loader()
    orch.register_loader('speaker', loader)
    monkeypatch.setattr(orch, '_get_compute_state', lambda: dict(ROOMY))
    return cat, orch, loader, orch.load(VOICEPRINT)


class TestACpuOnlyRowLoadsOnTheCpu:

    def test_selection_keeps_its_answer(self):
        # rv_102b1 F1: the rank select_best gives these rows is not changed here.
        assert _voiceprint_row().matches_compute(
            ROOMY['vram_free_gb'], ROOMY['ram_free_gb'], ROOMY['gpu_available']) == 'gpu'

    def test_its_load_runs_and_records_the_cpu(self, tmp_path, monkeypatch, mgr, quiet_catalog):
        cat, _orch, loader, loaded = _load_voiceprint(tmp_path, monkeypatch)
        assert loaded is not None
        assert loader.modes == ['cpu']
        assert cat.get(VOICEPRINT).device == 'cpu'
        assert mgr._models[VOICEPRINT].device == ml.ModelDevice.CPU

    def test_the_faces_swap_does_not_evict_it(self, tmp_path, monkeypatch, mgr, quiet_catalog):
        _load_voiceprint(tmp_path, monkeypatch)
        unloaded = []
        monkeypatch.setattr(mgr, '_do_unload', lambda name: unloaded.append(name))
        assert mgr.request_swap(FACE) is False     # nothing on the GPU it could free
        assert unloaded == []
        assert list(mgr._swap_queue) == []


class TestAFailedLoadLeavesOneGiveBack:

    def test_three_failed_undos_leave_one_entry(self, mgr, monkeypatch):
        tries = []
        # The give-back cannot restart it yet (the live 'not restarted yet' arm).
        monkeypatch.setattr(mgr, '_restore_swapped',
                            lambda e, wait: tries.append(e.get('name')) or False)
        for _ in range(3):  # three loads of the face, each evicting the same model
            mgr._swap_queue.append({'name': VOICEPRINT, 'device': 'gpu', 'evicted_for': FACE,
                                    'timestamp': 1.0})
            mgr.undo_swap(FACE)
        queued = [e for e in mgr._swap_queue if e.get('name') == VOICEPRINT]
        assert len(queued) == 1, queued
        assert queued[0].get('evicted_for') == FACE

    def test_other_entries_are_not_folded_in(self, mgr, monkeypatch):
        monkeypatch.setattr(mgr, '_restore_swapped', lambda e, wait: False)
        mgr._swap_queue.append({'name': 'llm', 'device': 'gpu', 'evicted_for': 'stt',
                                'timestamp': 1.0})
        mgr._swap_queue.append({'name': VOICEPRINT, 'device': 'gpu', 'evicted_for': FACE,
                                'timestamp': 2.0})
        mgr.undo_swap(FACE)
        names = sorted((e.get('name'), e.get('evicted_for')) for e in mgr._swap_queue)
        assert names == [('llm', 'stt'), (VOICEPRINT, FACE)]
