"""Each voice of an open-mic final reaches the voice window (C3, diarization
with context; scope_1202.md, hartos-91's notes (1) and (3)).

At each open-mic final, AFTER the final is sent and off the reply path, one
request goes to the speaker-turns worker: Nemotron's offline call (the label
op's own call) over the stream's history plus the utterance, at most
DIARIZE_MAX_SECONDS.  It is sent only when no gate label is in flight or due,
so labels go first, and it is waited for at most DIARIZE_TIMEOUT_S.  Its
segments split the final's words (Whisper's word times) by speaker; each
source goes through _hear_voice / voiceprint.hear, so the voice window holds
one line per voice.  The page text never changes; a late or failed answer
means the utterance is heard once, whole, as before.

Gate 2 (12-02, sidecar_list.md): a 30 s request takes 0.03 s on NVIDIA,
0.37 s on the iGPU and 0.6 s on the CPU, all under a 1 s label step, so it
shares the labeller's worker.

Through the real stream handler, the real _SpeechLabels and the real
voiceprint.hear; stood in for at the seams every stream test uses: the label
op (speech_in), Whisper (_transcribe_buffer), the diarize request
(speaker_turns.diarize) and CAM++ (_embed_samples).
"""
import os
import sys
import threading
import time
import unittest
from unittest import mock

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from integrations.audio import speaker_turns, voiceprint  # noqa: E402
from integrations.service_tools import whisper_tool as wt  # noqa: E402
from tests.unit.test_the_desktop_mic_stream_stays_alive import (  # noqa: E402
    CONTINUOUS, FINAL, RATE, ROOM, VOICE, _audio, _frames, _serve)
from tests.unit.test_the_open_mic_keeps_what_the_labels_call_speech import (  # noqa: E402
    _frames_of, _labeller, _Mic)

OTHER = 1500           # the second voice's level: a voice to the labels, not the first one
PERSON = 'u-c3'


def _kind(x):
    """0 for the first voice (VOICE), 1 for the second (OTHER), None for room."""
    a = np.abs(x.astype(np.int32))
    return np.where(a >= 2000, 0, np.where(a >= 200, 1, -1))


def _runs(pcm):
    """(start_s, end_s, voice) of each run of one voice in PCM16 bytes."""
    x = np.frombuffer(pcm[:len(pcm) - len(pcm) % 2], dtype='<i2')
    k = _kind(x)
    runs, start = [], None
    for i in range(len(k) + 1):
        v = k[i] if i < len(k) else -1
        if start is not None and v != k[start]:
            runs.append((start / RATE, i / RATE, int(k[start])))
            start = None
        if start is None and v >= 0:
            start = i
    return runs


WORDS = {0: (' hello', ' there'), 1: (' good', ' morning')}


def _whisper(finals):
    """A stand-in decode: for a final, two words over each run of a voice,
    with their times (Whisper's kept words); for an interim, 'hel' where a
    voice is."""
    def _transcribe(buf, keep_buffer=False, language=None, kind='final', languages=None):
        data = buf.getvalue()
        runs = _runs(data)
        if keep_buffer:
            wt._decode_timing.quiet_s = (None if not runs else
                                         len(data) / 2.0 / RATE - runs[-1][1])
            return ('hel' if runs else '', 'en')
        words = []
        for s, e, v in runs:
            mid = (s + e) / 2
            words += [[round(s, 2), round(mid, 2), WORDS[v][0]],
                      [round(mid, 2), round(e, 2), WORDS[v][1]]]
        wt._decode_timing.kept_words = words
        finals.append(data)
        return (''.join(w[2] for w in words).strip(), 'en')
    return _transcribe


class Diarizer:
    """speaker_turns.diarize as the worker answers it: a segment per run of a
    voice in the request, speaker numbers as the model gives them.  Records
    each request, when it ran, and can be slow or fail."""

    def __init__(self, delay=0.0, fails=False):
        self.delay, self.fails = delay, fails
        self.requests, self.spans = [], []

    def __call__(self, pcm):
        t0 = time.perf_counter()
        self.requests.append(bytes(pcm))
        if self.delay:
            time.sleep(self.delay)
        self.spans.append((t0, time.perf_counter()))
        if self.fails:
            return None
        return [(s, e, v) for s, e, v in _runs(pcm)]


class _TimedMic(_Mic):
    """The page's socket, with the time each message was sent to it."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.sent_at = []

    async def send(self, payload):
        await super().send(payload)
        self.sent_at.append(time.perf_counter())


#: Where the agent's voice starts on the page.  Not a message: the page's mic
#: sends nothing while the voice plays, nor for the tail after it.
AGENT_SPEAKS = object()


class _TheAgentSpeaks(_TimedMic):
    """The page while the agent's voice plays (Demopage _useStreamingWhisper,
    its hearsAgentVoice gate): at AGENT_SPEAKS no frame comes for
    ``quiet_s``, and nothing ends the utterance the server holds (C3, 12-03:
    the end the page sent there split a word said just before the voice from
    the answer given right after it).  ``quiet`` is that stretch, (start,
    end)."""

    def __init__(self, *a, quiet_s=0.5, **k):
        super().__init__(*a, **k)
        self.quiet_s, self.quiet = quiet_s, None

    def __aiter__(self):
        import asyncio

        async def _gen():
            for m in self._messages:
                if m is AGENT_SPEAKS:
                    t0 = time.perf_counter()
                    await asyncio.sleep(self.quiet_s)
                    self.quiet = (t0, time.perf_counter())
                    continue
                await asyncio.sleep(0.01)
                self.consumed += 1
                yield m
        return _gen()


def _embed(_extractor, samples):
    """CAM++ stood in for: the share of the first voice and of the second."""
    k = _kind((np.asarray(samples) * 32768).astype(np.int32))
    n = max(1, int((k >= 0).sum()))
    return [float((k == 0).sum()) / n, float((k == 1).sum()) / n]


def _open_mic(test, messages, diarizer, label_s=0.0, mic=None, ready=True, before=None,
              phones=False):
    """The real handler on an open mic for PERSON.  Returns (socket, the
    decodes' audio, the ingested finals' audio, the _hear_voice calls, the
    label calls' (start, end)).  ``mic``: the page's socket class
    (_TimedMic by default).  ``ready`` False: no speech labels on this
    machine (no placement, files missing), so the stream runs as without
    them.  ``before`` runs with every stand-in in place, before the stream
    (voices this device heard earlier).  ``phones``: the person's agent
    works on speech, so each heard voice goes to the phonetic model."""
    finals, ingested, heard, labels = [], [], [], []
    real_hear = wt._hear_voice
    labeller = _labeller()

    def _speech_in(pcm):
        t0 = time.perf_counter()
        if label_s:
            time.sleep(label_s)
        # speech_in's own answer type (rv_7d05 minor: not a copy of it).
        out = speaker_turns.Speech(labeller(pcm))
        # How many voices the window heard, as the worker's answer says it
        # (speaker_turns.speech_in's ``voices``).
        out.voices = max(1, len({v for _s, _e, v in _runs(pcm)}))
        labels.append((t0, time.perf_counter()))
        return out

    def _hear(user_id, pcm, words, voiced=None):
        heard.append((user_id, bytes(pcm), words))
        return real_hear(user_id, pcm, words, voiced=voiced)

    voiceprint.forget(PERSON)
    test.addCleanup(voiceprint.forget, PERSON)
    socket = (mic or _TimedMic)(messages, path='/?user_id=%s' % PERSON)
    with mock.patch.object(speaker_turns, 'labels_ready', lambda: ready), \
            mock.patch.object(speaker_turns, 'speech_in', _speech_in), \
            mock.patch.object(speaker_turns, 'diarize', diarizer, create=True), \
            mock.patch.object(wt, '_transcribe_buffer', _whisper(finals)), \
            mock.patch.object(wt, '_maybe_ingest_audio_sensor',
                              lambda call_id, user_id, pcm, text, lang: ingested.append(pcm)), \
            mock.patch.object(wt, '_hear_voice', _hear), \
            mock.patch.object(voiceprint, 'ready', lambda: True), \
            mock.patch.object(voiceprint, '_embed_samples', _embed), \
            mock.patch.object(voiceprint, '_phones_wanted', lambda person: phones):
        if before is not None:
            before()
        _serve(socket)
    return socket, finals, ingested, heard, labels


def _two_voices():
    return [CONTINUOUS, *_frames(2.0, ROOM), *_frames(1.5, VOICE), *_frames(1.5, OTHER),
            *_frames(3.0, ROOM)]


def _window_lines():
    return [line for line in voiceprint.voice_window(PERSON).splitlines()
            if line.startswith('voice ')]


#: Today's final for _two_voices(): the decode's words as Whisper wrote them.
TODAY = 'hello there good morning'
#: S4: the same words in ONE final, grouped by voice, in the order the voices
#: first spoke.
GROUPED = 'voice A: hello there\nvoice B: good morning'


class TwoVoicesInOneFinal(unittest.TestCase):

    def test_one_final_is_sent_and_the_window_has_a_line_per_voice(self):
        """RED at 2e4a4de80: the utterance was heard once, whole, so the
        window held one voice and showed nothing.  S4 (design_1201 test 3):
        the one final carries the words grouped by voice.  RED at 18358f01d:
        the final was the decode's words, ungrouped."""
        socket, finals, _i, heard, _l = _open_mic(self, _two_voices(), Diarizer())
        self.assertEqual(socket.finals(), [GROUPED])
        self.assertEqual(len([d for d in finals if _runs(d)]), 1, 'not ONE decode')
        self.assertEqual(_window_lines(), ['voice A: "hello there"', 'voice B: "good morning"'])
        self.assertEqual([words for _u, _p, words in heard], ['hello there', 'good morning'])

    def test_each_voices_line_hears_only_that_voices_audio(self):
        _s, _f, _i, heard, _l = _open_mic(self, _two_voices(), Diarizer())
        self.assertEqual(len(heard), 2)
        for (_u, pcm, _w), voice in zip(heard, (0, 1)):
            self.assertEqual({v for _s, _e, v in _runs(pcm)}, {voice})


class TheFinalIsNeverTouched(unittest.TestCase):

    def _finals(self, diarizer, ready=True):
        socket, *_rest = _open_mic(self, _two_voices(), diarizer, ready=ready)
        return [m for m in socket.sent if m.get('is_final') and m.get('text')], _rest[2]

    def test_a_failed_diarizer_gives_a_byte_identical_final_and_one_whole_line(self):
        """GUARD for the page: with no answer the final is today's, byte for
        byte, as on a machine with no speech labels (design_1201 test 5)."""
        today, _heard = self._finals(Diarizer(), ready=False)
        failed, heard = self._finals(Diarizer(fails=True))
        self.assertEqual(failed, today)
        self.assertEqual(len(heard), 1, 'heard as before: once, whole')
        self.assertEqual(heard[0][2], 'hello there good morning')

    def test_no_speech_labels_here_is_todays_final_and_no_request(self):
        """design_1201 test 5: no placement or no files, so no labels: the
        final is today's path exactly, and nothing is asked."""
        diarizer = Diarizer()
        socket, *_rest = _open_mic(self, _two_voices(), diarizer, ready=False)
        self.assertEqual(socket.finals(), [TODAY])
        self.assertEqual(diarizer.requests, [])

    def test_a_raising_diarizer_is_a_failed_one(self):
        def _raises(pcm):
            raise RuntimeError('worker gone')
        socket, _f, _i, heard, _l = _open_mic(self, _two_voices(), _raises)
        self.assertEqual(socket.finals(), ['hello there good morning'])
        self.assertEqual([w for _u, _p, w in heard], ['hello there good morning'])


class ASlowDiarizer(unittest.TestCase):

    def test_the_final_leaves_first_and_a_late_answer_adds_no_line(self):
        """RED at 2e4a4de80: no request was made at all."""
        slow = Diarizer(delay=0.4)
        with mock.patch.object(speaker_turns, 'DIARIZE_TIMEOUT_S', 0.1, create=True):
            socket, _f, _i, heard, _l = _open_mic(self, _two_voices(), slow)
        self.assertEqual(len(slow.requests), 1, 'no diarize request was made')
        final_at = [t for m, t in zip(socket.sent, socket.sent_at) if m.get('is_final')]
        self.assertLess(final_at[0], slow.spans[0][1], 'the final waited for the diarizer')
        self.assertEqual([w for _u, _p, w in heard], ['hello there good morning'])
        self.assertEqual(_window_lines(), [])


class AFinalJustBeforeTheAgentSpeaks(unittest.TestCase):
    """rv_c3 F2: a final with no frame after it, here an end marker
    ({control: final}) just before the agent speaks and the page sends
    nothing.  The page sent that marker at the voice's start until C3
    (12-03); it now ends nothing there and sends the marker only at a stop,
    but the stream takes one from any client at any time.  The request
    waited for the next frame, so the final's voice lines waited for the
    whole reply."""

    def test_its_request_goes_out_without_another_frame(self):
        """RED at a90f17371: sent at the first frame after the reply."""
        messages = [CONTINUOUS, *_frames(2.0, ROOM), *_frames(1.5, VOICE), *_frames(1.5, OTHER),
                    FINAL, AGENT_SPEAKS, *_frames(1.0, ROOM)]
        diarizer = Diarizer()
        socket, _f, _i, heard, _l = _open_mic(self, messages, diarizer, mic=_TheAgentSpeaks)
        self.assertEqual(socket.finals(), [GROUPED])
        self.assertEqual(len(diarizer.spans), 1, 'no diarize request was made')
        _quiet_from, quiet_to = socket.quiet
        self.assertLess(diarizer.spans[0][0], quiet_to,
                        'the request waited for a frame after the agent spoke')
        self.assertEqual([w for _u, _p, w in heard], ['hello there', 'good morning'])


class _Shaped(Diarizer):
    """The diarizer answering turns reshaped from the runs it hears:
    ``shape([(s0, e0, 0), (s1, e1, 1)])`` gives the turns."""

    def __init__(self, shape, **kw):
        super().__init__(**kw)
        self.shape = shape

    def __call__(self, pcm):
        runs = super().__call__(pcm)
        return None if runs is None else self.shape(runs)


class TheFinalCarriesEachVoice(unittest.TestCase):
    """design_1201 S4: ONE decode and ONE final, its words grouped by voice
    in time order, the voices in the order they first spoke; no decoded
    word dropped."""

    def test_the_voices_are_in_the_order_they_first_spoke(self):
        """design test 3, ordered as a transcript is: by when each voice
        first spoke in the utterance, whatever voiceprint heard before.  The
        second speaker here was heard twice earlier, so it is voice A; it
        still comes second.  No rule picks a persona (owner 11-30: CAM++
        gives each voice its persona tag, task #210, not built; no
        "signed-in", "first" or "most-heard" voice).  RED at 1ab3dff12:
        the voice heard most came first."""
        def _heard_before():
            for _ in range(2):
                voiceprint.hear(PERSON, _audio(1.0, OTHER), 'hi')
        socket, _f, _i, _h, _l = _open_mic(self, _two_voices(), Diarizer(), before=_heard_before)
        self.assertEqual(socket.finals(), ['voice B: hello there\nvoice A: good morning'])

    def test_a_word_before_the_first_or_after_the_last_label_is_kept(self):
        """design test 3b: no decoded word is lost; one under no label takes
        the label nearest in time."""
        def _shape(runs):
            (s0, e0, a), (s1, e1, b) = runs
            return [(s0 + 0.8, e0, a), (s1, e1 - 0.8, b)]
        socket, *_rest = _open_mic(self, _two_voices(), _Shaped(_shape))
        self.assertEqual(socket.finals(), [GROUPED])

    def test_a_word_between_two_labels_is_kept(self):
        """design test 3b, between two labels."""
        def _shape(runs):
            (s0, e0, a), (s1, e1, b) = runs
            return [(s0, s0 + 0.6, a), (e1 - 0.6, e1, b)]
        socket, *_rest = _open_mic(self, _two_voices(), _Shaped(_shape))
        self.assertEqual(socket.finals(), [GROUPED])

    def test_a_word_in_overlapping_speech_takes_the_label_it_overlaps_most(self):
        """design test 4: one decode; the same seconds carry two labels."""
        def _shape(runs):
            (s0, e0, a), (s1, e1, b) = runs
            return [(s0, e0 + 0.4, a), (s1 - 0.4, e1, b)]
        socket, finals, _i, _h, _l = _open_mic(self, _two_voices(), _Shaped(_shape))
        self.assertEqual(socket.finals(), [GROUPED])
        self.assertEqual(len([d for d in finals if _runs(d)]), 1, 'not ONE decode')

    def test_an_agent_that_wants_phones_gets_each_voices_own_sounds(self):
        """Owner 12-02 (coordinator): the labelled final keeps the phones for
        an agent that wants them; the label, the words and the phones come
        from the same utterance.  Each voice's audio goes to the phonetic
        model once, so the window's line for each voice carries its own
        sounds."""
        from integrations.service_tools import phonetic_tool
        asked = []

        def _phones(person, samples):
            asked.append(_kind((np.asarray(samples) * 32768).astype(np.int32)))
            return 'b a l' if len(asked) == 1 else 'k a t'
        with mock.patch.object(phonetic_tool, 'phones', _phones):
            socket, *_rest = _open_mic(self, _two_voices(), Diarizer(), phones=True)
            lines = [line for line in voiceprint.voice_window(PERSON, phones=True).splitlines()
                     if line.startswith('voice ')]
        self.assertEqual(socket.finals(), [GROUPED])
        self.assertEqual([sorted(set(k.tolist()) - {-1}) for k in asked], [[0], [1]])
        self.assertEqual(lines, ['voice A: "hello there" [b a l]', 'voice B: "good morning" [k a t]'])

    def test_the_page_gets_one_final_so_one_chat_turn(self):
        """design test 4b: the page turns each final with words into a /chat
        turn (Demopage, useSpeechRecognition): two voices, one final."""
        socket, _f, ingested, _h, _l = _open_mic(self, _two_voices(), Diarizer())
        said = [m for m in socket.sent if m.get('is_final') and m.get('text')]
        self.assertEqual(said, [{'text': GROUPED, 'language': 'en', 'is_final': True}])
        self.assertEqual(len([p for p in ingested if _runs(p)]), 1)


class GateLabelsGoFirst(unittest.TestCase):

    def test_no_request_is_sent_while_a_label_is_in_flight_and_labels_keep_their_steps(self):
        """RED at 2e4a4de80: no request was made at all."""
        slow = Diarizer(delay=0.3)
        _s, _f, _i, _h, labels = _open_mic(
            self, _two_voices() + [*_frames(6.0, ROOM)], slow, label_s=0.02)
        self.assertEqual(len(slow.requests), 1, 'no diarize request was made')
        sent, done = slow.spans[0]
        for t0, t1 in labels:
            self.assertFalse(t0 < sent < t1, 'a diarize request went out with a label in flight')
        during = [t0 for t0, _t1 in labels if sent < t0 < done]
        self.assertGreaterEqual(len(during), 2, 'labels stopped while the diarizer ran')


class AOneVoiceFinalIsNotHeld(unittest.TestCase):
    """rv_1ab3 F2: a final waits for who spoke when only when a label window
    over it heard two or more voices; with one it goes out at once, as
    before S4 (design_1201 S4's "two or more voices")."""

    def test_it_goes_out_with_no_request(self):
        """RED at 444aef31b: every final with words asked and waited."""
        slow = Diarizer(delay=0.5)
        messages = [CONTINUOUS, *_frames(2.0, ROOM), *_frames(1.5, VOICE), *_frames(3.0, ROOM)]
        socket, _f, _i, heard, _l = _open_mic(self, messages, slow)
        self.assertEqual(socket.finals(), ['hello there'])
        self.assertEqual(slow.requests, [], 'a one-voice final asked who spoke when')
        self.assertEqual([w for _u, _p, w in heard], ['hello there'])


class TheRequestIsHistoryPlusTheUtterance(unittest.TestCase):

    def test_the_second_finals_request_carries_the_first(self):
        """A one-voice final asks nothing (rv_1ab3 F2) but its audio is the
        history the next request carries."""
        messages = [CONTINUOUS, *_frames(2.0, ROOM), *_frames(1.5, VOICE), *_frames(3.0, ROOM),
                    *_frames(1.5, OTHER), *_frames(1.5, VOICE), *_frames(3.0, ROOM)]
        diarizer = Diarizer()
        _s, _f, ingested, _h, _l = _open_mic(self, messages, diarizer)
        spoken = [pcm for pcm in ingested if _runs(pcm)]
        self.assertEqual(len(spoken), 2)
        self.assertEqual(diarizer.requests, [spoken[0] + spoken[1]])

    def test_a_request_is_at_most_the_cap_and_ends_with_its_utterance(self):
        messages = [CONTINUOUS]
        for _ in range(4):
            messages += [*_frames(4.5, VOICE), *_frames(4.5, OTHER), *_frames(2.5, ROOM)]
        diarizer = Diarizer()
        _s, _f, ingested, _h, _l = _open_mic(self, messages, diarizer)
        cap = int(speaker_turns.DIARIZE_MAX_SECONDS * RATE) * 2
        self.assertTrue(diarizer.requests)
        last = [pcm for pcm in ingested if _runs(pcm)][-1]
        self.assertLessEqual(len(diarizer.requests[-1]), cap)
        self.assertTrue(diarizer.requests[-1].endswith(last))


class AFlushCarry(unittest.TestCase):
    """v4 bookkeeping: diarization runs only after the 60 s ceiling's cut;
    the audio carried to the next utterance is not this final's."""

    def test_the_ceiling_finals_request_is_its_audio_before_the_cut(self):
        def _words(n):
            # Two voices taking turns, a word each, so every label window
            # hears two (a one-voice final asks nothing, rv_1ab3 F2).
            out = []
            for i in range(n):
                out.append(_audio(0.5, VOICE if i % 2 else OTHER))
                if i < n - 1:
                    out.append(_audio(0.1, ROOM))
            return b''.join(out)
        # The longest quiet (0.6 s) is under the labels' pause, so the buffer
        # reaches the ceiling and is cut there.
        pcm = _audio(0.5, ROOM) + _words(20) + _audio(0.6, ROOM) + _words(80) + _audio(2.5, ROOM)
        diarizer = Diarizer()
        _s, finals, ingested, _h, _l = _open_mic(self, [CONTINUOUS, *_frames_of(pcm)], diarizer)
        ceiling = [d for d in finals if len(d) >= wt.STREAM_MAX_BUFFER_BYTES]
        self.assertTrue(ceiling, 'the buffer never reached its ceiling')
        self.assertTrue(diarizer.requests, 'no diarize request was made')
        first = diarizer.requests[0]
        self.assertLess(len(first), wt.STREAM_MAX_BUFFER_BYTES, 'the carried audio was diarized')
        self.assertEqual(first, [p for p in ingested if _runs(p)][0])


if __name__ == '__main__':
    unittest.main()
