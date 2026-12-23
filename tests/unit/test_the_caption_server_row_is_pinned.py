"""The 0.8B caption server's catalog row (vlm-qwen08b) on an 8 GB card.

Owner 2026-11-29: the 0.8B is pre-started and kept up ("the smallest model we
start early"), and on a GPU where the face cannot fit beside it the face's load
pauses it ("pause captions during face").  Design face_pauses_captions_on_8gb
(REVISED 3), review rv_facecap.

  * ModelEntry.pinned was read nowhere: a pinned row was idle-swept like any
    other.  _register_lifecycle now honours it for every model type.  The live
    log showed why it matters: 16:45:01 IST "evicting idle model 'vlm-qwen08b'
    (idle 927s > timeout 900s)" - harmless only while that unload stopped
    nothing.
  * populate_vlm_catalog owns the row's pin and its measured vram (1.3, not the
    weights' 0.5), and keeps a row an earlier build persisted in step, leaving
    every other field as it is.  gpu_yields_to ['video_gen'] waits for the
    lifecycle to unload the row through its loader (design M5).
  * VisionService writes the row with the SERVER's placement: it said 'cpu'
    (Qwen08BBackend loads nothing in-process) over orch.load's 'gpu', hiding the
    row from the face's yield.  The write itself stays: it is what announces
    "I can see" to the page (capability_update).
"""
from unittest.mock import MagicMock, patch


def _entry(model_id, model_type, **kw):
    from integrations.service_tools.model_catalog import ModelEntry
    return ModelEntry(id=model_id, name=model_id, model_type=model_type, **kw)


def _register(entry):
    from integrations.service_tools.model_lifecycle import get_model_lifecycle_manager
    from integrations.service_tools.model_orchestrator import ModelOrchestrator
    orch = ModelOrchestrator()
    mlm = get_model_lifecycle_manager()
    mlm._models.clear()
    orch._register_lifecycle(entry)
    return mlm._models.get(orch._lifecycle_name(entry))


def test_a_pinned_row_of_any_type_is_pinned_in_the_lifecycle():
    state = _register(_entry('vlm-qwen08b', 'vlm', pinned=True))
    assert state is not None and state.pinned, 'the row\'s own pin was ignored'


def test_a_row_without_a_pin_is_not_pinned():
    state = _register(_entry('vlm-minicpm-v2', 'vlm'))
    assert state is not None and not state.pinned


def test_a_fresh_catalog_gives_the_caption_row_its_pin_and_measured_vram(tmp_path):
    from integrations.service_tools.model_catalog import ModelCatalog
    from integrations.vision.lightweight_backend import populate_vlm_catalog
    cat = ModelCatalog(catalog_path=str(tmp_path / 'catalog.json'))
    populate_vlm_catalog(cat)
    row = cat.get('vlm-qwen08b')
    assert row.pinned is True
    assert row.vram_gb == 1.3
    # Not yet: a swap of this row must first unload it through its loader (design M5).
    assert not row.gpu_yields_to
    other = cat.get('vlm-qwen3vl')
    assert other is not None and not other.pinned and not other.gpu_yields_to


def test_a_row_an_earlier_build_persisted_is_kept_in_step_and_nothing_else_changes(tmp_path):
    from integrations.service_tools.model_catalog import ModelCatalog
    from integrations.vision.lightweight_backend import populate_vlm_catalog
    cat = ModelCatalog(catalog_path=str(tmp_path / 'catalog.json'))
    old = _entry('vlm-qwen08b', 'vlm', vram_gb=0.5, idle_timeout_s=900, enabled=False)
    cat.register(old, persist=False)
    populate_vlm_catalog(cat)
    row = cat.get('vlm-qwen08b')
    assert row.pinned is True and row.vram_gb == 1.3
    assert row.enabled is False, 'a field the owner edited was overwritten'
    assert row.idle_timeout_s == 900


def _start_with(backend):
    """Drive the REAL VisionService.start('lite') with only its threads, its
    screen capture and the backend choice stubbed; the orchestrator it syncs
    the catalog with."""
    from integrations.vision import vision_service as vs
    svc = vs.VisionService.__new__(vs.VisionService)
    svc._running = False
    svc._ws_thread = None
    svc._configured_interval = 1.0
    svc._start_screen_capture = lambda *a, **k: None
    orch = MagicMock()
    with patch.object(vs, 'get_vision_backend', return_value=backend), \
            patch.object(vs.threading, 'Thread'), \
            patch('integrations.service_tools.model_orchestrator.get_orchestrator',
                  return_value=orch):
        svc.start(mode='lite')
    return orch


def test_the_camera_pipeline_writes_the_caption_row_where_its_server_runs():
    from integrations.vision.lightweight_backend import Qwen08BBackend
    for cuda, want in ((True, 'gpu'), (False, 'cpu')):
        with patch('integrations.service_tools.vram_manager.vram_manager.detect_gpu',
                   return_value={'cuda_available': cuda}):
            orch = _start_with(Qwen08BBackend(port=59993))
        orch.notify_loaded.assert_called_once_with('vlm', 'qwen08b', device=want)


def test_any_other_backend_is_still_written_by_the_camera_pipeline():
    backend = MagicMock()
    backend.name = 'minicpm'
    backend.requires_gpu = True
    backend.start.return_value = True
    orch = _start_with(backend)
    orch.notify_loaded.assert_called_once_with('vlm', 'minicpm', device='gpu')
