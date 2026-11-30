"""Who spoke when is heard before any words are written.

Owner, 2026-11-30: "remove all the frigging hand crafted filters which fails
and keep only the spkdn or the pipeline i gave"; "attend to persona first";
"diarization responsibility is seperate sources but ingest each seperated
source so that the agent decides what to respond to".

Measured that evening: with every hand-written filter off, the recogniser
wrote words for 20 of 24 windows of noise ("Thank you."); the speaker-turns
model heard speech in 0 of those 24 and in 132 of 132 clips of speech
(English and Tamil, a fan running, a tenth of normal loudness, child pitch).

What this file pins: a window the speaker-turns model hears nobody in is not
decoded; a window with a voice is decoded and its answer says who spoke
when; and where that model is not on the machine the window is decoded as
before ("not known" is never "nobody spoke").
"""
import json
import os
import sys
import tempfile
import unittest
import wave
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from integrations.audio import speaker_turns  # noqa: E402
from integrations.service_tools import whisper_tool as wt  # noqa: E402

HEARD = json.dumps({'text': 'I want the red ball', 'language': 'en'})


class TheWindowIsHeardBeforeItIsDecoded(unittest.TestCase):

    def _transcribe(self, turns):
        decodes = []

        def _chain(*a, **k):
            decodes.append(a)
            return HEARD

        with mock.patch.object(wt, '_speaker_turns_of', lambda path: turns), \
                mock.patch.object(wt, '_run_engine_chain', _chain):
            return json.loads(wt._transcribe_impl('clip.wav')), decodes

    def test_a_window_nobody_speaks_in_is_not_decoded(self):
        out, decodes = self._transcribe([])
        self.assertEqual(decodes, [], 'the recogniser was asked to write words for a room')
        self.assertEqual((out['text'], out['language']), ('', 'unknown'))
        self.assertEqual(out[wt.SPEAKER_TURNS], [])

    def test_a_window_with_a_voice_is_decoded_and_says_who_spoke_when(self):
        out, decodes = self._transcribe([(0.81, 1.59, 1), (2.17, 3.42, 2)])
        self.assertEqual(len(decodes), 1)
        self.assertEqual(out['text'], 'I want the red ball')
        self.assertEqual(out[wt.SPEAKER_TURNS], [[0.81, 1.59, 1], [2.17, 3.42, 2]])

    def test_where_the_model_is_absent_the_window_is_decoded_as_before(self):
        out, decodes = self._transcribe(None)
        self.assertEqual(len(decodes), 1, '"not known" was read as "nobody spoke"')
        self.assertEqual(out['text'], 'I want the red ball')
        self.assertNotIn(wt.SPEAKER_TURNS, out)

    def test_an_engine_error_is_passed_on_whatever_was_heard(self):
        err = json.dumps({'error': 'No STT engine available'})
        with mock.patch.object(wt, '_speaker_turns_of', lambda path: [(0.0, 1.0, 1)]), \
                mock.patch.object(wt, '_run_engine_chain', lambda *a, **k: err):
            self.assertEqual(wt._transcribe_impl('clip.wav'), err)


class WhatIsNotKnownIsNotSilence(unittest.TestCase):

    def _wav(self, pcm, rate=16000):
        with tempfile.NamedTemporaryFile(suffix='.wav', delete=False) as f:
            path = f.name
        self.addCleanup(os.unlink, path)
        with wave.open(path, 'wb') as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(pcm)
        return path

    def test_a_file_that_cannot_be_read_is_not_known(self):
        self.assertIsNone(wt._speaker_turns_of('no-such-file.webm'))

    def test_a_wav_at_another_rate_is_not_known(self):
        with mock.patch.object(speaker_turns, 'turns_in', lambda pcm: []):
            self.assertIsNone(wt._speaker_turns_of(self._wav(b'\x00\x00' * 8000, rate=8000)))

    def test_a_failure_in_the_model_is_not_known(self):
        def _boom(pcm):
            raise RuntimeError('native fault')

        with mock.patch.object(speaker_turns, 'turns_in', _boom):
            self.assertIsNone(wt._speaker_turns_of(self._wav(b'\x00\x00' * 16000)))

    def test_the_streams_own_wav_reaches_the_model_whole(self):
        pcm = b'\x10\x00' * 24000
        got = []

        def _turns(p):
            got.append(p)
            return [(0.1, 1.2, 1)]

        with mock.patch.object(speaker_turns, 'turns_in', _turns):
            self.assertEqual(wt._speaker_turns_of(self._wav(pcm)), [(0.1, 1.2, 1)])
        self.assertEqual(got, [pcm])

    def test_a_model_not_on_this_machine_asks_for_no_download(self):
        # The process that decodes speech never fetches: model setup, in the app, does.
        fetched = []
        with mock.patch.object(speaker_turns, '_model', None), \
                mock.patch.object(speaker_turns, '_library_path', lambda: None), \
                mock.patch.object(speaker_turns, '_fetch',
                                  lambda *a: fetched.append(a)), \
                mock.patch.object(speaker_turns.SpeakerTurnsLoader, 'download',
                                  lambda self, entry: fetched.append(1) or False):
            self.assertIsNone(speaker_turns.turns_in(b'\x00\x00' * 16000))
        self.assertEqual(fetched, [])


class TheAppFetchesAndTheWorkerOpens(unittest.TestCase):
    # hartos-91's review, 30 Nov 2026: third-party native code is never
    # opened in the app's own process; a fault there must end the speech
    # worker, not the app.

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

    def test_a_file_that_is_not_the_pinned_one_is_not_loaded(self):
        loader = speaker_turns.SpeakerTurnsLoader()
        with mock.patch.object(speaker_turns, '_fetched', False), \
                mock.patch.object(speaker_turns.SpeakerTurnsLoader, 'is_downloaded',
                                  lambda self, entry: True), \
                mock.patch.object(speaker_turns.SpeakerTurnsLoader, '_verified',
                                  lambda self: False):
            self.assertFalse(loader.load(None))
            self.assertFalse(loader.is_loaded(None))

    def test_a_microphone_opening_asks_model_setup_when_the_files_are_missing(self):
        asked = []
        orch = mock.Mock()
        orch.ensure_loaded_async = lambda kind, **k: asked.append(kind)
        with mock.patch.object(speaker_turns, '_fetched', False), \
                mock.patch.object(speaker_turns.SpeakerTurnsLoader, 'is_downloaded',
                                  lambda self, entry: False), \
                mock.patch('integrations.service_tools.model_orchestrator.get_orchestrator',
                           lambda: orch):
            self.assertFalse(speaker_turns.ready())
        self.assertEqual(asked, ['speaker_turns'])

    def test_an_archive_member_outside_its_folder_is_refused(self):
        import zipfile
        from pathlib import Path
        folder = tempfile.mkdtemp()
        archive = os.path.join(folder, 'runtime.zip')
        self.addCleanup(os.rmdir, folder)
        self.addCleanup(os.unlink, archive)
        with zipfile.ZipFile(archive, 'w') as z:
            z.writestr('../escaped.dll', b'x')
        with self.assertRaises(RuntimeError):
            speaker_turns._unpack(Path(archive), Path(folder) / 'into')
        self.assertFalse(os.path.exists(os.path.join(folder, 'escaped.dll')))
        self.assertFalse(os.path.exists(os.path.join(folder, 'into')))

    def test_a_platform_with_no_published_runtime_has_none(self):
        with mock.patch.object(speaker_turns.sys, 'platform', 'sunos5'):
            self.assertIsNone(speaker_turns.runtime_asset())


if __name__ == '__main__':
    unittest.main()
