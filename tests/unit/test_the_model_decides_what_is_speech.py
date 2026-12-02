"""The speech model decides what is speech; no rule written in front of it or
behind it refuses audio or drops its text.

Owner, 2026-11-30: "its filtering out geunine speech"; "remove all the
frigging hand crafted filters which fails".

Measured that evening: Silero, run before the decode and again inside it
(``vad_filter``), heard no speech in 2 of the 20 room clips at full loudness
and in 6 of 20 at a tenth of it, "Hello! Can you hear me?" among them.  A
window it refused was not decoded (an interim), or was decoded under an
8-token cap and kept only under a 0.3 no-speech line (a closed utterance);
live, 31 of 34 such utterances kept nothing.  Text that survived was dropped
once more after the decode when the VAD had heard nothing.

What stays is the model's own filter with the library's defaults
(no_speech 0.6, avg_logprob -1.0), applied inside the model: it drops a
segment only when both fail.  The detector's code went on 2026-12-01
(owner: "remove all junk filters we agreed to remove"), so nothing here
patches it any more: there is nothing left to ask.  Our copy of that line
went on 2026-12-02: it dropped a segment when EITHER failed, so it lost
words the model kept (build #20: "Mama" at no_speech 0.75, logprob -0.3).
"""
import json
import os
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from integrations.service_tools import whisper_tool as wt  # noqa: E402


def _segment(text, no_speech_prob, avg_logprob=-0.3):
    return types.SimpleNamespace(text=text, no_speech_prob=no_speech_prob,
                                 avg_logprob=avg_logprob, tokens=list(range(12)), seek=0)


class _Model:
    def __init__(self, segments):
        self.segments = segments
        self.calls = []

    def transcribe(self, source, **kwargs):
        self.calls.append((source, kwargs))
        return iter(self.segments), types.SimpleNamespace(language='en')


class TheDecodeRefusesNothing(unittest.TestCase):

    def _decode(self, segments, **call):
        model = _Model(segments)
        with mock.patch.object(wt, '_decode_on_faster_whisper',
                               lambda size, decode: decode(model)), \
                mock.patch.object(wt, 'faster_whisper_model_size', lambda: 'small'):
            raw = wt._faster_whisper_transcribe('clip.wav', **call)
        return model, json.loads(raw)

    def test_the_librarys_voice_detector_is_not_run_inside_the_decode(self):
        model, _ = self._decode([_segment(' Hello! Can you hear me?', 0.2)])
        self.assertEqual(len(model.calls), 1)
        self.assertIs(model.calls[0][1].get('vad_filter'), False)

    def test_no_token_cap_is_put_on_the_decode(self):
        model, _ = self._decode([_segment(' Hello! Can you hear me?', 0.2)])
        self.assertNotIn('max_new_tokens', model.calls[0][1])

    def test_the_model_is_handed_the_clip_itself(self):
        # Not audio a detector decoded and cut first.
        model, _ = self._decode([_segment(' hello', 0.05)])
        self.assertEqual(model.calls[0][0], 'clip.wav')

    def test_no_language_is_pinned(self):
        # Owner 2026-11-27: "multilanguage lang agnostic".  Moved here from
        # test_stt_decodes_only_speech_and_is_bounded.py when its VAD and
        # token-bound tests went with that code (2026-12-01).
        model, _ = self._decode([_segment(' hello', 0.05)])
        kw = model.calls[0][1]
        self.assertNotIn('language', kw)
        self.assertIs(kw['multilingual'], True)

    def test_a_language_the_caller_names_is_kept(self):
        model, _ = self._decode([_segment(' vanakkam', 0.05)], language='ta')
        kw = model.calls[0][1]
        self.assertEqual(kw['language'], 'ta')
        self.assertNotIn('multilingual', kw)

    def test_an_interim_window_is_decoded_whatever_a_detector_says(self):
        model, out = self._decode([_segment(' ball', 0.2)], closed=False)
        self.assertEqual(len(model.calls), 1, 'the window was refused before the model')
        self.assertEqual(out['text'], 'ball')

    def test_text_is_kept_by_the_models_own_line_not_a_stricter_one(self):
        # 0.5 is under the library's 0.6 and over the removed 0.3 "sure" line.
        _, out = self._decode([_segment(' water', 0.5)], closed='pause')
        self.assertEqual(out['text'], 'water')

    def test_the_models_own_line_is_its_defaults_and_what_it_returns_is_kept(self):
        # The model drops a segment at its own defaults (no thresholds are
        # handed to it), so a segment it returned is one it kept: nothing of
        # ours drops it again, whatever its no-speech score.
        model, out = self._decode([_segment(' Mama', 0.75)])
        kw = model.calls[0][1]
        self.assertNotIn('no_speech_threshold', kw)
        self.assertNotIn('log_prob_threshold', kw)
        self.assertEqual(out['text'], 'Mama')


class ThePauseIsTimedFromAWordTheModelKept(unittest.TestCase):
    # Review rv_36c0 F5: the quiet after the words was timed from the last
    # segment with text, including one our filter dropped.  That filter is
    # gone (12-02): every segment the model returns is kept, so the quiet is
    # timed from the last one, as the text keeps it.

    def _quiet(self, segments, duration):
        model = _Model(segments)
        model.transcribe = lambda source, **kw: (
            iter(segments), types.SimpleNamespace(language='en', duration=duration))
        with mock.patch.object(wt, '_decode_on_faster_whisper',
                               lambda size, decode: decode(model)),                 mock.patch.object(wt, 'faster_whisper_model_size', lambda: 'small'):
            return json.loads(wt._faster_whisper_transcribe('clip.wav'))

    def _seg(self, text, end, no_speech_prob, avg_logprob=-0.3):
        seg = _segment(text, no_speech_prob, avg_logprob)
        seg.end = end
        seg.words = [types.SimpleNamespace(end=end)]
        return seg

    def test_the_quiet_is_timed_from_the_last_word_the_text_keeps(self):
        out = self._quiet([self._seg(' hello', 1.0, 0.1),
                           self._seg(' Thank you.', 5.5, 0.9)], 6.0)
        self.assertEqual(out['text'], 'hello Thank you.')
        self.assertEqual(out[wt.QUIET_AFTER_WORDS], 0.5)

    def test_a_kept_last_word_is_what_the_quiet_is_timed_from(self):
        out = self._quiet([self._seg(' hello', 1.0, 0.1), self._seg(' there', 5.5, 0.1)], 6.0)
        self.assertEqual(out[wt.QUIET_AFTER_WORDS], 0.5)


class NothingDropsTheTextAfterTheDecode(unittest.TestCase):

    def test_text_is_kept_when_a_detector_heard_no_speech_in_the_audio(self):
        raw = json.dumps({'text': 'hello can you hear me', 'language': 'en'})
        with mock.patch.object(wt, '_run_engine_chain', lambda *a, **k: raw):
            out = json.loads(wt._transcribe_impl('clip.wav'))
        self.assertEqual(out['text'], 'hello can you hear me')


class AShortWordIsDecoded(unittest.TestCase):
    # Until 2026-11-30 any buffer under one second came back empty with no
    # decode: a child's one-word answer ("ball") is often shorter.

    def _transcribe(self, seconds):
        import io
        calls = []

        def _worker(request):
            calls.append(request)
            return {'text': 'ball', 'language': 'en'}

        pcm = b'\x10\x00' * int(wt.STREAM_SAMPLE_RATE * seconds)
        with mock.patch.object(wt, '_stt_call', _worker):
            return wt._transcribe_buffer(io.BytesIO(pcm), keep_buffer=True), calls

    def test_half_a_second_of_audio_reaches_the_model(self):
        (text, lang), calls = self._transcribe(0.5)
        self.assertEqual(len(calls), 1, 'the short buffer was refused before the model')
        self.assertEqual((text, lang), ('ball', 'en'))

    def test_a_buffer_with_no_audio_is_not_sent(self):
        (text, _), calls = self._transcribe(0)
        self.assertEqual((text, calls), ('', []))


if __name__ == '__main__':
    unittest.main()
