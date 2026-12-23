"""A turn's voice and face name the chat the turn was sent in (#336).

Live on build #60, 20 Dec 2026 21:17-21:19 IST: a turn typed to Story Weaver
(362), then Tamil Speech Practice (361) opened; 24 s later Story Weaver's
live face and voice played on 361's panel.  The voice bundle
(_tts_synthesize_and_publish) carried no prompt_id, so the page could not
tell whose chat the clip belonged to.  Owner, 20 Dec ~22:00 IST: "each agent
conversation shd go to the respective agents ... nothing plays if the active
agent is switched and the current agent is not the response but a2a and
other scenarios ... not regress".

The key is the TURN's chat, the /chat body's prompt_id, not the agent that
spoke: an a2a helper's answer is relayed by the agent of that chat, under
that chat's turn (agentic_router PASS_IT_ON_RULE), and a helper's own sends
run in text mode, unvoiced.  So the one voicing decision for a turn
(crossbar_publish.turn_voice), which _chat_reply speaks the reply by and
_speak_send speaks each mid-turn send by, carries the chat, and the bundle
names it as the text push of the same turn already does.  A caller that
gives none (an older one) sends the bundle as before.

Real: turn_voice, _tts_synthesize_and_publish, _chat_reply, _speak_send.
Faked: the speech engine (a clip file on disk), the TTS worker (run inline)
and the publishers (recorded).

    python -m pytest tests/unit/test_a_turns_voice_names_its_chat.py -q
"""
import json
import os
import sys
import tempfile
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

TURN = '3e1f6a2b-9c4d-4e8f-a1b2-c3d4e5f60718'


def test_the_turns_voice_carries_its_chat():
    from core.peer_link.crossbar_publish import turn_voice
    voice = turn_voice({'prompt_id': 362, 'media_mode': 'video'}, '')
    assert voice['prompt_id'] == '362'


def test_a_turn_with_no_chat_says_none():
    from core.peer_link.crossbar_publish import turn_voice
    for body in ({'media_mode': 'audio'}, {'media_mode': 'audio', 'prompt_id': None},
                 {'media_mode': 'audio', 'prompt_id': ''},
                 # 0 is the default assistant: its page has no id to match.
                 {'media_mode': 'audio', 'prompt_id': 0}, {'media_mode': 'audio', 'prompt_id': '0'}):
        assert turn_voice(body, '')['prompt_id'] is None, body


def test_a_text_turn_is_still_not_spoken():
    from core.peer_link.crossbar_publish import turn_voice
    assert turn_voice({'prompt_id': 362, 'media_mode': 'text'}, '') is None


@pytest.fixture
def bundles(monkeypatch, tmp_path):
    """The real _tts_synthesize_and_publish with the engine stubbed and the
    worker inline; returns the bundles it published."""
    monkeypatch.setenv('HEVOLVE_CACHE_DIR', tempfile.mkdtemp())
    import hart_intelligence_entry as hie
    clip = tmp_path / 'clip.wav'
    clip.write_bytes(b'RIFF' + b'\0' * 64)
    fake = types.ModuleType('tts.tts_engine')
    fake.get_tts_engine = lambda: types.SimpleNamespace(backend_name='stub')
    fake.synthesize_text = lambda text, language=None, **k: str(clip)
    if 'tts' not in sys.modules:
        monkeypatch.setitem(sys.modules, 'tts', types.ModuleType('tts'))
    monkeypatch.setitem(sys.modules, 'tts.tts_engine', fake)

    class _Inline:
        def submit(self, fn, *a, **k):
            fn(*a, **k)

    monkeypatch.setattr(hie, '_tts_executor', _Inline())
    published = []
    monkeypatch.setattr(hie, 'publish_async',
                        lambda topic, payload, **k: published.append(payload))

    def said(**kw):
        hie._tts_synthesize_and_publish('Once upon a time.', 'u1', TURN,
                                        language='en', llm_rewrite=False, **kw)
        out = [json.loads(p) for p in published
               if isinstance(p, str) and '"generated_audio_url"' in p]
        assert out, published
        return out
    return said


def test_the_bundle_names_the_turns_chat(bundles):
    for b in bundles(prompt_id='362'):
        assert b['prompt_id'] == '362', b


def test_a_bundle_with_no_chat_is_as_before(bundles):
    for b in bundles():
        assert 'prompt_id' not in b, b
    for b in bundles(prompt_id=None):
        assert 'prompt_id' not in b, b


def test_the_reply_is_spoken_with_its_turns_chat(monkeypatch):
    monkeypatch.setenv('HEVOLVE_CACHE_DIR', tempfile.mkdtemp())
    import hart_intelligence_entry as hie
    calls = []
    monkeypatch.setattr(hie, '_tts_synthesize_and_publish',
                        lambda text, *a, **k: calls.append(k))
    monkeypatch.setattr(
        'core.safe_hartos_attr.safe_hartos_attr',
        lambda name: (lambda topic, payload, **f: None)
        if name == 'publish_async' else None)
    with hie.app.test_request_context(
            '/chat', json={'media_mode': 'audio', 'prompt': 'a story', 'prompt_id': 362}):
        hie._chat_reply('u1', TURN, 'Once upon a time.')
    assert calls and calls[-1].get('prompt_id') == '362', calls


def test_a_mid_turn_send_is_spoken_with_its_turns_chat(monkeypatch):
    from core.peer_link import crossbar_publish
    calls = []

    def speak(text, user_id, request_id, **k):
        calls.append(k)
    monkeypatch.setattr(
        'core.safe_hartos_attr.safe_hartos_attr',
        lambda name: speak if name == '_tts_synthesize_and_publish' else None)
    voice = {'turn': TURN, 'avatar_id': None, 'media_mode': 'audio',
             'language': 'en', 'prompt_id': '362'}
    assert crossbar_publish._speak_send(f'{TURN}-intermediate-1', 'Here is a hint.',
                                        'u1', voice=voice)
    assert calls and calls[-1].get('prompt_id') == '362', calls
