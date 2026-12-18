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
model's kept words with their times.  The cut falls in the longest quiet
the model heard (the quiet before the first word counts, the quiet after
the last means no cut), one pause before the next word; what comes after
the cut is carried in front of the next utterance and decoded with it.
One rule, no segment boundary, no new constant.  With no word times (an
engine that gives none) the cut stays at the ceiling, as before.

Nothing is dropped (rv_36c0 F1 on f97fe325a): the "quiet" is quiet only to
the recogniser, and may hold a child's sounds it wrote no words for.  The
final's audio is everything before the cut, the carry everything after,
so every byte reaches the phonetic model, the voice window and the learner
exactly once (owner 11-29: "nothing shd be missed neither by phonetic
model nor by whisper").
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
    FINAL, RATE, ROOM, SOFT, VOICE, _Socket, _audio, _serve)
from tests.unit.test_the_model_decides_what_is_speech import _Model, _segment  # noqa: E402
from tests.unit.module_swap import swap_modules

FRAME_BYTES = 4096 * 2
LEVEL = {'word': VOICE, 'sound': SOFT, 'room': ROOM}


def _speech(layout):
    """PCM for a list of (seconds, 'room' | 'sound' | 'word') pieces; a
    'sound' is louder than the room and is a word only to a model that
    keeps words that soft (TheRealAnswerPath, word_level)."""
    return b''.join(_audio(s, LEVEL[kind]) for s, kind in layout)


def _frames_of(pcm):
    return [pcm[i:i + FRAME_BYTES] for i in range(0, len(pcm), FRAME_BYTES)]


def _wordy_model(final_pcms=None, times=True):
    """A stand-in decode that hears like a model: each run of voice is one
    word, named by its place in this buffer; a final empties the buffer it
    was handed, as the real one does, and leaves the kept words with their
    times where the real decode leaves them (_decode_timing)."""
    def _transcribe(buf, keep_buffer=False, language=None, kind='final', languages=None):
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
            # The voice window is handed each final on an executor thread
            # nobody waits for; give the last hand-off its moment.
            import time
            for _ in range(100):
                if len(heard) >= 2:
                    break
                time.sleep(0.02)
        self.assertEqual(len(heard), 2)
        self.assertLess(heard[0], wt.STREAM_MAX_BUFFER_BYTES)
        # The quiet between the sentences is shorter than two pauses, so the
        # cut splits it down the middle: every byte is heard exactly once and
        # none is dropped (each sentence keeps the quiet a pause final would).
        self.assertEqual(sum(heard), total)


class TheRuleItself(unittest.TestCase):

    # (where the carry starts, words sent).  The final is everything before
    # that point and the carry everything after it: nothing is dropped,
    # because the quiet is quiet only to the recogniser (rv_36c0 F1).  The
    # carry starts the way an utterance after a pause starts, one pause
    # (STREAM_PAUSE_SECONDS) before its first word, or half the quiet if
    # that is shorter.  Carried from the next word's own time, the
    # recogniser read 15 of 20 real recordings right, one pause before it
    # 16/20 (design_1130/cut_truth_result.json); halving a long room
    # instead carried it again and again (review rv_85b8 N1).

    def test_a_quiet_shorter_than_two_pauses_is_split_down_the_middle(self):
        words = [[0.5, 1.0, ' a'], [1.1, 1.6, ' b'], [3.0, 3.5, ' c'], [3.6, 4.0, ' d']]
        self.assertEqual(wt._cut_at_longest_quiet(words, 4.2), (2.3, 2))

    def test_a_long_quiet_stays_with_the_final_but_one_pause(self):
        pause = wt.STREAM_PAUSE_SECONDS
        words = [[0.5, 1.0, ' a'], [4.0, 4.5, ' b']]
        self.assertEqual(wt._cut_at_longest_quiet(words, 5.0),
                         (round(4.0 - pause, 2), 1))

    def test_the_quiet_before_the_first_word_counts_and_the_carry_keeps_one_pause(self):
        pause = wt.STREAM_PAUSE_SECONDS
        words = [[58.5, 59.3, ' a'], [59.5, 60.0, ' b']]
        self.assertEqual(wt._cut_at_longest_quiet(words, 60.2),
                         (round(58.5 - pause, 2), 0))

    def test_audio_carried_once_is_never_carried_again(self):
        words = [[0.0, 1.0, ' a'], [1.2, 2.0, ' b'], [2.5, 3.0, ' c'], [3.05, 4.0, ' d']]
        self.assertEqual(wt._cut_at_longest_quiet(words, 4.0, not_before_s=1.5),
                         (2.25, 2))
        self.assertIsNone(wt._cut_at_longest_quiet(words, 4.0, not_before_s=3.5))

    def test_the_carry_never_starts_inside_audio_already_carried(self):
        # The longest quiet runs from 1.0 into the carried-in audio's end at
        # 3.5: its pause before the word would reach back into audio already
        # carried once, so the carry starts where that audio ended.
        words = [[0.0, 1.0, ' a'], [4.0, 5.0, ' b'], [5.1, 6.0, ' c']]
        self.assertEqual(wt._cut_at_longest_quiet(words, 6.0, not_before_s=3.5),
                         (3.5, 1))

    def test_the_longest_quiet_after_the_last_word_means_no_cut(self):
        words = [[0.2, 1.0, ' a'], [1.1, 2.0, ' b']]
        self.assertIsNone(wt._cut_at_longest_quiet(words, 5.0))

    def test_no_words_or_no_quiet_means_no_cut(self):
        self.assertIsNone(wt._cut_at_longest_quiet([], 60.0))
        self.assertIsNone(wt._cut_at_longest_quiet([[0.0, 30.0, ' a'], [30.0, 60.0, ' b']], 60.0))


class TheDecodeGivesItsKeptWords(unittest.TestCase):

    def _decode(self, segments, duration, closed='flush'):
        model = _Model(segments)
        model.transcribe = lambda source, **kw: (
            iter(segments), types.SimpleNamespace(language='en', duration=duration))
        with mock.patch.object(wt, '_decode_on_faster_whisper',
                               lambda size, decode: decode(model)), \
                mock.patch.object(wt, 'faster_whisper_model_size', lambda: 'small'):
            return json.loads(wt._faster_whisper_transcribe('clip.wav', closed=closed))

    def _seg(self, text, words, no_speech_prob, avg_logprob=-0.3):
        seg = _segment(text, no_speech_prob, avg_logprob)
        seg.words = [types.SimpleNamespace(start=s, end=e, word=w) for s, e, w in words]
        seg.end = words[-1][1]
        return seg

    def test_the_words_of_every_segment_with_text_but_a_looped_one(self):
        # Owner 2026-12-17: every decoded word is kept, so the words of a
        # segment Whisper scored at no_speech 0.9 are among the kept words
        # (from 12-04 until then they were not).  A looped segment's words
        # are still not kept.
        looped = self._seg(' la la la', [(5.2, 5.4, ' la'), (5.5, 5.7, ' la')], 0.1)
        looped.compression_ratio = 6.0
        out = self._decode([self._seg(' hello there', [(0.2, 0.6, ' hello'), (0.7, 1.0, ' there')], 0.1),
                            self._seg(' Thank you.', [(4.0, 4.5, ' Thank'), (4.5, 5.0, ' you.')],
                                      0.9),
                            looped], 6.0)
        self.assertEqual(out[wt.KEPT_WORDS], [[0.2, 0.6, ' hello'], [0.7, 1.0, ' there'],
                                              [4.0, 4.5, ' Thank'], [4.5, 5.0, ' you.']])

    def test_every_stream_final_gets_them_and_nothing_else_does(self):
        # rv_85b8 N2: every answer with text carried them, so the agents'
        # whisper tool handed them to the model (147 -> 654 bytes for 25
        # words).  An interim and the upload route still get none; every
        # stream final does since 12-02, for the speech labels to keep its
        # words (whisper_tool _HeardSpeech).
        seg = self._seg(' hello there', [(0.2, 0.6, ' hello'), (0.7, 1.0, ' there')], 0.1)
        for closed in (False, 'upload'):
            self.assertNotIn(wt.KEPT_WORDS, self._decode([seg], 6.0, closed=closed), closed)
        for closed in ('pause', 'client', 'flush'):
            self.assertIn(wt.KEPT_WORDS, self._decode([seg], 6.0, closed=closed), closed)

    def test_no_kept_words_means_no_word_list(self):
        seg = self._seg(' Thank you.', [(4.0, 4.5, ' Thank')], 0.1)
        seg.words = []          # the decode gave no word times
        out = self._decode([seg], 6.0)
        self.assertNotIn(wt.KEPT_WORDS, out)


class TheRealAnswerPath(unittest.TestCase):
    """Through the real worker answer (_stt_call answered in this process
    by the worker's own handler, _transcribe_impl, _faster_whisper_transcribe
    and the reader in _transcribe_buffer), with a model that reads the WAV
    it is given and takes a little while, so audio keeps arriving while the
    ceiling's decode runs (rv_85b8 m1: the first tests replaced that reader
    and handed over all audio before any decode answered)."""

    def _run(self, layout, path='/', word_level=200, phones=False):
        # ``word_level``: the softest sound the stand-in recogniser writes a
        # word for.  ``phones``: whether the person's agent works on speech,
        # so a final with no words still goes to the phonetic model and the
        # voice window (_phones_wanted; fixed here, never read off the
        # machine that runs the test).
        decodes = []

        class _Reading:
            def transcribe(self, source, **kw):
                import time
                import wave
                with wave.open(source, 'rb') as w:
                    data = w.readframes(w.getnframes())
                pcm = array.array('h')
                pcm.frombytes(data[:len(data) - (len(data) % 2)])
                words, start = [], None
                for i, v in enumerate(pcm):
                    if abs(v) >= word_level and start is None:
                        start = i
                    elif abs(v) < word_level and start is not None:
                        words.append((start / RATE, i / RATE))
                        start = None
                if start is not None:
                    words.append((start / RATE, len(pcm) / RATE))
                time.sleep(0.05)
                segs = []
                if words:
                    seg = _segment(' ' + ' '.join('w' for _ in words), 0.1)
                    seg.words = [types.SimpleNamespace(start=s, end=e, word=' w')
                                 for s, e in words]
                    seg.end = words[-1][1]
                    segs.append(seg)
                decodes.append((len(pcm) / RATE, words[0][0] if words else None))
                return iter(segs), types.SimpleNamespace(language='en',
                                                         duration=len(pcm) / RATE)

        model = _Reading()
        socket = _Paced([*_frames_of(_speech(layout)), FINAL], path=path)
        heard = []
        # Language is not this test's subject, and its stand-in model has no
        # language head: the window is decoded with no language set, as before
        # language narrowing (rv_L2 T1).
        with swap_modules({'faster_whisper': types.ModuleType('faster_whisper')}), \
                mock.patch.object(wt, '_narrowing_languages', lambda person, language=None: None), \
                mock.patch.object(wt, '_stt_worker_cannot_start', 'test'), \
                mock.patch.object(wt, '_stt_worker_size', 'small'), \
                mock.patch.object(wt, '_decode_on_faster_whisper',
                                  lambda size, decode: decode(model)), \
                mock.patch.object(wt, '_maybe_ingest_audio_sensor'), \
                mock.patch.object(wt, '_phones_wanted', lambda user_id: phones), \
                mock.patch.object(wt, '_hear_voice',
                                  lambda user_id, pcm, words: heard.append((len(pcm), words))):
            _serve(socket)
            # Each final's audio is handed over on an executor thread nobody
            # waits for; give the last hand-off its moment.
            import time
            time.sleep(0.2)
        return socket, decodes, heard

    def test_a_quiet_room_then_unbroken_talk_is_not_decoded_over_and_over(self):
        # rv_85b8 N1: the room's quiet was halved at every ceiling; one 95 s
        # stream took 11 decodes of 60-75 s.
        layout = [(30.0, 'room'), *_words(120, 0.5, 0.04)]
        socket, decodes, _ = self._run(layout)
        long_decodes = [d for d, _ in decodes if d >= 30.0]
        self.assertLessEqual(len(long_decodes), 3, decodes)
        self.assertEqual(sum(len(f.split()) for f in socket.finals()), 120)

    def test_a_long_gap_carries_one_pause_into_the_next_utterance(self):
        layout = [(0.5, 'room'), *_words(50, 0.5, 0.1), (10.0, 'room'),
                  *_words(40, 0.5, 0.1), (0.3, 'room')]
        socket, decodes, _ = self._run(layout)
        self.assertEqual([len(f.split()) for f in socket.finals()], [50, 40])
        last_leading = [lead for d, lead in decodes if d >= 20.0][-1]
        # One pause of the 10 s gap leads the next utterance (frame rounding
        # aside), the way a pause final's next utterance would start.
        self.assertAlmostEqual(last_leading, wt.STREAM_PAUSE_SECONDS, delta=0.05, msg=decodes)

    def test_a_long_quiet_inside_the_carried_front_is_never_the_cut(self):
        # hartos-57: the second ceiling's buffer starts with audio carried
        # from the first, and that front holds the longest quiet (3 s) while
        # the new talk after it is unbroken.  Cutting in the carried front
        # would send words twice or lose the ones between that quiet and the
        # front's end; the cut is chosen after the front, so every word ends
        # up in exactly one final.  The talk runs long enough for that
        # second ceiling to happen (rv_36c0 F2: with 60 words it never did,
        # and the test guarded nothing).
        layout = [(0.5, 'room'), *_words(40, 0.5, 0.1), (6.0, 'room'),
                  *_words(20, 0.5, 0.1), (3.0, 'room'),
                  *_words(120, 0.5, 0.04), (0.3, 'room')]
        cuts = []
        real_cut = wt._cut_at_longest_quiet

        def _cut(words, duration_s, not_before_s=0.0):
            cut = real_cut(words, duration_s, not_before_s=not_before_s)
            cuts.append((not_before_s, cut))
            return cut
        with mock.patch.object(wt, '_cut_at_longest_quiet', _cut):
            socket, _, _ = self._run(layout)
        fronted = [(nb, cut) for nb, cut in cuts if nb > 0]
        self.assertTrue(fronted, 'no ceiling with a carried front: %s' % cuts)
        for nb, cut in fronted:
            self.assertIsNotNone(cut, cuts)
            self.assertGreaterEqual(cut[0], nb, cuts)
        counts = [len(f.split()) for f in socket.finals()]
        self.assertEqual(sum(counts), 180, counts)
        self.assertEqual(counts[0], 40, counts)
        self.assertGreater(counts[1], 20, counts)

    def test_only_one_pause_of_the_room_before_a_sentence_reaches_its_final(self):
        layout = [(58.5, 'room'), *_words(3, 0.8, 0.2), (1.0, 'room')]
        socket, _, heard = self._run(layout, path='/?user_id=42')
        self.assertEqual(socket.finals(), ['w w w'])
        # The sentence (3 x 0.8 s words, 2 x 0.2 s gaps) with a pause of room
        # before it and the pause that ended it after: never half the room.
        words_s = 3 * 0.8 + 2 * 0.2
        bound = len(_audio(words_s + 2 * wt.STREAM_PAUSE_SECONDS + 0.1, ROOM))
        said = [n for n, words in heard if words]
        self.assertEqual(len(said), 1, heard)
        self.assertLessEqual(said[0], bound, heard)

    def test_sounds_the_recogniser_wrote_no_words_for_are_never_dropped(self):
        # rv_36c0 F1 (probe_f97_babble_dbg): a child's sounds with no words
        # for most of a minute, then anyone speaks across the ceiling.  No
        # interim words means no pause final, so the buffer runs to the
        # ceiling, and the longest "quiet" the recogniser heard is the
        # babble.  f97fe325a kept one pause of it and dropped 56.6 s.  Every
        # byte now reaches the phonetic model and the voice window once: the
        # babble as a final with no words, the sentence as its own final.
        layout = [(0.5, 'room')]
        for _ in range(83):
            layout += [(0.4, 'sound'), (0.3, 'room')]
        layout += [*_words(3, 0.8, 0.2), (1.0, 'room')]
        total = len(_speech(layout))
        socket, _, heard = self._run(layout, path='/?user_id=42',
                                     word_level=VOICE, phones=True)
        self.assertEqual(socket.finals(), ['w w w'])
        self.assertEqual(sum(n for n, _ in heard), total, heard)
        # The babble went downstream as what it is, sounds with no words,
        # all of it but the pause that leads the sentence.
        babble_end_s = 0.5 + 83 * 0.7
        unsaid = [n for n, words in heard if not words]
        self.assertGreaterEqual(
            max(unsaid), len(_audio(babble_end_s - wt.STREAM_PAUSE_SECONDS - 0.05, ROOM)), heard)


class _Paced(_Socket):
    def __aiter__(self):
        import asyncio

        async def _gen():
            for m in self._messages:
                await asyncio.sleep(0.003)
                self.consumed += 1
                yield m
        return _gen()


if __name__ == '__main__':
    unittest.main()
