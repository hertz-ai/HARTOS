"""An open mic whose labels check said no while the labeller's files were
still being fetched asks once more when they arrive, and labels from then on.

Live 12-03 (server_071029_to_end.log): the always-open mic's first stream
opened at 07:10:52 while the speech-labels runtime was still being fetched.
The check ran once, as the stream opened, and said no at 07:10:54.897
("speech labels off"): ready() found the files not yet on disk.  The loader
had them at 07:11:58.434, and the stream stayed unlabelled until 07:21:35
(629 s), paying three 60 s flush decodes of room on the way (07:13:19,
07:15:31, 07:16:08).  A "not yet" was kept as a "no" for the whole stream.

The check is asked once more, off the reader's loop, only on the change: the
loader was not loaded when the first check was sent and is loaded now.  At
most once per stream, and never for a stream whose loader was already loaded
when its check said no (the answer would be the same).

Through the real stream handler, as the open-mic tests run it: a socket that
hands over microphone frames, a scripted speech_in, a stand-in decode, and a
stand-in for the loader's is_loaded (SpeakerTurnsLoader).
"""
import logging
import os
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from integrations.audio import speaker_turns  # noqa: E402
from integrations.service_tools import whisper_tool as wt  # noqa: E402
from tests.unit.test_the_desktop_mic_stream_stays_alive import (  # noqa: E402
    CONTINUOUS, RATE, ROOM, SAID, VOICE, _frames)
from tests.unit.test_the_open_mic_keeps_what_the_labels_call_speech import (  # noqa: E402
    _labeller, _Mic, _serve_labelled, _transcriber)

FRAME_SAMPLES = 4096
#: The message after which the loader has its files: 10 s into the stream.
LOADED_AT = 1 + int(10.0 * RATE / FRAME_SAMPLES)
#: Voice between room, long enough to pass the 60 s ceiling without labels.
SPEECH_IN_ROOM = [CONTINUOUS, *_frames(8.0, ROOM), *_frames(1.5, VOICE), *_frames(62.0, ROOM)]


class _World:
    """The labeller's loader and the labels check, as stand-ins.  The loader
    is loaded or not; the check says yes exactly when the loader is loaded,
    unless ``says`` answers instead.  Records every check (the thread it ran
    on and its answer), whether the loader was loaded at each label window,
    every decode, and the reading thread."""

    def __init__(self, loaded=False, says=None):
        self.loaded = loaded
        self.says = says
        self.checks = []
        self.windows = []
        self.decodes = []
        self.reader = []
        self._label = _labeller()

    def check(self):
        ok = bool(self.loaded if self.says is None else self.says())
        self.checks.append((threading.get_ident(), ok))
        return ok

    def speech_in(self, pcm):
        self.windows.append(self.loaded)
        return self._label(pcm)

    def _load(self):
        self.loaded = True

    def stream(self, messages, loads_after=None):
        after = {0: lambda: self.reader.append(threading.get_ident())}
        if loads_after is not None:
            after[loads_after] = self._load
        with mock.patch.object(speaker_turns.SpeakerTurnsLoader, 'is_loaded',
                               lambda _loader, _entry: self.loaded):
            return _serve_labelled(_Mic(messages, after=after), self.speech_in,
                                   _transcriber(self.decodes), check=self.check)


def _labels_off(messages):
    """``messages`` through the real handler with a check that says no:
    (the finals sent, whole; what each final's decode was handed)."""
    decodes = []
    socket = _serve_labelled(_Mic(messages), _labeller(), _transcriber(decodes), ready=False)
    return _finals(socket), _final_audio(decodes)


def _finals(socket):
    return [m for m in socket.sent if m.get('is_final')]


def _final_audio(decodes):
    return [(k, d) for k, d in decodes if k != 'interim']


class TheLabellerArrivesMidStream(unittest.TestCase):

    def test_the_check_is_asked_again_and_ninety_seconds_of_room_never_flush(self):
        """RED on 52c9d35d2: the check ran once, as the stream opened, and its
        no held for the whole stream, so the room went to Whisper at the 60 s
        ceiling."""
        w = _World()
        with self.assertLogs(wt.logger, logging.INFO) as logs:
            socket = w.stream([CONTINUOUS, *_frames(90.0, ROOM)], loads_after=LOADED_AT)
        self.assertEqual([ok for _t, ok in w.checks], [False, True],
                         'the check was not asked again when the labeller arrived')
        self.assertTrue(w.windows, 'no label window was asked after the labeller arrived')
        self.assertTrue(all(w.windows), 'a label window was asked before the labeller arrived')
        kinds = [k for k, _ in w.decodes]
        self.assertNotIn('flush', kinds, 'the room was decoded at the 60 s ceiling')
        # No final: the labels judge the stream's first second like the rest
        # of the room (C2), as on a stream labelled from its start.
        self.assertEqual([k for k, _ in _final_audio(w.decodes)], [])
        self.assertEqual(socket.sent, [])
        said = [r for r in logs.output if 'STT stream: speech labels' in r]
        self.assertEqual(len(said), 2, said)
        self.assertIn('speech labels off', said[0])
        self.assertIn('speech labels on', said[1])

    def test_both_checks_run_off_the_reading_thread(self):
        # The check hashes the runtime and the weights (_pins_hold), and never
        # does so on an event loop: on the reader's loop the re-check would say
        # no, since the first check kept no pin answer.
        w = _World()
        w.stream([CONTINUOUS, *_frames(15.0, ROOM)], loads_after=LOADED_AT)
        self.assertEqual(len(w.checks), 2)
        self.assertNotIn(w.reader[0], [t for t, _ok in w.checks])


class NoReCheck(unittest.TestCase):

    def test_a_no_with_the_labeller_already_loaded_is_not_asked_again(self):
        # The loader was loaded when the check said no (no mode of the
        # labeller runs here, or the pins do not hold): nothing changed.
        w = _World(loaded=True, says=lambda: False)
        w.stream([CONTINUOUS, *_frames(20.0, ROOM)])
        self.assertEqual(len(w.checks), 1)
        self.assertEqual(w.windows, [])

    def test_a_labeller_that_never_arrives_streams_as_without_labels(self):
        w = _World()
        socket = w.stream(SPEECH_IN_ROOM)
        self.assertEqual(len(w.checks), 1)
        self.assertEqual(w.windows, [])
        finals, audio = _labels_off(SPEECH_IN_ROOM)
        self.assertEqual(_finals(socket), finals)
        self.assertEqual(_final_audio(w.decodes), audio)
        self.assertEqual(socket.finals(), [SAID])

    def test_the_check_is_asked_again_at_most_once(self):
        # The labeller arrives and the second check still says no: the loader
        # stays loaded for the rest of the stream, and nothing asks a third
        # time.  The stream is the one without labels.
        w = _World(says=lambda: False)
        socket = w.stream(SPEECH_IN_ROOM, loads_after=LOADED_AT)
        self.assertEqual([ok for _t, ok in w.checks], [False, False])
        self.assertEqual(w.windows, [])
        finals, audio = _labels_off(SPEECH_IN_ROOM)
        self.assertEqual(_finals(socket), finals)
        self.assertEqual(_final_audio(w.decodes), audio)


if __name__ == '__main__':
    unittest.main()
