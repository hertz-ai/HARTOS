"""Every open-mic final is judged by its speech labels up to its last sample,
and each final leaves one log line (C1, pipeline wiring plan 12-03).

What was wrong: the labels run on a grid, a 4 s window ending on each second,
so the newest second or so of every final had never been labelled when it
closed.  Live 12-03 07:32 a 7.3 s 'client' final went out as the turn
'3.5 kg. 4.5 kg.': six of its words lay in audio no window had answered over
enough times, and the keep rule sends such words unjudged.  Owner 12-03: NeMo
"is more than realtime", so a final waits for its answer.

Now, as a final closes, one more window is asked, ending where the final
ends (its tail), through the lane's one-at-a-time slot: out at once when no
label is in flight, else as soon as the one in flight is answered, so there
are never two label calls at once.  Its answer is in the final's own copy of
the labels before the keep rule and the two-voice check read them.  The keep
rule still drops a word only where at least ``needed`` windows answered
(rule 1's count): the tail is one more answer, never a verdict on its own.
Labels that are off or have lapsed ask nothing: the final goes as today and
its line says "no tail label".  A mic stop's final ('client') waits for its
tail like any final (C2b, rv_a255 F1): the page closes the socket on the
server's {"flushed": true} after that final (S-flush a255b25eb, Nunba
e6c363a6), not on a 500 ms timer, so a later send is no longer lost.

Each final logs one line of counts and tags, never its words: where it
starts and ends in the connection, its kind, words decoded and sent, whether
its tail label answered (tail=), its voices and their tags, whether a hint
was applied, decode ms and the wait after the decode (ablation plan 12-03,
2.1), and since C13 how many words the labels left undecided, how many of
those speech_confidence dropped, and its state (none, learning, ready).

Through the real stream handler, the real _SpeechLabels and _emit_final; the
label op (speech_in), Whisper (_transcribe_buffer) and, for two voices, the
diarizer and CAM++ are stood in for at the seams the stream tests use.
"""
import asyncio
import logging
import os
import re
import sys
import threading
import time
import unittest
from unittest import mock

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from integrations.service_tools import whisper_tool as wt  # noqa: E402
from tests.unit.test_the_desktop_mic_stream_stays_alive import (  # noqa: E402
    CONTINUOUS, FINAL, RATE, ROOM, SAID, VOICE, _audio, _frames)
from tests.unit.test_the_open_mic_keeps_what_the_labels_call_speech import (  # noqa: E402
    _frames_of, _labeller, _loud, _Mic, _serve_labelled, _transcriber)
from tests.unit.test_each_voice_of_a_final_reaches_the_voice_window import (  # noqa: E402
    OTHER, Diarizer, _open_mic)

STEP_BYTES = RATE * 2          # the label grid: a window ends on every second

#: One line per final (ablation plan 12-03, 2.1).
PER_FINAL = re.compile(
    r"STT final \((?P<kind>\w+)\): start=(?P<start>\S+) end=(?P<end>\S+) "
    r"decoded=(?P<decoded>\d+) sent=(?P<sent>\d+) tail=(?P<judged>yes|no) "
    r"voices=(?P<voices>\d+) tags=(?P<tags>\S+) hint=(?P<hint>no) "
    r"decode_ms=(?P<decode_ms>\d+) diarize_wait_ms=(?P<wait_ms>\d+) "
    r"undecided=(?P<undecided>\d+) judged_out=(?P<judged_out>\d+) "
    r"confidence=(?P<confidence>none|learning|ready)"
    r"(?P<unjudged> \(no tail label\))?$")


def _marked(layout, seed=1203):
    """PCM16 for [(seconds, level), ...], every sample drawn at random just
    under its level (a voice stays a voice to the stand-ins and the room
    stays room), so any stretch of it is found once in the stream: a label
    window tells where it ends."""
    rng = np.random.default_rng(seed)
    parts = []
    for seconds, level in layout:
        n = int(round(seconds * RATE))
        x = rng.integers(level // 2 + 1, level + 1, n) * np.where(np.arange(n) % 2, 1, -1)
        parts.append(x.astype('<i2').tobytes())
    return b''.join(parts)


class _Labels:
    """speaker_turns.speech_in stood in for: hears like the model (a span
    per run of voice, _labeller) and records every call, its window and when
    it started and ended.  ``slow(i, pcm)``: the seconds call ``i`` takes;
    ``answer``: as _labeller's."""

    def __init__(self, slow=None, answer=None):
        self.calls = []
        self._hear = _labeller(answer=answer)
        self._slow = slow
        self._lock = threading.Lock()
        self._n = 0

    def __call__(self, pcm):
        with self._lock:
            i, self._n = self._n, self._n + 1
        t0 = time.perf_counter()
        if self._slow:
            time.sleep(self._slow(i, pcm))
        out = self._hear(pcm)
        with self._lock:
            self.calls.append((bytes(pcm), t0, time.perf_counter(), i))
        return out

    def ending_at(self, stream, end):
        """The calls whose window is the stream's audio ending at byte ``end``."""
        return [c for c in self.calls if c[0] and stream[end - len(c[0]):end] == c[0]]

    def overlapping(self):
        spans = sorted((t0, t1) for _w, t0, t1, _i in self.calls)
        return [(a, b) for a, b in zip(spans, spans[1:]) if b[0] < a[1]]


class _Page(_Mic):
    """The page's socket: frames spaced as a microphone's (_Mic), when each
    message was sent to it, when the end marker was read and, with
    ``closes_on_flushed``, the page's mic stop: it closes the socket when the
    server sends {"flushed": true} (Demopage finish, Nunba e6c363a6), and a
    send after that fails as a closed socket's does."""

    def __init__(self, messages, closes_on_flushed=False, path='/'):
        super().__init__(messages, path=path)
        self.closes_on_flushed = closes_on_flushed
        self.sent_at, self.final_at, self.closed = [], None, False

    def __aiter__(self):
        async def _gen():
            for m in self._messages:
                await asyncio.sleep(0.01)
                self.consumed += 1
                if m == FINAL:
                    self.final_at = time.perf_counter()
                yield m
                if m == FINAL and self.closes_on_flushed:
                    # Bounded only so a missing marker fails the test, not
                    # the run: the page itself has no timer.
                    deadline = time.perf_counter() + wt.STREAM_DRAIN_TIMEOUT_S
                    while (not any(s.get('flushed') for s in self.sent)
                           and time.perf_counter() < deadline):
                        await asyncio.sleep(0.01)
                    self.closed = True
                    return
        return _gen()

    def flushed_at(self):
        """When the {"flushed": true} marker was sent, or None."""
        return next((t for m, t in zip(self.sent, self.sent_at) if m.get('flushed')), None)

    async def send(self, payload):
        if self.closed:
            raise ConnectionError('the page closed the socket')
        await super().send(payload)
        self.sent_at.append(time.perf_counter())

    def said(self):
        """(words, when) of each final with words the page got."""
        return [(m['text'], t) for m, t in zip(self.sent, self.sent_at)
                if m.get('is_final') and m.get('text')]


def _decoder(decodes, ended, final_s=0.0, model=None):
    """A decode that hears like a model (_transcriber, or ``model``), taking
    ``final_s`` for a final; records (kind, audio) of every decode in
    ``decodes`` and (kind, when it ended) of every final in ``ended``."""
    hear = model or _transcriber(decodes)

    def _transcribe(buf, keep_buffer=False, language=None, kind='final', languages=None):
        if model is not None:
            decodes.append(('interim' if keep_buffer else kind, buf.getvalue()))
        out = hear(buf, keep_buffer=keep_buffer, language=language, kind=kind)
        if not keep_buffer:
            if final_s:
                time.sleep(final_s)
            ended.append((kind, time.perf_counter()))
        return out
    return _transcribe


def _run(test, page, labels, decode, ready=True):
    """``page`` through the real handler; returns the per-final log lines
    (matches of PER_FINAL, in order) and every record's text."""
    with test.assertLogs(wt.logger, logging.INFO) as logs:
        _serve_labelled(page, labels, decode, ready=ready)
    lines = [PER_FINAL.search(r) for r in logs.output]
    return [m for m in lines if m], logs.output


def _worded(decodes):
    """The audio of each final decode that heard a voice."""
    return [d for k, d in decodes if k != 'interim' and len(_loud(d))]


class ATailLabelBeforeTheFinal(unittest.TestCase):

    def test_a_final_whose_end_lies_past_the_last_answered_window_waits_for_one_ending_there(self):
        """RED at ce1058574: no window was asked over the final's last
        second; its newest audio went out unlabelled.  The window off the
        label grid (the tail) takes 0.2 s and the decode none, so a final
        that did not wait for it would go out first."""
        stream = _marked([(8.0, ROOM), (1.5, VOICE), (3.0, ROOM)])

        def _tail_is_slow(_i, pcm):
            return 0.2 if (stream.find(pcm) + len(pcm)) % STEP_BYTES else 0.0

        labels, decodes, ended = _Labels(slow=_tail_is_slow), [], []
        page = _Page([CONTINUOUS, *_frames_of(stream)])
        lines, _out = _run(self, page, labels, _decoder(decodes, ended))
        self.assertEqual([w for w, _t in page.said()], [SAID])
        audio = _worded(decodes)[0]
        at = stream.find(audio)
        self.assertGreaterEqual(at, 0)
        end = at + len(audio)
        self.assertNotEqual(end % STEP_BYTES, 0, 'the stimulus ends on the grid')
        tails = labels.ending_at(stream, end)
        self.assertEqual(len(tails), 1, 'no window was asked over the final\'s end')
        _w, _t0, t1, _i = tails[0]
        self.assertLess(t1, page.said()[0][1], 'the final went out before its tail was answered')
        self.assertEqual(labels.overlapping(), [], 'two label calls ran at once')
        said = [m for m in lines if int(m['sent'])]
        self.assertEqual([(m['kind'], m['judged']) for m in said], [('pause', 'yes')])


class TheTailTakesTheOneSlot(unittest.TestCase):

    def test_a_mic_stop_while_a_label_runs_sends_its_tail_after_that_label_never_beside_it(self):
        """RED at ce1058574: no tail was asked.  The page ends the stream
        while the window ending on the 4th second is still labelling; the
        final's decode takes 0.6 s, so its tail has the time to be answered."""
        stream = _marked([(3.0, ROOM), (1.2, VOICE), (0.3, ROOM)])
        labels = _Labels(slow=lambda i, _pcm: 0.3 if i == 3 else 0.0)
        decodes, ended = [], []
        page = _Page([CONTINUOUS, *_frames_of(stream), FINAL])
        lines, _out = _run(self, page, labels, _decoder(decodes, ended, final_s=0.6))
        self.assertEqual([w for w, _t in page.said()], [SAID])
        in_flight = [c for c in labels.calls if c[3] == 3]
        self.assertEqual(len(in_flight), 1, 'no label was in flight at the stop')
        tails = labels.ending_at(stream, len(stream))
        self.assertEqual(len(tails), 1, 'no window was asked over the final\'s end')
        self.assertGreaterEqual(tails[0][1], in_flight[0][2],
                                'the tail went out beside the label in flight')
        self.assertLess(tails[0][2], page.said()[0][1])
        self.assertEqual(labels.overlapping(), [], 'two label calls ran at once')
        self.assertEqual([(m['kind'], m['judged']) for m in lines], [('client', 'yes')])


class LabelsThatDoNotAct(unittest.TestCase):
    """Labels off or lapsed: no tail is asked and nothing waits; the final is
    sent as today and its line says so."""

    def test_labels_off_send_the_final_as_today_and_say_it_went_unjudged(self):
        """RED at ce1058574: no line said so."""
        labels, decodes, ended = _Labels(), [], []
        page = _Page([CONTINUOUS, *_frames(3.0, ROOM), *_frames(1.5, VOICE),
                      *_frames(0.5, ROOM), FINAL])
        lines, _out = _run(self, page, labels, _decoder(decodes, ended), ready=False)
        self.assertEqual([w for w, _t in page.said()], [SAID])
        self.assertEqual(labels.calls, [])
        self.assertEqual([(m['kind'], m['judged'], bool(m['unjudged'])) for m in lines],
                         [('client', 'no', True)])

    def test_lapsed_labels_ask_no_tail_and_add_no_wait(self):
        """RED at ce1058574: no line said so.  From the fifth window on the
        labeller answers nothing, so the stream goes on as without labels and
        Whisper's own pause ends the utterance."""
        answered = []

        def _goes_quiet(x, spans):
            answered.append(1)
            return spans if len(answered) <= 4 else None

        stream = _marked([(6.0, ROOM), (1.5, VOICE), (3.0, ROOM)])
        labels, decodes, ended = _Labels(answer=_goes_quiet), [], []
        page = _Page([CONTINUOUS, *_frames_of(stream)])
        lines, _out = _run(self, page, labels, _decoder(decodes, ended))
        self.assertEqual([w for w, _t in page.said()], [SAID])
        audio = _worded(decodes)[0]
        end = stream.find(audio) + len(audio)
        self.assertEqual(labels.ending_at(stream, end), [], 'a tail was asked of lapsed labels')
        decoded_at = [t for k, t in ended if k == 'pause'][-1]
        self.assertLess(page.said()[0][1] - decoded_at, 0.5, 'the final waited')
        said = [m for m in lines if int(m['sent'])]
        self.assertEqual([(m['judged'], bool(m['unjudged'])) for m in said], [('no', True)])


class AMicStopFinalReachesThePage(unittest.TestCase):
    """The page closes the socket when the server sends {"flushed": true}
    after a mic stop's final (S-flush a255b25eb, Nunba e6c363a6), so that
    final waits for its tail like any other (C2b, rv_a255 F1)."""

    def test_with_a_slow_labeller_the_final_waits_for_its_tail_and_arrives(self):
        """RED before C2b: a 'client' final skipped its tail and went out
        unjudged.  The window in flight and then the tail take 0.34 s each
        (the worst figure on record, speaker_turns.py): the final waits for
        the tail, at most DIARIZE_TIMEOUT_S from the close, and reaches the
        page before the marker that closes it."""
        stream = _marked([(3.0, ROOM), (1.2, VOICE), (0.3, ROOM)])
        labels = _Labels(slow=lambda i, _pcm: 0.34 if i >= 3 else 0.0)
        decodes, ended = [], []
        page = _Page([CONTINUOUS, *_frames_of(stream), FINAL], closes_on_flushed=True)
        lines, _out = _run(self, page, labels, _decoder(decodes, ended))
        said = page.said()
        self.assertEqual([w for w, _t in said], [SAID], 'the final was lost to the close')
        self.assertIsNotNone(page.flushed_at(), 'no {"flushed": true} closed the page')
        self.assertLess(said[0][1], page.flushed_at())
        self.assertEqual([(m['kind'], m['judged']) for m in lines], [('client', 'yes')])

    def test_a_judged_mic_stop_final_arrives_before_the_marker(self):
        stream = _marked([(3.0, ROOM), (1.2, VOICE), (0.3, ROOM)])
        labels, decodes, ended = _Labels(), [], []
        page = _Page([CONTINUOUS, *_frames_of(stream), FINAL], closes_on_flushed=True)
        lines, _out = _run(self, page, labels, _decoder(decodes, ended, final_s=0.15))
        said = page.said()
        self.assertEqual([w for w, _t in said], [SAID])
        self.assertLess(said[0][1], page.flushed_at())
        self.assertEqual([(m['kind'], m['judged']) for m in lines], [('client', 'yes')])


class NoWordIsDroppedOnFewerAnswersThanRuleOneNeeds(unittest.TestCase):

    def test_words_in_the_last_second_of_room_are_kept_after_the_tail(self):
        """The conservative rule (hevolve-66e6, 12-03): the tail is one more
        answer, so the last second of a final, over which only it and one
        grid window answered, keeps Whisper's words; the room older than a
        window and a step, which every window called silent, still loses its
        word.  RED at ce1058574 only because no tail was asked; the words
        went out the same."""
        stream = _marked([(10.3, ROOM)])
        labels, decodes, ended = _Labels(), [], []

        def _room_words(buf, keep_buffer=False, language=None, kind='final', languages=None):
            data = buf.getvalue()
            if keep_buffer:
                wt._decode_timing.quiet_s = None
                return ('', 'en')
            if kind != 'client':
                return ('', 'en')
            d = len(data) / 2.0 / RATE
            wt._decode_timing.kept_words = [
                [0.2, 0.6, ' Hello'], [d - 0.9, d - 0.6, ' Thank'], [d - 0.5, d - 0.2, ' you.']]
            return ('Hello Thank you.', 'en')

        page = _Page([CONTINUOUS, *_frames_of(stream), FINAL])
        lines, _out = _run(self, page, labels,
                           _decoder(decodes, ended, final_s=0.2, model=_room_words))
        said = page.said()
        self.assertEqual([w for w, _t in said], ['Thank you.'])
        tails = labels.ending_at(stream, len(stream))
        self.assertEqual(len(tails), 1, 'no window was asked over the final\'s end')
        self.assertLess(tails[0][2], said[0][1])
        client = [m for m in lines if m['kind'] == 'client']
        self.assertEqual([(m['judged'], m['decoded'], m['sent']) for m in client],
                         [('yes', '3', '2')])


class OneLinePerFinal(unittest.TestCase):

    def test_a_pause_a_ceiling_and_a_mic_stop_final_each_log_one_line_with_no_words(self):
        """RED at ce1058574: no such line; the old line logged only drops."""
        from tests.unit.test_the_long_cut_never_splits_a_sentence import (
            _speech, _wordy_model, _words)
        layout = [(3.0, 'room'), *_words(107, 0.5, 0.1), (8.0, 'room')]
        decodes, ended = [], []
        page = _Page([CONTINUOUS, *_frames_of(_speech(layout)), FINAL])
        lines, out = _run(self, page, _Labels(),
                          _decoder(decodes, ended, model=_wordy_model()))
        kinds = [k for k, _d in decodes if k != 'interim']
        self.assertIn('flush', kinds, 'the ceiling was never reached')
        self.assertIn('pause', kinds)
        self.assertEqual(kinds[-1], 'client')
        self.assertEqual([m['kind'] for m in lines], kinds, 'not one line per final')
        for m in lines:
            self.assertEqual(m['hint'], 'no')
            self.assertGreaterEqual(int(m['decoded']), int(m['sent']))
            self.assertIsNone(re.search(r'\bw\d+\b', m.group(0)), 'a word was logged')
        self.assertEqual(sum(int(m['sent']) for m in lines),
                         sum(len(f.split()) for f in page.finals()))
        self.assertEqual(sum(len(f.split()) for f in page.finals()), 107)
        self.assertFalse([r for r in out if 'settled as silent' in r], 'the old drop line is left')


class TwoVoicesAreReadAfterTheTail(unittest.TestCase):

    def test_a_second_voice_only_the_tail_heard_groups_the_final_by_voice(self):
        """RED at ce1058574: the second voice started after the last window
        answered, so the final was read as one voice: no who-spoke-when
        request, and its words went out ungrouped."""
        pcm = _audio(2.0, ROOM) + _audio(1.5, VOICE) + _audio(0.5, ROOM) + _audio(0.608, OTHER)
        diarizer = Diarizer()
        real = wt._transcribe_final

        def _slow_final(*a, **k):
            time.sleep(0.3)         # the decode outlasts the tail, as Whisper's does
            return real(*a, **k)

        with mock.patch.object(wt, '_transcribe_final', _slow_final), \
                self.assertLogs(wt.logger, logging.INFO) as logs:
            socket, *_rest = _open_mic(self, [CONTINUOUS, *_frames_of(pcm), FINAL], diarizer)
        self.assertEqual(socket.finals(), ['voice A: hello there\nvoice B: good morning'])
        self.assertEqual(len(diarizer.requests), 1, 'no who-spoke-when request was made')
        lines = [m for m in (PER_FINAL.search(r) for r in logs.output) if m]
        self.assertEqual([(m['judged'], m['voices'], m['tags']) for m in lines],
                         [('yes', '2', 'A,B')])


if __name__ == '__main__':
    unittest.main()
