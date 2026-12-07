"""The speaker-turns model never decides that a window is not decoded.

Owner, 2026-11-30: "its filtering out geunine speech"; "remove all the
frigging hand crafted filters which fails"; "ingest each seperated source so
that the agent decides what to respond to vs what not to respond to".

HARTOS 36c049749 asked the speaker-turns model about every window before the
decode and skipped the decode when it answered "nobody spoke".  Review
rv_36c0 the same evening, then reproduced on the real library: a word that
starts at the first sample of a window is missed (10 of 36 one-word cases;
all 36 are found once 0.1 s of audio stands in front of the word).  So that
skip dropped a child's word said as the microphone opened, a trimmed voice
note, and the second half of an utterance cut by the long flush.

What this file pins: every window is decoded, whatever that model would say;
the app's own process only fetches and verifies the model's files and never
opens the native library; and native code runs only when its content is
pinned.
"""
import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from integrations.audio import speaker_turns  # noqa: E402
from integrations.service_tools import whisper_tool as wt  # noqa: E402

HEARD = json.dumps({'text': 'ball', 'language': 'en'})


class EveryWindowIsDecoded(unittest.TestCase):

    def test_a_window_the_speaker_model_hears_nobody_in_is_still_decoded(self):
        asked, decodes = [], []

        def _nobody(pcm):
            asked.append(len(pcm))
            return []

        def _chain(*a, **k):
            decodes.append(a)
            return HEARD

        # The stream's own format (PCM16 mono 16 kHz), which 36c049749 read
        # and handed to the speaker model before the decode.
        import wave
        with tempfile.NamedTemporaryFile(suffix='.wav', delete=False) as f:
            clip = f.name
        self.addCleanup(os.unlink, clip)
        with wave.open(clip, 'wb') as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(b'\x10\x00' * 16000)
        # The speaker model's two entries in the app (speech_in, diarize;
        # turns_in is deleted, rv_c3 F3): neither is asked on a decode.
        with mock.patch.object(speaker_turns, 'speech_in', _nobody), \
                mock.patch.object(speaker_turns, 'diarize', _nobody), \
                mock.patch.object(wt, '_run_engine_chain', _chain):
            out = json.loads(wt._transcribe_impl(clip))
        self.assertEqual(len(decodes), 1, 'a window was refused before the recogniser')
        self.assertEqual(out['text'], 'ball')
        self.assertEqual(asked, [], 'the whole window was pushed through the speaker model '
                                    'again on a decode call (rv_36c0 F2: 4 s at 20 s of audio)')

    def test_the_decode_step_opens_no_native_library(self):
        # Where no worker could be started the app's own process decodes
        # (_stt_call), so nothing on this path may open third-party native
        # code.  The clip is a real one in the stream's format, the kind
        # 36c049749 read and handed to the speaker model (rv_36c0 N4).
        import wave
        with tempfile.NamedTemporaryFile(suffix='.wav', delete=False) as f:
            clip = f.name
        self.addCleanup(os.unlink, clip)
        with wave.open(clip, 'wb') as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(b'\x10\x00' * 16000)
        opened = []
        with mock.patch.object(speaker_turns, '_open_native',
                               lambda: opened.append(1) or False),                 mock.patch.object(wt, '_run_engine_chain', lambda *a, **k: HEARD):
            wt._transcribe_impl(clip)
        self.assertEqual(opened, [])


class TheAppFetchesAndTheWorkerOpens(unittest.TestCase):
    # hartos-91's review, 30 Nov 2026: third-party native code is never
    # opened in the app's own process; a fault there must end a worker, not
    # the app.

    def test_loading_in_the_app_opens_no_native_library(self):
        opened = []
        loader = speaker_turns.SpeakerTurnsLoader()
        with mock.patch.object(speaker_turns, '_bind', lambda path: opened.append(path)), \
                mock.patch.object(speaker_turns, '_fetched', False), \
                mock.patch.object(speaker_turns.SpeakerTurnsLoader, 'is_downloaded',
                                  lambda self, entry: True), \
                mock.patch.object(speaker_turns.SpeakerTurnsLoader, '_verified',
                                  lambda self: True):
            self.assertTrue(loader.load(None))
            self.assertTrue(loader.is_loaded(None))
        self.assertEqual(opened, [])

    def test_weights_that_are_not_the_pinned_file_are_not_loaded(self):
        loader = speaker_turns.SpeakerTurnsLoader()
        with mock.patch.object(speaker_turns, '_fetched', False), \
                mock.patch.object(speaker_turns.SpeakerTurnsLoader, 'is_downloaded',
                                  lambda self, entry: True), \
                mock.patch.object(speaker_turns.SpeakerTurnsLoader, '_verified',
                                  lambda self: False):
            self.assertFalse(loader.load(None))
            self.assertFalse(loader.is_loaded(None))

    def test_model_setup_is_asked_when_the_files_are_missing(self):
        asked = []
        orch = mock.Mock()
        orch.ensure_loaded_async = lambda kind, **k: asked.append(kind)
        # On a platform with a pinned runtime (the Windows build here): since
        # f99df51ef ready() asks nothing where none is pinned (runtime_asset
        # None, as on Linux: test_a_platform_with_no_pinned_archive_has_no_runtime).
        pinned = 'nemo-speech-0.3.0-windows-x86_64-cpu.zip'
        with mock.patch.object(speaker_turns, 'runtime_asset',
                               lambda mode='cpu': pinned), \
                mock.patch.object(speaker_turns, '_fetched', False), \
                mock.patch.object(speaker_turns.SpeakerTurnsLoader, 'is_downloaded',
                                  lambda self, entry: False), \
                mock.patch('integrations.service_tools.model_orchestrator.get_orchestrator',
                           lambda: orch):
            self.assertFalse(speaker_turns.ready())
        self.assertEqual(asked, ['speaker_turns'])

    def test_a_worker_without_the_files_fetches_nothing(self):
        fetched = []
        with mock.patch.object(speaker_turns, '_model', None), \
                mock.patch.object(speaker_turns, '_library_path', lambda *a: None), \
                mock.patch.object(speaker_turns, '_fetch', lambda *a: fetched.append(a)), \
                mock.patch.object(speaker_turns.SpeakerTurnsLoader, 'download',
                                  lambda self, entry: fetched.append(1) or False):
            self.assertFalse(speaker_turns._open_native())
        self.assertEqual(fetched, [])


class NativeCodeRunsOnlyWhenItsContentIsPinned(unittest.TestCase):
    # rv_36c0 F7: a checksum fetched from the release beside the archive
    # proves nothing about the archive.

    def _folder(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(os.rmdir, folder)
        return folder

    def test_an_archive_that_is_not_the_pinned_one_is_removed_and_not_unpacked(self):
        folder = self._folder()
        asset = 'nemo-speech-0.3.0-windows-x86_64-cpu.zip'
        unpacked = []

        def _fetch(url, to):
            with open(to, 'wb') as f:
                f.write(b'not the release')

        with mock.patch.object(speaker_turns, 'runtime_asset', lambda: asset), \
                mock.patch.object(speaker_turns, 'model_dir', lambda: Path(folder)), \
                mock.patch.object(speaker_turns, '_fetch', _fetch), \
                mock.patch.object(speaker_turns, '_unpack', lambda *a: unpacked.append(a)):
            self.assertFalse(speaker_turns._fetch_runtime())
        self.assertEqual(unpacked, [])
        self.assertEqual(os.listdir(folder), [])

    def test_a_platform_with_no_pinned_archive_has_no_runtime(self):
        for platform_name in ('linux', 'darwin', 'sunos5'):
            with mock.patch.object(speaker_turns.sys, 'platform', platform_name):
                self.assertIsNone(speaker_turns.runtime_asset(), platform_name)

    def test_every_pin_is_a_whole_sha256(self):
        self.assertTrue(speaker_turns.RUNTIME_SHA256)
        for asset, digest in speaker_turns.RUNTIME_SHA256.items():
            self.assertIn(speaker_turns.RUNTIME_VERSION, asset)
            self.assertRegex(digest, r'^[0-9a-f]{64}$')

    def test_an_archive_member_outside_its_folder_is_refused(self):
        folder = self._folder()
        archive = os.path.join(folder, 'runtime.zip')
        self.addCleanup(os.unlink, archive)
        with zipfile.ZipFile(archive, 'w') as z:
            z.writestr('../escaped.dll', b'x')
        with self.assertRaises(RuntimeError):
            speaker_turns._unpack(Path(archive), Path(folder) / 'into')
        self.assertFalse(os.path.exists(os.path.join(folder, 'escaped.dll')))
        self.assertFalse(os.path.exists(os.path.join(folder, 'into')))


if __name__ == '__main__':
    unittest.main()
