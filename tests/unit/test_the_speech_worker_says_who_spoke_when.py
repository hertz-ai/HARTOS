"""The speaker-turns worker says who spoke when in a stretch of audio (C3), and
the readers the pyannote sidecar served go through it (gate 1,
sidecar_list.md).

Worker side: a 'diarize' request is Nemotron's stateless offline call over
the audio (the label op's own call; gate 2: 30 s in 0.03 s on NVIDIA, 0.37 s
on the iGPU, 0.6 s on the CPU), read with the library's default segmentation,
speaker numbers kept.  The worker's start warms one window of the cap's
length too, so the 30 s NVIDIA peak (187 MiB, gate 2) is in what it reports.

App side: speaker_turns.diarize asks the placement ladder before any start,
as speech_in does; speaker_count counts the voices of a clip of any length;
readiness() is the /ready line.  AudioProcessor's speakers come from it; the
pyannote sidecar is gone (rv_c3 F1).  Nothing native is loaded.
"""
import asyncio
import base64
import importlib
import os
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from integrations.audio import speaker_turns as st  # noqa: E402
from tests.unit.test_speaker_turns_are_placed_by_the_orchestrator import (  # noqa: E402
    INTEL, RTX, AMachine, LabellerProcess)
from tests.unit.test_speaker_turns_take_the_device_the_ladder_answers import (  # noqa: E402
    Machine, _started, app)

vm = importlib.import_module('integrations.service_tools.vram_manager')
TWO_S = b'\x00\x10' * (2 * st.SAMPLE_RATE)


class _Turns:
    """nemo_speech_asr_c's offline call and segments, answering scripted
    turns (start, end, speaker); records which readings were asked for."""

    def __init__(self, turns):
        self.turns = turns
        self.offline, self.readings, self.closed = [], [], []

    def nemo_speech_diar_offline_f32(self, model, samples, n, rate, handle_ref):
        self.offline.append(n / float(rate))
        handle_ref._obj.value = 9
        return 0

    def nemo_speech_diar_segments(self, handle, config, out, cap, n_ref):
        self.readings.append(config is not None)
        n_ref._obj.value = len(self.turns)
        if out is not None:
            for i, (s, e, k) in enumerate(self.turns[:cap]):
                out[i].start_time, out[i].end_time, out[i].speaker = s, e, k
        return 0

    def nemo_speech_diar_stream_close(self, handle):
        self.closed.append(handle.value)

    def nemo_speech_asr_last_error(self):
        return b''


class TheWorkerSaysWhoSpokeWhen(unittest.TestCase):

    def _ask(self, turns, pcm=TWO_S):
        runtime = _Turns(turns)
        with mock.patch.object(st, '_lib', runtime), mock.patch.object(st, '_model', 'model'):
            out = st._synthesize(None, {'op': 'diarize',
                                        'pcm': base64.b64encode(pcm).decode('ascii')})
        return out, runtime

    def test_one_offline_call_its_default_reading_and_the_speaker_numbers(self):
        """RED at 2e4a4de80: 'unknown op'."""
        out, runtime = self._ask([(0.0, 0.8, 0), (1.0, 1.9, 1)])
        self.assertEqual(out['turns'], [[0.0, 0.8, 0], [1.0, 1.9, 1]])
        self.assertEqual(runtime.offline, [2.0])
        self.assertEqual(runtime.readings, [False, False], 'not the library default reading')
        self.assertEqual(runtime.closed, [9])

    def test_no_audio_is_no_turns(self):
        out, runtime = self._ask([(0.0, 0.8, 0)], pcm=b'')
        self.assertEqual(out['turns'], [])
        self.assertEqual(runtime.offline, [])


class TheStartWarmsTheCapsLength(unittest.TestCase):

    def test_one_window_of_each_label_length_and_one_of_the_cap(self):
        """RED at 2e4a4de80: the 30 s window first ran on a live final, and
        its NVIDIA peak (187 MiB, gate 2) was never in what the worker
        reported."""
        m = AMachine().patches(self)
        st._load()
        self.assertEqual(sorted(m.runtime.windows),
                         st.label_window_lengths() + [st.DIARIZE_MAX_SECONDS])


class TheAppAsksTheWorker(unittest.TestCase):

    def _machine(self, **kw):
        return Machine(self, manager=vm.vram_manager, **kw)

    def test_a_request_is_placed_like_a_label_and_answered_in_seconds(self):
        """RED at 2e4a4de80: no diarize()."""
        app(self, self._machine(cuda_free=0.05))
        self.assertEqual(st.diarize(TWO_S), [(0.0, 2.0, 0)])
        self.assertEqual(_started(), ['igpu'])

    def test_no_mode_here_is_no_answer_and_no_start(self):
        app(self, self._machine(cuda_free=None, vulkan=None, ram_free_gb=0.1))
        self.assertIsNone(st.diarize(TWO_S))
        self.assertEqual(_started(), [])

    def test_a_test_process_never_asks(self):
        with mock.patch.object(st, '_labelled', side_effect=AssertionError('asked')):
            self.assertIsNone(st.diarize(TWO_S))

    def test_a_worker_error_is_no_answer(self):
        with mock.patch('core.platform_paths.under_test', lambda: False), \
                mock.patch.object(st, '_labelled', lambda req: {'error': 'gone'}):
            self.assertIsNone(st.diarize(TWO_S))


class TheVoicesOfAClip(unittest.TestCase):

    def test_a_clip_is_counted_in_pieces_of_the_cap(self):
        seen = []

        def _diarize(pcm):
            seen.append(len(pcm) / 2.0 / st.SAMPLE_RATE)
            return [(0.0, 1.0, 0), (1.0, 2.0, 1)] if len(seen) == 2 else [(0.0, 1.0, 0)]
        with mock.patch.object(st, 'diarize', _diarize, create=True):
            self.assertEqual(st.speaker_count(b'\x00\x10' * int(45 * st.SAMPLE_RATE)), 2)
        self.assertEqual(seen, [st.DIARIZE_MAX_SECONDS, 15.0])

    def test_no_answer_is_no_count(self):
        with mock.patch.object(st, 'diarize', lambda pcm: None, create=True):
            self.assertIsNone(st.speaker_count(TWO_S))


class TheReadinessLine(unittest.TestCase):

    def test_it_names_where_the_worker_runs_or_that_it_is_not_running(self):
        """RED at 2e4a4de80: /ready read the pyannote sidecar, off on this
        install (no whisperx)."""
        tool = mock.Mock(run_mode='igpu')
        tool.is_alive.return_value = True
        with mock.patch.object(st, '_tool', tool):
            self.assertEqual(st.readiness(), 'ready (igpu)')
            tool.is_alive.return_value = False
            self.assertEqual(st.readiness(), 'not running')
        with mock.patch.object(st, '_tool', None):
            self.assertEqual(st.readiness(), 'not running')


def _wav(seconds):
    path = Path(tempfile.mkdtemp()) / 'clip.wav'
    with wave.open(str(path), 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(st.SAMPLE_RATE)
        w.writeframes(b'\x00\x10' * int(seconds * st.SAMPLE_RATE))
    return path


class AudioProcessorsSpeakersComeFromTheWorker(unittest.TestCase):

    def test_its_speakers_are_the_workers_count_and_no_socket_is_opened(self):
        """RED at 2e4a4de80: it asked the sidecar's socket (unset here: no
        speakers)."""
        from integrations.channels.media import audio as media_audio
        path = _wav(2.0)
        self.addCleanup(lambda: (path.unlink(), path.parent.rmdir()))
        counted = []
        processor = media_audio.AudioProcessor()
        with mock.patch.object(st, 'speaker_count',
                               lambda pcm: counted.append(len(pcm)) or 2, create=True), \
                mock.patch('integrations.service_tools.whisper_tool.whisper_transcribe',
                           lambda path, language=None: '{"text": "hi", "language": "en"}'):
            result = asyncio.run(processor.transcribe(str(path), speaker_diarization=True))
        self.assertEqual(result.speakers, ['Speaker_0', 'Speaker_1'])
        self.assertEqual(counted, [2 * 2 * st.SAMPLE_RATE])

    def test_the_clip_is_read_by_voiceprints_public_reader(self):
        """rv_c3 F6 / N-R1: one public reader of a clip, which Nunba's
        /voice/diarize uses too.  RED at 69cac5a2c: AudioProcessor reached
        into voiceprint._read_audio and there was no public one."""
        import numpy as np
        from integrations.audio import voiceprint
        from integrations.channels.media import audio as media_audio
        path = _wav(2.0)
        self.addCleanup(lambda: (path.unlink(), path.parent.rmdir()))
        read, counted = [], []
        with mock.patch.object(voiceprint, 'read_audio', create=True,
                               new=lambda p: read.append(p) or np.zeros(8000, 'float32')), \
                mock.patch.object(st, 'speaker_count', lambda pcm: counted.append(len(pcm)) or 1), \
                mock.patch('integrations.service_tools.whisper_tool.whisper_transcribe',
                           lambda path, language=None: '{"text": "hi", "language": "en"}'):
            asyncio.run(media_audio.AudioProcessor().transcribe(str(path),
                                                                speaker_diarization=True))
        self.assertEqual(read, [str(path)])
        self.assertEqual(counted, [8000 * 2])


if __name__ == '__main__':
    unittest.main()
