"""The desktop opening an agent with no face does not end the face another conversation's video
agent is using (#261).

Owner, 10 Dec ~17:25 IST: "what if tyhe child is speaking in tamil from android path and desktop
user persona is talking in english, they share the same compute (desktop) for different persona
agents".  The face's keep (#181, the lifecycle's temporary pin since #220) ended whenever the
desktop page opened an agent whose record names no face (agent_opened).  The Android app sends no
open, so the child's video agent on the tablet lost its keep when the desktop user opened a
faceless agent, and VRAM pressure could then take the face between the child's turns.  The tablet
speaks as the owner's own account (auth.allowed_device_account), so the person cannot tell the two
apart; the avatar can.  The keep now notes each avatar that kept it; a faceless open ends the
desktop's own last-opened avatar's share, and the face stays kept while another avatar kept it
within the quiet period (voiceprint.IDLE_S).  One conversation ends it as before.

Real agent_opened, live_session's keep, _keep_face and ModelLifecycleManager; the stand-ins of
test_opening_a_video_agent_sets_the_face_up and test_a_video_agent_in_use_pins_the_face.

    python -m pytest tests/unit/test_a_faceless_open_keeps_another_persons_face.py --noconftest -q
"""
import importlib
import time

import pytest

from tests.unit.test_a_video_agent_in_use_pins_the_face import _Resp
from tests.unit.test_opening_a_video_agent_sets_the_face_up import node  # noqa: F401 (fixture)

af = importlib.import_module('integrations.service_tools.avatarforcing_tool')
rm = importlib.import_module('integrations.service_tools.runtime_manager')
vp = importlib.import_module('integrations.audio.voiceprint')

DESKTOP_FACE, CHILD_FACE = 7, 9   # agent 11's avatar (node fixture); the tablet agent's avatar


@pytest.fixture
def turn(node, monkeypatch, tmp_path):  # noqa: F811
    """A video turn on ``avatar`` that the face serves (live_session), all as the owner's account
    (the tablet's turns are), with a fresh keep."""
    monkeypatch.setattr(af, '_keep_period', {'timer': None, 'n': 0})
    monkeypatch.setattr(af, '_setup', {'started_at': 0.0, 'failed': False, 'future': None})
    monkeypatch.setattr(af, '_backoff', {'until': 0.0})
    monkeypatch.setattr(rm.runtime_tool_manager, 'get_tool_port', lambda t: 4321)
    face = tmp_path / 'any_face.png'
    face.write_bytes(b'png')
    monkeypatch.setattr('core.teacher_avatar.image_reference', lambda a: str(face))
    monkeypatch.setattr(af, '_record_last_run', lambda port: None)
    monkeypatch.setattr(af, '_hold_while_streaming', lambda *a, **k: None)
    monkeypatch.setattr('integrations.service_tools.avatarforcing_idle.cancel_idle', lambda: False)
    monkeypatch.setattr('core.http_pool.pooled_post_once',
                        lambda url, timeout=None, json=None: _Resp())
    audio = tmp_path / 'a.wav'
    audio.write_bytes(b'wav')
    yield lambda avatar: af.live_session(str(audio), avatar, 'video', request_id='r1',
                                         user_id='owner')
    if af._keep_period.get('timer') is not None:
        af._keep_period['timer'].cancel()


def test_the_desktop_opening_a_faceless_agent_keeps_the_childs_face(node, turn):  # noqa: F811
    """The child's video turn (tablet) keeps the face; the desktop user opens a faceless agent.
    Red today: agent_opened ends the keep whoever is using the face."""
    assert turn(CHILD_FACE)
    assert node.kept()
    node.open('12')
    assert node.kept()


def test_the_desktops_own_video_agent_still_ends_on_a_faceless_open(node, turn):  # noqa: F811
    """#181 as before: the desktop's video agent kept the face; it opens a faceless agent."""
    node.open('11')
    assert turn(DESKTOP_FACE)
    node.open('12')
    assert not node.kept()


def test_a_face_agent_the_desktop_left_earlier_does_not_hold_the_face(node, turn, tmp_path):  # noqa: F811
    """#181 for one person (review rv_p261 R2-1): the desktop opens face agent 11, then face agent
    13, then a faceless one: nobody uses a face, so the keep ends."""
    (tmp_path / 'prompts' / '13.json').write_text('{"prompt_id": 13, "teacher_avatar_id": 8}',
                                                  encoding='utf-8')
    node.open('11')
    assert turn(DESKTOP_FACE)
    node.open('13')
    node.open('12')
    assert not node.kept()


def test_the_desktop_leaving_its_video_agent_keeps_the_childs(node, turn):  # noqa: F811
    """Both use a video agent; the desktop leaves its own for a faceless one: the child's keeps."""
    node.open('11')
    assert turn(DESKTOP_FACE) and turn(CHILD_FACE)
    node.open('12')
    assert node.kept()


def test_a_use_older_than_the_quiet_period_does_not_hold_the_face(node, turn):  # noqa: F811
    assert turn(CHILD_FACE)
    af._keep_period['faces'][CHILD_FACE] = time.time() - vp.IDLE_S - 1
    node.open('12')
    assert not node.kept()


def test_the_quiet_period_still_ends_the_keep_for_every_face(node, turn):  # noqa: F811
    assert turn(CHILD_FACE)
    af._keep_face(False, 'no use for 1800 s', period=af._keep_period['n'])
    assert not node.kept()
    assert af._keep_period['faces'] == {}
