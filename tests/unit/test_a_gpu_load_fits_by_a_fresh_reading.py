"""A load that wants the GPU is fitted by a reading taken now, not by the one the manager saved.

Live, installed build #24 (HARTOS 06908e51e), 2026-12-04, request msg_1796355120657_ydt6ng
(~/Documents/Nunba/logs/gui_app.log):

    09:02:04,308  GPU (nvidia-smi): NVIDIA GeForce RTX 3070 Laptop GPU - 8.0 GB total, 1.23 GB free
    09:02:04,312  mms_tts: spawning ...          (it takes GPU memory; the bookings do not change)
    09:02:23,935  Loading video_gen-avatarforcing (video_gen) in gpu mode...
    09:02:24,159  GPU (nvidia-smi): NVIDIA GeForce RTX 3070 Laptop GPU - 8.0 GB total, 0.87 GB free
    09:02:24,351  Not starting avatarforcing: no mode of avatarforcing can run on this machine
                  right now: ... (GPU free 0.9 GB)

load() fitted the face (1.0 GB) against the saved 1.23 GB: vram_manager reads the card again only
when the bookings change, and nothing had changed them since mms_tts spawned.  So the fit said 'gpu',
the swap whose first step moves the 4B's projector to the CPU never ran, and the face was refused.
When the saved reading was already under 1.0 GB (12-03 20:20, 12-04 09:13:19) the fit said
'impossible', the step down ran, and the face loaded.

Real VRAMManager (its saved reading, refresh_gpu_info, detect_gpu, get_free_vram, allocate), the real
ModelOrchestrator.load, _get_compute_state and _attempt_swap, and the real face row.  Stand-ins: the
nvidia-smi read (a card model), the chat model's step down (it frees the projector's share and
rebooks 'llm', as the lifecycle's restart does), the face's process start, and its lifecycle and
service-tool registration.

    python -m pytest tests/unit/test_a_gpu_load_fits_by_a_fresh_reading.py --noconftest -q
"""
import importlib
import types

import pytest

vmod = importlib.import_module('integrations.service_tools.vram_manager')
mc = importlib.import_module('integrations.service_tools.model_catalog')
mo = importlib.import_module('integrations.service_tools.model_orchestrator')
ma = importlib.import_module('integrations.service_tools.media_agent')

FACE = 'video_gen-avatarforcing'
SAVED_GB = 1.23          # 09:02:04,308, taken 4 ms before mms_tts spawned
NOW_GB = 0.87            # 09:02:24,159, after mms_tts took its memory
LLM_GB = 4.67            # the 4B with its projector on the GPU, the ledger's 'llm' row
SHARE_GB = 0.84          # the projector's share the step down moves to the CPU


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)      # the manager's measurements file lands here, not in the repo
    card = types.SimpleNamespace(free_gb=SAVED_GB)
    vm = vmod.VRAMManager()
    probes = []

    def nvidia_smi():
        """The vendor read (_probe_gpu): what the card has free now, stored as the saved reading."""
        probes.append(round(card.free_gb, 2))
        vm._gpu_info = {'name': 'NVIDIA GeForce RTX 3070 Laptop GPU', 'total_gb': 8.0,
                        'free_gb': round(card.free_gb, 2), 'cuda_available': True}
        return vm._gpu_info
    vm._probe_gpu = nvidia_smi
    refreshes = []
    real_refresh = vm.refresh_gpu_info

    def refresh_gpu_info(force=False):
        refreshes.append(force)
        return real_refresh(force=force)
    vm.refresh_gpu_info = refresh_gpu_info
    monkeypatch.setattr(vmod, 'vram_manager', vm)
    vm._allocations['llm'] = LLM_GB

    cat = mc.ModelCatalog(catalog_path=str(tmp_path / 'model_catalog.json'))
    ma.populate_videogen_catalog(cat)
    orch = mo.ModelOrchestrator(catalog=cat)
    w = types.SimpleNamespace(card=card, vm=vm, cat=cat, orch=orch, probes=probes,
                              refreshes=refreshes, steps=[], loads=[])

    def step_chat_model_down(needed):
        """The 4B restarts with its projector on the CPU (lifecycle _restart_llm): its share of the
        card is free, and its 'llm' row is booked again at what it now holds."""
        w.steps.append(needed.id)
        card.free_gb += SHARE_GB
        vm._allocations['llm'] = LLM_GB - SHARE_GB
        return True
    orch._step_chat_model_down = step_chat_model_down

    def dispatch_load(entry, fit):
        w.loads.append((entry.id, fit))
        return True
    orch._dispatch_load = dispatch_load
    orch._register_lifecycle = lambda entry: None
    orch._register_service_tool = lambda entry: None
    monkeypatch.setattr(mo, '_orchestrator_instance', orch)
    return w


def _saved_then_changed(w, saved_gb, now_gb):
    """The manager reads the card (saved_gb), then the card changes with no booking change."""
    w.card.free_gb = saved_gb
    w.vm.detect_gpu()
    w.card.free_gb = now_gb
    w.probes.clear()
    w.refreshes.clear()


def test_a_saved_reading_that_fits_does_not_stop_the_step_down_the_card_needs(world):
    """09:02:23: saved 1.23 GB, card 0.87 GB, the face needs 1.0 GB.  The fit reads the card now,
    says 'impossible', and the swap's first step (the 4B's projector to the CPU) runs; the face
    then loads on the GPU beside it."""
    _saved_then_changed(world, SAVED_GB, NOW_GB)
    face = world.cat.get(FACE)
    assert face.vram_gb == pytest.approx(1.0) and face.supports_gpu
    assert world.vm.get_free_vram() == pytest.approx(SAVED_GB)    # what the old fit read

    assert world.orch.load(FACE) is face
    assert world.steps == [FACE]
    assert world.loads == [(FACE, 'gpu')]
    # One forced read for the load, taken before the fit: the cost is one nvidia-smi per GPU load.
    assert world.refreshes == [True]
    assert world.probes[0] == pytest.approx(NOW_GB)


def test_a_saved_reading_too_low_does_not_step_the_4b_down_for_nothing(world):
    """The mirror: the card freed memory without a booking change (a worker that booked nothing
    went away).  Fitted by the saved 0.5 GB the 4B would restart for a face that already fits.
    2.5 GB, not 2.0: a face load that would leave the card over the lifecycle's 85% line steps the
    4B down first (#181), and 2.0 GB less the face's 1.0 GB is over it
    (test_a_load_crossing_the_pressure_line_steps_the_4b_down)."""
    _saved_then_changed(world, 0.5, 2.5)
    assert world.orch.load(FACE) is world.cat.get(FACE)
    assert world.steps == []
    assert world.loads == [(FACE, 'gpu')]
    assert world.refreshes == [True]


@pytest.mark.parametrize('fields', [
    {'supports_gpu': False, 'supports_cpu': True, 'ram_gb': 0.1},
    {'vram_gb': 0.0, 'supports_cpu': True, 'ram_gb': 0.1},
], ids=['no_gpu_support', 'no_vram_need'])
def test_a_row_that_does_not_want_the_gpu_takes_no_new_reading(world, fields):
    """A row that cannot run on the GPU, or needs none of it, never pays for an nvidia-smi read."""
    _saved_then_changed(world, SAVED_GB, NOW_GB)
    world.cat.override(FACE, **fields)
    assert world.orch.load(FACE) is world.cat.get(FACE)
    assert len(world.loads) == 1
    assert world.refreshes == []
    assert world.probes == []


def test_a_swap_that_answers_no_after_freeing_the_room_still_loads_the_face(world, monkeypatch):
    """#291, installed build #49, 14 Dec 08:47 IST (server.log): the face's step down restarted the
    4B with its projector on the CPU and the card went from 0.76 to 1.69 GB free, but the step
    answered False (a second, watchdog restart had declared 'gpu' last) and the lifecycle's swap
    found nothing to evict.  load() then fitted the face against its 0.76 GB reading from before
    the swap: 'Cannot load video_gen-avatarforcing: insufficient compute', and video turns were
    heard only for 10 min.  The fit after any swap attempt reads the card again."""
    ml = importlib.import_module('integrations.service_tools.model_lifecycle')
    monkeypatch.setattr(ml, 'get_model_lifecycle_manager',
                        lambda: types.SimpleNamespace(request_swap=lambda **kw: False))

    def step_down_that_answers_no(needed):
        world.steps.append(needed.id)
        world.card.free_gb += 0.93          # 0.76 -> 1.69 GB, as live
        world.vm._allocations['llm'] = 3.67
        return False
    world.orch._step_chat_model_down = step_down_that_answers_no
    _saved_then_changed(world, 0.76, 0.76)
    face = world.cat.get(FACE)
    assert world.orch.load(FACE) is face
    assert world.steps == [FACE]
    assert world.loads == [(FACE, 'gpu')]
