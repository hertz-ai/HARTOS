"""No hint reaches Whisper from an open-mic final (rv_1ab3 F1 of 1ab3dff12).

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
decode request carries no hint from it, and the phones get none either.

C12 (identity design 12-03, review F5; pipeline plan 12-03) brings the
benched hint back, the 12-01 ablation's word list: the lesson words the
agent's own memory keeps for the person (known_words), as faster-whisper's
hotwords, through 1ab3dff12's path (the request's 'hint', the worker's
hotwords).  Only for a final whose labels heard one voice, whose labelled
speech CAM++ matches one of the agent's personas (owner 12-01: "a device's
signed-in persona never decides whose a clip is"), while the person's
current agent works on speech (phonetic_tool's mark, review F5b).  Gated on
NeMo speech, personas only; the phones and interims stay unhinted, and the
one CAM++ call is reused for the voice window.
"""
import logging
import os
import sys
import time
import types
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


# ── C12: the agent's lesson words, for one of its personas' voices ──────────

AGENT = '9312'
#: CAM++'s answer (test_each_voice_of_a_final_reaches_the_voice_window's
#: stand-in) for the first voice's labelled speech: the Child's profile.
CHILD = [1.0, 0.0]


class _FinalLines(logging.Handler):
    """whisper_tool's per-final log lines, as written."""

    def __init__(self):
        super().__init__(logging.INFO)
        self.lines = []

    def emit(self, record):
        message = record.getMessage()
        if message.startswith('STT final ('):
            self.lines.append(message)


def _lesson_mic(test, messages, known=('ball', 'apple'), speech_agent=True, profile=CHILD,
                labels=None, phones=None):
    """The real handler on an open mic for PERSON, whose own latest turn was
    with AGENT (a speech agent unless ``speech_agent`` is False), whose memory
    for AGENT keeps ``known`` under known_words, and whose device holds the
    Child's voice profile ``profile`` for AGENT (None: no profile).  The real
    ResonanceIdentifier and voiceprint, CAM++ stood in for and counted.
    Returns (socket, the worker's requests, CAM++ calls, per-final lines)."""
    from tests.unit.test_each_voice_of_a_final_reaches_the_voice_window import (
        Diarizer, _embed, _runs)
    requests, embeds = [], []
    phonetic_tool.want_phones(PERSON, speech_agent, AGENT)
    test.addCleanup(phonetic_tool.want_phones, PERSON, False)
    voiceprint.forget(PERSON)
    test.addCleanup(voiceprint.forget, PERSON)
    store = ({(PERSON, AGENT): {'Child': {'emb': list(profile), 'n': 1, 'at': time.time()}}}
             if profile is not None else {})
    labeller = labels or _labeller()

    def _speech_in(pcm):
        out = speaker_turns.Speech(labeller(pcm))
        out.voices = max(1, len({v for _s, _e, v in _runs(pcm)}))
        return out

    def _cam(extractor, samples):
        embeds.append(len(samples))
        return _embed(extractor, samples)

    def _memory(store_id):
        # The person's own store for AGENT holds the lesson words; the
        # agent's shared store holds none.
        return {'known_words': list(known)} if str(store_id) != AGENT else {}

    lines, level = _FinalLines(), wt.logger.level
    wt.logger.addHandler(lines)
    wt.logger.setLevel(logging.INFO)
    test.addCleanup(wt.logger.removeHandler, lines)
    test.addCleanup(wt.logger.setLevel, level)
    socket = _Mic(messages, path='/?user_id=%s' % PERSON)
    with mock.patch.object(speaker_turns, 'labels_ready', lambda: True), \
            mock.patch.object(speaker_turns, 'speech_in', _speech_in), \
            mock.patch.object(speaker_turns, 'diarize', Diarizer(), create=True), \
            mock.patch.object(wt, '_stt_call', _worker(requests)), \
            mock.patch.object(wt, '_maybe_ingest_audio_sensor', lambda *a: None), \
            mock.patch.object(voiceprint, '_profiles', store), \
            mock.patch.object(voiceprint, '_extractor', object()), \
            mock.patch.object(voiceprint, '_embed_samples', _cam), \
            mock.patch.object(voiceprint, '_consented', lambda person: False), \
            mock.patch.object(phonetic_tool, 'phones',
                              lambda *a, **k: phones.append((a, k)) or '' if phones is not None
                              else ''), \
            mock.patch('core.cache_loaders.load_agent_data', _memory):
        _serve(socket)
    return socket, requests, embeds, lines.lines


def _other_alone():
    from tests.unit.test_each_voice_of_a_final_reaches_the_voice_window import OTHER
    return [CONTINUOUS, *_frames(2.0, ROOM), *_frames(1.5, OTHER), *_frames(3.0, ROOM)]


def _two_voices():
    from tests.unit.test_each_voice_of_a_final_reaches_the_voice_window import OTHER
    return [CONTINUOUS, *_frames(2.0, ROOM), *_frames(1.5, VOICE), *_frames(1.5, OTHER),
            *_frames(3.0, ROOM)]


class TheAgentsLessonWordsAreTheHint(unittest.TestCase):

    def test_a_childs_voice_with_a_speech_agent_is_decoded_with_its_lesson_words(self):
        """RED before C12: no request carried a hint."""
        socket, requests, _embeds, lines = _lesson_mic(self, _one_voice())
        self.assertEqual([r.get('hint') for r in _finals(requests)], ['ball apple'])
        self.assertEqual(socket.finals(), ['hello there'])
        self.assertEqual(len(lines), 1, lines)
        self.assertIn(' hint=yes ', lines[0])

    def test_the_one_cam_plus_call_is_reused_for_the_voice_window(self):
        _s, _r, embeds, _l = _lesson_mic(self, _one_voice())
        self.assertEqual(len(embeds), 1, 'CAM++ ran %d times for one final' % len(embeds))
        # The voice window's line for it is the Child's (C9), from that call.
        self.assertEqual([row[1] for row in voiceprint._heard.get(PERSON) or ()], ['Child'])

    def test_no_labelled_speech_no_hint(self):
        nobody = _labeller(answer=lambda x, spans: [])
        _s, requests, embeds, lines = _lesson_mic(
            self, [CONTINUOUS, *_frames(1.5, VOICE), FINAL], labels=nobody)
        self.assertEqual([r.get('hint') for r in _finals(requests)], [None])
        self.assertIn(' hint=no ', lines[0])

    def test_two_voices_no_hint(self):
        _s, requests, _e, _l = _lesson_mic(self, _two_voices())
        self.assertTrue(_finals(requests))
        self.assertEqual({r.get('hint') for r in _finals(requests)}, {None})

    def test_a_voice_no_persona_matches_no_hint(self):
        _s, requests, _e, lines = _lesson_mic(self, _other_alone())
        self.assertEqual([r.get('hint') for r in _finals(requests)], [None])
        self.assertIn(' hint=no ', lines[0])

    def test_no_profile_yet_no_hint(self):
        _s, requests, _e, _l = _lesson_mic(self, _one_voice(), profile=None)
        self.assertEqual([r.get('hint') for r in _finals(requests)], [None])

    def test_an_agent_that_does_not_work_on_speech_no_hint(self):
        _s, requests, embeds, _l = _lesson_mic(self, _one_voice(), speech_agent=False)
        self.assertEqual([r.get('hint') for r in _finals(requests)], [None])
        self.assertEqual(len(embeds), 1, 'the voice window still hears it once')

    def test_no_lesson_words_no_hint(self):
        _s, requests, _e, _l = _lesson_mic(self, _one_voice(), known=())
        self.assertEqual([r.get('hint') for r in _finals(requests)], [None])

    def test_an_interim_is_never_hinted(self):
        _s, requests, _e, _l = _lesson_mic(self, _one_voice())
        interims = [r for r in requests if r.get('closed') is False]
        self.assertTrue(interims)
        self.assertEqual({r.get('hint') for r in interims}, {None})

    def test_the_phones_get_no_hint(self):
        phones = []
        _lesson_mic(self, _one_voice(), phones=phones)
        self.assertEqual(len(phones), 1, 'the phonetic model was not asked')
        args, kwargs = phones[0]
        self.assertEqual((args[0], kwargs, len(args)), (PERSON, {}, 2))


class TheWorkerHandsTheHintToWhisperAsHotwords(unittest.TestCase):

    def _decode(self, **kw):
        seen = []
        segment = types.SimpleNamespace(
            text=' ball', no_speech_prob=0.1, avg_logprob=-0.2, end=0.6,
            words=[types.SimpleNamespace(start=0.2, end=0.6, word=' ball')])

        def _transcribe(source, **kwargs):
            seen.append(kwargs)
            return iter([segment]), types.SimpleNamespace(language='en', duration=1.0)
        model = types.SimpleNamespace(transcribe=_transcribe)
        with mock.patch.object(wt, '_decode_on_faster_whisper', lambda size, decode: decode(model)), \
                mock.patch.object(wt, 'faster_whisper_model_size', lambda: 'small'), \
                mock.patch.object(wt, '_whisper_load_breaker', None), \
                mock.patch.object(wt, '_record_whisper_success'):
            wt._faster_whisper_transcribe('clip.wav', closed='pause', **kw)
        return seen[0]

    def test_a_hint_is_hotwords_never_a_prompt(self):
        """RED before C12: the decode took no hint."""
        kwargs = self._decode(hint='ball apple')
        self.assertEqual(kwargs.get('hotwords'), 'ball apple')
        self.assertNotIn('initial_prompt', kwargs)
        self.assertNotIn('max_new_tokens', kwargs)

    def test_no_hint_no_hotwords(self):
        self.assertNotIn('hotwords', self._decode())

    def test_the_request_hint_reaches_the_faster_whisper_decode(self):
        """The worker's op: req['hint'] -> _transcribe_impl -> _run_engine_chain
        -> _faster_whisper_transcribe."""
        got = []
        with mock.patch.object(wt, '_faster_whisper_transcribe',
                               lambda path, language=None, model_size=None, closed=False,
                               **kw: got.append(kw) or '{"text": "ball", "language": "en"}'), \
                mock.patch.dict(sys.modules, {'faster_whisper': types.ModuleType('faster_whisper')}):
            wt._synthesize(None, {'op': 'transcribe', 'audio_path': 'clip.wav',
                                  'closed': 'pause', 'hint': 'ball apple'})
            wt._synthesize(None, {'op': 'transcribe', 'audio_path': 'clip.wav',
                                  'closed': 'pause'})
        self.assertEqual(got, [{'hint': 'ball apple'}, {}])


if __name__ == '__main__':
    unittest.main()
