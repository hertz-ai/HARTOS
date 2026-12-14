"""The desktop mic keeps hearing the person (owner 2026-11-24).

What happened on the installed Nunba that day: the owner said "hello do you
hear me" and nothing showed.  The speech stream (ws://127.0.0.1:8005) had
received audio in bursts and then closed with only a DEBUG line; a mic the page
opens by itself is never released, so its only final was the 30 s flush; the
pause gate compared every room against a fixed RMS line of 400; and nothing the
desktop mic heard reached the person's voice window.  The owner: "it shd be
adaptive based on voice activity and energy", "it should all be natural and
intuitive for user".

Pinned here, through the real stream handler with a scripted socket and a
stand-in for the Whisper worker (the loudness pause gate those days built
went on 2026-11-30 and its code on 2026-12-01: the pause is the model's
words stopping, and the gate's own tests went with it):
  * a mic that stays open ({type:config, continuous:true}) ends an utterance
    at a pause, and a long quiet spell before it cannot get it cut in two by
    the 30 s flush, while anything louder than the room stays for the final;
    a call stream keeps its speech; a push-to-talk mic still never finalizes
    on a pause; when the page ends an utterance because the agent starts
    speaking (#289), a stream holding only the room decodes nothing, words
    said before the end are kept, and a push-to-talk release decodes as
    before;
  * the reader never waits on a transcription, finals still leave in the
    order spoken, and a final never lands before the interim still decoding;
  * the stream's end is logged at INFO with its close code;
  * a final heard on a signed-in desktop mic is told apart for the voice
    window from the in-memory audio (a call's speakers are left to the
    diarizer), and the voice reader takes those bytes without a file;
  * a person the page names on the open stream ({type:config, user_id},
    #345) has the next final narrowed to their languages and heard for their
    voice window, and asks for the speaker model if the labels are already
    on; a call keeps its URL's speaker, and an empty name changes nothing.
"""
import array
import asyncio
import json
import os
import sys
import threading
import time
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from integrations.service_tools import whisper_tool as wt  # noqa: E402

RATE = wt.STREAM_SAMPLE_RATE
FRAME = 4096                      # samples per page frame (ScriptProcessor 4096)
FRAME_MS = FRAME * 1000.0 / RATE  # 256 ms
ROOM, SOFT, FAN, VOICE = 30, 500, 600, 3000  # SOFT: over the 400 silence line
SOFT_OVER_FAN = 780  # a quiet voice over the fan: under its speech line (600 x 1.4)
SAID = 'hello do you hear me'


def _audio(seconds, level):
    """PCM16 mono at 16 kHz whose RMS is ``level``."""
    n = int(RATE * seconds)
    return array.array('h', [level if i % 2 else -level for i in range(n)]).tobytes()


def _frames(seconds, level):
    data = _audio(seconds, level)
    step = FRAME * 2
    return [data[i:i + step] for i in range(0, len(data), step)]


class _Socket:
    """The page's socket: yields to the loop between frames, as a real one
    does, counts what the server has read, and records what it sent."""

    def __init__(self, messages, path='/', close_code=None, close_reason=''):
        self._messages = list(messages)
        self.request = types.SimpleNamespace(path=path)
        self.close_code = close_code
        self.close_reason = close_reason
        self.consumed = 0
        self.sent = []

    def __aiter__(self):
        async def _gen():
            for m in self._messages:
                await asyncio.sleep(0)
                self.consumed += 1
                yield m
        return _gen()

    async def send(self, payload):
        self.sent.append(json.loads(payload))

    def finals(self):
        """The finals with words: the turns the person's words become."""
        return [m['text'] for m in self.sent if m.get('is_final') and m.get('text')]

    def ends(self):
        """Empty finals: an utterance the page was shown words for ended
        with none kept (rv_livemic MF-1)."""
        return [m for m in self.sent if m.get('is_final') and not m.get('text')]


def _serve(socket):
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(wt._stt_stream_handler(socket))
    finally:
        loop.close()


def _stand_in(final_text=SAID, interim_text='hel', final_sizes=None):
    def _transcribe(buf, keep_buffer=False, language=None, kind='final', languages=None):
        if keep_buffer:
            return (interim_text, 'en')
        if final_sizes is not None:
            final_sizes.append(len(buf.getvalue()))
        return (final_text, 'en')
    return _transcribe


def _hearing_model(calls=None):
    """A transcriber stand-in that hears like a model: words where the audio
    holds a voice (any sample at or over 200, so a quiet voice at 300 counts
    and the room at 30 does not), none elsewhere, and how long ago its last
    word ended.  It knows nothing of loudness lines."""
    def _transcribe(buf, keep_buffer=False, language=None, kind='final', languages=None):
        pcm = array.array('h')
        data = buf.getvalue()
        pcm.frombytes(data[:len(data) - (len(data) % 2)])
        last = max((i for i, v in enumerate(pcm) if abs(v) >= 200), default=None)
        if not keep_buffer:
            if calls is not None:
                calls.append(kind)
            return (SAID if last is not None else '', 'en')
        wt._decode_timing.quiet_s = (
            None if last is None else (len(pcm) - 1 - last) / float(RATE))
        return ('hel' if last is not None else '', 'en')
    return _transcribe


class _PacedSocket(_Socket):
    """A socket whose frames arrive spaced out, as a microphone's do: an
    interim decode started on one frame has answered before the next few
    arrive.  (The plain socket hands over minutes of audio in one loop pass,
    so no decode ever answers while the stream is open.)"""

    def __aiter__(self):
        async def _gen():
            for m in self._messages:
                await asyncio.sleep(0.02)
                self.consumed += 1
                yield m
        return _gen()


CONTINUOUS = json.dumps({'type': 'config', 'continuous': True})
FINAL = json.dumps({'control': 'final'})


class AMicThatStaysOpen(unittest.TestCase):

    def setUp(self):
        # The learner producer reads the consent DB and posts to HevolveAI;
        # what it receives is pinned in test_whisper_stream_call_id.py.
        p = mock.patch.object(wt, '_maybe_ingest_audio_sensor')
        p.start()
        self.addCleanup(p.stop)

    def _speak(self, *messages, path='/', transcribe=None):
        socket = _Socket(messages, path=path)
        with mock.patch.object(wt, '_transcribe_buffer', transcribe or _stand_in()):
            _serve(socket)
        return socket

    def _hear(self, *messages, path='/'):
        """Frames spaced as a microphone's are, decoded by a stand-in that
        hears words only where a voice is: what a pause is read from."""
        socket = _PacedSocket(messages, path=path)
        with mock.patch.object(wt, '_transcribe_buffer', _hearing_model()):
            _serve(socket)
        return socket

    def test_an_open_mic_ends_an_utterance_at_a_pause(self):
        socket = self._hear(CONTINUOUS, *_frames(1.0, ROOM), *_frames(1.5, VOICE),
                            *_frames(3.0, ROOM))
        self.assertEqual(socket.finals(), [SAID])

    def test_hello_said_as_the_mic_opens_gets_its_final(self):
        # The owner's "hello do you hear me", said the moment the mic opened.
        socket = self._hear(CONTINUOUS, *_frames(1.5, VOICE), *_frames(3.0, ROOM))
        self.assertEqual(socket.finals(), [SAID])

    def test_a_one_frame_word_gets_its_final(self):
        socket = self._hear(CONTINUOUS, *_frames(2.0, ROOM),
                            *_frames(FRAME_MS / 1000, VOICE), *_frames(3.0, ROOM))
        self.assertEqual(socket.finals(), [SAID])

    def test_a_sound_the_model_writes_no_words_for_ends_nothing(self):
        # A knock in one page frame: the model writes no words for it, so no
        # pause is read and nothing is sent (the pause is the words stopping).
        socket = self._speak(CONTINUOUS, *_frames(2.0, ROOM),
                             *_frames(FRAME_MS / 1000, VOICE), *_frames(3.0, ROOM),
                             transcribe=_stand_in(final_text='', interim_text=''))
        self.assertEqual(socket.sent, [])

    # ── every utterance the page was shown words for ends on the page ────
    # rv_livemic MF-1 (2026-11-29): an interim's words stayed on screen for
    # good when the utterance ended with none kept.

    def test_an_utterance_with_words_sends_no_empty_end(self):
        socket = self._hear(CONTINUOUS, *_frames(1.0, ROOM), *_frames(3.0, VOICE),
                            *_frames(3.0, ROOM))
        self.assertTrue(any(not m.get('is_final') for m in socket.sent))
        self.assertEqual(socket.finals(), [SAID])
        last_final = max(i for i, m in enumerate(socket.sent) if m.get('text') == SAID)
        self.assertFalse(any(m.get('is_final') and not m.get('text')
                             for m in socket.sent[last_final:]))

    def test_room_audio_is_kept_for_the_model_and_nothing_is_trimmed(self):
        # Until 2026-11-30 a quiet trim cut 20 s of room down to the newest
        # interim window and told the page its words were gone.  That trim
        # threw away quiet speech too (owner: "its filtering out geunine
        # speech"), so it is removed: the audio stays, an interim's words stay
        # on the page until the utterance ends, and no words become a turn
        # here because the model wrote none for the final.
        sizes = []
        socket = self._speak(CONTINUOUS, *_frames(20.0, ROOM), FINAL,
                             transcribe=_stand_in(final_text='', interim_text='Thank you.',
                                                  final_sizes=sizes))
        self.assertIn('Thank you.', [m.get('text') for m in socket.sent if not m.get('is_final')])
        self.assertGreaterEqual(sizes[0], len(_audio(20.0, ROOM)), 'room audio was trimmed')
        self.assertEqual(socket.finals(), [])
        self.assertEqual(len(socket.ends()), 1)

    def test_a_push_to_talk_release_with_no_words_ends_what_it_showed(self):
        socket = self._speak(*_frames(3.0, VOICE), FINAL,
                             transcribe=_stand_in(final_text='', interim_text='hel'))
        self.assertIn('hel', [m.get('text') for m in socket.sent if not m.get('is_final')])
        self.assertEqual(socket.finals(), [])
        self.assertEqual(len(socket.ends()), 1)

    def test_an_utterance_that_showed_nothing_sends_no_end(self):
        socket = self._speak(*_frames(3.0, VOICE), FINAL,
                             transcribe=_stand_in(final_text='', interim_text=''))
        # Only the end of the page's flush (S-flush): no words, no empty end.
        self.assertEqual(socket.sent, [{'flushed': True}])

    def test_a_push_to_talk_mic_still_never_finalizes_on_a_pause(self):
        socket = self._speak(*_frames(1.0, ROOM), *_frames(1.5, VOICE), *_frames(1.2, ROOM))
        self.assertEqual(socket.finals(), [])

    def test_a_long_quiet_spell_and_the_utterance_after_it_both_reach_the_model(self):
        # With no trim (owner 2026-11-30) a quiet spell rides in front of the
        # next utterance, as on 2026-10-30; every byte the page sent is decoded.
        sizes = []
        socket = self._speak(CONTINUOUS, *_frames(25.0, ROOM), *_frames(8.0, VOICE),
                             *_frames(1.2, ROOM), FINAL,
                             transcribe=_stand_in(final_sizes=sizes))
        self.assertTrue(socket.finals())
        self.assertGreaterEqual(sum(sizes), len(_audio(25.0, ROOM)) + len(_audio(8.0, VOICE)),
                                'audio was dropped before the model heard it')

    def test_a_room_the_model_writes_no_words_for_becomes_no_turn(self):
        # A room with nobody speaking: the model writes no words for it, so it
        # ends nothing and no words reach anyone.  A voice in it ends on its pause.
        self.assertEqual(self._hear(CONTINUOUS, *_frames(10.0, ROOM)).finals(), [])
        socket = self._hear(CONTINUOUS, *_frames(3.0, ROOM), *_frames(1.5, VOICE),
                            *_frames(3.0, ROOM))
        self.assertEqual(socket.finals(), [SAID])

    def test_a_voice_under_the_speech_line_is_kept_for_the_final(self):
        # rv_4594: while nobody "spoke" the quiet trim dropped everything
        # under the speech line, so a soft voice just under it (410 in a room
        # of 300, line 420) was thrown away.  Only the room itself goes now.
        soft = []
        for _ in range(12):
            soft += _frames(2 * FRAME_MS / 1000, 410) + _frames(FRAME_MS / 1000, 300)
        sizes = []
        socket = self._speak(CONTINUOUS, *_frames(9.0, 300), *soft, FINAL,
                             transcribe=_stand_in(final_sizes=sizes))
        self.assertEqual(socket.finals(), [SAID])
        self.assertGreaterEqual(sizes[0], sum(len(f) for f in soft),
                                'the soft voice was trimmed away')

    def test_an_end_from_the_page_is_decoded_whatever_the_room_holds(self):
        # Until 2026-11-30 a hold whose chunks were all near the room's
        # loudness floor was dropped at the page's end before any model heard
        # it (a 6.1 s hold on the owner's first use of build #18).  It is
        # decoded now; whether it holds words is the model's to say.
        for level in (ROOM, FAN):
            with self.subTest(room=level):
                sizes = []
                self._speak(CONTINUOUS, *_frames(8.0, level), FINAL,
                            *_frames(1.2, level), transcribe=_stand_in(final_sizes=sizes))
                self.assertEqual(len(sizes), 1, 'the hold never reached the model')
                self.assertGreaterEqual(sizes[0], len(_audio(8.0, level)))

    def test_no_final_is_dropped_as_room_only(self):
        # The "STT room-only hold dropped" line counted finals a loudness
        # rule threw away; the rule is gone (owner 2026-11-30), so the line
        # never appears.
        for frames in ((_frames(8.0, ROOM),), (_frames(2.0, ROOM), _frames(0.6, VOICE))):
            with self.assertLogs(wt.logger.name, level='INFO') as logs:
                self._speak(CONTINUOUS, *[f for part in frames for f in part], FINAL,
                            transcribe=_stand_in(final_sizes=[]))
            self.assertFalse([m for m in logs.output if 'room-only hold dropped' in m])

    def test_an_end_from_the_page_keeps_what_was_said_before_it(self):
        # The person was talking when the agent started: the words so far
        # are their utterance, ended there, not dropped.
        sizes = []
        socket = self._speak(CONTINUOUS, *_frames(2.0, ROOM), *_frames(0.6, VOICE), FINAL,
                             transcribe=_stand_in(final_sizes=sizes))
        self.assertEqual(socket.finals(), [SAID])
        self.assertGreaterEqual(sizes[0], len(_audio(0.6, VOICE)), 'the words were cut')

    def test_a_push_to_talk_release_still_decodes_what_it_holds(self):
        # A clicked mic keeps no room levels: its Stop decodes as before.
        sizes = []
        self._speak(*_frames(2.0, ROOM), FINAL, transcribe=_stand_in(final_sizes=sizes))
        self.assertEqual(len(sizes), 1)

    def test_a_syllable_early_in_a_frame_is_not_taken_for_the_room(self):
        # hartos-17 on 0c7673852: a held chunk's level was its last 100 ms,
        # so a word in the first ~156 ms of a 256 ms page frame, the rest of
        # it quiet, read as the room, and the end dropped it.  No chunk's
        # level is kept or read now (2026-12-01): the end decodes it all.
        head = int(RATE * 0.15)
        syllable = _audio(head / RATE, VOICE) + _audio((FRAME - head) / RATE, ROOM)
        sizes = []
        socket = self._speak(CONTINUOUS, *_frames(2.0, ROOM), syllable, *_frames(0.5, ROOM),
                             FINAL, transcribe=_stand_in(final_sizes=sizes))
        self.assertEqual(len(sizes), 1, 'the syllable was dropped as the room')
        self.assertEqual(socket.finals(), [SAID])

    def test_a_soft_voice_over_a_fan_is_not_taken_for_the_room(self):
        # hartos-17 on 0c7673852 (probe A4): a voice at 780 over a fan at
        # 600 is under the speech line (840), so the floor climbs toward it
        # (at most 2x per 4 s).  Judged by the floor at the end, the voice
        # read as the room after ~1.5 s and was dropped: the quiet child's
        # voice.  It is judged by the room's floor from before it.
        sizes = []
        socket = self._speak(CONTINUOUS, *_frames(6.0, FAN), *_frames(3.0, SOFT_OVER_FAN),
                             FINAL, transcribe=_stand_in(final_sizes=sizes))
        self.assertEqual(len(sizes), 1, 'the soft voice was dropped as the room')
        self.assertEqual(socket.finals(), [SAID])

    def test_a_knock_and_a_long_quiet_room_reach_the_model_at_the_fixed_interval(self):
        # With no trim (owner 2026-11-30) a long room plus a knock goes to the
        # model at the fixed interval ("or 60 seconds fixed interval").  The
        # model writes nothing for it, so no words reach anyone.
        head = int(RATE * 0.1)
        knock = _audio(head / RATE, VOICE) + _audio((FRAME - head) / RATE, ROOM)
        sizes = []
        seconds = wt.STREAM_MAX_BUFFER_BYTES / (2.0 * RATE) + 2.0
        socket = self._speak(CONTINUOUS, *_frames(2.0, ROOM), knock, *_frames(seconds, ROOM),
                             transcribe=_stand_in(final_text='', final_sizes=sizes))
        self.assertTrue(sizes, 'the buffer never reached the model')
        self.assertEqual(socket.finals(), [])

    def test_a_call_keeps_its_speech(self):
        # A call ends its utterances the same way: when the words stop.  One
        # pause rule for every stream (owner 2026-11-30).
        segments = []
        with mock.patch.object(wt, '_maybe_enqueue_call_segment',
                               lambda *a: segments.append(a)):
            socket = self._hear(*_frames(3.0, ROOM), *_frames(1.5, VOICE),
                                *_frames(3.0, ROOM), path='/?call_id=7&user_id=42')
        self.assertEqual(socket.finals(), [SAID])
        self.assertEqual([a[2] for a in segments], [SAID])

    def test_reading_never_waits_on_a_slow_transcription(self):
        read_when_done = []
        socket_box = []

        def _slow(buf, keep_buffer=False, language=None, kind='final', languages=None):
            time.sleep(0.4)
            read_when_done.append(socket_box[0].consumed)
            return ('hel', 'en')

        frames = _frames(6.0, VOICE)
        socket = _Socket(frames)
        socket_box.append(socket)
        with mock.patch.object(wt, '_transcribe_buffer', _slow):
            _serve(socket)
        self.assertTrue(read_when_done, 'no transcription ran')
        self.assertEqual(read_when_done[0], len(frames),
                         'the reader stopped while Whisper was working')

    def test_finals_leave_in_the_order_they_were_spoken(self):
        lock, calls = threading.Lock(), []

        def _transcribe(buf, keep_buffer=False, language=None, kind='final', languages=None):
            if keep_buffer:
                return ('', 'en')
            with lock:
                calls.append(1)
                first = len(calls) == 1
            if first:
                time.sleep(0.3)
            return ('first' if first else 'second', 'en')

        socket = self._speak(*_frames(1.5, VOICE), FINAL, *_frames(1.5, VOICE), FINAL,
                             transcribe=_transcribe)
        self.assertEqual(socket.finals(), ['first', 'second'])

    def test_a_final_never_lands_before_the_interim_still_decoding(self):
        # rv_4594: a slow interim sent after its final put stale words back
        # on the page under the finished sentence.
        def _transcribe(buf, keep_buffer=False, language=None, kind='final', languages=None):
            if keep_buffer:
                time.sleep(0.4)
                return ('hel', 'en')
            return (SAID, 'en')

        socket = self._speak(*_frames(2.0, VOICE), FINAL, transcribe=_transcribe)
        # The page's flush ends with {flushed: true} after its final (S-flush).
        kinds = [m.get('is_final') for m in socket.sent if 'text' in m]
        self.assertIn(False, kinds, 'no interim ran')
        self.assertEqual(kinds[-1], True, socket.sent)

    def test_the_end_of_a_stream_is_logged_with_its_close_code(self):
        socket = _Socket(_frames(2.0, VOICE), close_code=1011,
                         close_reason='keepalive ping timeout')
        with mock.patch.object(wt, '_transcribe_buffer', _stand_in()), \
                self.assertLogs(wt.logger, level='INFO') as seen:
            _serve(socket)
        ended = [r for r in seen.output if 'STT stream ended' in r]
        self.assertEqual(len(ended), 1, seen.output)
        self.assertIn('1011', ended[0])
        self.assertIn('keepalive ping timeout', ended[0])
        self.assertIn('2.0 s of audio received', ended[0])


class TheDesktopMicReachesTheVoiceWindow(unittest.TestCase):

    def setUp(self):
        p = mock.patch.object(wt, '_maybe_ingest_audio_sensor')
        p.start()
        self.addCleanup(p.stop)

    def _heard(self, path):
        heard = mock.Mock()
        utterance = _audio(2.0, VOICE)
        socket = _Socket([utterance, FINAL], path=path)
        with mock.patch.object(wt, '_transcribe_buffer', _stand_in()), \
                mock.patch.object(wt, '_hear_voice', heard):
            _serve(socket)
            deadline = time.time() + 2.0
            while not heard.called and time.time() < deadline:
                time.sleep(0.02)
            time.sleep(0.1)
        return heard, utterance

    def test_a_final_on_a_signed_in_mic_is_told_apart_once(self):
        heard, utterance = self._heard('/?user_id=42')
        heard.assert_called_once_with('42', utterance, SAID)

    def test_a_call_leaves_its_speakers_to_the_diarizer(self):
        heard, _ = self._heard('/?call_id=7&user_id=42')
        heard.assert_not_called()

    def test_the_voice_reader_takes_live_mic_bytes_without_a_file(self):
        from integrations.audio import voiceprint
        pcm = array.array('h', [16384, -16384, 0]).tobytes() + b'\x01'
        self.assertEqual(list(voiceprint.read_audio(pcm)), [0.5, -0.5, 0.0])


def _naming(user_id):
    """The page's config naming whose mic this is (#345)."""
    return json.dumps({'type': 'config', 'user_id': user_id})


class APersonThePageNamesLater(unittest.TestCase):
    """#345, live 2026-12-09: the desktop mic opened at 14:42:45 before the
    page knew who was signed in, so its URL carried no user_id.  For 2.5 h
    nothing was narrowed to the person's languages (124 language detections,
    0 narrowed; room noise decoded as 'nn' looped, decode p90 5.1 s) and no
    final was heard for a voice.  The mic is always on, so the stream never
    reopens: the page names the person on the open stream, in the same
    {type:config} message it already sends, and the next final is the
    person's.  Read through what a final visibly does: the languages its
    decode is given and the voice window it is heard for."""

    def setUp(self):
        # The learner's own record of whose speech a final is (call_id,
        # user_id, pcm, text, lang): a call's speaker shows here.
        p = mock.patch.object(wt, '_maybe_ingest_audio_sensor')
        self.ingest = p.start()
        self.addCleanup(p.stop)

    def _serve_finals(self, path, messages, finals):
        heard = mock.Mock()
        given, narrowed_for = [], []   # each final decode's languages; who they were read for
        self.captions = []             # each caption decode's languages

        def _transcribe(buf, keep_buffer=False, language=None, kind='final', languages=None):
            if keep_buffer:
                self.captions.append(languages)
                return ('hel', 'en')
            given.append(languages)
            return (SAID, 'en')

        def _narrowing(person, language=None):
            if not person:
                return None
            narrowed_for.append(person)
            return ['ta', 'en']

        socket = _Socket(messages, path=path)
        with mock.patch.object(wt, '_transcribe_buffer', _transcribe), \
                mock.patch.object(wt, '_narrowing_languages', _narrowing), \
                mock.patch.object(wt, '_hear_voice', heard):
            _serve(socket)
            deadline = time.time() + 2.0
            while len(given) < finals and time.time() < deadline:
                time.sleep(0.02)
            time.sleep(0.1)
        return heard, given, narrowed_for

    def test_a_person_named_after_the_mic_opened_is_heard_and_narrowed(self):
        utterance = _audio(2.0, VOICE)
        heard, languages, narrowed_for = self._serve_finals(
            '/', [utterance, _naming('u1'), FINAL], finals=1)
        self.assertEqual(languages, [['ta', 'en']])
        # Asked for the interims as well as the final: who, not how often.
        self.assertEqual(set(narrowed_for), {'u1'})
        heard.assert_called_once_with('u1', utterance, SAID)

    def test_a_person_named_before_any_audio_counts_from_the_first_final(self):
        utterance = _audio(2.0, VOICE)
        heard, languages, _ = self._serve_finals(
            '/', [_naming('u1'), utterance, FINAL], finals=1)
        self.assertEqual(languages, [['ta', 'en']])
        heard.assert_called_once_with('u1', utterance, SAID)
        # The captions shown while the person speaks are read in their
        # languages too, not only the final (rv_345 code review m1).
        self.assertTrue(self.captions)
        self.assertEqual([c for c in self.captions if c != ['ta', 'en']], [])

    def test_a_mic_nobody_named_is_neither_narrowed_nor_heard(self):
        heard, languages, narrowed_for = self._serve_finals(
            '/', [_audio(2.0, VOICE), FINAL], finals=1)
        self.assertEqual(languages, [None])
        self.assertEqual(narrowed_for, [])
        heard.assert_not_called()

    def test_a_call_keeps_the_speaker_its_url_named(self):
        heard, languages, narrowed_for = self._serve_finals(
            '/?call_id=7&user_id=42', [_audio(2.0, VOICE), _naming('u2'), FINAL], finals=1)
        self.assertEqual(languages, [None])
        self.assertEqual(narrowed_for, [])
        heard.assert_not_called()
        # Narrowing and voices skip a call on their own, so they cannot show
        # an overwrite; whose speech the call's final is can (rv_345 code
        # review M1): still the speaker its URL named.
        self.assertTrue(self.ingest.called)
        self.assertEqual({c.args[:2] for c in self.ingest.call_args_list}, {('7', '42')})

    def test_a_person_the_url_named_is_not_renamed_by_a_config(self):
        # #253 rv_253a F1: a phone's stream reaches here over its link with
        # the URL's user_id set by the desktop to the admitted link's user;
        # a config naming another person must not move its audio to them.
        utterance = _audio(2.0, VOICE)
        heard, languages, narrowed_for = self._serve_finals(
            '/?user_id=42', [_naming('u2'), utterance, _naming('u3'), FINAL], finals=1)
        self.assertEqual(set(narrowed_for), {'42'})
        heard.assert_called_once_with('42', utterance, SAID)
        self.assertEqual({c.args[:2] for c in self.ingest.call_args_list}, {(None, '42')})

    def test_a_person_named_on_an_open_labelled_mic_turns_its_voices_on(self):
        # A continuous mic has speech labels; naming its person afterwards
        # must turn their voices on, which asks for the speaker model once
        # (rv_345 F2 through the handler, code review M2).
        with mock.patch.object(wt._SpeechLabels, 'hear_voices') as hear_voices:
            self._serve_finals(
                '/', [CONTINUOUS, *_frames(1.0, VOICE), _naming('u1'),
                      *_frames(1.0, VOICE), FINAL], finals=1)
        self.assertEqual(hear_voices.call_count, 1)

    def test_an_empty_or_non_text_name_leaves_the_person_as_it_was(self):
        utterance = _audio(2.0, VOICE)
        heard, languages, narrowed_for = self._serve_finals(
            '/?user_id=42',
            [_naming(''), _naming('   '), _naming(5), _naming(None), utterance, FINAL],
            finals=1)
        self.assertEqual(set(narrowed_for), {'42'})
        heard.assert_called_once_with('42', utterance, SAID)


class APersonNamedLateGetsTheSpeakerModel(unittest.TestCase):
    """rv_345 F2: the speaker model is asked for once, when a stream's labels
    go on with a person (_SpeechLabels.on, C7, so the first labelled final
    does not wait for its load: live 12-03).  A person the page names after
    the labels went on must ask for it then, or the first finals after
    sign-in wait for the load again."""

    def _labels_scenario(self, steps):
        asked = mock.Mock()

        async def _run():
            labels = wt._SpeechLabels(0, hears_voices=False)
            await steps(labels)
            await asyncio.sleep(0.2)
            return asked.call_count

        with mock.patch.object(wt, '_speech_labels_ready', return_value=True), \
                mock.patch.object(wt, '_speech_labeller_loaded', return_value=False), \
                mock.patch.object(wt, '_ask_for_the_speaker_model', asked):
            loop = asyncio.new_event_loop()
            try:
                return loop.run_until_complete(_run())
            finally:
                loop.close()

    def test_a_person_named_after_the_labels_went_on_asks_for_the_model_once(self):
        async def steps(labels):
            await labels.gate
            self.assertTrue(labels.on())
            labels.hear_voices()
            labels.hear_voices()
        self.assertEqual(self._labels_scenario(steps), 1)

    def test_a_person_named_before_the_labels_went_on_is_asked_for_as_they_go_on(self):
        async def steps(labels):
            labels.hear_voices()
            await labels.gate
            self.assertTrue(labels.on())
        self.assertEqual(self._labels_scenario(steps), 1)

    def test_no_person_asks_for_no_model(self):
        async def steps(labels):
            await labels.gate
            self.assertTrue(labels.on())
        self.assertEqual(self._labels_scenario(steps), 0)


if __name__ == '__main__':
    unittest.main()
