"""No hint reaches Whisper from an open-mic final (rv_1ab3 F1 of 1ab3dff12),
while the hint's way to the decoder stays in place, unused.

1ab3dff12 gave each open-mic final with speech the conversation (the open
question, the agent's name, its last chat lines) as faster-whisper's
``hotwords``.  The review ran the real _faster_whisper_transcribe on the
room clips: no hint 10/10 right; with a 200-token chat hint "ball" became
"No. All.", "apple" "Yes, I do. Apple.", "Zoey" "Zoe", and the agent's own
chat line was written in as the child's words.  Owner 12-01: a hint only "as
long as the hint does not correct the response aggressively".  The 12-01
ablation's winning hint was a word list, not chat lines; a hint from the
conversation waits for its own bench (design_1201 S5: both forms, turns that
follow and change the subject, other-word clips, noise).

So, through the real stream handler and the real _transcribe_buffer, with
the decode worker (_stt_call) stood in for: whatever the chat holds, the
decode request carries no hint, and the phones get none either.  The
decoder side (a given hint goes to faster-whisper as ``hotwords``, never
initial_prompt or max_new_tokens) is pinned as the path a benched hint
would use.
"""
import os
import sys
import unittest
import wave
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from integrations.audio import addressee, speaker_turns, voiceprint  # noqa: E402
from integrations.service_tools import phonetic_tool  # noqa: E402
from integrations.service_tools import whisper_tool as wt  # noqa: E402
from tests.unit.test_the_desktop_mic_stream_stays_alive import (  # noqa: E402
    CONTINUOUS, FINAL, RATE, ROOM, VOICE, _frames, _serve)
from tests.unit.test_the_open_mic_keeps_what_the_labels_call_speech import (  # noqa: E402
    _labeller, _loud, _Mic)

PERSON = 'u-s5'
DOG = 'Tell me about your dog'


def _worker(requests, said=None):
    """The STT worker as _stt_call reaches it: records each request and
    answers like the model, words where a voice is (two of them over its
    loud samples, or ``said``) with their times for a final, and the quiet
    after them for an interim."""
    def _call(req):
        requests.append(dict(req))
        with wave.open(req['audio_path'], 'rb') as w:
            data = w.readframes(w.getnframes())
        loud = _loud(data)
        if not loud.size:
            return {'text': '', 'language': 'en'}
        s, e = loud[0] / RATE, (loud[-1] + 1) / RATE
        if req.get('closed') is False:
            return {'text': 'hel', 'language': 'en',
                    wt.QUIET_AFTER_WORDS: len(data) / 2.0 / RATE - e}
        text = said or 'hello there'
        first, rest = text.split(' ', 1)
        mid = (s + e) / 2
        return {'text': text, 'language': 'en',
                wt.KEPT_WORDS: [[round(s, 2), round(mid, 2), ' ' + first],
                                [round(mid, 2), round(e, 2), ' ' + rest]]}
    return _call


def _mic(test, messages, rows=(), question=None, labels=None, said=None, phones=None):
    """The real handler on an open mic for PERSON, whose chat holds ``rows``
    (and an open ``question``).  Returns (socket, the worker's requests)."""
    requests = []
    # The person's latest turn was with agent 77, as 1ab3dff12's hint read it
    # (want_phones' user_prompt, deleted by rv_1ab3 F3): set where it exists,
    # so the hint 1ab3dff12 built would have been built here.
    try:
        phonetic_tool.want_phones(PERSON, False, user_prompt=f'{PERSON}_77')
    except TypeError:
        pass
    test.addCleanup(phonetic_tool.want_phones, PERSON, False)
    socket = _Mic(messages, path='/?user_id=%s' % PERSON)
    with mock.patch.object(speaker_turns, 'labels_ready', lambda: True), \
            mock.patch.object(speaker_turns, 'speech_in', labels or _labeller()), \
            mock.patch.object(speaker_turns, 'diarize', lambda pcm: None, create=True), \
            mock.patch.object(wt, '_stt_call', _worker(requests, said)), \
            mock.patch.object(wt, '_maybe_ingest_audio_sensor', lambda *a: None), \
            mock.patch.object(addressee, '_recent_turns', lambda user_id, prompt_id: list(rows)), \
            mock.patch.object(addressee, 'open_question', lambda user_id, prompt_id: question), \
            mock.patch.object(addressee, '_agent_name', lambda prompt_id: 'Buddy'), \
            mock.patch.object(voiceprint, 'ready', lambda: False), \
            mock.patch.object(voiceprint, '_phones_wanted', lambda person: phones is not None), \
            mock.patch.object(phonetic_tool, 'phones',
                              lambda *a, **k: phones.append((a, k)) or '' if phones is not None
                              else ''):
        _serve(socket)
    return socket, requests


def _one_voice():
    return [CONTINUOUS, *_frames(2.0, ROOM), *_frames(1.5, VOICE), *_frames(3.0, ROOM)]


def _finals(requests):
    return [r for r in requests if r.get('closed') not in (False, None)]


class NoHintReachesTheDecoder(unittest.TestCase):

    def test_after_the_agents_line_the_final_is_decoded_unhinted(self):
        """rv_1ab3 F1.  RED at 1ab3dff12: the final's request carried the
        chat ("Buddy Tell me about your dog I have a dog")."""
        socket, requests = _mic(self, _one_voice(), rows=[
            ('user', 'I have a dog', None), ('assistant', DOG, None)])
        self.assertEqual(len(_finals(requests)), 1, requests)
        self.assertEqual([r.get('hint') for r in _finals(requests)], [None])
        self.assertEqual(socket.finals(), ['hello there'])

    def test_an_open_question_is_not_a_hint_either(self):
        """RED at 1ab3dff12: "Say ball" was the hint's first words."""
        _s, requests = _mic(self, _one_voice(), rows=[('assistant', 'Say ball', None)],
                            question='Say ball')
        self.assertEqual([r.get('hint') for r in _finals(requests)], [None])

    def test_a_change_of_subject_reaches_the_decoder_unhinted(self):
        """design test 2b at the decoder's boundary: what the person said is
        decoded with nothing from the chat in front of it.  RED at
        1ab3dff12: the dog chat went with "can we play a game"."""
        socket, requests = _mic(self, _one_voice(), rows=[('assistant', DOG, None)],
                                said='can we play a game')
        self.assertEqual([r.get('hint') for r in _finals(requests)], [None])
        self.assertEqual(socket.finals(), ['can we play a game'])

    def test_a_final_the_labels_heard_nobody_in_is_unhinted(self):
        """design test 1: no speech, no hint (as before 1ab3dff12)."""
        nobody = _labeller(answer=lambda x, spans: [])
        socket, requests = _mic(self, [CONTINUOUS, *_frames(1.5, VOICE), FINAL],
                                rows=[('assistant', DOG, None)], labels=nobody)
        self.assertEqual([r.get('hint') for r in _finals(requests)], [None])
        self.assertEqual(socket.finals(), ['hello there'])

    def test_an_interim_is_never_hinted(self):
        _s, requests = _mic(self, _one_voice(), rows=[('assistant', DOG, None)])
        interims = [r for r in requests if r.get('closed') is False]
        self.assertTrue(interims)
        self.assertEqual({r.get('hint') for r in interims}, {None})

    def test_the_phones_get_no_hint(self):
        """Owner 12-01: the phones stay the record of what was said; the
        phonetic model gets the person and the audio, nothing more."""
        phones = []
        _mic(self, _one_voice(), rows=[('assistant', DOG, None)], phones=phones)
        self.assertEqual(len(phones), 1, 'the phonetic model was not asked')
        args, kwargs = phones[0]
        self.assertEqual((args[0], kwargs, len(args)), (PERSON, {}, 2))


class AGivenHintReachesWhisperAsHotwords(unittest.TestCase):
    """The way a benched hint would take, unused by the stream until then:
    faster-whisper's ``hotwords``, never initial_prompt, no max_new_tokens."""

    def _kwargs(self, hint):
        seen = {}

        class _Model:
            def transcribe(self, source, **kwargs):
                seen.update(kwargs)
                return iter(()), mock.Mock(language='en', duration=1.0)
        with mock.patch.object(wt, '_decode_on_faster_whisper',
                               lambda size, decode: decode(_Model())), \
                mock.patch.object(wt, '_whisper_load_breaker', None):
            wt._faster_whisper_transcribe('clip.wav', 'en', 'small', closed='pause', hint=hint)
        return seen

    def test_a_hint_is_hotwords_and_nothing_else(self):
        kwargs = self._kwargs(DOG)
        self.assertEqual(kwargs.get('hotwords'), DOG)
        self.assertNotIn('initial_prompt', kwargs)
        self.assertNotIn('max_new_tokens', kwargs)

    def test_no_hint_is_todays_decode(self):
        self.assertNotIn('hotwords', self._kwargs(None))

    def test_the_stream_buffer_carries_a_given_hint_to_the_worker(self):
        import io
        sent, chained = [], []
        with mock.patch.object(wt, '_stt_call',
                               lambda req: sent.append(req) or {'text': '', 'language': 'en'}):
            wt._transcribe_buffer(io.BytesIO(b'\x00\x10' * 1600), kind='pause', hint=DOG)
        self.assertEqual(sent[0].get('hint'), DOG)
        with mock.patch.object(wt, '_run_engine_chain',
                               lambda path, language=None, size=None, closed=False, hint=None:
                               chained.append(hint) or '{"text": ""}'):
            wt._synthesize(None, {'op': 'transcribe', 'audio_path': 'x', 'hint': DOG})
        self.assertEqual(chained, [DOG])


if __name__ == '__main__':
    unittest.main()
