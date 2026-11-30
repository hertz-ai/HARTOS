"""The speaker-turns model is fed one stream per microphone, in a worker of
its own, and what it says is logged and decides nothing.

Design D6, step (a), after review rv_36c0 (hartos-91, 30 Nov 2026).  Fed a
window at a time (HARTOS 36c049749), the model missed a word that started at
the first sample of the window (10 of 36 cases) and the whole window was
pushed again on every decode (4 s at 20 s of audio).  Fed every frame once on
one stream per microphone, it always has what came before: measured that
evening through this code, a word starting exactly where a window would have
started was found 12 of 12 times, with labels trailing the audio by 0.9 to
1.0 s at microphone speed and the worker holding 172 MB of RAM.

What this file pins: each frame reaches the feed once and in order; the
stream is closed when the microphone goes; a final is sent whatever the feed
says or fails to say; the worker keeps one stream per microphone; and the
native library is opened only when every file beside it is the pinned one.
"""
import base64
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from integrations.audio import speaker_turns  # noqa: E402
from integrations.service_tools import whisper_tool as wt  # noqa: E402
from tests.unit.test_the_desktop_mic_stream_stays_alive import (  # noqa: E402
    CONTINUOUS, FINAL, ROOM, SAID, VOICE, _Socket, _frames, _serve, _stand_in)


class _Feed:
    def __init__(self, turns=None, fail=False):
        self.pushed, self.closed, self.asked = [], 0, []
        self._turns, self._fail = turns, fail

    def push(self, pcm):
        self.pushed.append(bytes(pcm))

    def turns(self, from_s, to_s):
        self.asked.append((from_s, to_s))
        if self._fail:
            raise RuntimeError('worker gone')
        return self._turns

    def close(self):
        self.closed += 1


class TheMicrophoneFeedsEveryFrameOnce(unittest.TestCase):

    def setUp(self):
        p = mock.patch.object(wt, '_maybe_ingest_audio_sensor')
        p.start()
        self.addCleanup(p.stop)

    def _speak(self, feed, *messages):
        socket = _Socket(messages)
        with mock.patch.object(wt, '_transcribe_buffer', _stand_in()), \
                mock.patch.object(wt, '_speaker_turns_feed', lambda user_id, ws: feed), \
                mock.patch.object(wt, '_run_off_the_loop', _inline):
            _serve(socket)
        return socket

    def test_each_frame_reaches_the_feed_once_and_in_order(self):
        frames = [*_frames(1.0, ROOM), *_frames(1.5, VOICE)]
        feed = _Feed()
        self._speak(feed, CONTINUOUS, *frames, FINAL)
        self.assertEqual(feed.pushed, [bytes(f) for f in frames])

    def test_the_stream_is_closed_when_the_microphone_goes(self):
        feed = _Feed()
        self._speak(feed, CONTINUOUS, *_frames(1.0, VOICE), FINAL)
        self.assertEqual(feed.closed, 1)

    def test_a_final_is_sent_when_the_feed_knows_nothing(self):
        socket = self._speak(_Feed(turns=None), CONTINUOUS, *_frames(1.5, VOICE), FINAL)
        self.assertEqual(socket.finals(), [SAID])

    def test_a_final_is_sent_when_the_feed_says_nobody_spoke(self):
        # 36c049749 dropped the words here.  A label never drops anything.
        nobody = {'turns': [], 'heard_s': 1.5, 'labelled_s': 1.5}
        socket = self._speak(_Feed(turns=nobody), CONTINUOUS, *_frames(1.5, VOICE), FINAL)
        self.assertEqual(socket.finals(), [SAID])

    def test_a_final_is_sent_when_the_feed_fails(self):
        feed = _Feed(fail=True)
        socket = self._speak(feed, CONTINUOUS, *_frames(1.5, VOICE), FINAL)
        self.assertEqual(socket.finals(), [SAID])
        self.assertEqual(len(feed.asked), 1, 'the labels were not read at the final')

    def test_the_final_asks_about_its_own_span_of_the_stream(self):
        feed = _Feed(turns={'turns': [[1.2, 2.3, 1]], 'heard_s': 2.5, 'labelled_s': 1.9})
        with self.assertLogs(wt.logger, 'INFO') as logs:
            self._speak(feed, CONTINUOUS, *_frames(1.0, ROOM), *_frames(1.5, VOICE), FINAL)
        (from_s, to_s), = feed.asked
        self.assertAlmostEqual(to_s, 2.5, places=1)
        self.assertAlmostEqual(from_s, 0.0, places=1)
        line = next(m for m in logs.output if 'speaker turn' in m)
        self.assertIn('1 speaker turn(s) by 1 voice(s)', line)
        self.assertIn('trail the audio by 0.60 s', line)

    def test_the_span_is_the_utterance_though_the_decode_empties_the_buffer(self):
        # The real final decode empties the buffer it was handed
        # (_transcribe_buffer, keep_buffer False).  15aa7ffa1 measured the
        # buffer after the decode, so every final asked about a span of no
        # length and its line read "0.0 s of audio, 0 speaker turn(s)".
        def _emptying(buf, keep_buffer=False, language=None, kind='final'):
            if keep_buffer:
                return ('hel', 'en')
            buf.seek(0)
            buf.truncate(0)
            return (SAID, 'en')

        feed = _Feed(turns={'turns': [[0.2, 1.4, 1]], 'heard_s': 1.5, 'labelled_s': 1.5})
        socket = _Socket((CONTINUOUS, *_frames(1.5, VOICE), FINAL))
        with mock.patch.object(wt, '_transcribe_buffer', _emptying), \
                mock.patch.object(wt, '_speaker_turns_feed', lambda user_id, ws: feed), \
                mock.patch.object(wt, '_run_off_the_loop', _inline):
            _serve(socket)
        (from_s, to_s), = feed.asked
        self.assertAlmostEqual(to_s - from_s, 1.5, places=1)

    def test_without_the_model_the_stream_is_as_it_was(self):
        socket = self._speak(None, CONTINUOUS, *_frames(1.5, VOICE), FINAL)
        self.assertEqual(socket.finals(), [SAID])

    def test_a_test_process_never_starts_the_real_worker(self):
        with mock.patch.object(speaker_turns, 'ready', lambda: True), \
                mock.patch.object(speaker_turns, '_send') as sent:
            self.assertIsNone(speaker_turns.feed('someone:1'))
        sent.assert_not_called()


def _inline(work):
    """Runs the read where it is started, so the test sees its log line; a
    failure is logged as the real one is."""
    try:
        work()
    except Exception:
        wt.logger.warning('STT stream: a background read failed', exc_info=True)


class _Stream:
    made = 0

    def __init__(self, lib, model):
        type(self).made += 1
        self.pcm, self.closed = b'', False

    def push(self, pcm):
        self.pcm += pcm

    def heard_s(self):
        return len(self.pcm) / 32000.0

    def labelled_s(self):
        return max(0.0, self.heard_s() - 0.6)

    def segments(self):
        return [(0.5, 1.0, 1), (2.0, 2.5, 2), (4.0, 4.5, 1)]

    def close(self):
        self.closed = True


class TheWorkerKeepsOneStreamPerMicrophone(unittest.TestCase):

    def setUp(self):
        _Stream.made = 0
        for p in (mock.patch.object(speaker_turns, 'Stream', _Stream),
                  mock.patch.object(speaker_turns, '_streams', {})):
            p.start()
            self.addCleanup(p.stop)

    def _ask(self, **req):
        return speaker_turns._synthesize(True, req)

    def _push(self, key, seconds):
        pcm = base64.b64encode(b'\x01\x00' * int(16000 * seconds)).decode('ascii')
        return self._ask(op='push', stream=key, pcm=pcm)

    def test_pushes_to_one_microphone_grow_one_stream(self):
        self._push('a', 1.0)
        out = self._push('a', 1.5)
        self.assertEqual(_Stream.made, 1)
        self.assertEqual(out['heard_s'], 2.5)

    def test_two_microphones_have_a_stream_each(self):
        self._push('a', 1.0)
        self._push('b', 2.0)
        self.assertEqual(_Stream.made, 2)
        self.assertEqual(self._ask(op='turns', stream='a')['heard_s'], 1.0)

    def test_turns_are_the_ones_inside_the_span_asked_for(self):
        self._push('a', 5.0)
        out = self._ask(op='turns', stream='a', from_s=1.5, to_s=3.0)
        self.assertEqual(out['turns'], [[2.0, 2.5, 2]])
        self.assertEqual(out['labelled_s'], 4.4)

    def test_a_stream_that_was_never_fed_is_not_known(self):
        self.assertEqual(self._ask(op='turns', stream='nobody'), {'turns': None})

    def test_closing_frees_the_stream_and_a_new_push_starts_another(self):
        self._push('a', 1.0)
        stream = speaker_turns._streams['a']
        self.assertEqual(self._ask(op='close', stream='a'), {'closed': True})
        self.assertTrue(stream.closed)
        self.assertEqual(self._push('a', 0.5)['heard_s'], 0.5)

    def test_an_unknown_op_and_a_missing_stream_name_are_refused_with_the_reason(self):
        self.assertIn('unknown op', self._ask(op='sing', stream='a')['error'])
        self.assertIn('no stream', self._ask(op='push')['error'])

    def test_the_answer_is_json(self):
        json.dumps(self._push('a', 1.0))


class TheLibraryOpensOnlyWhenEveryFileIsThePinnedOne(unittest.TestCase):
    # rv_36c0 F7/N2: files already on disk were trusted unread.

    ASSET = 'nemo-speech-0.3.0-windows-x86_64-cpu.zip'

    def _runtime(self, files):
        folder = Path(tempfile.mkdtemp())
        for name, data in files.items():
            (folder / name).write_bytes(data)
        # Cleanups run last-added first: the files go, then the folder.
        self.addCleanup(folder.rmdir)
        self.addCleanup(lambda: [f.unlink() for f in folder.iterdir()])
        return folder

    def _check(self, files, pins):
        folder = self._runtime(files)
        with mock.patch.object(speaker_turns, 'runtime_asset', lambda: self.ASSET), \
                mock.patch.object(speaker_turns, '_library_path', lambda: folder / 'lib.dll'), \
                mock.patch.dict(speaker_turns.RUNTIME_FILES_SHA256, {self.ASSET: pins}):
            return speaker_turns.runtime_is_the_pinned_one()

    def _sha(self, data):
        import hashlib
        return hashlib.sha256(data).hexdigest()

    def test_the_pinned_files_and_nothing_else_pass(self):
        files = {'lib.dll': b'library', 'dep.dll': b'dependency'}
        self.assertTrue(self._check(files, {n: self._sha(d) for n, d in files.items()}))

    def test_a_changed_file_fails(self):
        pins = {'lib.dll': self._sha(b'library'), 'dep.dll': self._sha(b'dependency')}
        self.assertFalse(self._check({'lib.dll': b'library', 'dep.dll': b'swapped'}, pins))

    def test_a_file_that_is_not_pinned_fails(self):
        pins = {'lib.dll': self._sha(b'library')}
        self.assertFalse(self._check({'lib.dll': b'library', 'planted.dll': b'x'}, pins))

    def test_a_missing_file_fails(self):
        pins = {'lib.dll': self._sha(b'library'), 'dep.dll': self._sha(b'dependency')}
        self.assertFalse(self._check({'lib.dll': b'library'}, pins))

    def test_the_library_is_not_opened_when_the_check_fails(self):
        opened = []
        folder = self._runtime({'lib.dll': b'library'})
        weights = folder / 'weights.gguf'
        weights.write_bytes(b'w')
        with mock.patch.object(speaker_turns, '_model', None), \
                mock.patch.object(speaker_turns, '_library_path', lambda: folder / 'lib.dll'), \
                mock.patch.object(speaker_turns, 'model_path', lambda: weights), \
                mock.patch.object(speaker_turns, 'runtime_is_the_pinned_one', lambda: False), \
                mock.patch.object(speaker_turns, '_bind', lambda path: opened.append(path)):
            self.assertFalse(speaker_turns._open_native())
        self.assertEqual(opened, [])

    def test_every_pinned_file_is_a_whole_sha256_and_the_library_is_among_them(self):
        pins = speaker_turns.RUNTIME_FILES_SHA256[self.ASSET]
        self.assertIn('nemo_speech_asr_c.dll', pins)
        for name, digest in pins.items():
            self.assertRegex(digest, r'^[0-9a-f]{64}$', name)


if __name__ == '__main__':
    unittest.main()
