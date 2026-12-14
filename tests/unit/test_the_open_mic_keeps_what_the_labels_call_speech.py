"""The open mic keeps what the speech labels call speech (design D10 v4, A).

What broke (triage D10, 12-01): 349 decodes of a full 60 s of room sound, each
"Detected language 'jw'"; 0 finals for 28 of 30 stream-rerun clips, because
each of those flushes held the one-at-a-time speech worker a median 21.3 s.
Owner 2026-12-01: "we added NeMo for exactly this and benchmarked".

The rules, through the real stream handler with a socket that hands over
microphone frames (0.256 s each) and a scripted speech_in that hears like the
model (a span wherever a window holds a voice):
  * every second of audio received, the last 4 s are labelled fresh, ending
    exactly on the second;
  * a 0.05 s piece of the buffer is cut only when it is older than 5 s and 3
    or more answered windows called it silent; a piece left with fewer
    answers (skipped ticks) gets a catch-up window, so the cut never stalls;
  * the stream's first second is judged by the labels like every other
    second (C2, pipeline plan 12-03): room in it is cut and never decoded,
    and a first word the labels hear is kept;
  * while the labels act an interim is decoded only once the buffer holds
    speech they labelled, one at a time, the next as soon as the one before
    it is done; the turn is one whole decode at the labelled pause;
  * a labelled pause of STREAM_PAUSE_SECONDS ends the utterance;
  * an answer is placed by its own window's time, and acts on nothing once
    the utterance it was asked for has ended;
  * a stream with no labels behaves as it did before them.
"""
import asyncio
import base64
import os
import sys
import threading
import time
import unittest
from unittest import mock

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from integrations.audio import speaker_turns  # noqa: E402
from integrations.service_tools import whisper_tool as wt  # noqa: E402
from tests.unit.test_the_desktop_mic_stream_stays_alive import (  # noqa: E402
    CONTINUOUS, FINAL, RATE, ROOM, SAID, VOICE, _audio, _frames, _serve, _Socket)

FRAME_BYTES = 4096 * 2
LINE = 200          # the stand-ins' voice line: a sample at or over it is a voice


def _frames_of(pcm):
    return [pcm[i:i + FRAME_BYTES] for i in range(0, len(pcm), FRAME_BYTES)]


def _marked_room(seconds):
    """Room sound under the voice line whose samples say where they are: the
    second they belong to (0..97), plus 100 on each second's first and last
    sample, so a window shows which seconds it starts and ends on."""
    i = np.arange(int(seconds * RATE))
    edge = (i % RATE == 0) | (i % RATE == RATE - 1)
    return ((i // RATE) % 98 + np.where(edge, 100, 0)).astype('<i2').tobytes()


def _grid_end(x):
    """The second a window ends on, or None when it does not end on one."""
    if len(x) and x[0] >= 100 and x[-1] >= 100:
        return int(x[-1]) - 100 + 1
    return None


def _loud(data):
    x = np.frombuffer(data[:len(data) - len(data) % 2], dtype='<i2').astype(np.int32)
    return np.flatnonzero(np.abs(x) >= LINE)


def _labeller(windows=None, answer=None):
    """A stand-in for speaker_turns.speech_in that hears like the model: one
    span per run of voice, in seconds from the window's first sample.
    ``windows`` collects each window's samples; ``answer(x, spans)`` may change
    one window's answer (None: no answer for it)."""
    def _speech_in(pcm):
        x = np.frombuffer(pcm[:len(pcm) - len(pcm) % 2], dtype='<i2')
        loud = (np.abs(x.astype(np.int32)) >= LINE).astype(np.int8)
        edges = np.flatnonzero(np.diff(np.concatenate(([0], loud, [0]))))
        spans = [(s / RATE, e / RATE) for s, e in zip(edges[::2], edges[1::2])]
        if windows is not None:
            windows.append(x)
        return answer(x, spans) if answer is not None else spans
    return _speech_in


def _transcriber(decodes, interim_text=None):
    """A stand-in decode that hears like a model and records every decode as
    (the final's kind or 'interim', its audio): words where a voice is, and
    how long ago its last word ended.  A final's words carry their times, as
    the worker's do (_transcribe_final), so the speech labels' keep rule
    hears every final here (rv_stt2 F1: without them it never ran)."""
    def _transcribe(buf, keep_buffer=False, language=None, kind='final', languages=None):
        data = buf.getvalue()
        loud = _loud(data)
        decodes.append(('interim' if keep_buffer else kind, data))
        if keep_buffer:
            wt._decode_timing.quiet_s = (
                None if not len(loud) else (len(data) // 2 - 1 - loud[-1]) / float(RATE))
            if interim_text is not None:
                return (interim_text, 'en')
            return ('hel' if len(loud) else '', 'en')
        if not len(loud):
            return ('', 'en')
        wt._decode_timing.kept_words = [
            [loud[0] / float(RATE), (loud[-1] + 1) / float(RATE), ' ' + SAID]]
        return (SAID, 'en')
    return _transcribe


class _Mic(_Socket):
    """Frames spaced out as a microphone's are (shortened), so a label answer
    arrives between frames; ``after[i]`` runs once message ``i`` was read."""

    def __init__(self, messages, path='/', after=None):
        super().__init__(messages, path=path)
        self.after = after or {}

    def __aiter__(self):
        async def _gen():
            for i, m in enumerate(self._messages):
                await asyncio.sleep(0.01)
                self.consumed += 1
                yield m
                if i in self.after:
                    self.after[i]()
        return _gen()


def _serve_labelled(socket, speech_in, transcribe, ready=True, asked=None, check=None):
    def _ready():
        if asked is not None:
            asked.append(1)
        return ready
    with mock.patch.object(speaker_turns, 'labels_ready', check or _ready, create=True), \
            mock.patch.object(speaker_turns, 'speech_in', speech_in, create=True), \
            mock.patch.object(wt, '_transcribe_buffer', transcribe), \
            mock.patch.object(wt, '_maybe_ingest_audio_sensor'):
        _serve(socket)
    return socket


def _seconds(name):
    return getattr(speaker_turns, name)


def _kept_bound_bytes():
    """What the open buffer may hold in a room: the 5 s (one window and one
    step) no piece is cut before, up to two steps more between answers, and
    one step of slack."""
    step, window = _seconds('LABEL_STEP_SECONDS'), _seconds('LABEL_WINDOW_SECONDS')
    return int((step + window + step + 2 * step) * RATE) * 2


class TheRoomIsNeverDecoded(unittest.TestCase):

    def test_ninety_seconds_of_room_give_no_flush_and_no_decode(self):
        # C2: the stream's first second is room the labels call silent like
        # the rest, so nothing of it goes to Whisper.
        decodes, asked = [], []
        socket = _serve_labelled(_Mic([CONTINUOUS, *_frames(90.0, ROOM)]), _labeller(),
                                 _transcriber(decodes), asked=asked)
        self.assertEqual([(k, len(d)) for k, d in decodes], [])
        self.assertEqual(socket.sent, [])
        self.assertEqual(len(asked), 1, 'the check runs once per stream')

    def test_the_room_the_page_ends_holds_only_a_few_seconds(self):
        decodes = []
        _serve_labelled(_Mic([CONTINUOUS, *_frames(90.0, ROOM), FINAL]), _labeller(),
                        _transcriber(decodes))
        self.assertEqual([k for k, _ in decodes], ['client'])
        self.assertLessEqual(len(decodes[-1][1]), _kept_bound_bytes())

    def test_a_push_to_talk_stream_asks_for_no_labels(self):
        decodes, asked, windows = [], [], []
        _serve_labelled(_Mic([*_frames(3.0, VOICE), FINAL]), _labeller(windows),
                        _transcriber(decodes), asked=asked)
        self.assertEqual((asked, windows), ([], []))
        self.assertIn('client', [k for k, _ in decodes])


class SpeechThenALabelledPause(unittest.TestCase):

    def test_one_final_with_the_speech_and_the_room_in_front_of_it(self):
        decodes = []
        socket = _serve_labelled(
            _Mic([CONTINUOUS, *_frames(20.0, ROOM), *_frames(2.0, VOICE), *_frames(3.0, ROOM)]),
            _labeller(), _transcriber(decodes))
        self.assertEqual(socket.finals(), [SAID])
        self.assertEqual(socket.ends(), [])
        finals = [d for k, d in decodes if k != 'interim']
        # The speech's final only: the room in front of the first window and
        # a step, the stream's first second with it, is cut undecoded (C2).
        self.assertEqual([k for k, _ in decodes if k != 'interim'], ['pause'])
        loud = _loud(finals[-1])
        self.assertEqual(len(loud), int(2.0 * RATE), 'the speech was cut')
        self.assertLess(loud[0], int(20.0 * RATE), 'the 20 s of room in front was never cut')
        # Room in front of the speech: nothing younger than one window and one
        # step is cut, so at least one window of it is kept (design v3 MUST 2).
        self.assertGreaterEqual(loud[0], int(_seconds('LABEL_WINDOW_SECONDS') * RATE))
        # And the pause that ended it.
        self.assertGreaterEqual(len(finals[-1]) // 2 - 1 - loud[-1],
                                int(wt.STREAM_PAUSE_SECONDS * RATE) - 1)

    def test_while_the_labels_decide_the_speech_gets_one_final_at_its_pause(self):
        # Live 2026-12-12, build #43, the owner at the open mic: 233 Whisper
        # decodes for 78 finals.  The interim tick ran on every second the mic
        # sent, room or speech; interims took two of every three decodes, each
        # final waited behind the one that was running (5 to 29 s), and the
        # chat model beside them on the GPU fell to a fifth of its speed.  The
        # owner: "when it hears an audio for the last time fully it properly
        # decodes in target lang".
        decodes = []
        socket = _serve_labelled(
            _Mic([CONTINUOUS, *_frames(20.0, ROOM), *_frames(6.0, VOICE), *_frames(3.0, ROOM)]),
            _labeller(), _transcriber(decodes))
        self.assertEqual(socket.finals(), [SAID])
        self.assertEqual([k for k, _ in decodes if k != 'interim'], ['pause'])
        self.assertEqual(len(_loud(decodes[-1][1])), int(6.0 * RATE), 'the speech was cut')

    def test_live_words_come_only_while_the_labels_hold_speech(self):
        # The owner 2026-12-12: "i want how android wrks now".  The phone sends
        # audio only inside an utterance, so its live words are decoded while
        # the person speaks and at no other time.  On the open mic the labels
        # say when that is: an interim is decoded once the buffer holds speech
        # they labelled, never on room alone, and the final stays the one
        # whole decode at the labelled pause.
        decodes = []
        socket = _serve_labelled(
            _Mic([CONTINUOUS, *_frames(20.0, ROOM), *_frames(6.0, VOICE), *_frames(3.0, ROOM)]),
            _labeller(), _transcriber(decodes))
        kinds = [k for k, _ in decodes]
        self.assertIn('interim', kinds, 'no live words while the person spoke')
        self.assertEqual(kinds[-1], 'pause', 'the final is the last decode')
        self.assertEqual([k for k in kinds if k != 'interim'], ['pause'])
        for kind, audio in decodes:
            if kind == 'interim':
                self.assertTrue(len(_loud(audio)), 'an interim decoded room alone')
        self.assertEqual(socket.finals(), [SAID])

    def test_the_next_interim_starts_when_the_slow_one_is_done(self):
        # The owner 2026-12-14: "spacing shd not be always , we just queue and
        # prioritise the segment cancelling old when final segment arrives".
        # c9eb2fc0b followed an interim that took N seconds of the person's
        # speech with N seconds of none, to keep Whisper free for the final;
        # live it left a phone's 3.5 s utterance one live decode (08:46 IST,
        # build #49).  The final's place is kept by the order requests are
        # answered in (_DecodeTurns), so the next interim starts on the newest
        # window as soon as the one before it is done.
        room, voice = _frames(20.0, ROOM), _frames(14.0, VOICE)
        first_voice = 1 + len(room)                  # the message a voice starts at
        release_at = first_voice + int(6.0 * RATE * 2 / FRAME_BYTES)
        gate, starts = threading.Event(), []
        mic = _Mic([CONTINUOUS, *room, *voice, *_frames(3.0, ROOM)],
                   after={release_at: gate.set})
        plain = _transcriber([])

        def _transcribe(buf, keep_buffer=False, **kw):
            if keep_buffer:
                starts.append(mic.consumed)
                if len(starts) == 1:
                    gate.wait(5)
            return plain(buf, keep_buffer=keep_buffer, **kw)

        socket = _serve_labelled(mic, _labeller(), _transcribe)
        self.assertGreaterEqual(len(starts), 2, 'no interim after the slow one')
        cost = release_at - starts[0]                # messages the slow interim spanned
        self.assertGreater(cost, 0)
        self.assertLess(starts[1] - release_at, cost - 1,
                        'the next interim waited out the slow one\'s cost')
        self.assertEqual(socket.finals(), [SAID])

    def test_an_interim_that_decides_the_pause_is_not_spaced_by_its_cost(self):
        # rv_c9eb F1: on an open mic whose labels do not act, the interim is
        # what hears the pause (_quiet_heard).  Spacing it by its cost made a
        # slow decoder miss the pause (the only final was the 60 s flush,
        # 23.5 s late, in 2 of 12 phases at 2.6 s a decode), so there the next
        # interim starts on the next second of audio, as before c9eb2fc0b.
        slow = 10                                     # messages one interim takes
        mic = _Mic([CONTINUOUS, *_frames(6.0, VOICE), *_frames(12.0, ROOM)])
        plain, spans = _transcriber([]), []

        def _transcribe(buf, keep_buffer=False, **kw):
            if keep_buffer:
                start = mic.consumed
                until = time.monotonic() + 5
                while mic.consumed < start + slow and time.monotonic() < until:
                    time.sleep(0.002)
                spans.append((start, mic.consumed))
            return plain(buf, keep_buffer=keep_buffer, **kw)

        _serve_labelled(mic, _labeller(), _transcribe, ready=False)
        self.assertGreaterEqual(len(spans), 2, 'one interim only')
        for (_s, done), (start, _d) in zip(spans, spans[1:]):
            self.assertLess(start - done, slow,
                            'the pause detector waited out a decode\'s cost')


class SkippedTicksNeverStallTheCut(unittest.TestCase):

    def _run(self, skipped):
        windows, failed, decodes = [], [], []

        def _answer(x, spans):
            end = _grid_end(x)
            if end in skipped and end not in failed:
                failed.append(end)
                return None
            return spans

        # Longer than the 60 s ceiling: a cut that stalled would flush.
        _serve_labelled(_Mic([CONTINUOUS, *_frames_of(_marked_room(75.0)), FINAL]),
                        _labeller(windows, _answer), _transcriber(decodes))
        self.assertEqual(sorted(failed), sorted(skipped), 'the ticks were not skipped')
        kinds = [k for k, _ in decodes]
        self.assertNotIn('flush', kinds)
        self.assertEqual(kinds.count('client'), 1)
        page_end = [d for k, d in decodes if k == 'client'][0]
        self.assertLessEqual(len(page_end), _kept_bound_bytes())
        return windows

    def test_one_skipped_tick(self):
        self._run({20})

    def test_two_skipped_ticks_get_a_catch_up_window(self):
        windows = self._run({20, 21})
        catch_up = [x for x in windows if _grid_end(x) is None]
        self.assertTrue(catch_up, 'no catch-up window was asked')
        window = int(_seconds('LABEL_WINDOW_SECONDS') * RATE)
        self.assertTrue(all(len(x) == window for x in catch_up))


class WindowsEndOnTheSecond(unittest.TestCase):

    def test_quarter_second_frames_give_windows_on_the_exact_second(self):
        windows = []
        # Half a second past the last window, so its answer is in before the end.
        _serve_labelled(_Mic([CONTINUOUS, *_frames_of(_marked_room(12.5))]),
                        _labeller(windows), _transcriber([]))
        self.assertEqual([_grid_end(x) for x in windows], list(range(1, 13)))
        window = int(_seconds('LABEL_WINDOW_SECONDS') * RATE)
        self.assertEqual([len(x) for x in windows],
                         [min(k * RATE, window) for k in range(1, 13)])


def _writes_words_for_any_sound(decodes):
    """A stand-in decode that writes words for any sound, as Whisper wrote
    "Thank you." for a first second of room on build #24, and records every
    decode as (the final's kind or 'interim', its audio)."""
    def _transcribe(buf, keep_buffer=False, language=None, kind='final', languages=None):
        data = buf.getvalue()
        decodes.append(('interim' if keep_buffer else kind, data))
        if keep_buffer:
            wt._decode_timing.quiet_s = None
            return ('Thank you.', 'en')
        wt._decode_timing.kept_words = [[0.0, len(data) / 2.0 / RATE, ' Thank you.']]
        return ('Thank you.', 'en')
    return _transcribe


class TheFirstSecondIsJudgedByTheLabels(unittest.TestCase):
    """C2 (pipeline plan 12-03): NeMo judges the stream's first second like
    every other.  Until C2 the first second went to Whisper on its own, at
    the first cut, and its words were sent as Whisper wrote them (rv_f99d F1,
    rv_stt2 F1): live on build #24 at 20:19:09 IST, server.log read "STT final
    (pause): start=0.00 end=1.00 decoded=2 sent=2 judged=no ... (sent
    unjudged)" (build #24's wording; C6 made it tail=no and "(no tail
    label)") and "Thank you." was dispatched as the person's turn.  What is
    measured about a word at the stream's first sample (the old miss there
    was 10 of 36, rv_36c0): with the union reading, speech running past the
    stream's first second is labelled after 1 s in 55 of 55 clips longer
    than 1 s (the default missed 5; n1_bench 12-02 skips clips of 1 s or
    less and does not score the first second), and on installed build #24
    (12-04 03:24Z, real time) the S_edge probe's child "ball" at sample 0
    was labelled: "STT final (pause): start=0.00 end=2.30 decoded=1 sent=1
    judged=yes voices=1"."""

    def test_room_in_the_first_second_sends_nothing(self):
        first = _audio(1.0, 150)            # under the voice line, but not the room
        decodes = []
        socket = _serve_labelled(
            _Mic([CONTINUOUS, *_frames_of(first), *_frames(15.0, ROOM)]),
            _labeller(), _writes_words_for_any_sound(decodes))
        self.assertEqual(socket.sent, [], 'words Whisper wrote for the room were sent')
        self.assertEqual(decodes, [], 'the first second of room went to Whisper')

    def test_a_first_word_the_labels_hear_is_kept(self):
        voice = _audio(0.6, VOICE)
        decodes = []
        socket = _serve_labelled(
            _Mic([CONTINUOUS, *_frames_of(voice), *_frames(15.0, ROOM)]),
            _labeller(), _transcriber(decodes))
        self.assertEqual(socket.finals(), [SAID])
        finals = [d for k, d in decodes if k != 'interim']
        self.assertEqual(len(finals), 1, [k for k, _ in decodes])
        self.assertEqual(finals[0][:len(voice)], voice, 'the first word was cut')

    def test_the_pages_end_decodes_the_newest_audio_whole(self):
        first = _audio(1.0, 150)
        rest = _audio(30.0, ROOM)
        decodes = []
        socket = _serve_labelled(
            _Mic([CONTINUOUS, *_frames_of(first), *_frames_of(rest), FINAL]),
            _labeller(), _transcriber(decodes))
        self.assertEqual([k for k, _ in decodes], ['client'])
        # Silently: only the end of the page's flush (S-flush).
        self.assertEqual(socket.sent, [{'flushed': True}],
                         'a decode with no words did not end silently')
        data = decodes[0][1]
        self.assertLess(len(data), len(rest), 'nothing was cut')
        # What the page's end decodes is the newest audio, whole: no gap.
        self.assertEqual(data, (first + rest)[-len(data):])


class SpeechAtTheStreamsFirstSample(unittest.TestCase):
    """rv_f99d F1, probed on f99df51ef: 0.6 s of voice at sample 0 that the
    labels missed was never decoded, because the first second waited for a
    final that a quiet open mic never gives.  rv_stt2 F1 then sent that
    second's words unjudged.  Since C2 the labels judge it: what no window
    labels is not sent, and the union reading is what hears a voice at a
    window's first sample (below)."""

    def test_a_word_no_window_labels_at_sample_zero_is_not_sent(self):
        def _misses_the_streams_start(x, spans):
            # Every window over the stream's first sample starts on it, and
            # here every one of them misses it.
            return [] if abs(int(x[0])) >= LINE else spans

        voice = _audio(0.6, VOICE)
        decodes = []
        socket = _serve_labelled(
            _Mic([CONTINUOUS, *_frames_of(voice), *_frames(15.0, ROOM)]),
            _labeller(answer=_misses_the_streams_start), _transcriber(decodes))
        self.assertEqual(socket.finals(), [])
        self.assertEqual([k for k, _ in decodes if k != 'interim'], [])

    def test_speech_from_sample_zero_past_the_first_second_loses_nothing(self):
        # rv_e036 N1: speech from the stream's first sample to 1.5 s, which
        # every window over it starts on.  The library's default reading
        # misses a run at a window's first sample (on the real model, 5 of
        # 55 such clips had nothing labelled after 1 s, n1_bench.py 12-02),
        # so on e036d33b2 the first second went to Whisper on its own and
        # rule 1 cut the rest.  The second, sensitive reading of the same
        # answer labels it (0 of 55), so none of it is cut.  (Until 12-02
        # this test's labels were stubbed on from 1.0 s, and it passed on the
        # code it was meant to catch: rv_e036 N2.)
        n = int(1.5 * RATE)
        idx = np.arange(n)
        word = ((1000 + idx) * np.where(idx % 2, 1, -1)).astype('<i2').tobytes()
        socket, decodes = _serve_through_the_label_op(
            _HearingRuntime(misses_window_start=True),
            [CONTINUOUS, *_frames_of(word), *_frames(12.0, ROOM)])
        # Each word sample says where it is (|value| - 1000).
        heard = set()
        for kind, data in decodes:
            if kind != 'interim':
                x = np.abs(np.frombuffer(data, dtype='<i2').astype(np.int32))
                heard.update((x[x >= 1000] - 1000).tolist())
        missing = sorted(set(range(n)) - heard)
        self.assertEqual(len(missing), 0, 'cut: %d samples, from %.3f s' % (
            len(missing), missing[0] / RATE if missing else 0))
        self.assertEqual(socket.finals(), [SAID])


class TheCheckRunsOffTheReadingThread(unittest.TestCase):

    def test_the_once_per_stream_check_never_runs_on_the_loop(self):
        # rv_f99d F3: the check hashes the runtime and the weights; on the
        # loop it would stop the stream reading frames.
        ran_on, reader = [], []

        def _check():
            ran_on.append(threading.get_ident())
            return False

        _serve_labelled(_Mic([CONTINUOUS, *_frames(2.0, ROOM)],
                             after={0: lambda: reader.append(threading.get_ident())}),
                        _labeller(), _transcriber([]), check=_check)
        self.assertEqual(len(ran_on), 1)
        self.assertNotEqual(ran_on[0], reader[0])


class ALateAnswer(unittest.TestCase):

    def test_an_answer_that_comes_after_the_page_ended_the_utterance_ends_nothing_after_it(self):
        # The voice ends on the 8th second; the window that ends there answers
        # only after the page has ended the utterance (the agent started
        # speaking).  Placed by its own window's time, its speech is before the
        # next utterance, so the room after the page's end is never decoded.
        room, voice = _frames(6.0, ROOM), _frames(2.0, VOICE)
        final_at = 1 + len(room) + len(voice)
        released = threading.Event()
        calls = []

        def _answer(x, spans):
            calls.append(1)
            if len(calls) == 8:
                released.wait(5.0)
            return spans

        decodes = []
        socket = _Mic([CONTINUOUS, *room, *voice, FINAL, *_frames(6.0, ROOM)],
                      after={final_at + 2: released.set})
        _serve_labelled(socket, _labeller(answer=_answer), _transcriber(decodes))
        kinds = [k for k, _ in decodes]
        self.assertIn('client', kinds)
        self.assertEqual(kinds[kinds.index('client') + 1:], [],
                         'the room after the page ended the utterance was decoded')
        self.assertEqual(socket.finals(), [SAID])
        self.assertGreaterEqual(len(calls), 8)


class ASlowLabel(unittest.TestCase):

    def test_reading_never_waits_on_a_slow_label(self):
        seen, calls = [], []
        box = []

        def _answer(x, spans):
            calls.append(1)
            if len(calls) == 3:
                before = box[0].consumed
                time.sleep(0.3)
                seen.append((before, box[0].consumed))
            return spans

        # Long enough that frames are still coming when the slow call returns.
        socket = _Mic([CONTINUOUS, *_frames(30.0, ROOM)])
        box.append(socket)
        _serve_labelled(socket, _labeller(answer=_answer), _transcriber([]))
        self.assertTrue(seen, 'no label was asked')
        before, after = seen[0]
        self.assertGreaterEqual(after - before, 5, 'the reader stopped while a label ran')
        # Counted late, not the end of the labels: they go on after it.
        self.assertGreater(len(calls), 4, 'no label was asked after the slow one')


class WordsShownForRoomEndOnThePage(unittest.TestCase):

    def test_a_cut_after_shown_words_sends_the_empty_final(self):
        # The first two windows get no answer, so interims run as before
        # labels and show the decode's words for the room; once three answered
        # windows call it silent it is cut, and the words come off the page.
        calls = []

        def _answer(x, spans):
            calls.append(1)
            return None if len(calls) <= 2 else spans

        socket = _serve_labelled(_Mic([CONTINUOUS, *_frames(12.0, ROOM)]),
                                 _labeller(answer=_answer),
                                 _transcriber([], interim_text='Thank you.'))
        shown = [i for i, m in enumerate(socket.sent)
                 if not m.get('is_final') and m.get('text') == 'Thank you.']
        self.assertTrue(shown, 'no words were shown')
        self.assertEqual(socket.finals(), [])
        ends = [i for i, m in enumerate(socket.sent) if m.get('is_final') and not m.get('text')]
        self.assertTrue(ends, 'the shown words stayed on the page')
        self.assertGreater(ends[0], shown[0])


class TheCeilingCarryAndTheCut(unittest.TestCase):

    def test_no_speech_is_lost_across_the_carry_and_the_room_after_is_cut(self):
        from tests.unit.test_the_long_cut_never_splits_a_sentence import (
            _speech, _wordy_model, _words)
        layout = [(3.0, 'room'), *_words(107, 0.5, 0.1), (8.0, 'room')]
        pcm = _speech(layout)
        kinds, heard = [], []
        model = _wordy_model()

        def _transcribe(buf, keep_buffer=False, language=None, kind='final', languages=None):
            if not keep_buffer:
                kinds.append((kind, len(buf.getvalue())))
            return model(buf, keep_buffer=keep_buffer, language=language, kind=kind)

        with mock.patch.object(wt, '_hear_voice',
                               lambda user_id, data, words, voiced=None: heard.append((data, words))), \
                mock.patch.object(wt, '_phones_wanted', lambda user_id: False):
            socket = _serve_labelled(_Mic([CONTINUOUS, *_frames_of(pcm), FINAL],
                                          path='/?user_id=42'),
                                     _labeller(), _transcribe)
            for _ in range(100):
                if sum(1 for _d, w in heard if w) >= 2:
                    break
                time.sleep(0.02)
            time.sleep(0.1)
        self.assertIn('flush', [k for k, _ in kinds], 'the ceiling was never reached')
        self.assertEqual(sum(len(f.split()) for f in socket.finals()), 107)
        self.assertEqual(sum(len(_loud(d)) for d, _w in heard), len(_loud(pcm)),
                         'speech was lost')
        # The room after the speech ended its utterance and was cut down.
        self.assertIn('pause', [k for k, _ in kinds], 'no labelled pause ended the speech')
        self.assertEqual(kinds[-1][0], 'client')
        self.assertLessEqual(kinds[-1][1], _kept_bound_bytes())


class _HearingRuntime:
    """The runtime's C calls the label op makes, answered like the model: a
    span per run of voice in the window it was handed.  Read with the library
    default (no config) it is tuned like the library's callhome setting: a run
    shorter than ``shortest_s`` is dropped and each span is padded by
    ``pad_s``.  Read with a segmentation config it keeps every run, unpadded
    (``sensitive=False``: it answers the default reading either way).
    ``once``: a short run is labelled by the first window that holds it and by
    no other.  ``misses_window_start``: the default reading also drops a run
    that starts on the window's first sample (the old 10-of-36 miss)."""

    def __init__(self, shortest_s=0.3, pad_s=0.0, sensitive=True, once=False,
                 misses_window_start=False):
        self.shortest_s, self.pad_s = shortest_s, pad_s
        self.sensitive, self.once = sensitive, once
        self.misses_window_start = misses_window_start
        self.windows, self.answers, self.next = {}, {}, 1
        self.short_labelled = False

    def nemo_speech_diar_offline_f32(self, model, samples, n, rate, handle_ref):
        self.windows[self.next] = np.ctypeslib.as_array(samples, shape=(n,)).copy()
        handle_ref._obj.value = self.next
        self.next += 1
        return 0

    def _read(self, x, with_config):
        loud = (np.abs(x) >= LINE / 32768.0).astype(np.int8)
        edges = np.flatnonzero(np.diff(np.concatenate(([0], loud, [0]))))
        length, spans = len(x) / RATE, []
        for s, e in zip(edges[::2] / RATE, edges[1::2] / RATE):
            short = e - s < self.shortest_s
            if not (with_config and self.sensitive):
                if not short and not (self.misses_window_start and s == 0):
                    spans.append((max(0.0, s - self.pad_s), min(length, e + self.pad_s)))
            elif not (short and self.once and self.short_labelled):
                spans.append((s, e))
                self.short_labelled = self.short_labelled or short
        return spans

    def nemo_speech_diar_segments(self, handle, config, out, cap, n_ref):
        key = (handle.value, config is not None)
        if key not in self.answers:
            self.answers[key] = self._read(self.windows[handle.value], config is not None)
        spans = self.answers[key]
        n_ref._obj.value = len(spans)
        if out is not None:
            for i, (s, e) in enumerate(spans[:cap]):
                out[i].start_time, out[i].end_time, out[i].speaker = s, e, 0
        return 0

    def nemo_speech_diar_stream_close(self, handle):
        self.windows.pop(handle.value, None)

    def nemo_speech_asr_last_error(self):
        return b''


def _serve_through_the_label_op(runtime, messages):
    """The real handler, its labels from the real label op (_label) on a
    runtime stand-in; only the transport to the worker is left out."""
    decodes = []

    def _speech_in(pcm):
        # The worker's own 'label' op, the answer speech_in reads: _label now
        # returns (spans, voices), so calling it bare raised on every window
        # and these guards passed whatever the labels said (rv_7d05 F1).
        answer = speaker_turns._synthesize(
            None, {'op': 'label', 'pcm': base64.b64encode(pcm).decode('ascii')})
        return [tuple(span) for span in answer['speech']]

    with mock.patch.object(speaker_turns, '_lib', runtime), \
            mock.patch.object(speaker_turns, '_model', 'model'):
        socket = _serve_labelled(_Mic(messages), _speech_in, _transcriber(decodes))
    return socket, decodes


class AShortSoundTheDefaultReadingDrops(unittest.TestCase):
    """rv_36c0 F2, probed on f99df51ef with the real model: a lone 0.14 to
    0.16 s "s" or "m" was in no window's default reading, so rule 1 cut it
    and Whisper never heard it.  Through the real label op (_label) on a
    runtime stand-in; only the transport to the worker is left out."""

    def _serve(self, runtime, messages):
        return _serve_through_the_label_op(runtime, messages)

    def test_a_short_sound_one_window_labels_is_kept_and_decoded_after_a_pause(self):
        sound = _audio(0.15, VOICE)
        socket, decodes = self._serve(
            _HearingRuntime(once=True),
            [CONTINUOUS, *_frames(8.0, ROOM), *_frames_of(sound), *_frames(6.0, ROOM)])
        heard = [(k, d) for k, d in decodes if k != 'interim' and len(_loud(d))]
        self.assertEqual(len(heard), 1, 'the sound was cut before any decode heard it')
        kind, data = heard[0]
        self.assertEqual(kind, 'pause')
        loud = _loud(data)
        self.assertEqual(len(loud), len(_loud(sound)))
        self.assertGreaterEqual(len(data) // 2 - 1 - loud[-1],
                                int(wt.STREAM_PAUSE_SECONDS * RATE) - 1)
        self.assertEqual(socket.finals(), [SAID])

    def test_the_union_never_ends_an_utterance_before_the_default_reading_would(self):
        # The default reading pads a span's end; the sensitive one does not,
        # so on its own it would start the pause earlier.  The union ends
        # where the later of the two does.
        def _room_after_the_voice(runtime):
            _socket, decodes = self._serve(runtime, [
                CONTINUOUS, *_frames(8.0, ROOM), *_frames(1.0, VOICE), *_frames(6.0, ROOM)])
            data = [d for k, d in decodes if k == 'pause' and len(_loud(d))][0]
            return len(data) // 2 - 1 - _loud(data)[-1]

        default_alone = _room_after_the_voice(_HearingRuntime(pad_s=0.5, sensitive=False))
        union = _room_after_the_voice(_HearingRuntime(pad_s=0.5))
        self.assertGreaterEqual(union, default_alone)
        self.assertGreaterEqual(union, int((0.5 + wt.STREAM_PAUSE_SECONDS) * RATE))


class WithoutLabels(unittest.TestCase):
    """No pinned runtime, no files, a test process, or a worker that never
    answers: the stream works as it did before labels."""

    def _today(self, ready, speech_in):
        socket = _serve_labelled(
            _Mic([CONTINUOUS, *_frames(1.0, ROOM), *_frames(1.5, VOICE), *_frames(3.0, ROOM)]),
            speech_in, _transcriber([]), ready=ready)
        self.assertEqual(socket.finals(), [SAID])
        decodes = []
        _serve_labelled(_Mic([CONTINUOUS, *_frames(62.0, ROOM)]), speech_in,
                        _transcriber(decodes), ready=ready)
        kinds = [k for k, _ in decodes]
        self.assertIn('interim', kinds)
        self.assertIn('flush', kinds)

    def test_a_stream_the_check_says_no_to(self):
        self._today(False, _labeller())

    def test_labels_that_never_answer(self):
        self._today(True, lambda pcm: None)


if __name__ == '__main__':
    unittest.main()
