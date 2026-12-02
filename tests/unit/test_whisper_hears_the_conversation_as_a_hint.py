"""Whisper gets the conversation as a hint, only when the speech labels heard
a person speak (design_1201 speaker_turns_live.md, S5).

Owner 12-01: the hinted words say what the speaker meant, the phones say
what they actually said, and their delta is what a speech-therapy or
language-learning agent works on; for other agents the hint is a value add
"as long as the hint does not correct the response aggressively".

- The hint is the conversation's context, through the readers
  integrations/audio/addressee.py already has: the open question, the
  agent's name, the last turns of the agent's chat with the person.
- Its form is the one the 12-01 ablation's hint arm used
  (D:\\claude_scratch\\66e67cad\\codemix_1201\\pipeline_ablation.py): faster-
  whisper's ``hotwords``.  faster-whisper keeps at most 223 of its tokens
  (max_length // 2 - 1) and no max_new_tokens is set, so the prompt and the
  answer stay within Whisper's 448.
- No hint when the labels found no speech in the utterance, so noise is
  never written as the hint.  The phones are never hinted.
- Which agent the person talks to: the person's own latest turn, the one
  record the phones already keep (phonetic_tool.want_phones), now with its
  user_prompt (current_turn).

Through the real stream handler, the real labels lane and the real
addressee.context_hint; stood in for at the seams the stream tests use: the
label op (speech_in), Whisper (_transcribe_buffer), the chat rows and open
question readers, and the phonetic model.
"""
import os
import sys
import unittest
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
AGENT = '77'
DOG = 'Tell me about your dog'


def _whisper(decodes, said=None):
    """A stand-in decode that records each decode's kind and hint: words
    where a voice is, two of them over its loud samples (or ``said``)."""
    def _transcribe(buf, keep_buffer=False, language=None, kind='final', hint=None):
        data = buf.getvalue()
        loud = _loud(data)
        decodes.append(('interim' if keep_buffer else kind, hint))
        if not loud.size:
            wt._decode_timing.quiet_s = None
            wt._decode_timing.kept_words = None
            return ('', 'en')
        s, e = loud[0] / RATE, (loud[-1] + 1) / RATE
        if keep_buffer:
            wt._decode_timing.quiet_s = len(data) / 2.0 / RATE - e
            return ('hel', 'en')
        text = said or 'hello there'
        first, rest = text.split(' ', 1)
        mid = (s + e) / 2
        wt._decode_timing.kept_words = [[round(s, 2), round(mid, 2), ' ' + first],
                                        [round(mid, 2), round(e, 2), ' ' + rest]]
        return (text, 'en')
    return _transcribe


def _mic(test, messages, rows=(), question=None, labels=None, said=None, phones=None):
    """The real handler on an open mic for PERSON, whose latest turn was with
    agent AGENT.  ``rows``: that chat's last turns; ``question``: its open
    question.  Returns (socket, decodes)."""
    decodes = []
    try:
        phonetic_tool.want_phones(PERSON, False, user_prompt=f'{PERSON}_{AGENT}')
    except TypeError:       # before S5 the record kept no user_prompt
        phonetic_tool.want_phones(PERSON, False)
    test.addCleanup(phonetic_tool.want_phones, PERSON, False)
    socket = _Mic(messages, path='/?user_id=%s' % PERSON)
    asked = []

    def _rows(user_id, prompt_id):
        asked.append((user_id, prompt_id))
        return list(rows)
    with mock.patch.object(speaker_turns, 'labels_ready', lambda: True), \
            mock.patch.object(speaker_turns, 'speech_in', labels or _labeller()), \
            mock.patch.object(speaker_turns, 'diarize', lambda pcm: None, create=True), \
            mock.patch.object(wt, '_transcribe_buffer', _whisper(decodes, said)), \
            mock.patch.object(wt, '_maybe_ingest_audio_sensor', lambda *a: None), \
            mock.patch.object(addressee, '_recent_turns', _rows), \
            mock.patch.object(addressee, 'open_question', lambda user_id, prompt_id: question), \
            mock.patch.object(addressee, '_agent_name', lambda prompt_id: 'Buddy'), \
            mock.patch.object(voiceprint, 'ready', lambda: False), \
            mock.patch.object(voiceprint, '_phones_wanted', lambda person: phones is not None), \
            mock.patch.object(phonetic_tool, 'phones',
                              lambda *a, **k: phones.append((a, k)) or '' if phones is not None
                              else ''):
        _serve(socket)
    test.asked = asked
    return socket, decodes


def _one_voice():
    return [CONTINUOUS, *_frames(2.0, ROOM), *_frames(1.5, VOICE), *_frames(3.0, ROOM)]


def _final_hints(decodes):
    return [hint for kind, hint in decodes if kind != 'interim']


class NoSpeechNoHint(unittest.TestCase):

    def test_a_final_the_labels_heard_nobody_in_is_decoded_once_unhinted(self):
        """design test 1: no segments, so no hint, the same text as today."""
        nobody = _labeller(answer=lambda x, spans: [])
        socket, decodes = _mic(self, [CONTINUOUS, *_frames(1.5, VOICE), FINAL], rows=[
            ('assistant', DOG, None)], labels=nobody)
        self.assertEqual(_final_hints(decodes), [None])
        self.assertEqual(socket.finals(), ['hello there'])

    def test_an_interim_is_never_hinted(self):
        _s, decodes = _mic(self, _one_voice(), rows=[('assistant', DOG, None)])
        self.assertTrue([h for k, h in decodes if k == 'interim'])
        self.assertEqual({h for k, h in decodes if k == 'interim'}, {None})


class TheConversationIsTheHint(unittest.TestCase):

    def test_after_the_agents_line_the_decode_gets_that_conversation(self):
        """design test 2, no question open.  RED at 18358f01d: no decode got
        a hint (and the record kept no user_prompt)."""
        socket, decodes = _mic(self, _one_voice(), rows=[
            ('user', 'I have a dog', None), ('assistant', DOG, None)])
        hints = [h for h in _final_hints(decodes) if h]
        self.assertEqual(len(hints), 1, decodes)
        self.assertIn(DOG, hints[0])
        self.assertIn('I have a dog', hints[0])
        self.assertIn('Buddy', hints[0])
        self.assertIn((PERSON, AGENT), self.asked, 'not the chat of the agent the person talks to')
        self.assertEqual(socket.finals(), ['hello there'])

    def test_an_open_question_is_in_the_hint(self):
        """design test 2, with an open question."""
        _s, decodes = _mic(self, _one_voice(), rows=[('assistant', 'Say ball', None)],
                           question='Say ball')
        hints = [h for h in _final_hints(decodes) if h]
        self.assertEqual(len(hints), 1)
        self.assertTrue(hints[0].startswith('Say ball'), hints[0])

    def test_the_phones_get_no_hint(self):
        """design test 2: the phones stay the record of what was said."""
        phones = []
        _s, decodes = _mic(self, _one_voice(), rows=[('assistant', DOG, None)], phones=phones)
        self.assertTrue([h for h in _final_hints(decodes) if h], 'no hint was set for this final')
        self.assertEqual(len(phones), 1, 'the phonetic model was not asked')
        args, kwargs = phones[0]
        self.assertEqual((args[0], kwargs), (PERSON, {}), 'the phonetic decode got a hint')
        self.assertEqual(len(args), 2, 'the phonetic model got more than the person and the audio')

    def test_a_turn_that_changes_the_subject_is_decoded_as_said(self):
        """design test 2b: nothing pulls the words toward the context; the
        final is what the decode wrote.  (Whether Whisper itself is pulled is
        the 12-01 bench's question, not re-run here.)"""
        socket, decodes = _mic(self, _one_voice(), rows=[('assistant', DOG, None)],
                               said='can we play a game')
        self.assertTrue([h for h in _final_hints(decodes) if h])
        self.assertEqual(socket.finals(), ['can we play a game'])

    def test_no_conversation_is_no_hint(self):
        _s, decodes = _mic(self, _one_voice(), rows=[])
        self.assertEqual(set(_final_hints(decodes)), {None})


class TheHintReachesWhisperAsHotwords(unittest.TestCase):
    """The decode path carries the hint to faster-whisper as ``hotwords``,
    the ablation's hint form, and sets no max_new_tokens."""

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
        """RED at 18358f01d: no hint parameter."""
        kwargs = self._kwargs(DOG)
        self.assertEqual(kwargs.get('hotwords'), DOG)
        self.assertNotIn('initial_prompt', kwargs)
        self.assertNotIn('max_new_tokens', kwargs)

    def test_no_hint_is_todays_decode(self):
        self.assertNotIn('hotwords', self._kwargs(None))

    def test_the_stream_buffer_carries_it_to_the_worker(self):
        """_transcribe_buffer -> _stt_call -> the worker's _synthesize ->
        _transcribe_impl -> _run_engine_chain."""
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


class OneRecordOfThePersonsAgent(unittest.TestCase):

    def test_the_phones_record_keeps_the_turn_and_its_agent(self):
        """design S5: "the person's current agent turn", read by the phones
        and the hint from one record."""
        with mock.patch.object(phonetic_tool, '_wanted', {}):
            phonetic_tool.want_phones('p1', False, user_prompt='p1_9')
            self.assertEqual(phonetic_tool.current_turn('p1'), 'p1_9')
            self.assertFalse(phonetic_tool._is_wanted('p1'))
            phonetic_tool.want_phones('p1', True, user_prompt='p1_10')
            self.assertEqual(phonetic_tool.current_turn('p1'), 'p1_10')
            self.assertTrue(phonetic_tool._is_wanted('p1'))
            self.assertIsNone(phonetic_tool.current_turn('nobody'))


if __name__ == '__main__':
    unittest.main()
