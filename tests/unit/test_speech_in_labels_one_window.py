"""speech_in: where speech is in one window of the open mic, from the
speaker-turns worker, and the stream's check that says whether a
stream may ask it.

Design D10 v4, part A (owner 2026-12-01: "we added NeMo for exactly this and
benchmarked").  The open mic's audio is labelled in fresh 4 s windows, each
one on its own with the runtime's stateless offline call, in the worker that
owns the native library (never in the app's process).  Measured 12-01
(window_bench.py, 699 s real-room timeline, CPU): child 20/20, soft 20/20,
slow+fan+quiet 48/48; one OpenMP thread ran as fast as two (166 vs 175 ms
per window).

Pinned here, with no native library loaded:
  * speech_in sends one 'label' request and gives back the spans; None on an
    error, on no answer, with no model, and in a test process;
  * the worker labels a window with nemo_speech_diar_offline_f32 and closes
    the handle;
  * the worker's environment carries one OpenMP thread that waits passively,
    an operator's own value wins, and its request time is one label step;
  * the stream's check tests for a test process before anything
    else (so it never calls ready() under test), then the pin checks the
    worker's own start makes; ready() asks model setup only where a runtime
    is pinned for this platform.
"""
import base64
import ctypes
import os
import struct
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from integrations.audio import speaker_turns  # noqa: E402
from integrations.service_tools import gpu_worker as gw  # noqa: E402
from integrations.service_tools.vram_manager import vram_manager  # noqa: E402  (the singleton)

PCM = struct.pack('<4h', 16384, -16384, 0, 8192)


class _Worker:
    """A worker already running on the CPU (so no start, and no placement,
    is asked)."""

    def __init__(self, answer):
        self.answer = answer
        self.asked = []
        self.run_mode = 'cpu'

    def is_alive(self):
        return True

    def call(self, request):
        self.asked.append(request)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class SpeechInAsksTheWorkerOnce(unittest.TestCase):

    def _speech_in(self, answer):
        worker = _Worker(answer)
        with mock.patch('core.platform_paths.under_test', lambda: False), \
                mock.patch.object(speaker_turns, '_worker', lambda: worker):
            return speaker_turns.speech_in(PCM), worker.asked

    def test_one_label_request_and_the_spans_it_answered(self):
        out, asked = self._speech_in({'speech': [[0.5, 1.25], [2.0, 3.5]]})
        self.assertEqual(out, [(0.5, 1.25), (2.0, 3.5)])
        self.assertEqual(len(asked), 1)
        self.assertEqual(asked[0]['op'], 'label')
        self.assertEqual(base64.b64decode(asked[0]['pcm']), PCM)

    def test_nobody_heard_is_an_empty_list_not_none(self):
        self.assertEqual(self._speech_in({'speech': []})[0], [])

    def test_the_spans_carry_how_many_voices_the_window_heard(self):
        """rv_1ab3 F2: the open mic holds a final for who spoke when only
        when a window over it heard two or more voices.  RED at 444aef31b:
        speech_in kept the spans only."""
        out, _asked = self._speech_in({'speech': [[0.5, 1.25], [2.0, 3.5]], 'voices': 2})
        self.assertEqual(out, [(0.5, 1.25), (2.0, 3.5)])
        self.assertEqual(getattr(out, 'voices', None), 2)
        one, _asked = self._speech_in({'speech': [[0.5, 1.25]]})
        self.assertEqual(getattr(one, 'voices', None), 1)

    def test_none_on_an_error_on_no_answer_and_with_no_model(self):
        for answer in (
                {'error': 'speaker-turns-nemotron-3 crashed: no response', 'transient': True},
                # The worker's start refused the runtime or the weights (they
                # are not the pinned ones): _load raised, the start failed.
                {'error': 'speaker-turns-nemotron-3 worker startup failed: exit 2',
                 'start_failed': True},
                {},
                {'speech': None},
                RuntimeError('pipe closed')):
            with self.subTest(answer=answer):
                self.assertIsNone(self._speech_in(answer)[0])

    def test_a_test_process_never_asks_the_worker(self):
        worker = _Worker({'speech': [[0.0, 1.0]]})
        with mock.patch.object(speaker_turns, '_worker', lambda: worker):
            self.assertIsNone(speaker_turns.speech_in(PCM))
        self.assertEqual(worker.asked, [])


class _OfflineLib:
    """The runtime's C calls the label op makes, answered in Python."""

    def __init__(self, segments):
        self.segments = segments
        self.offline, self.closed = [], []

    def nemo_speech_diar_offline_f32(self, model, samples, n, rate, handle_ref):
        self.offline.append((model, [samples[i] for i in range(n)], n, rate))
        handle_ref._obj.value = 77
        return 0

    def nemo_speech_diar_segments(self, handle, _filter, out, cap, n_ref):
        n_ref._obj.value = len(self.segments)
        for i, (s, e, k) in enumerate(self.segments[:cap] if out is not None else []):
            out[i].start_time, out[i].end_time, out[i].speaker = s, e, k
        return 0

    def nemo_speech_diar_stream_close(self, handle):
        self.closed.append(handle.value if hasattr(handle, 'value') else handle)

    def nemo_speech_asr_last_error(self):
        return b''


def _near(value, tolerance=1e-6):
    """A float32 field read back as a Python float."""
    class _Near:
        def __eq__(self, other):
            return abs(other - value) <= tolerance

        def __repr__(self):
            return '~%r' % value
    return _Near()


class _TwoReadingsLib(_OfflineLib):
    """A runtime whose segments answer depends on the setting it is read
    with: the library default (None) or a segmentation config."""

    def __init__(self, default, sensitive):
        super().__init__(default)
        self.default, self.sensitive = default, sensitive
        self.readings = []

    def nemo_speech_diar_segments(self, handle, config, out, cap, n_ref):
        if config is None:
            self.readings.append(None)
            self.segments = self.default
        else:
            c = config._obj
            self.readings.append((c.onset, c.offset, c.pad_onset_sec, c.pad_offset_sec,
                                  c.min_gap_sec, c.min_duration_sec))
            self.segments = self.sensitive
        return super().nemo_speech_diar_segments(handle, config, out, cap, n_ref)


class TheWorkerLabelsOneWindowOnItsOwn(unittest.TestCase):

    def test_the_offline_call_labels_the_window_and_its_handle_is_closed(self):
        lib = _OfflineLib([(0.4, 1.2, 0), (2.0, 3.25, 1)])
        with mock.patch.object(speaker_turns, '_lib', lib), \
                mock.patch.object(speaker_turns, '_model', 'model'):
            out = speaker_turns._synthesize(True, {
                'op': 'label', 'pcm': base64.b64encode(PCM).decode('ascii')})
        # Two speakers in the window's own (default) reading: the answer says
        # so (rv_1ab3 F2).  RED at 444aef31b: the speech spans only.
        self.assertEqual(out, {'speech': [[0.4, 1.2], [2.0, 3.25]], 'voices': 2})
        self.assertEqual(len(lib.offline), 1)
        model, samples, n, rate = lib.offline[0]
        self.assertEqual((model, n, rate), ('model', 4, speaker_turns.SAMPLE_RATE))
        self.assertEqual(samples, [0.5, -0.5, 0.0, 0.25])
        self.assertEqual(lib.closed, [77])

    def test_a_window_nobody_spoke_in_is_an_empty_list(self):
        lib = _OfflineLib([])
        with mock.patch.object(speaker_turns, '_lib', lib), \
                mock.patch.object(speaker_turns, '_model', 'model'):
            out = speaker_turns._synthesize(True, {
                'op': 'label', 'pcm': base64.b64encode(PCM).decode('ascii')})
        self.assertEqual(out, {'speech': []})
        self.assertEqual(lib.closed, [77])

    def test_a_window_is_read_twice_and_its_spans_are_the_union(self):
        # rv_36c0 F2: the library's default segmentation dropped a lone
        # 0.12-0.18 s "s" or "m" in every window over it.  The same answer is
        # read again with the sensitive setting, and either reading's speech
        # is speech.
        lib = _TwoReadingsLib(default=[(1.0, 2.5, 0)],
                              sensitive=[(1.1, 2.6, 0), (3.0, 3.15, 1)])
        with mock.patch.object(speaker_turns, '_lib', lib), \
                mock.patch.object(speaker_turns, '_model', 'model'):
            out = speaker_turns._synthesize(True, {
                'op': 'label', 'pcm': base64.b64encode(PCM).decode('ascii')})
        self.assertEqual(out, {'speech': [[1.0, 2.6], [3.0, 3.15]]})
        self.assertEqual(len(lib.offline), 1, 'one model call per window')
        self.assertIn(None, lib.readings, 'the library default was not read')
        sensitive = [r for r in lib.readings if r is not None]
        self.assertTrue(sensitive, 'the sensitive setting was not read')
        want = speaker_turns.LABEL_SENSITIVE_SEGMENTS
        self.assertEqual(sensitive[0], tuple(_near(want[k]) for k in (
            'onset', 'offset', 'pad_onset_sec', 'pad_offset_sec', 'min_gap_sec',
            'min_duration_sec')))
        # The runtime reads a 0 minimum duration as its own default (which
        # dropped the short sounds), so the minimum asked for is above 0.
        self.assertGreater(sensitive[0][5], 0.0)
        self.assertEqual(lib.closed, [77])

    def test_speech_at_the_windows_start_the_default_misses_is_labelled(self):
        # rv_e036 N1 at the label op: speech from a window's first sample
        # (the stream's start, or any window that starts on a word) that the
        # library's default reading misses, as it did for 5 of 55 real clips
        # (n1_bench.py 12-02).  The sensitive reading of the same answer has
        # it, and the window's spans do.
        from tests.unit.test_the_open_mic_keeps_what_the_labels_call_speech import (
            _HearingRuntime)
        voice = struct.pack('<2h', 3000, -3000) * int(0.75 * speaker_turns.SAMPLE_RATE)
        room = struct.pack('<2h', 30, -30) * int(1.25 * speaker_turns.SAMPLE_RATE)
        runtime = _HearingRuntime(misses_window_start=True)
        with mock.patch.object(speaker_turns, '_lib', runtime), \
                mock.patch.object(speaker_turns, '_model', 'model'):
            out = speaker_turns._synthesize(True, {
                'op': 'label', 'pcm': base64.b64encode(voice + room).decode('ascii')})
        readings = dict(((with_config, spans) for (_h, with_config), spans
                         in runtime.answers.items()))
        self.assertEqual(readings.get(False), [], 'the default reading should miss it')
        self.assertEqual(readings.get(True), [(0.0, 1.5)])
        self.assertEqual(out, {'speech': [[0.0, 1.5]]})

    def test_the_binding_declares_the_offline_call(self):
        # The argument types the window bench used (window_bench.py 12-01).
        lib = mock.MagicMock()
        with mock.patch.object(speaker_turns.ctypes, 'CDLL', lambda path: lib), \
                mock.patch.object(speaker_turns.os, 'add_dll_directory', lambda p: None,
                                  create=True):
            speaker_turns._bind(speaker_turns.Path('lib.dll'))
        p = ctypes.c_void_p
        self.assertEqual(lib.nemo_speech_diar_offline_f32.argtypes, [
            p, ctypes.POINTER(ctypes.c_float), ctypes.c_size_t, ctypes.c_int32,
            ctypes.POINTER(p)])


class _Spawned:
    seen = []

    def __init__(self, **kw):
        type(self).seen.append(kw)

    def start(self):
        pass

    def is_alive(self):
        return True

    def is_starting(self):
        # Its start is done at once: never a start left loading.
        return False

    def stop(self, timeout=None):
        pass


class TheWorkerRunsOnOneQuietThread(unittest.TestCase):

    def _spawn(self, environ):
        _Spawned.seen = []
        with mock.patch.dict(os.environ, environ, clear=False), \
                mock.patch.object(speaker_turns, '_tool', None):
            for var in ('OMP_NUM_THREADS', 'OMP_WAIT_POLICY'):
                if var not in environ:
                    os.environ.pop(var, None)
            tool = speaker_turns._worker()
            with mock.patch.object(gw, 'GPUWorker', _Spawned), \
                    mock.patch.object(tool, '_allocate_vram', return_value=True), \
                    mock.patch.object(tool, '_ensure_vram_headroom'):
                tool._get_or_start()
        return tool, _Spawned.seen[-1]

    def test_one_openmp_thread_that_waits_passively(self):
        tool, spawned = self._spawn({})
        env = spawned.get('env') or {}
        self.assertEqual(env.get('OMP_NUM_THREADS'), '1')
        self.assertEqual(env.get('OMP_WAIT_POLICY'), 'PASSIVE')

    def test_an_operators_own_value_wins(self):
        _tool, spawned = self._spawn({'OMP_NUM_THREADS': '3'})
        self.assertEqual(spawned['env']['OMP_NUM_THREADS'], '3')

    def test_a_label_gets_the_workers_normal_request_time(self):
        # rv_f99d F2: one step was the whole request time, and a request that
        # runs out of it has its worker killed and started again, model and
        # all.  The stream copes with a late answer by itself.
        import inspect
        normal = inspect.signature(gw.ToolWorker.__init__).parameters['request_timeout'].default
        tool, spawned = self._spawn({})
        self.assertEqual(tool.request_timeout, normal)
        self.assertEqual(spawned['request_timeout'], normal)


ECHO_MODULE = 'integrations.service_tools._test_echo_worker'


class ASlowLabelKeepsItsWorker(unittest.TestCase):
    """Through a real worker process: the speaker-turns worker's own
    settings, with the test echo module standing in for the native one."""

    def test_a_label_slower_than_one_step_does_not_restart_the_worker(self):
        events = []
        with mock.patch.object(speaker_turns, '_tool', None):
            tool = speaker_turns._worker()
            tool.tool_module = ECHO_MODULE
            tool.add_observer(lambda name, event: events.append(event))
            try:
                with mock.patch.object(tool, '_allocate_vram', return_value=True), \
                        mock.patch.object(tool, '_ensure_vram_headroom'):
                    slow_s = 1.5 * speaker_turns.LABEL_STEP_SECONDS
                    slow = tool.call({'op': 'sleep', 'sleep_s': slow_s})
                    after = tool.call({'op': 'echo'})
            finally:
                tool.stop()
        self.assertNotIn('error', slow)
        self.assertEqual(slow.get('slept'), slow_s)
        self.assertNotIn('error', after)
        self.assertEqual(events.count('spawned'), 1, events)
        self.assertNotIn('crashed', events)


class AToolWorkersEnvGoesToItsProcess(unittest.TestCase):

    def _env(self, run_mode, env):
        _Spawned.seen = []
        tool = gw.ToolWorker(tool_name='env_%s' % run_mode, tool_module='x.y',
                             vram_budget='none', output_subdir='env', engine='test',
                             idle_timeout=0.0, env=env)
        tool.run_mode = run_mode
        with mock.patch.object(gw, 'GPUWorker', _Spawned), \
                mock.patch.object(tool, '_allocate_vram', return_value=True), \
                mock.patch.object(tool, '_ensure_vram_headroom'):
            tool._get_or_start()
        return _Spawned.seen[-1].get('env')

    def test_merged_with_the_hidden_gpu_of_a_cpu_worker(self):
        self.assertEqual(self._env('cpu', {'A': '1'}), {'A': '1', 'CUDA_VISIBLE_DEVICES': '-1'})
        self.assertEqual(self._env(None, {'A': '1'}), {'A': '1'})

    def test_no_env_starts_exactly_as_before(self):
        self.assertIsNone(self._env(None, None))
        self.assertEqual(self._env('cpu', None), {'CUDA_VISIBLE_DEVICES': '-1'})


class TheOncePerStreamCheck(unittest.TestCase):
    ASSET = 'nemo-speech-0.3.0-windows-x86_64-cpu.zip'

    def _check(self, *, test_process=False, asset=ASSET, ready=True, pinned=True,
               verified=True):
        called = []
        # The placement ladder answers the CPU (its asks are pinned in
        # test_speaker_turns_take_the_device_the_ladder_answers.py).
        with mock.patch('core.platform_paths.under_test', lambda: test_process), \
                mock.patch.object(speaker_turns, '_tool', None), \
                mock.patch.object(vram_manager, 'suggest_offload_mode', lambda *a, **k: 'cpu'), \
                mock.patch.object(speaker_turns, '_pins_seen', {}, create=True), \
                mock.patch.object(speaker_turns, '_pinned_files_stamp', lambda *a: (),
                                  create=True), \
                mock.patch.object(speaker_turns, 'runtime_asset', lambda *a: asset), \
                mock.patch.object(speaker_turns, 'ready',
                                  lambda: called.append('ready') or ready), \
                mock.patch.object(speaker_turns, 'runtime_is_the_pinned_one',
                                  lambda *a: called.append('pinned') or pinned), \
                mock.patch.object(speaker_turns.SpeakerTurnsLoader, '_verified',
                                  lambda self: called.append('verified') or verified):
            return speaker_turns.labels_ready(), called

    def test_a_test_process_is_told_no_before_ready_is_called(self):
        self.assertEqual(self._check(test_process=True), (False, []))

    def test_no_pinned_runtime_for_this_platform_asks_nothing(self):
        self.assertEqual(self._check(asset=None), (False, []))

    def test_the_files_missing_is_no(self):
        self.assertEqual(self._check(ready=False)[0], False)

    def test_files_that_are_not_the_pinned_ones_are_no(self):
        self.assertFalse(self._check(pinned=False)[0])
        self.assertFalse(self._check(verified=False)[0])

    def test_the_pinned_runtime_and_weights_are_yes(self):
        ok, called = self._check()
        self.assertTrue(ok)
        self.assertEqual(called, ['ready', 'pinned', 'verified'])


class ThePinChecksRunOncePerFileState(unittest.TestCase):
    """rv_f99d F3: each new stream hashed about 140 MB of runtime and weights
    (0.33-0.44 CPU-s warm, 3.7 s cold).  The answer is kept for the process
    and the files are hashed again only when one's size or mtime changes."""

    ASSET = 'nemo-speech-0.3.0-windows-x86_64-cpu.zip'

    def setUp(self):
        import tempfile
        from pathlib import Path
        folder = Path(tempfile.mkdtemp())
        self.lib = folder / 'runtime' / 'lib.dll'
        self.lib.parent.mkdir()
        self.lib.write_bytes(b'library')
        self.weights = folder / 'weights.gguf'
        self.weights.write_bytes(b'weights')
        # Cleanups run last-added first: the files, then their folders
        # (shutil.rmtree is not used: this venv's copy fails on Windows).
        self.addCleanup(folder.rmdir)
        self.addCleanup(self.lib.parent.rmdir)
        self.addCleanup(lambda: [p.unlink() for p in (self.lib, self.weights) if p.exists()])
        self.hashed = []
        self.pinned = True
        for p in (
                mock.patch('core.platform_paths.under_test', lambda: False),
                mock.patch.object(speaker_turns, '_tool', None),
                mock.patch.object(vram_manager, 'suggest_offload_mode', lambda *a, **k: 'cpu'),
                mock.patch.object(speaker_turns, 'runtime_asset', lambda *a: self.ASSET),
                mock.patch.object(speaker_turns, 'ready', lambda: True),
                mock.patch.object(speaker_turns, '_library_path', lambda *a: self.lib),
                mock.patch.object(speaker_turns, 'model_path', lambda: self.weights),
                mock.patch.object(speaker_turns, 'runtime_is_the_pinned_one',
                                  lambda *a: self.hashed.append('runtime') or self.pinned),
                mock.patch.object(speaker_turns.SpeakerTurnsLoader, '_verified',
                                  lambda loader: self.hashed.append('weights') or True),
                # Nothing remembered from another test.
                mock.patch.object(speaker_turns, '_pins_seen', {}, create=True)):
            p.start()
            self.addCleanup(p.stop)

    def _touch(self, path, seconds):
        st = path.stat()
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + int(seconds * 1e9)))

    def test_two_streams_hash_once(self):
        self.assertTrue(speaker_turns.labels_ready())
        self.assertTrue(speaker_turns.labels_ready())
        self.assertEqual(self.hashed, ['runtime', 'weights'])

    def test_a_changed_mtime_hashes_again(self):
        speaker_turns.labels_ready()
        self._touch(self.weights, 1)
        speaker_turns.labels_ready()
        self.assertEqual(len(self.hashed), 4)
        self._touch(self.lib, 2)
        speaker_turns.labels_ready()
        self.assertEqual(len(self.hashed), 6)

    def test_a_no_is_kept_too_until_a_file_changes(self):
        self.pinned = False
        self.assertFalse(speaker_turns.labels_ready())
        self.assertFalse(speaker_turns.labels_ready())
        self.assertEqual(self.hashed, ['runtime'])
        self.pinned = True
        self._touch(self.lib, 1)
        self.assertTrue(speaker_turns.labels_ready())

    def test_an_event_loop_thread_never_hashes(self):
        import asyncio

        async def _on_the_loop():
            return speaker_turns.labels_ready()

        self.assertFalse(asyncio.run(_on_the_loop()))
        self.assertEqual(self.hashed, [])
        # An answer already kept is given there without hashing.
        self.assertTrue(speaker_turns.labels_ready())
        self.assertTrue(asyncio.run(_on_the_loop()))
        self.assertEqual(self.hashed, ['runtime', 'weights'])


class ReadyAsksSetupOnlyWhereARuntimeIsPinned(unittest.TestCase):

    def _ready(self, asset):
        asked = []
        orch = mock.Mock()
        orch.ensure_loaded_async = lambda kind, **k: asked.append(kind)
        with mock.patch.object(speaker_turns, 'runtime_asset', lambda: asset), \
                mock.patch.object(speaker_turns, '_fetched', False), \
                mock.patch.object(speaker_turns.SpeakerTurnsLoader, 'is_downloaded',
                                  lambda self, entry: False), \
                mock.patch('integrations.service_tools.model_orchestrator.get_orchestrator',
                           lambda: orch):
            return speaker_turns.ready(), asked

    def test_no_pinned_runtime_asks_for_no_weights(self):
        self.assertEqual(self._ready(None), (False, []))

    def test_a_pinned_runtime_still_asks_for_missing_files(self):
        self.assertEqual(self._ready('nemo-speech-0.3.0-windows-x86_64-cpu.zip'),
                         (False, ['speaker_turns']))


if __name__ == '__main__':
    unittest.main()
