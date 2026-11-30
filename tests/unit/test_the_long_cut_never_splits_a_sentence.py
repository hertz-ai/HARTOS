"""The 60 s ceiling is a backstop that never cuts a word, and the pause the
model heard decides where it falls.

Owner, 2026-11-30, asked whether the 60 s cut may wait for the words to stop:
"what is this we have auto pause based on pause duration built isnt?".  So
the pause decides; 60 s (his number) only bounds the buffer.  Until this
fix the stream finalized the whole buffer the moment it reached 60 s,
wherever that fell (review rv_36c0 F8: 58.5 s of room and then a 3 s
sentence came out as two turns, the sentence cut 1.5 s in).

The rule (design F8, reviewed by hartos-91 the same evening): at the
ceiling the final decode already covers the whole buffer and gives the
model's kept words with their times.  The cut falls in the middle of the
longest quiet the model heard (the quiet before the first word counts, the
quiet after the last means no cut); what comes after the cut is carried in
front of the next utterance and decoded with it.  One rule, no segment
boundary, no new constant.  With no word times (an engine that gives none)
the cut stays at the ceiling, as before.  Everything downstream of the
final (the voice window, the learner) hears only the final's own audio, so
carried audio is heard once.
"""
import array
import json
import os
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from integrations.service_tools import whisper_tool as wt  # noqa: E402
from tests.unit.test_the_desktop_mic_stream_stays_alive import (  # noqa: E402
    FINAL, RATE, ROOM, VOICE, _Socket, _audio, _serve)
from tests.unit.test_the_model_decides_what_is_speech import _Model, _segment  # noqa: E402

FRAME_BYTES = 4096 * 2


def _speech(layout):
    """PCM for a list of (seconds, 'room' | 'word') pieces."""
    return b''.join(_audio(s, VOICE if kind == 'word' else ROOM) for s, kind in layout)


def _frames_of(pcm):
    return [pcm[i:i + FRAME_BYTES] for i in range(0, len(pcm), FRAME_BYTES)]


def _wordy_model(final_pcms=None, times=True):
    """A stand-in decode that hears like a model: each run of voice is one
    word, named by its place in this buffer; a final empties the buffer it
    was handed, as the real one does, and leaves the kept words with their
    times where the real decode leaves them (_decode_timing)."""
    def _transcribe(buf, keep_buffer=False, language=None, kind='final'):
        data = buf.getvalue()
        if not keep_buffer:
            buf.seek(0)
            buf.truncate(0)
        if keep_buffer:
            return ('', 'en')
        if final_pcms is not None:
            final_pcms.append(len(data))
        pcm = array.array('h')
        pcm.frombytes(data[:len(data) - (len(data) % 2)])
        words, start = [], None
        for i, v in enumerate(pcm):
            if abs(v) >= 200 and start is None:
                start = i
            elif abs(v) < 200 and start is not None:
                words.append([start / RATE, i / RATE, ' w%d' % len(words)])
                start = None
        if start is not None:
            words.append([start / RATE, len(pcm) / RATE, ' w%d' % len(words)])
        if times:
            wt._decode_timing.kept_words = words
        return (''.join(w[2] for w in words).strip(), 'en')
    return _transcribe


def _speak(layout, model, path='/'):
    socket = _Socket([*_frames_of(_speech(layout)), FINAL], path=path)
    with mock.patch.object(wt, '_transcribe_buffer', model), \
            mock.patch.object(wt, '_maybe_ingest_audio_sensor'):
        _serve(socket)
    return socket


def _words(n, word_s, gap_s):
    out = []
    for i in range(n):
        out.append((word_s, 'word'))
        if i < n - 1:
            out.append((gap_s, 'room'))
    return out


class TheCutFallsInTheLongestQuiet(unittest.TestCase):

    def test_room_then_a_sentence_across_the_ceiling_is_one_turn(self):
        # rv_36c0 F8: 58.5 s of room and then the sentence.
        layout = [(58.5, 'room'), *_words(3, 0.8, 0.2), (1.0, 'room')]
        socket = _speak(layout, _wordy_model())
        self.assertEqual(socket.finals(), ['w0 w1 w2'])

    def test_two_sentences_across_the_ceiling_split_between_them(self):
        a = _words(83, 0.5, 0.1)          # 0.5 .. 50.3 s
        b = _words(32, 0.5, 0.1)          # 51.5 .. 70.7 s
        layout = [(0.5, 'room'), *a, (1.2, 'room'), *b, (0.5, 'room')]
        socket = _speak(layout, _wordy_model())
        finals = socket.finals()
        self.assertEqual([len(f.split()) for f in finals], [83, 32])

    def test_one_long_sentence_is_never_cut_inside_a_word(self):
        before = _words(70, 0.5, 0.1)     # 0.2 .. 42.1 s
        after = _words(40, 0.5, 0.1)      # 42.4 .. 66.3 s
        layout = [(0.2, 'room'), *before, (0.3, 'room'), *after, (0.5, 'room')]
        socket = _speak(layout, _wordy_model())
        finals = socket.finals()
        self.assertEqual(sum(len(f.split()) for f in finals), 110,
                         'a word was cut in two: %s' % [len(f.split()) for f in finals])
        self.assertEqual(len(finals[0].split()), 70)

    def test_without_word_times_the_cut_stays_at_the_ceiling(self):
        sizes = []
        layout = [(0.5, 'room'), *_words(110, 0.5, 0.1), (0.5, 'room')]
        _speak(layout, _wordy_model(final_pcms=sizes, times=False))
        self.assertGreaterEqual(sizes[0], wt.STREAM_MAX_BUFFER_BYTES)
        self.assertEqual(len(sizes), 2)


class EverythingAfterTheFinalHearsItsOwnAudio(unittest.TestCase):
    # hartos-91 on F8: with a carry, the carried sentence would otherwise
    # reach the voice window and the learner twice.

    def test_the_voice_window_hears_each_byte_once_and_the_first_final_only_its_own(self):
        heard = []
        a = _words(83, 0.5, 0.1)
        b = _words(32, 0.5, 0.1)
        layout = [(0.5, 'room'), *a, (1.2, 'room'), *b, (0.5, 'room')]
        total = len(_speech(layout))
        with mock.patch.object(wt, '_hear_voice',
                               lambda user_id, pcm, words: heard.append(len(pcm))):
            _speak(layout, _wordy_model(), path='/?user_id=42')
        self.assertEqual(len(heard), 2)
        self.assertLess(heard[0], wt.STREAM_MAX_BUFFER_BYTES)
        self.assertEqual(sum(heard), total)


class TheRuleItself(unittest.TestCase):

    def test_the_cut_is_the_middle_of_the_longest_quiet_between_words(self):
        words = [[0.5, 1.0, ' a'], [1.1, 1.6, ' b'], [3.0, 3.5, ' c'], [3.6, 4.0, ' d']]
        self.assertEqual(wt._cut_at_longest_quiet(words, 4.2), (2.3, 2))

    def test_the_quiet_before_the_first_word_counts(self):
        words = [[58.5, 59.3, ' a'], [59.5, 60.0, ' b']]
        self.assertEqual(wt._cut_at_longest_quiet(words, 60.2), (29.25, 0))

    def test_the_longest_quiet_after_the_last_word_means_no_cut(self):
        words = [[0.2, 1.0, ' a'], [1.1, 2.0, ' b']]
        self.assertIsNone(wt._cut_at_longest_quiet(words, 5.0))

    def test_no_words_or_no_quiet_means_no_cut(self):
        self.assertIsNone(wt._cut_at_longest_quiet([], 60.0))
        self.assertIsNone(wt._cut_at_longest_quiet([[0.0, 30.0, ' a'], [30.0, 60.0, ' b']], 60.0))


class TheDecodeGivesItsKeptWords(unittest.TestCase):

    def _decode(self, segments, duration):
        model = _Model(segments)
        model.transcribe = lambda source, **kw: (
            iter(segments), types.SimpleNamespace(language='en', duration=duration))
        with mock.patch.object(wt, '_decode_on_faster_whisper',
                               lambda size, decode: decode(model)), \
                mock.patch.object(wt, 'faster_whisper_model_size', lambda: 'small'):
            return json.loads(wt._faster_whisper_transcribe('clip.wav'))

    def _seg(self, text, words, no_speech_prob, avg_logprob=-0.3):
        seg = _segment(text, no_speech_prob, avg_logprob)
        seg.words = [types.SimpleNamespace(start=s, end=e, word=w) for s, e, w in words]
        seg.end = words[-1][1]
        return seg

    def test_only_words_of_segments_the_model_kept(self):
        out = self._decode([self._seg(' hello there', [(0.2, 0.6, ' hello'), (0.7, 1.0, ' there')], 0.1),
                            self._seg(' Thank you.', [(4.0, 4.5, ' Thank'), (4.5, 5.0, ' you.')],
                                      0.9, avg_logprob=-1.4)], 6.0)
        self.assertEqual(out[wt.KEPT_WORDS], [[0.2, 0.6, ' hello'], [0.7, 1.0, ' there']])

    def test_no_kept_words_means_no_word_list(self):
        out = self._decode([self._seg(' Thank you.', [(4.0, 4.5, ' Thank')], 0.9,
                                      avg_logprob=-1.4)], 6.0)
        self.assertNotIn(wt.KEPT_WORDS, out)


if __name__ == '__main__':
    unittest.main()
