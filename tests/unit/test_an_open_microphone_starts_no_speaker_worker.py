"""The speaker-turns worker keeps one stream per microphone and opens its
native library only when every file beside it is the pinned one.  Nothing
feeds it from the microphone yet.

Design D6, step (a).  HARTOS 15aa7ffa1 fed every microphone frame to this
worker and logged what it labelled.  Review rv_36c0 rejected that commit: an
open microphone cost 1.2 to 2.5 CPU cores for a log line nobody read (the
commit said a seventh of a core), a worker that refused to load was started
again about every 0.8 s, and the queue to it had no bound.  This file pins
the forward fix (the microphone feeds nothing) and what stays true of the
worker itself.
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
    CONTINUOUS, FINAL, SAID, VOICE, _Socket, _frames, _serve, _stand_in)


class AnOpenMicrophoneStartsNoSpeakerWorkerYet(unittest.TestCase):
    # Review rv_36c0 of 15aa7ffa1 (C1), then measured again by the author:
    # fed at microphone speed the model uses about 2 CPU-seconds per second
    # of audio, whatever thread count is asked for (2.0, 2.1, 2.1, 1.9 at the
    # library's own choice, 1, 2 and 4 threads).  With no push-to-talk the
    # microphone is always open, so that was two busy cores for a log line
    # nobody read.  The stream handler feeds nothing until that cost has an
    # owner's yes and the labels have a reader.

    def test_a_stream_with_speech_asks_for_no_feed(self):
        asked = []
        socket = _Socket((CONTINUOUS, *_frames(1.5, VOICE), FINAL))
        with mock.patch.object(wt, '_maybe_ingest_audio_sensor'),                 mock.patch.object(wt, '_transcribe_buffer', _stand_in()),                 mock.patch.object(speaker_turns, 'feed',
                                  lambda key: asked.append(key)),                 mock.patch.object(speaker_turns, 'ready',
                                  lambda: asked.append('ready') or False):
            _serve(socket)
        self.assertEqual(asked, [])
        self.assertEqual(socket.finals(), [SAID])

    def test_a_test_process_never_starts_the_real_worker(self):
        with mock.patch.object(speaker_turns, 'ready', lambda: True),                 mock.patch.object(speaker_turns, '_send') as sent:
            self.assertIsNone(speaker_turns.feed('someone:1'))
        sent.assert_not_called()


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
        with mock.patch.object(speaker_turns, 'runtime_asset', lambda *a: self.ASSET), \
                mock.patch.object(speaker_turns, '_library_path', lambda *a: folder / 'lib.dll'), \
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
                mock.patch.object(speaker_turns, '_library_path', lambda *a: folder / 'lib.dll'), \
                mock.patch.object(speaker_turns, 'model_path', lambda: weights), \
                mock.patch.object(speaker_turns, 'runtime_is_the_pinned_one', lambda *a: False), \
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
