"""A camera caption stores no face.

Found 2026-12-03 (identity design review, privacy section): every tick of the
vision loop that held a camera frame also sent the frame's first 4 KB to
HevolveAI as a face enrolment (ResonanceIdentifier.enroll_face ->
WorldModelBridge.record_interaction, model 'biometric_face_enroll').
record_interaction keeps its prompt as the person's own chat turn, so the
local database held 9,998 user rows of base64 camera-frame heads
(2026-08-02 to 12-01), and with consent each was taken in as the person's
words.  Its "5 samples, then stop" never applied: nothing counted them.

Owner 11-29: faces are detection only, no recognition, no stored
biometrics.  So a caption tick sends no frame to the identifier and keeps
no frame as anyone's turn, while the caption itself is still made and kept.

One real tick of VisionService._description_loop.  Stood in: the caption
model (_describe_frame), the caption row post, the memory graph, the
perception event and the visual triggers (none of them on this path); at
the bridge, only what leaves the process: the database session, the
consented utterance sensor, and the raw-frame forward to the visual learner
(submit_sensor_frame, a separate path this file does not judge).
ResonanceIdentifier, record_interaction and the conversation-row writer run
as written.
"""
import base64
import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

CAPTION = 'a red ball on a wooden table'
USER = 'u-camera-no-face'


def _jpeg():
    import cv2
    ok, buf = cv2.imencode('.jpg', np.full((8, 8, 3), 40, dtype=np.uint8))
    assert ok
    return buf.tobytes()


def _bridge():
    """The real WorldModelBridge, built as test_world_model_bridge builds it:
    no HevolveAI URL (HTTP off), no in-process learner."""
    with patch.dict(os.environ, {'HEVOLVEAI_API_URL': '',
                                 'HEVOLVE_NODE_TIER': 'flat'}, clear=False), \
            patch('integrations.agent_engine.world_model_bridge.'
                  'WorldModelBridge._init_in_process'), \
            patch('integrations.agent_engine.world_model_bridge.'
                  'WorldModelBridge._start_crawl_integrity_watcher'):
        from integrations.agent_engine.world_model_bridge import WorldModelBridge
        bridge = WorldModelBridge()
    bridge._in_process_retry_done = True
    bridge._http_disabled = True
    return bridge


class _Session:
    """What the conversation-row writer adds, instead of a database."""

    def __init__(self):
        self.added = []

    def add(self, row):
        self.added.append(row)

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


@pytest.fixture
def tick(monkeypatch, tmp_path):
    from core import resonance_profile
    from core.resonance_identifier import ResonanceIdentifier
    from integrations.agent_engine import world_model_bridge
    from integrations.social import models
    from integrations.vision import vision_service as vs

    # A resonance profile, if anything reads one, comes from an empty folder.
    monkeypatch.setattr(resonance_profile, 'RESONANCE_STORAGE_DIR', str(tmp_path))

    # The service reads the feed answers when it is made, so it is made, and
    # the frame put in, before the session below stands in for the database.
    svc = vs.VisionService(description_interval=0.0)
    frame = _jpeg()
    svc.store.put_frame(USER, frame, source='ws:phone')
    assert svc.store.latest(USER, 'camera'), \
        'the camera feed refused the frame, so this tick would reach nothing'

    bridge = _bridge()
    monkeypatch.setattr(world_model_bridge, 'get_world_model_bridge',
                        lambda: bridge)
    session = _Session()
    monkeypatch.setattr(models, 'get_db', lambda: session)
    heard = []
    monkeypatch.setattr(bridge, '_ingest_user_utterance',
                        lambda user_id, text: heard.append(text))
    monkeypatch.setattr(bridge, 'submit_sensor_frame', MagicMock())
    records = []
    real_record = bridge.record_interaction

    def _record(*args, **kwargs):
        records.append(kwargs)
        return real_record(*args, **kwargs)
    monkeypatch.setattr(bridge, 'record_interaction', _record)

    to_identifier = []
    real_dispatch = ResonanceIdentifier._dispatch_enrollment

    def _dispatch(self, modality, user_id, raw_bytes):
        to_identifier.append((modality, user_id, raw_bytes))
        return real_dispatch(self, modality, user_id, raw_bytes)
    monkeypatch.setattr(ResonanceIdentifier, '_dispatch_enrollment', _dispatch)

    posted = []

    def _post(user_id, desc, label='Visual Context',
              zeroshot_label='Video Reasoning', source=None):
        posted.append(desc)

    def _stop_after_the_pass(_seconds):
        svc._running = False

    svc._running = True
    with patch.object(svc, '_describe_frame', return_value=CAPTION), \
            patch.object(svc, '_post_description_to_db', side_effect=_post), \
            patch.object(svc, '_save_to_memory_graph'), \
            patch.object(svc, '_emit_perception_event'), \
            patch.object(svc, '_evaluate_visual_triggers'), \
            patch.object(vs.time, 'sleep', side_effect=_stop_after_the_pass):
        svc._description_loop()
        # The caption's row, memory entry and event are written on the
        # service's one background thread; wait for them while the stand-ins
        # are still in place.
        executor = getattr(svc, '_frame_forward_executor', None)
        if executor is not None:
            executor.submit(lambda: None).result(timeout=10)

    # Base64 of the frame's first 36 bytes: any base64 of a frame head starts
    # with it (36 is a whole number of 3-byte groups).
    head = base64.b64encode(frame[:36]).decode('ascii')
    return SimpleNamespace(svc=svc, frame=frame, head=head, posted=posted,
                           rows=session.added, heard=heard, records=records,
                           to_identifier=to_identifier)


def test_no_camera_frame_reaches_the_identifier(tick):
    assert [(m, u) for m, u, _ in tick.to_identifier] == []


def test_no_camera_frame_is_kept_as_the_persons_turn(tick):
    user_rows = [(r.prompt_id, (r.content or '')[:60])
                 for r in tick.rows if r.role == 'user']
    assert [r for r in user_rows if tick.head in r[1]] == []
    assert [r for r in tick.rows if r.prompt_id == 'biometric_enrollment'] == []


def test_no_camera_frame_goes_to_hevolveai_as_words(tick):
    sent = [(kw.get('prompt_id'), kw.get('model_id')) for kw in tick.records
            if tick.head in (kw.get('prompt') or '')
            or str(kw.get('model_id') or '').startswith('biometric_')]
    assert sent == []
    assert [t[:60] for t in tick.heard if tick.head in t] == []


def test_the_caption_is_still_made_and_kept(tick):
    assert tick.posted == [CAPTION]
    assert tick.svc.store.get_description(USER) == CAPTION
    assert [kw['response'] for kw in tick.records
            if kw.get('prompt_id') == 'vision_camera'] == [CAPTION]
    assert [r.content for r in tick.rows
            if r.role == 'assistant' and r.prompt_id == 'vision_camera'] == [CAPTION]
