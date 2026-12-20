"""A camera caption made by a turn is kept, and the turn does not wait for it.

Vision F5, design_note_r3 section 1 (review N2).  Nunba captions the frame a
camera-live turn was sent with, and until now that caption lived only inside
the turn's words: no store kept it, so the next turn, the kept history and
every reader of FrameStore saw nothing.  VisionService.record_camera_caption
is the one place a camera caption is kept, whoever made it:

- the turn pays one dict write (FrameStore.put_description), so the caption
  is in the store when the method returns;
- the caption row, the memory graph and the perception event are written on
  the service's background thread, never on the caller's;
- the visual triggers and the world model are not run for it: the loop runs
  them only on a changed scene, and a turn's caption comes on every
  camera-live turn, changed or not.

The description loop calls the same method, so the two captioners cannot
drift apart.

Stood in: the three writers (to see which thread runs them and with what),
the triggers and the world model (to see that nothing calls them), and the
caption model in the loop test.  The service, its FrameStore and its
background thread are real.
"""
import threading
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest

USER = 'u-turn-caption'
CAPTION = 'a red ball on a wooden table'


def _jpeg(value=40):
    import cv2
    ok, buf = cv2.imencode('.jpg', np.full((8, 8, 3), value, dtype=np.uint8))
    assert ok
    return buf.tobytes()


def _wait_for_background(svc):
    """Every job handed to the service's background thread has run: it has
    one worker, so a job submitted now runs after them."""
    executor = getattr(svc, '_frame_forward_executor', None)
    if executor is not None:
        executor.submit(lambda: None).result(timeout=10)


@pytest.fixture
def seen(monkeypatch):
    """A real VisionService whose caption writers record who ran them."""
    from integrations.vision.vision_service import VisionService
    svc = VisionService(description_interval=0.0)
    release = threading.Event()
    calls = []

    def _writer(name, block=False):
        def _run(*args, **kwargs):
            if block:
                release.wait(timeout=10)
            calls.append((name, threading.current_thread().name, args, kwargs))
        return _run

    monkeypatch.setattr(svc, '_post_description_to_db', _writer('row', block=True))
    monkeypatch.setattr(svc, '_save_to_memory_graph', _writer('memory'))
    monkeypatch.setattr(svc, '_emit_perception_event', _writer('event'))
    monkeypatch.setattr(svc, '_evaluate_visual_triggers', _writer('triggers'))
    monkeypatch.setattr(svc, '_record_to_world_model', _writer('world model'))
    yield SimpleNamespace(svc=svc, calls=calls, release=release)
    release.set()
    _wait_for_background(svc)


def test_the_caption_is_in_the_store_when_the_method_returns(seen):
    """The row writer is held, so returning proves the turn did not wait on
    it; the store already has the caption for the turn to read."""
    seen.svc.record_camera_caption(USER, CAPTION, sender='ws:phone')
    assert seen.svc.store.get_description(USER) == CAPTION
    assert [c[0] for c in seen.calls if c[0] == 'row'] == []


def test_row_memory_and_event_are_written_off_the_callers_thread(seen):
    seen.svc.record_camera_caption(USER, CAPTION, sender='ws:phone')
    seen.release.set()
    _wait_for_background(seen.svc)
    caller = threading.current_thread().name
    written = {c[0]: c for c in seen.calls}
    assert sorted(written) == ['event', 'memory', 'row']
    assert [c[1] for c in written.values() if c[1] == caller] == []
    assert written['row'][2] == (USER, CAPTION)
    assert written['row'][3] == {'source': 'camera|ws:phone'}
    assert written['memory'][2] == (USER, CAPTION, 'camera')
    assert written['event'][2] == (USER, CAPTION, 'camera')


def test_no_trigger_and_no_world_model_run_for_it(seen):
    seen.svc.record_camera_caption(USER, CAPTION, sender='ws:phone')
    seen.release.set()
    _wait_for_background(seen.svc)
    assert [c[0] for c in seen.calls if c[0] in ('triggers', 'world model')] == []


def test_a_caption_with_no_sender_says_so_on_its_row(seen):
    from integrations.vision.frame_store import FrameStore
    seen.svc.record_camera_caption(USER, CAPTION)
    seen.release.set()
    _wait_for_background(seen.svc)
    rows = [c[3] for c in seen.calls if c[0] == 'row']
    assert rows == [{'source': f'camera|{FrameStore.UNSTATED}'}]


def test_the_loop_keeps_its_caption_through_the_same_method():
    """One pass of the description loop: its camera caption goes through
    record_camera_caption with the frame's sender, and the loop still runs
    the world model and the triggers for it (a changed scene)."""
    from integrations.vision import vision_service as vs
    svc = vs.VisionService(description_interval=0.0)
    svc.store.put_frame(USER, _jpeg(), source='ws:phone')
    kept, after = [], []

    def _stop_after_the_pass(_seconds):
        svc._running = False

    svc._running = True
    with patch.object(svc, '_describe_frame', return_value=CAPTION), \
            patch.object(svc, 'record_camera_caption',
                         side_effect=lambda *a, **k: kept.append((a, k))), \
            patch.object(svc, '_record_to_world_model',
                         side_effect=lambda *a, **k: after.append('world model')), \
            patch.object(svc, '_evaluate_visual_triggers',
                         side_effect=lambda *a, **k: after.append('triggers')), \
            patch.object(vs.time, 'sleep', side_effect=_stop_after_the_pass):
        svc._description_loop()
    assert kept == [((USER, CAPTION), {'sender': 'ws:phone'})]
    assert after == ['world model', 'triggers']
