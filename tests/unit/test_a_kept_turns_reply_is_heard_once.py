"""A kept turn's reply is heard once, in the turn's voice.

Live 18 Dec 2026 on the installed desktop (build #57, speech agent, open mic in
video mode), 19:48:43-52 IST: a message the person spoke while the agent was
answering was kept (_admit_chat_turn), and once the conversation was free its
turn ran on the kept-turn thread (_read_kept_messages, /chat replayed in-process
by _replay_chat).  The replay's _chat_reply spoke the reply: one clip under the
turn's request id.  _read_kept_messages then published the same reply as the
agent's message with no 'voiced' mark, so the chat page took it for a pushed
text nothing else would say and said it itself (Demopage: not voiced ->
speakHere): "[TTS] Page voice starts" at 19:48:44.717, then the clip at
19:48:52.679.  The person heard the reply twice.  The same at 19:18:00 and
20:04:44 IST (there the reply was the turn's last send, already heard when it
was sent, and the page said it again).

The mark for "this message's own voice follows under its request id" already
exists (crossbar_publish.publish_agent_message 'voiced'); the kept reply did
not carry it because only a mid-turn send (the send mark in its id) earned it.
Now the replay's request carries a record (crossbar_publish.KEPT_REPLAY_
ENVIRON) that its _chat_reply fills when it speaks the reply voiced, so what
of it is not said is told to the page in the clip's place, or when the reply
was already heard as the turn's last send.  The kept reply is published
'voiced' from that record, never from a guess: a replay whose reply was not
voiced here (a text-mode turn, a refusal, a path that answers without
_chat_reply) still leaves the page to say it, as before.

Real: _read_kept_messages, _replay_chat, _chat_reply, publish_agent_message,
turn_voice, turn_speech_text.  Faked: the replayed turn's view (the stand-in
runs the real _chat_reply in the request _replay_chat would make), the
realtime publisher (recorded), the speech engine (recorded).

    python -m pytest tests/unit/test_a_kept_turns_reply_is_heard_once.py --noconftest -q
"""
import os
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

pytestmark = pytest.mark.timeout(240)

TURN = 'msg_1797601642815_oht9p3'      # the live kept turn's id shape
REPLY = 'Shall we try the next picture?'


@pytest.fixture(scope='module')
def hie():
    # The real _chat_reply mirrors each reply to the person's chat
    # (com.hertzai.hevolve.chat.new.<user>) on a worker thread that outlives
    # the test, through the router named at import (WAMP_URL, else
    # localhost:8088, the LIVE router on a desktop running Nunba).  A closed
    # port keeps every reply these tests make out of a real person's chat.
    saved = os.environ.get('WAMP_URL')
    os.environ['WAMP_URL'] = 'http://127.0.0.1:9/publish'
    try:
        import hart_intelligence_entry
        yield hart_intelligence_entry
    finally:
        if saved is None:
            os.environ.pop('WAMP_URL', None)
        else:
            os.environ['WAMP_URL'] = saved


def _kept(media_mode='audio', request_id=TURN):
    return [{'body': {'user_id': '10202', 'prompt_id': '361', 'prompt': 'a',
                      'media_mode': media_mode},
             'request_id': request_id, 'words': 'ball', 'headers': {},
             'peer': '127.0.0.1'}]


def _read(hie, kept, refused=False):
    """_read_kept_messages with the replayed turn answering REPLY through the
    real _chat_reply, in the request _replay_chat makes (the kept body as its
    JSON, the replay's record in its environ).  Returns (what was published,
    what the speech engine was handed)."""
    from core.peer_link.crossbar_publish import KEPT_REPLAY_ENVIRON
    published, spoken = [], []

    def replay(body, headers, remote_addr=None, heard=None):
        if refused:
            return 401, {'error': 'unauthorized'}
        with hie.app.test_request_context(
                '/chat', method='POST', json=body,
                environ_base={'REMOTE_ADDR': remote_addr or '',
                              KEPT_REPLAY_ENVIRON: {} if heard is None else heard}):
            answer = hie.app.make_response(
                hie._chat_reply(body['user_id'], body['request_id'], REPLY))
        return answer.status_code, (answer.get_json(silent=True) or {})

    with patch.object(hie, '_replay_chat', side_effect=replay), \
            patch.object(hie, '_tts_synthesize_and_publish',
                         lambda text, *a, **k: spoken.append((text, k))), \
            patch('core.peer_link.crossbar_publish.publish_agent_message',
                  side_effect=lambda **k: published.append(k) or True):
        hie._read_kept_messages('10202', '361', kept)
    return published, spoken


# -- the kept reply goes out voiced, spoken voiced ---------------------------

def test_a_spoken_kept_turns_reply_goes_out_voiced(hie):
    """THE REGRESSION (19:48:44): the reply the replay spoke was pushed
    unmarked, and the page said it a second time."""
    published, spoken = _read(hie, _kept('audio'))
    assert [p['text'] for p in published] == [REPLY]
    assert published[0].get('voiced') is True, published
    # Spoken voiced: what of it is not said is told to the page in the
    # clip's place, so the page never waits in silence on it.
    assert [s[0] for s in spoken] == [REPLY]
    assert spoken[0][1].get('voiced') is True, spoken


def test_a_video_turns_kept_reply_goes_out_voiced(hie):
    """The live case was a video turn: its reply carries a face and a voice."""
    published, spoken = _read(hie, _kept('video'))
    assert published[0].get('voiced') is True, published
    assert spoken and spoken[0][1].get('voiced') is True, spoken


def test_a_kept_reply_already_heard_as_its_send_is_not_said_again(hie):
    """20:04:44: the reply was the turn's last send, spoken when it was sent.
    Nothing is left to say (turn_speech_text ''): nothing is spoken, nothing
    is told unsaid (a whole 'not said' tell would make the page say it), and
    the message goes out voiced so the page does not say it either."""
    with patch('core.peer_link.crossbar_publish.turn_speech_text',
               return_value=''):
        published, spoken = _read(hie, _kept('audio'))
    assert spoken == [], spoken
    assert [p['text'] for p in published] == [REPLY]
    assert published[0].get('voiced') is True, published


def test_a_text_mode_kept_reply_is_not_voiced(hie):
    """A text-mode turn is not spoken (turn_voice None): nothing follows the
    message, so it is not marked, as before."""
    published, spoken = _read(hie, _kept('text'))
    assert spoken == []
    assert [p['text'] for p in published] == [REPLY]
    assert not published[0].get('voiced'), published


def test_a_refusal_line_is_not_voiced(hie):
    """A replay the gate refused spoke nothing: its line is the page's to say,
    as before."""
    published, spoken = _read(hie, _kept('audio'), refused=True)
    assert spoken == []
    assert len(published) == 1
    assert not published[0].get('voiced'), published


def test_a_reply_that_never_reached_chat_reply_is_not_voiced(hie):
    """A replay answered on a path that does not go through _chat_reply (the
    speculative fast reply) left its record empty: nothing here speaks the
    reply, so the page still says it, as before."""
    published = []
    with patch.object(hie, '_replay_chat',
                      side_effect=lambda b, h, a=None, heard=None: (200, {'response': REPLY})), \
            patch('core.peer_link.crossbar_publish.publish_agent_message',
                  side_effect=lambda **k: published.append(k) or True):
        hie._read_kept_messages('10202', '361', _kept('audio'))
    assert [p['text'] for p in published] == [REPLY]
    assert not published[0].get('voiced'), published


# -- the publisher takes the mark from the caller that speaks the message ----

class _Published:
    def __init__(self):
        self.payloads = []

    def __call__(self, name):
        if name == 'publish_async':
            return lambda topic, payload, **flags: self.payloads.append(payload)
        return None


def test_a_message_whose_voice_follows_is_marked_voiced():
    from core.peer_link import crossbar_publish as cp
    out = _Published()
    with patch('core.safe_hartos_attr.safe_hartos_attr', out):
        assert cp.publish_agent_message(text=REPLY, user_id='10202',
                                        request_id=TURN, prompt_id='361',
                                        voiced=True)
    assert out.payloads[-1].get('voiced') is True


def test_a_voiced_callers_message_is_not_spoken_by_the_publisher_too():
    """The caller speaks it (the replay's _chat_reply): the publisher marks it
    and says nothing itself, while a mid-turn send is still said as it goes
    out, as before."""
    from core.peer_link import crossbar_publish as cp
    said = []
    voice = {'turn': TURN}
    for voiced in (True, False):
        out = _Published()
        with patch('core.safe_hartos_attr.safe_hartos_attr', out), \
                patch.object(cp, '_send_voice', return_value=voice), \
                patch.object(cp, '_speak_send',
                             side_effect=lambda rid, text, uid, voice=None:
                             said.append((voiced, text, voice))):
            assert cp.publish_agent_message(text=REPLY, user_id='10202',
                                            request_id=TURN, prompt_id='361',
                                            voiced=voiced)
        assert out.payloads[-1].get('voiced') is True
    assert said == [(False, REPLY, voice)], said


def test_a_plain_message_stays_unmarked():
    """Every other caller: exactly as before (no send mark, no 'voiced')."""
    from core.peer_link import crossbar_publish as cp
    out = _Published()
    with patch('core.safe_hartos_attr.safe_hartos_attr', out):
        assert cp.publish_agent_message(text=REPLY, user_id='10202',
                                        request_id=TURN, prompt_id='361')
    assert 'voiced' not in out.payloads[-1]


# -- a request's own reply is spoken as before --------------------------------

def test_a_requests_own_reply_is_spoken_as_before(hie):
    """A reply that answers its own request (the HTTP path, no replay record)
    is spoken unvoiced and tells nothing, exactly as before."""
    calls = []
    with patch.object(hie, '_tts_synthesize_and_publish',
                      lambda text, *a, **k: calls.append((text, k))):
        with hie.app.test_request_context(
                '/chat', method='POST',
                json={'media_mode': 'audio', 'prompt': 'ball'},
                environ_base={'REMOTE_ADDR': '127.0.0.1'}):
            hie._chat_reply('10202', TURN, REPLY)
    assert [c[0] for c in calls] == [REPLY]
    assert not calls[0][1].get('voiced'), calls


def test_the_replay_carries_its_record(hie):
    """_replay_chat is the one door of a kept turn: its request carries the
    record _chat_reply fills, the very dict its caller reads."""
    from core.peer_link.crossbar_publish import KEPT_REPLAY_ENVIRON
    environs = []
    real_context = hie.app.test_request_context

    class _Stop(Exception):
        pass

    def at_the_seam(*_a, **_k):
        raise _Stop()
    heard = {}
    with patch.object(hie.thread_local_data, 'set_task_source', side_effect=at_the_seam), \
            patch.dict(hie.app.config, {'PROPAGATE_EXCEPTIONS': False, 'TESTING': False}), \
            patch.object(hie.app, 'test_request_context',
                         side_effect=lambda *a, **k: environs.append(k.get('environ_base'))
                         or real_context(*a, **k)):
        hie._replay_chat({'user_id': 'u1', 'prompt_id': 'p1', 'prompt': 'hi',
                          'request_id': TURN}, {}, '192.168.0.40', heard=heard)
    assert environs and environs[0].get(KEPT_REPLAY_ENVIRON) is heard, environs
    assert environs[0].get('REMOTE_ADDR') == '192.168.0.40'
