"""The speech model decides what is speech: no rule of ours stands in front of
it or behind it, and Whisper's own segment line does.

Owner, 2026-11-30: "its filtering out geunine speech"; "remove all the
frigging hand crafted filters which fails".

Measured that evening: Silero, run before the decode and again inside it
(``vad_filter``), heard no speech in 2 of the 20 room clips at full loudness
and in 6 of 20 at a tenth of it, "Hello! Can you hear me?" among them.  A
window it refused was not decoded (an interim), or was decoded under an
8-token cap and kept only under a 0.3 no-speech line (a closed utterance);
live, 31 of 34 such utterances kept nothing.  Text that survived was dropped
once more after the decode when the VAD had heard nothing.

Owner, 2026-12-04: "on Nov 30th I meant we remove our loudness filter etc".
So OUR rules stay out (the Silero pre-check that refused a window, the
8-token cap, the 0.3 no-speech line, the loudness floor), and Whisper's own
segment line is back as it was until 2026-11-30 (keep a segment only when
no_speech_prob <= 0.6 and avg_logprob >= -1.0).  Without it room sound became
turns on 12-04 (Japanese "thank you for watching", Korean, Chinese).
Whisper's built-in speech detector (vad_filter) stays OFF: owner 2026-12-04
~22:35 IST picked "Line only" after a bench of this decode on the 20 recorded
room clips, where the detector lost 14 of 48 words ("I want the red ball."
whole, twice) and the line alone lost none.
Known cost, told to the owner: every segment of one decode window carries the
same two scores, so the line keeps or drops the whole utterance; one Whisper
scores over 0.6 no-speech, like build #20's "Mama" (0.75), is lost whole.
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


class TheDecodeKeepsWhatWhispersOwnChecksKeep(unittest.TestCase):

    def _decode(self, segments, **call):
        model = _Model(segments)
        with mock.patch.object(wt, '_decode_on_faster_whisper',
                               lambda size, decode: decode(model)), \
                mock.patch.object(wt, 'faster_whisper_model_size', lambda: 'small'):
            raw = wt._faster_whisper_transcribe('clip.wav', **call)
        return model, json.loads(raw)

    def test_whispers_built_in_detector_stays_off(self):
        # RED on a055b18a1, which turned it on: on the recorded room clips it
        # lost 14 of 48 words (owner 12-04 picked "Line only").
        model, _ = self._decode([_segment(' Hello! Can you hear me?', 0.2)])
        self.assertEqual(len(model.calls), 1)
        self.assertIs(model.calls[0][1].get('vad_filter'), False)

    def test_whisper_answers_on_its_first_pass(self):
        # Owner 12-05 picked "New build before demo" for Whisper's first pass
        # only: on the 20 room clips + 70 sounds its retries found 0 words and
        # made one sign-off up; first pass only = same 44/48, less decode time.
        model, _ = self._decode([_segment(' Hello! Can you hear me?', 0.2)])
        self.assertEqual(model.calls[0][1].get('temperature'), 0.0)

    def test_no_token_cap_is_put_on_the_decode(self):
        model, _ = self._decode([_segment(' Hello! Can you hear me?', 0.2)])
        self.assertNotIn('max_new_tokens', model.calls[0][1])

    def test_the_model_is_handed_the_clip_itself(self):
        # Not audio a pre-check or a detector cut first: the whole clip.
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

    def test_an_interim_window_reaches_the_model_with_no_pre_check_of_ours(self):
        model, out = self._decode([_segment(' ball', 0.2)], closed=False)
        self.assertEqual(len(model.calls), 1, 'the window was refused before the model')
        self.assertEqual(out['text'], 'ball')

    def test_text_is_kept_by_whispers_own_line_not_a_stricter_one(self):
        # 0.5 is under Whisper's 0.6 and over our removed 0.3 "sure" line.
        _, out = self._decode([_segment(' water', 0.5)], closed='pause')
        self.assertEqual(out['text'], 'water')

    def test_no_threshold_of_ours_is_handed_to_the_model(self):
        model, _ = self._decode([_segment(' hello', 0.05)])
        kw = model.calls[0][1]
        self.assertNotIn('no_speech_threshold', kw)
        self.assertNotIn('log_prob_threshold', kw)

    def test_room_noise_whisper_scored_as_no_speech_is_dropped(self):
        # The 12-04 shape: room sound decoded with confidence (log
        # probability -0.15) at a no-speech probability of 0.85.  RED before
        # 2026-12-04: it went out as a turn.
        _, out = self._decode([_segment(' Thank you for watching.', 0.85, avg_logprob=-0.15)],
                              closed='pause')
        self.assertEqual(out['text'], '')
        self.assertEqual(out['language'], 'unknown')

    def test_a_segment_over_whispers_no_speech_line_is_dropped(self):
        # The known cost: build #20's real "Mama" scored 0.75 and goes too.
        _, out = self._decode([_segment(' Mama', 0.75)])
        self.assertEqual(out['text'], '')

    def test_a_segment_under_whispers_log_probability_line_is_dropped(self):
        _, out = self._decode([_segment(' garbled', 0.2, avg_logprob=-1.2)])
        self.assertEqual(out['text'], '')

    def test_a_segment_on_both_lines_is_kept(self):
        _, out = self._decode([_segment(' ball', 0.6, avg_logprob=-1.0)])
        self.assertEqual(out['text'], 'ball')

    def test_a_segment_with_no_scores_is_kept(self):
        seg = types.SimpleNamespace(text=' ball', tokens=list(range(12)), seek=0)
        _, out = self._decode([seg])
        self.assertEqual(out['text'], 'ball')


class ThePauseIsTimedFromAWordTheModelKept(unittest.TestCase):
    # Review rv_36c0 F5: the quiet after the words was timed from the last
    # segment with text, including one the line dropped.  The quiet is timed
    # from the last segment Whisper's own line keeps, as the text keeps it.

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
        # ' Thank you.' at no-speech 0.9 is dropped, so the 5 s after
        # 'hello' are quiet.
        out = self._quiet([self._seg(' hello', 1.0, 0.1),
                           self._seg(' Thank you.', 5.5, 0.9)], 6.0)
        self.assertEqual(out['text'], 'hello')
        self.assertEqual(out[wt.QUIET_AFTER_WORDS], 5.0)

    def test_a_kept_last_word_is_what_the_quiet_is_timed_from(self):
        out = self._quiet([self._seg(' hello', 1.0, 0.1), self._seg(' there', 5.5, 0.1)], 6.0)
        self.assertEqual(out[wt.QUIET_AFTER_WORDS], 0.5)


class NothingDropsTheTextAfterTheDecode(unittest.TestCase):

    def test_nothing_of_ours_drops_the_decodes_text_afterwards(self):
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
