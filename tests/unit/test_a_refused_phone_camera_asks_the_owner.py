"""A phone that streams its camera here is the person's camera, even while the
owner's saved No for the camera feed refuses every frame (#251).

Owner 10 Dec 2026 ~10:16 IST, on the tablet: "the camera stream is active I
asked do you see me and it says here's your quick lesson".  The desktop held
a saved No for the camera feed (server.log 9 Dec 23:49:26 "Feed camera
restored from saved consent: No"), so FrameStore.put_frame dropped every
phone frame, and it dropped the phone's stamp with it: phone_camera_live read
False, so nothing on the person's turn could tell that the phone's camera was
on and ask the owner (#153: the framework asks when the person opens the
camera while the feed says No).  The frame itself stays refused.

The real FrameStore and the real core.ai_sensing gate.

    python -m pytest tests/unit/test_a_refused_phone_camera_asks_the_owner.py -q -p no:cacheprovider --noconftest
"""
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import pytest  # noqa: E402

PHONE = 'device:3f9a 1c02 77de b4e1'
PAGE = 'ws:127.0.0.1:50000'
USER = '10202'
JPEG = b'\xff\xd8 a phone frame'


@pytest.fixture
def store(monkeypatch):
    from core import ai_sensing
    # The gate as at a fresh start (another test may have cut a sense).
    monkeypatch.setattr(ai_sensing, '_state', {'mic': False, 'camera': False, 'screen': False})
    monkeypatch.setattr(ai_sensing, '_withheld', {'camera': False, 'screen': False})
    monkeypatch.setattr(ai_sensing, '_answered', set())
    from integrations.vision.frame_store import FrameStore
    return FrameStore()


def test_a_phone_refused_by_the_feeds_no_still_streams(store):
    from core import ai_sensing
    assert ai_sensing.restore_withheld('camera', True)  # the saved No, as at boot
    store.put_frame(USER, JPEG, source=PHONE)
    assert store.latest(USER) is None, 'the frame stays refused'
    assert not store._frames.get(USER), 'nothing is kept for the captions'
    assert store.phone_camera_live(USER) is True, "the phone's camera is on"


def test_a_phone_cut_by_the_eye_button_still_streams(store):
    from core import ai_sensing
    ai_sensing._state['camera'] = True  # the eye button's cut (is_disabled)
    store.put_frame(USER, JPEG, source=PHONE)
    assert store.latest(USER) is None
    assert store.phone_camera_live(USER) is True


def test_a_refused_page_frame_is_no_phone(store):
    from core import ai_sensing
    ai_sensing.restore_withheld('camera', True)
    store.put_frame(USER, JPEG, source=PAGE)
    assert store.phone_camera_live(USER) is False


def test_an_allowed_phone_frame_is_kept_as_before(store):
    store.put_frame(USER, JPEG, source=PHONE)
    assert store.latest(USER) == (JPEG, PHONE)
    assert store.phone_camera_live(USER) is True
