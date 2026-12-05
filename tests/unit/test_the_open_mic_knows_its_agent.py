"""The open mic and the phone's transcribe route know which agent the person
is talking to (S0, identity design 12-03, with review F1).

Design: F:/claude_scratch/66e67cad/identity_design_1203.md (section 1, S0).
Review: F:/claude_scratch/66e67cad/identity_design_1203_review.md (F1: no
Nunba change; one source for "this person's current agent").

The server already records the person's current agent from their own turn:
reuse_recipe._reuse_agent_hears_phones tells phonetic_tool.want_phones,
whose record both hearing routes read (phones_wanted).  That record now keeps
the agent's prompt_id it was handed, and the one speaker place
(core.resonance_identifier.ResonanceIdentifier.hear_voice) reads it for
voiceprint.hear, so a heard voice knows whose voice profiles it may match
(C9).  It authorises nothing; it is a hint, never a gate.

Behaviour as reviewed: before any turn the agent is None and the hearing is
as today; a switch counts from the person's next turn.

Through the real code: a person's turn through reuse_recipe's voice window,
then an open-mic final through the real stream handler (labels on, a
scripted speech_in, a stand-in decode), the real ResonanceIdentifier, and
voiceprint.hear stood in for by a recorder; the phone's clip through the
real Flask route and the speech loop it hands the clip to (transcribe_clip,
on the test's own port).
"""
import io
import json
from types import SimpleNamespace

import pytest

from integrations.audio import voiceprint
from integrations.service_tools import phonetic_tool
from tests.unit.test_a_voice_is_heard_from_its_labelled_speech_only import _wait_for
from tests.unit.test_phones_hear_every_closed_utterance import (  # noqa: F401 (fixtures)
    _wav, speech_loop, stream_port)
from tests.unit.test_the_desktop_mic_stream_stays_alive import (
    CONTINUOUS, ROOM, SAID, VOICE, _frames, _stand_in)
from tests.unit.test_the_open_mic_keeps_what_the_labels_call_speech import (
    _labeller, _Mic, _serve_labelled, _transcriber)

PERSON = 'open_mic_agent_test'
AGENT_A, AGENT_B = '9101', '9102'
SPEECH = [CONTINUOUS, *_frames(2.0, ROOM), *_frames(1.5, VOICE), *_frames(3.0, ROOM)]


@pytest.fixture
def heard(monkeypatch, tmp_path):
    """voiceprint.hear at its door: (person, the agent it was handed) per
    call.  No person has taken a turn yet, and the agents' records are read
    from an empty prompts folder (no agent here works on speech)."""
    from hartos import helper
    prompts = tmp_path / 'prompts'
    prompts.mkdir()
    monkeypatch.setattr(helper, 'PROMPTS_DIR', str(prompts))
    monkeypatch.setattr(phonetic_tool, '_wanted', {})
    calls = []

    def _hear(person, audio_path, words='', **kw):
        calls.append((person, kw.get('agent')))
        return None
    monkeypatch.setattr(voiceprint, 'hear', _hear)
    return calls


def _turn(agent):
    """The person's own turn with ``agent``, as REUSE seeds it: the voice
    window is read for the person's own request."""
    from hartos import reuse_recipe as rr
    rr._reuse_voice_window(f'{PERSON}_{agent}', 'request-1')


def _final():
    """One open-mic final for PERSON through the real stream handler."""
    socket = _serve_labelled(_Mic(SPEECH, path=f'/?user_id={PERSON}'), _labeller(),
                             _transcriber([]))
    assert socket.finals() == [SAID]


class TestTheOpenMic:

    def test_after_a_turn_to_agent_a_the_next_final_hears_agent_a(self, heard):
        """RED on 00cc9f622: the stream's final reached the speaker model with
        no agent."""
        _turn(AGENT_A)
        _final()
        assert heard == [(PERSON, AGENT_A)]

    def test_after_a_turn_to_agent_b_the_next_final_hears_agent_b(self, heard):
        _turn(AGENT_A)
        _final()
        _turn(AGENT_B)
        _final()
        assert heard == [(PERSON, AGENT_A), (PERSON, AGENT_B)]

    def test_with_no_turn_yet_the_final_hears_no_agent(self, heard):
        _final()
        assert heard == [(PERSON, None)]

    def test_another_persons_turn_is_not_this_persons_agent(self, heard):
        from hartos import reuse_recipe as rr
        rr._reuse_voice_window(f'someone_else_{AGENT_A}', 'request-1')
        _final()
        assert heard == [(PERSON, None)]

    def test_a_daemon_turn_names_no_agent(self, heard):
        # Only the person's own turn reads the voice window (and so marks the
        # agent); a goal's background turn for the same pair does not.
        from hartos import reuse_recipe as rr
        rr._reuse_voice_window(f'{PERSON}_{AGENT_A}', 'daemon_goal_turn')
        _final()
        assert heard == [(PERSON, None)]

    def test_a_turn_to_a_speech_agent_still_marks_the_phones(self, heard, monkeypatch, tmp_path):
        # The phones mark the record already carried is unchanged: a speech
        # agent's turn wants phones, a planner's turn does not.
        from hartos import helper
        demo = ('Provide a comprehensive speech therapy companion for young '
                'children with speech delays.')
        (tmp_path / 'prompts' / f'{AGENT_A}.json').write_text(
            json.dumps({'goal': demo}), encoding='utf-8')
        monkeypatch.setattr(phonetic_tool, 'ready', lambda: True)
        assert helper.PROMPTS_DIR == str(tmp_path / 'prompts')
        _turn(AGENT_A)
        assert phonetic_tool._is_wanted(PERSON)
        assert phonetic_tool.current_agent(PERSON) == AGENT_A
        _turn(AGENT_B)
        assert not phonetic_tool._is_wanted(PERSON)
        assert phonetic_tool.current_agent(PERSON) == AGENT_B


class TestThePhoneRoute:
    """The phone's clip is heard by the speech loop the route hands it to
    (owner 2026-12-05: one place where the phone's speech and the desktop
    mic's meet), through the same speaker place, reading the same record.
    A clip with words is answered after its voice is heard (_emit_final's
    ``clip``); each post still waits for its own hearing before the next
    turn changes the agent, so a clip heard off the path would fail here
    too."""

    @pytest.fixture
    def client(self, speech_loop, monkeypatch):
        from hart_intelligence_entry import app
        from integrations.service_tools import whisper_tool
        if not any(r.rule == '/chat' for r in app.url_map.iter_rules()):
            pytest.skip("Flask app has no routes (partial import)")
        monkeypatch.setattr(whisper_tool, '_transcribe_buffer', _stand_in(final_text='ball'))
        app.config['TESTING'] = True
        with app.test_client() as c:
            yield c

    def _post(self, client, monkeypatch, heard):
        from integrations.social import auth

        class _Db:
            def close(self):
                pass
        monkeypatch.setattr(auth, '_get_user_from_token',
                            lambda token: (SimpleNamespace(id=PERSON), _Db()))
        before = len(heard)
        resp = client.post('/api/voice/transcribe', data={
            'audio': (io.BytesIO(_wav(1.5)), 'clip.wav')},
            content_type='multipart/form-data', headers={'Authorization': 'Bearer t'})
        assert resp.status_code == 200
        assert resp.get_json() == {'text': 'ball', 'language': 'en'}
        _wait_for(lambda: len(heard) > before, seconds=5.0)

    def test_the_phone_route_reads_the_same_agent(self, client, heard, monkeypatch):
        """RED on 00cc9f622: the route's hear carried no agent."""
        _turn(AGENT_A)
        self._post(client, monkeypatch, heard)
        _turn(AGENT_B)
        self._post(client, monkeypatch, heard)
        assert heard == [(PERSON, AGENT_A), (PERSON, AGENT_B)]

    def test_with_no_turn_yet_the_phone_route_hears_no_agent(self, client, heard, monkeypatch):
        self._post(client, monkeypatch, heard)
        assert heard == [(PERSON, None)]
