"""No hand-written loudness rule throws audio away before a model hears it.

Owner, 2026-11-30, after speaking to a fresh install and getting no
transcription: "its filtering out geunine speech" and "remove all the
frigging hand crafted filters which fails".

Measured that evening on build #18: the speech model alone wrote 22 of 23
words of five room sentences; the losses were in front of it.  On an open mic
a voice under the loudness line (400, or 1.2 x the room) was trimmed down to
the newest 6 s while "nobody had spoken", and a final holding only such audio
was dropped as "room only" (a 6.1 s hold at 18:35:21 IST).  "ball" at RMS
~297 is real speech under that line.

What this file pins: on a mic that stays open, audio the page sent is still
in the buffer when the utterance ends, and an end from the page is decoded
whatever its loudness.  What the words are is the model's to say.
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from integrations.service_tools import whisper_tool as wt  # noqa: E402
from tests.unit.test_the_desktop_mic_stream_stays_alive import (  # noqa: E402
    CONTINUOUS, FINAL, ROOM, SAID, _PacedSocket, _Socket, _audio, _frames,
    _hearing_model, _serve, _stand_in)

QUIET_VOICE = 300   # real speech under the 400 loudness line ("ball" measured ~297)


class AQuietVoiceReachesTheModel(unittest.TestCase):

    def setUp(self):
        p = mock.patch.object(wt, '_maybe_ingest_audio_sensor')
        p.start()
        self.addCleanup(p.stop)

    def _speak(self, *messages, transcribe=None):
        socket = _Socket(messages)
        with mock.patch.object(wt, '_transcribe_buffer', transcribe or _stand_in()):
            _serve(socket)
        return socket

    def test_twelve_seconds_of_quiet_voice_are_all_decoded_when_the_page_ends_it(self):
        sizes = []
        socket = self._speak(CONTINUOUS, *_frames(2.0, ROOM), *_frames(12.0, QUIET_VOICE),
                             FINAL, transcribe=_stand_in(final_sizes=sizes))
        self.assertEqual(socket.finals(), [SAID])
        self.assertGreaterEqual(sizes[0], len(_audio(12.0, QUIET_VOICE)),
                                'audio was thrown away before the model heard it')

    def test_an_end_from_the_page_is_decoded_however_quiet_the_audio(self):
        socket = self._speak(CONTINUOUS, *_frames(3.0, QUIET_VOICE), FINAL)
        self.assertEqual(socket.finals(), [SAID])

    def test_quiet_audio_is_still_there_when_the_long_buffer_is_decoded(self):
        # With nothing trimmed, a quiet spell reaches the long-buffer decode
        # whole, as on 2026-10-30; the model decides whether it holds words.
        sizes = []
        seconds = wt.STREAM_MAX_BUFFER_BYTES / (2.0 * wt.STREAM_SAMPLE_RATE) + 1.0
        self._speak(CONTINUOUS, *_frames(seconds, QUIET_VOICE),
                    transcribe=_stand_in(final_sizes=sizes))
        self.assertTrue(sizes, 'the quiet audio never reached the model')
        self.assertGreaterEqual(sizes[0], wt.STREAM_MAX_BUFFER_BYTES)


class ThePauseIsTheWordsStopping(unittest.TestCase):
    # Owner 2026-11-30: "wrong the pause decided" (the chat page of 30 Oct
    # sent 1 s after the last new words) and "ideally the pause shd decide
    # them".  The loudness gate decided it from 24 Nov, so a voice under its
    # line never ended an utterance.

    def setUp(self):
        p = mock.patch.object(wt, '_maybe_ingest_audio_sensor')
        p.start()
        self.addCleanup(p.stop)

    def _speak(self, *messages, calls=None):
        socket = _PacedSocket(messages)
        with mock.patch.object(wt, '_transcribe_buffer', _hearing_model(calls)):
            _serve(socket)
        return socket

    def test_a_quiet_voice_gets_its_final_when_its_words_stop(self):
        kinds = []
        socket = self._speak(CONTINUOUS, *_frames(2.0, ROOM), *_frames(3.0, QUIET_VOICE),
                             *_frames(5.0, ROOM), calls=kinds)
        self.assertEqual(socket.finals(), [SAID])
        self.assertEqual(kinds[:1], ['pause'], 'the utterance did not end on its pause')

    def test_a_loud_voice_gets_one_final_not_two(self):
        socket = self._speak(CONTINUOUS, *_frames(1.0, ROOM), *_frames(3.0, 3000),
                             *_frames(5.0, ROOM))
        self.assertEqual(socket.finals(), [SAID])

    def test_a_room_with_no_words_ends_nothing_on_a_pause(self):
        kinds = []
        self._speak(CONTINUOUS, *_frames(20.0, ROOM), calls=kinds)
        self.assertNotIn('pause', kinds)

    def test_words_still_coming_do_not_end_the_utterance(self):
        kinds = []
        self._speak(CONTINUOUS, *_frames(1.0, ROOM), *_frames(8.0, QUIET_VOICE), calls=kinds)
        self.assertNotIn('pause', kinds)


if __name__ == '__main__':
    unittest.main()
