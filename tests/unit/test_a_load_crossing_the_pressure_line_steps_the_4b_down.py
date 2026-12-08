"""A GPU-only load the lifecycle's VRAM pressure could take later, and that would leave the card over
its pressure line, steps the 4B down first (#181; hartos-c9 verdict 12-08, A_fit_design_verdict.md).

Live, installed Nunba 5814cdd7 + HARTOS 51cd8e2e7, 2026-12-08 (~/Documents/Nunba/logs/server.log*):
the face started on the 8 GB card at 7669 MiB of 8192 (93.6%), over the lifecycle's 85% line
(HEVOLVE_VRAM_PRESSURE_PCT), and pressure took it 4-12 min after each reply (14:56 15:14 15:38
16:22 16:38 16:46 IST).  load() fitted it by the whole card's free VRAM, so its swap's first step
(the 4B's projector to the CPU, owner 12-02 "projector first") never ran.

Real ModelOrchestrator.load, _get_compute_state and _attempt_swap, the real face row, a real
VRAMManager and a real ModelLifecycleManager (its pressure line, its pinned/in-use record).  Stand-ins
as in test_a_gpu_load_fits_by_a_fresh_reading, whose `world` fixture this reuses: the nvidia-smi read,
the chat model's step down, the face's process start.

    python -m pytest tests/unit/test_a_load_crossing_the_pressure_line_steps_the_4b_down.py --noconftest -q
"""
import importlib

import pytest

from tests.unit.test_a_gpu_load_fits_by_a_fresh_reading import FACE, world  # noqa: F401 (fixture)

ml = importlib.import_module('integrations.service_tools.model_lifecycle')


@pytest.fixture
def line(world, tmp_path, monkeypatch):  # noqa: F811 (the imported fixture)
    """A fresh lifecycle manager, the one load() asks; its pressure line from the environment."""
    monkeypatch.setattr(ml, 'LIFECYCLE_STATE_FILE', tmp_path / 'lifecycle_state.json')

    def make(pct=None):
        if pct is None:
            monkeypatch.delenv('HEVOLVE_VRAM_PRESSURE_PCT', raising=False)
        else:
            monkeypatch.setenv('HEVOLVE_VRAM_PRESSURE_PCT', str(pct))
        mlm = ml.ModelLifecycleManager()
        monkeypatch.setattr(ml, 'get_model_lifecycle_manager', lambda: mlm)
        return mlm
    return make


def _card(world, free_gb):  # noqa: F811
    world.card.free_gb = free_gb
    world.probes.clear()
    world.refreshes.clear()


def test_a_face_that_would_cross_the_line_steps_the_4b_down_first(world, line):  # noqa: F811
    """2.0 GB free on the 8 GB card: the face (1.0 GB) fits the card but would leave it at 87.5%,
    over the 85% line.  The fit stays 'gpu', the 4B's projector moves first, the face loads.
    Red today: load() :348 fits it by the whole 2.0 GB ('gpu'), so world.steps stays []."""
    line()
    _card(world, 2.0)
    assert world.orch.load(FACE) is world.cat.get(FACE)
    assert world.steps == [FACE]
    assert world.loads == [(FACE, 'gpu')]


@pytest.mark.parametrize('pct, steps', [(85, [FACE]), (95, [])], ids=['line_85', 'line_95'])
def test_the_line_is_the_lifecycles_own(world, line, pct, steps):  # noqa: F811
    """The line is read from the lifecycle manager (HEVOLVE_VRAM_PRESSURE_PCT), never a copy: at
    95% the 2.0 GB card leaves 1.6 GB below it, room for the face, and nothing steps down.
    Red today: line_85 (no step at all)."""
    line(pct)
    _card(world, 2.0)
    assert world.orch.load(FACE) is world.cat.get(FACE)
    assert world.steps == steps
    assert world.loads == [(FACE, 'gpu')]


def test_a_model_in_use_is_fitted_by_the_whole_card(world, line):  # noqa: F811
    """Pressure never takes a model in use, so its load is fitted by the whole card, as before.
    The mark is staged before the model is tracked, as an open mic holds Whisper from boot
    (12-08 10:17: Whisper sent to the CPU, finals p90 31 s).  Guard: green today, must stay."""
    mlm = line()
    _card(world, 2.0)
    with mlm.inference_guard('avatarforcing'):
        assert world.orch.load(FACE) is world.cat.get(FACE)
    assert world.steps == []
    assert world.loads == [(FACE, 'gpu')]


def test_a_pinned_row_is_fitted_by_the_whole_card(world, line):  # noqa: F811
    """A pinned row (the 0.8B's own pin) is never taken by pressure.  Guard: green today."""
    line()
    _card(world, 2.0)
    world.cat.override(FACE, pinned=True)
    assert world.orch.load(FACE) is world.cat.get(FACE)
    assert world.steps == []
    assert world.loads == [(FACE, 'gpu')]


def test_a_row_that_can_run_on_the_cpu_asks_no_step(world, line):  # noqa: F811
    """A row with a CPU arm (a voice, STT) that fits the card but would cross the line loads on the
    GPU as before and asks no Step 1: pressure can offload or move it, and a 4B restart would make
    chat wait for a load that needs no swap (verdict F1a).  Guard: green today, must stay."""
    line()
    _card(world, 2.0)
    world.cat.override(FACE, supports_cpu=True, ram_gb=0.1)
    assert world.orch.load(FACE) is world.cat.get(FACE)
    assert world.steps == []
    assert world.loads == [(FACE, 'gpu')]


def test_a_card_with_no_total_is_unknown_before_its_free_is_read(world, line, monkeypatch):  # noqa: F811
    """A card with no total (0.0, as a reading with no total_gb gives) is an unknown card: False,
    answered before its free VRAM is read (hartos-c9 verdict F3), so the load goes on as before.
    Slot 1208c: free was read first and its KeyError 'free_gb' failed a face start
    (test_one_face_server_for_overlapping_starts).  Red before the fix (free read)."""
    mlm = line()
    from integrations.service_tools.vram_manager import vram_manager
    asked = []
    monkeypatch.setattr(vram_manager, 'get_total_vram', lambda: 0.0)
    monkeypatch.setattr(vram_manager, 'get_free_vram', lambda: asked.append('free') or 0.0)
    assert mlm.load_crosses_vram_line('avatarforcing', 1.0) is False
    assert asked == [], 'the free VRAM of an unknown card was read'


def test_still_over_the_line_after_the_step_it_loads_where_the_card_fits(world, line):  # noqa: F811
    """0.87 GB free: after the step the card has 1.71 GB, 0.51 GB below the line, short of the row's
    1.0 GB.  The face still loads on the GPU, where it loads today, and the step stays (it is given
    back when the face leaves the GPU).  Refusing it here would be a regression.  Guard: green today."""
    line()
    _card(world, 0.87)
    assert world.orch.load(FACE) is world.cat.get(FACE)
    assert world.steps == [FACE]
    assert world.loads == [(FACE, 'gpu')]
