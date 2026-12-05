"""An open-mic final's voiceprint is taken from the speech NeMo labelled in it,
never from the room around it; the phones still hear the whole final (C8,
identity design 12-03, with review F2).

Design: F:/claude_scratch/66e67cad/identity_design_1203.md (C8).
Review: F:/claude_scratch/66e67cad/identity_design_1203_review.md (F2: the
labelled speech and the agent go through ResonanceIdentifier.hear_voice, the
one speaker place, never to voiceprint directly).

Until 12-03 the speaker model (CAM++) embedded each final's whole audio, so
the room before and after a child's word went into the voiceprint the
person's voices are matched by.  Now:
  * ``voiced`` = the final's audio inside its labelled speech spans (each
    span once, however many label windows answered over it) is what CAM++
    hears; the phonetic model still hears the whole final;
  * a final with no labelled speech in it gets no voiceprint;
  * a final Whisper wrote no words for, holding labelled speech, is heard too
    when the person's stream has an agent (S0): the voice's profile grows from
    its sounds, words or not (owner 11-30); with no agent it is heard as
    before (only for a speech agent's phones);
  * a final with no labels (no labeller here) and the phone's clip are
    heard as before, whole: the speech loop the phone's route hands its clip
    to (transcribe_clip) gives labels only to an open mic or a call.

Through the real stream handler (a socket handing over microphone frames, a
scripted speech_in, a stand-in decode), the real ResonanceIdentifier and the
real voiceprint.hear; CAM++ (_embed_samples) and the phonetic model
(phonetic_tool.phones) stood in for by recorders of what they were handed.
"""
import io
import time
import wave
from types import SimpleNamespace

import numpy as np
import pytest

from integrations.audio import voiceprint
from integrations.service_tools import phonetic_tool
from integrations.service_tools import whisper_tool as wt
from tests.unit.test_phones_hear_every_closed_utterance import (  # noqa: F401 (fixtures)
    speech_loop, stream_port)
from tests.unit.test_the_desktop_mic_stream_stays_alive import (
    CONTINUOUS, FINAL, RATE, ROOM, SAID, VOICE, _audio, _frames, _serve, _Socket,
    _stand_in)
from tests.unit.test_the_open_mic_keeps_what_the_labels_call_speech import (
    _labeller, _Mic, _serve_labelled, _transcriber)

PERSON = 'voiced_only_test'
AGENT = '9201'
#: 2 s of room, 1 s of voice, then room until the labelled pause ends it.
ROOM_VOICE_ROOM = [CONTINUOUS, *_frames(2.0, ROOM), *_frames(1.0, VOICE), *_frames(2.0, ROOM)]
#: The same, ended by the page 0.9 s after the voice (before the pause rule).
ENDED_BY_THE_PAGE = [CONTINUOUS, *_frames(2.0, ROOM), *_frames(1.0, VOICE),
                     *_frames(0.9, ROOM), FINAL]


class _Models:
    """CAM++ and the phonetic model at their doors: the samples each was
    handed, per call."""

    def __init__(self, sounds='a'):
        self.embedded, self.phoned = [], []
        self.sounds = sounds

    def embed(self, _extractor, samples):
        self.embedded.append(len(samples))
        return [1.0, 0.0]

    def phones(self, _person, samples):
        self.phoned.append(len(samples))
        return self.sounds


@pytest.fixture
def models(monkeypatch):
    m = _Models()
    monkeypatch.setattr(voiceprint, '_extractor', object())
    monkeypatch.setattr(voiceprint, '_embed_samples', m.embed)
    monkeypatch.setattr(phonetic_tool, 'phones', m.phones)
    monkeypatch.setattr(phonetic_tool, '_wanted', {})
    voiceprint.forget(PERSON)
    yield m
    voiceprint.forget(PERSON)


def _final_audio(decodes):
    return [d for k, d in decodes if k != 'interim']


def _silent_whisper(decodes):
    """A decode that writes no words for anything (a soft child sound)."""
    def _transcribe(buf, keep_buffer=False, language=None, kind='final', languages=None):
        decodes.append(('interim' if keep_buffer else kind, buf.getvalue()))
        if keep_buffer:
            wt._decode_timing.quiet_s = None
        else:
            wt._decode_timing.kept_words = []
        return ('', 'en')
    return _transcribe


def _wait_for(predicate, seconds=2.0):
    deadline = time.time() + seconds
    while not predicate() and time.time() < deadline:
        time.sleep(0.02)


class TestAFinalWithLabels:

    def test_only_the_labelled_second_is_embedded_and_the_phones_hear_it_all(self, models):
        """RED on 00cc9f622: CAM++ heard the whole final, room and all."""
        decodes = []
        socket = _serve_labelled(_Mic(ROOM_VOICE_ROOM, path=f'/?user_id={PERSON}'),
                                 _labeller(), _transcriber(decodes))
        assert socket.finals() == [SAID]
        (final,) = _final_audio(decodes)
        assert len(final) // 2 >= 4 * RATE, 'the final lost the room around the voice'
        assert models.embedded == [RATE], 'CAM++ did not hear exactly the 1 s of voice'
        assert models.phoned == [len(final) // 2], 'the phones did not hear the whole final'

    def test_a_final_with_no_labelled_speech_gets_no_voiceprint(self, models):
        """RED on 00cc9f622: the room was embedded.  The labeller hears no
        speech; the page ends the utterance and its words are kept (too few
        windows answered over them to drop them)."""
        decodes = []
        socket = _serve_labelled(_Mic(ENDED_BY_THE_PAGE, path=f'/?user_id={PERSON}'),
                                 _labeller(answer=lambda x, spans: []), _transcriber(decodes))
        assert socket.finals() == [SAID]
        (final,) = _final_audio(decodes)
        assert models.embedded == []
        assert models.phoned == [len(final) // 2]

    def test_the_voice_is_embedded_once_however_many_windows_labelled_it(self, models):
        # Four label windows answer over the voice; its audio is taken once.
        decodes = []
        _serve_labelled(_Mic(ROOM_VOICE_ROOM, path=f'/?user_id={PERSON}'),
                        _labeller(), _transcriber(decodes))
        assert sum(models.embedded) == RATE


class TestAFinalWithNoWords:

    def test_labelled_speech_with_no_words_is_embedded_for_a_stream_with_an_agent(self, models):
        """RED on 00cc9f622: a final with no words reached nothing unless the
        person's agent works on speech (owner 11-30: the profile grows from
        vocal sound with or without words)."""
        models.sounds = ''
        phonetic_tool.want_phones(PERSON, False, AGENT)
        decodes = []
        socket = _serve_labelled(_Mic(ROOM_VOICE_ROOM, path=f'/?user_id={PERSON}'),
                                 _labeller(), _silent_whisper(decodes))
        _wait_for(lambda: models.embedded)
        assert socket.finals() == []
        assert models.embedded == [RATE]

    def test_with_no_agent_it_is_heard_as_before(self, models):
        models.sounds = ''
        decodes = []
        _serve_labelled(_Mic(ROOM_VOICE_ROOM, path=f'/?user_id={PERSON}'),
                        _labeller(), _silent_whisper(decodes))
        time.sleep(0.2)
        assert models.embedded == []

    def test_no_labelled_speech_and_no_words_embeds_nothing(self, models):
        models.sounds = ''
        phonetic_tool.want_phones(PERSON, False, AGENT)
        decodes = []
        _serve_labelled(_Mic(ENDED_BY_THE_PAGE, path=f'/?user_id={PERSON}'),
                        _labeller(answer=lambda x, spans: []), _silent_whisper(decodes))
        time.sleep(0.2)
        assert models.embedded == []


class TestWithoutLabels:

    def test_a_final_with_no_labels_is_embedded_whole_as_before(self, models):
        decodes = []
        socket = _serve_labelled(_Mic(ROOM_VOICE_ROOM, path=f'/?user_id={PERSON}'),
                                 _labeller(), _transcriber(decodes), ready=False)
        _wait_for(lambda: models.embedded)
        assert socket.finals() == [SAID]
        (final,) = _final_audio(decodes)
        assert models.embedded == [len(final) // 2]
        assert models.phoned == [len(final) // 2]

    def test_a_push_to_talk_final_is_embedded_whole_as_before(self, models):
        utterance = _audio(2.0, VOICE)
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(wt, '_transcribe_buffer', _stand_in())
            mp.setattr(wt, '_maybe_ingest_audio_sensor', lambda *a: None)
            _serve(_Socket([utterance, FINAL], path=f'/?user_id={PERSON}'))
            _wait_for(lambda: models.embedded)
        assert models.embedded == [len(utterance) // 2]


class TestThePhoneRoute:
    """The phone's clip is heard whole, as before: the route hands it to the
    desktop mic's own speech loop (owner 2026-12-05), which gives a clip no
    labels, and the loop hears its voice off the final's path."""

    @pytest.fixture
    def client(self, speech_loop):
        from hart_intelligence_entry import app
        if not any(r.rule == '/chat' for r in app.url_map.iter_rules()):
            pytest.skip("Flask app has no routes (partial import)")
        app.config['TESTING'] = True
        with app.test_client() as c:
            yield c

    def test_the_phones_clip_is_embedded_whole(self, client, models, monkeypatch):
        from integrations.social import auth

        class _Db:
            def close(self):
                pass
        clip = io.BytesIO()
        with wave.open(clip, 'wb') as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(_audio(1.5, VOICE))
        clip.seek(0)
        monkeypatch.setattr(wt, '_transcribe_buffer', _stand_in(final_text='ball'))
        monkeypatch.setattr(auth, '_get_user_from_token',
                            lambda token: (SimpleNamespace(id=PERSON), _Db()))
        phonetic_tool.want_phones(PERSON, False, AGENT)
        resp = client.post('/api/voice/transcribe', data={'audio': (clip, 'clip.wav')},
                           content_type='multipart/form-data',
                           headers={'Authorization': 'Bearer t'})
        assert resp.status_code == 200
        assert resp.get_json() == {'text': 'ball', 'language': 'en'}
        _wait_for(lambda: models.embedded and models.phoned, seconds=5.0)
        assert models.embedded == [int(1.5 * RATE)]
        assert models.phoned == [int(1.5 * RATE)]
