"""A flush the page asks for ({"control": "final"}) always ends with one
{"flushed": true}, sent after any final for it (S-flush, 12-03).

rv_9403 F2: a mic stop's page sends {control: final} and closes the STT
socket on a 500 ms timer (Demopage finish(500)), because the server says
nothing when a client flush's decode has no words: _emit_final sends a final
only with text, and _end_shown sends the empty final only when words were
shown.  So the page cannot tell when the flush is over, and a final that takes
longer than the timer is lost.  Now each 'client' final ends with exactly one
{"flushed": true} (no text, no is_final, so no page reader takes it for
words), on the same socket, after that flush's final and its empty end, every
time.  impl_mic's page half closes the socket on it.  A pause final or a
ceiling final sends none.

Through the real stream handler with Whisper stood in for.
"""
import unittest
from unittest import mock

from integrations.service_tools import whisper_tool as wt
from tests.unit.test_the_desktop_mic_stream_stays_alive import (
    CONTINUOUS, FINAL, ROOM, SAID, VOICE, _frames, _hearing_model, _PacedSocket, _serve,
    _Socket, _stand_in)

MARKER = {'flushed': True}
EMPTY_END = {'text': '', 'is_final': True}


class AClientFlushEndsWithAMarker(unittest.TestCase):

    def setUp(self):
        p = mock.patch.object(wt, '_maybe_ingest_audio_sensor')
        p.start()
        self.addCleanup(p.stop)

    def _serve(self, socket, transcribe):
        with mock.patch.object(wt, '_transcribe_buffer', transcribe):
            _serve(socket)
        return socket

    def test_an_empty_flush_gets_the_marker_alone(self):
        """RED on HEAD: the server sent nothing at all."""
        socket = self._serve(_Socket([FINAL]), _stand_in(final_text='', interim_text=''))
        self.assertEqual(socket.sent, [MARKER])

    def test_a_flush_with_words_sends_its_final_then_the_marker(self):
        socket = self._serve(_Socket([*_frames(1.5, VOICE), FINAL]), _stand_in())
        self.assertEqual(socket.finals(), [SAID])
        self.assertEqual(socket.sent.count(MARKER), 1)
        self.assertEqual(socket.sent[-1], MARKER)
        final_at = max(i for i, m in enumerate(socket.sent) if m.get('text') == SAID)
        self.assertLess(final_at, len(socket.sent) - 1)

    def test_a_flush_whose_shown_words_end_empty_sends_the_end_then_the_marker(self):
        socket = self._serve(_PacedSocket([*_frames(1.5, VOICE), FINAL]),
                             _stand_in(final_text='', interim_text='hel'))
        self.assertTrue(any(m.get('text') == 'hel' for m in socket.sent), 'no words were shown')
        self.assertEqual(socket.sent[-2:], [EMPTY_END, MARKER])
        self.assertEqual(socket.sent.count(MARKER), 1)

    def test_a_pause_final_gets_no_marker(self):
        socket = self._serve(_PacedSocket([CONTINUOUS, *_frames(1.0, ROOM),
                                           *_frames(1.5, VOICE), *_frames(3.0, ROOM)]),
                             _hearing_model())
        self.assertEqual(socket.finals(), [SAID])
        self.assertNotIn(MARKER, socket.sent)
