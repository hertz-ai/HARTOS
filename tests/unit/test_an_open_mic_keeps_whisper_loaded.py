"""An open mic keeps Whisper loaded (owner 2026-12-07: "I want a robust Speech to text").

What happened on the installed Nunba that day: at 16:24:59 IST Whisper's own idle
timer (300 s) stopped the STT worker while the desktop mic was still open, only
quiet.  The next speech (16:25:32) started it again with 0.79 GB free on the card,
under the 1.0 GB its row needs, so it ran on the CPU: 8.6 s for 6 s of audio.

The lifecycle already has the mark for "in use" (inference_guard): every eviction
path skips a model holding it, and the owner's word was to use the mechanisms the
product has ("we already have all capabilities pinning, priority, swap").  It did
not hold Whisper because:
  * the open mic never took the mark;
  * the lifecycle tracks no 'whisper' record (the STT worker registers none), and a
    mark on an untracked model counted nothing.  The desktop mic opens at boot and
    stays open for hours, so the mark counts before any record exists, staged the
    way set_pressure_evict_only stages a pin, and a record built later takes it;
  * holds(), the reader the worker's idle timer asks, ignored the mark;
  * a rebuilt record (a restart, a stop, a dead worker) dropped it.

Pinned through the real lifecycle manager and the real stream handler.  No test
reads the live card: pressure is set per test.  Run with a fake HOME.
"""
import asyncio
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from integrations.service_tools import model_lifecycle as ml  # noqa: E402
from integrations.service_tools import model_orchestrator as mo  # noqa: E402
from integrations.service_tools import whisper_tool as wt  # noqa: E402

RATE = wt.STREAM_SAMPLE_RATE
FRAME = 4096
CONTINUOUS = json.dumps({'type': 'config', 'continuous': True})
FINAL = json.dumps({'control': 'final'})
#: A message the handler reads and ignores: sent after the final, so the
#: final's decode answers while the stream is still open, as a mic's does.
QUIET = json.dumps({'type': 'config'})


def _fresh_manager():
    """A manager of its own: nothing tracked, nothing staged, no state file
    written, and no pressure unless a test sets it (the live card is never read)."""
    m = ml.ModelLifecycleManager()
    m._models.clear()
    m._persisted_hints.clear()
    m._persist_state_to_disk = lambda force=False: None
    m._detect_vram_pressure = lambda: False
    m._detect_ram_pressure = lambda: False
    return m


def _voice_frames(seconds=1.0, level=3000):
    n = int(RATE * seconds)
    pcm = b''.join(int(level if i % 2 else -level).to_bytes(2, 'little', signed=True)
                   for i in range(n))
    step = FRAME * 2
    return [pcm[i:i + step] for i in range(0, len(pcm), step)]


class _Socket:
    """The page's socket, as test_the_desktop_mic_stream_stays_alive's paced
    one: frames spaced as a mic's, so a decode answers while it is open."""

    def __init__(self, messages):
        self._messages = list(messages)
        self.request = types.SimpleNamespace(path='/')
        self.close_code = None
        self.close_reason = ''
        self.sent = []

    def __aiter__(self):
        async def _gen():
            for m in self._messages:
                await asyncio.sleep(0.02)
                yield m
        return _gen()

    async def send(self, payload):
        self.sent.append(json.loads(payload))


class TheMarkCountsBeforeTheModelIsTracked(unittest.TestCase):
    """The desktop mic opens at boot, about 2 s before the first worker start
    (server.log 12-07 15:52:15.658 then 15:52:17.623)."""

    def test_a_held_mark_holds_a_model_not_yet_tracked(self):
        m = _fresh_manager()
        with m.inference_guard('whisper', counts_as_use=False):
            self.assertTrue(m.holds('whisper'))
        self.assertFalse(m.holds('whisper'))
        self.assertNotIn('whisper', m._persisted_hints)

    def test_a_released_mark_leaves_a_staged_pin_as_it_was(self):
        m = _fresh_manager()
        m.set_pressure_evict_only('whisper', True)
        with m.inference_guard('whisper', counts_as_use=False):
            pass
        self.assertEqual(m._persisted_hints.get('whisper'), {'pressure_evict_only': True})

    def test_the_mark_reaches_the_record_when_the_tool_starts(self):
        m = _fresh_manager()
        with m.inference_guard('whisper', counts_as_use=False):
            m._on_tool_started('whisper', device='gpu', inprocess=True, model_type='stt')
            self.assertEqual(m._models['whisper'].active_inference_count, 1)
            self.assertTrue(m.holds('whisper'))
        self.assertEqual(m._models['whisper'].active_inference_count, 0)
        self.assertFalse(m.holds('whisper'))

    def test_the_mark_reaches_the_record_the_orchestrator_builds(self):
        # A voice's record is built by the orchestrator (notify_loaded ->
        # _register_lifecycle), under the name its worker holds it by.
        m = _fresh_manager()
        row = types.SimpleNamespace(id='tts-piper', device='gpu', model_type='tts',
                                    pinned=False, idle_timeout_s=None)
        name = mo.ModelOrchestrator._lifecycle_name(row)
        orch = types.SimpleNamespace(_lifecycle_name=mo.ModelOrchestrator._lifecycle_name)
        with mock.patch.object(ml, 'get_model_lifecycle_manager', return_value=m):
            with m.inference_guard(name, counts_as_use=False):
                mo.ModelOrchestrator._register_lifecycle(orch, row)
                self.assertIn(name, m._models)
                self.assertEqual(m._models[name].active_inference_count, 1)
                self.assertTrue(m.holds(name))
                mo.ModelOrchestrator._register_lifecycle(orch, row)
                self.assertEqual(m._models[name].active_inference_count, 1,
                                 're-registering dropped the mark')
            self.assertEqual(m._models[name].active_inference_count, 0)
        self.assertNotIn(name, m._persisted_hints)

    def test_a_staged_mark_never_reaches_the_state_file(self):
        # A crash mid-stream must not boot into a hold nobody releases.
        m = ml.ModelLifecycleManager()
        m._models.clear()
        m._persisted_hints.clear()
        m._on_tool_started('voice-x', device='gpu', inprocess=True, model_type='tts')
        m.notify_access('voice-x')
        # mkdtemp, not TemporaryDirectory: the venv's cleanup of the latter needs
        # os._walk_symlinks_as_files, which its mixed stdlib lacks (task #35).
        tmp = tempfile.mkdtemp(prefix='mic_hold_')
        path = os.path.join(tmp, 'state.json')
        try:
            with mock.patch.object(ml, 'LIFECYCLE_STATE_FILE', ml.Path(path)):
                with m.inference_guard('whisper', counts_as_use=False):
                    m._persist_state_to_disk(force=True)
                with open(path, encoding='utf-8') as f:
                    saved = json.load(f)
        finally:
            if os.path.exists(path):
                os.remove(path)
            os.rmdir(tmp)
        self.assertIn('voice-x', saved['models'])
        self.assertNotIn('whisper', saved['models'])
        self.assertTrue(all('active_inference_count' not in h for h in saved['models'].values()))


class ARebuildRacingTheMarkCountsItOnce(unittest.TestCase):
    """_on_tool_started reads the old record, lets go of the lock to look up the
    model type, then builds the new record.  The orchestrator may rebuild the
    record in that gap, and a mic may close or stay open across it (review of
    fbcdcb882).  The count the new record carries is the one standing when it is
    built, not the one read before the gap."""

    def _race(self, during):
        """A voice row the orchestrator builds; `during` runs in the gap."""
        m = _fresh_manager()
        row = types.SimpleNamespace(id='tts-piper', device='gpu', model_type='tts',
                                    pinned=False, idle_timeout_s=None)
        name = mo.ModelOrchestrator._lifecycle_name(row)
        orch = types.SimpleNamespace(_lifecycle_name=mo.ModelOrchestrator._lifecycle_name)
        fired = []

        def _gap(tool_name):
            # The type lookup is the gap between the two lock blocks; it answers
            # what a start of this voice carries.
            if not fired:
                fired.append(1)
                during(m, orch, row)
            return row.model_type

        return m, name, _gap

    def test_a_mark_released_during_a_rebuild_stays_released(self):
        holder = {}

        def during(m, orch, row):
            mo.ModelOrchestrator._register_lifecycle(orch, row)
            holder['guard'].__exit__(None, None, None)

        m, name, gap = self._race(during)
        with mock.patch.object(ml, 'get_model_lifecycle_manager', return_value=m):
            m._on_tool_started(name, device='gpu', inprocess=True, model_type='tts')
            holder['guard'] = m.inference_guard(name, counts_as_use=False)
            holder['guard'].__enter__()
            with mock.patch.object(ml, '_tool_model_type', gap):
                m._on_tool_started(name, device='gpu', inprocess=True)
        self.assertEqual(m._models[name].active_inference_count, 0,
                         'a mark nobody holds came back: the model is held forever')
        self.assertFalse(m.holds(name))

    def test_a_mark_held_across_a_rebuild_is_kept(self):
        def during(m, orch, row):
            mo.ModelOrchestrator._register_lifecycle(orch, row)

        m, name, gap = self._race(during)
        with mock.patch.object(ml, 'get_model_lifecycle_manager', return_value=m):
            with m.inference_guard(name, counts_as_use=False):
                with mock.patch.object(ml, '_tool_model_type', gap):
                    m._on_tool_started(name, device='gpu', inprocess=True)
                self.assertEqual(m._models[name].active_inference_count, 1,
                                 'the open mic still holds it, and the mark was dropped')
                self.assertTrue(m.holds(name))
            self.assertEqual(m._models[name].active_inference_count, 0)


class AHeldModelIsKeptThroughIdle(unittest.TestCase):

    def test_holds_honours_the_mark_on_a_tracked_model(self):
        m = _fresh_manager()
        m._on_tool_started('whisper', device='gpu', inprocess=True, model_type='stt')
        self.assertFalse(m.holds('whisper'))
        with m.inference_guard('whisper', counts_as_use=False):
            self.assertTrue(m.holds('whisper'))
        self.assertFalse(m.holds('whisper'))

    def test_the_mark_holds_under_memory_pressure(self):
        # In use is never evicted by any path; holds() says the same.
        m = _fresh_manager()
        m._detect_vram_pressure = lambda: True
        m._detect_ram_pressure = lambda: True
        with m.inference_guard('whisper', counts_as_use=False):
            self.assertTrue(m.holds('whisper'), 'untracked')
            m._on_tool_started('whisper', device='gpu', inprocess=True, model_type='stt')
            self.assertTrue(m.holds('whisper'), 'tracked')


class ARebuiltRecordKeepsTheMark(unittest.TestCase):

    def _held(self):
        m = _fresh_manager()
        m._on_tool_started('whisper', device='gpu', inprocess=True, model_type='stt')
        guard = m.inference_guard('whisper', counts_as_use=False)
        guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)
        return m

    def test_a_restart_keeps_the_mark(self):
        m = self._held()
        m._on_tool_started('whisper', device='gpu', inprocess=True, model_type='stt')
        self.assertEqual(m._models['whisper'].active_inference_count, 1)

    def test_a_stop_keeps_the_mark(self):
        m = self._held()
        m._on_tool_stopped('whisper')
        self.assertEqual(m._models['whisper'].active_inference_count, 1)

    def test_a_dead_worker_keeps_the_mark(self):
        m = self._held()
        with mock.patch.object(mo, 'get_orchestrator', return_value=mock.Mock()):
            m._handle_dead_process('whisper', None, 'inprocess')
        self.assertEqual(m._models['whisper'].active_inference_count, 1)


class AnOpenMicHoldsWhisper(unittest.TestCase):
    """Through the real stream handler, with a stand-in decoder that reads
    holds() under the name the STT worker's idle timer asks for."""

    def setUp(self):
        p = mock.patch.object(wt, '_maybe_ingest_audio_sensor')
        p.start()
        self.addCleanup(p.stop)
        self.m = _fresh_manager()
        p2 = mock.patch.object(ml, 'get_model_lifecycle_manager', return_value=self.m)
        p2.start()
        self.addCleanup(p2.stop)
        self.name = wt._stt_tool._lifecycle_name()

    def _serve(self, *messages):
        seen = []

        def _transcribe(buf, keep_buffer=False, language=None, kind='final', languages=None):
            seen.append(self.m.holds(self.name))
            return ('hello', 'en')

        loop = asyncio.new_event_loop()
        try:
            with mock.patch.object(wt, '_transcribe_buffer', _transcribe):
                loop.run_until_complete(wt._stt_stream_handler(_Socket(messages)))
        finally:
            loop.close()
        return seen

    def test_an_open_mic_holds_whisper_while_it_is_open(self):
        seen = self._serve(CONTINUOUS, *_voice_frames(1.0), FINAL, *[QUIET] * 10)
        self.assertTrue(seen, 'nothing was decoded')
        self.assertTrue(all(seen), seen)
        self.assertFalse(self.m.holds(self.name), 'the mic closed and Whisper is still held')
        self.assertNotIn(self.name, self.m._persisted_hints)

    def test_a_second_config_takes_no_second_mark(self):
        seen = self._serve(CONTINUOUS, CONTINUOUS, *_voice_frames(1.0), FINAL, *[QUIET] * 10)
        self.assertTrue(all(seen), seen)
        self.assertNotIn(self.name, self.m._persisted_hints, 'a mark was left behind')

    def test_a_mic_that_sends_no_flag_holds_whisper_too(self):
        # Owner 12-07: "all ways are always listening, there is a switch to
        # control the mic listens or not that's it".  The chat panel's mic,
        # the kids games and the embed send no `continuous`; their mic is
        # open all the same.
        seen = self._serve(*_voice_frames(1.0), FINAL, *[QUIET] * 10)
        self.assertTrue(seen, 'nothing was decoded')
        self.assertTrue(all(seen), seen)
        self.assertFalse(self.m.holds(self.name), 'the mic closed and Whisper is still held')
        self.assertNotIn(self.name, self.m._persisted_hints)


class TheWorkerEvictionSkipsAModelInUse(unittest.TestCase):
    """Live on the installed Nunba 2026-12-08 10:17 IST: the Tamil voice
    (mms_tts) started with 0.2 GB free against the 0.7 GB it books, and
    gpu_worker.try_free_vram stopped Whisper, the least recently used worker,
    under an open mic.  Whisper came back on the CPU and stayed there: that
    day's finals took p90 31 s, max 139 s, against 0.8 s on the GPU the day
    before.  Every other eviction path skips a model in use; this one picked by
    its own order and never asked.

    Through the real try_free_vram and the real lifecycle answer
    (ModelLifecycleManager.pinned_or_in_use); only the card's free memory and the
    workers' stop() are stood in for.  A voice kept only through idle time is
    still stopped for room (test_the_last_spoken_voice_outlives_its_idle_timer::
    test_lru_eviction_still_stops_a_pinned_voice)."""

    def setUp(self):
        from integrations.service_tools import gpu_worker as gw
        # The package rebinds the name vram_manager to the singleton, so the
        # module comes from sys.modules (as test_gpu_worker's eviction test does).
        vm = sys.modules['integrations.service_tools.vram_manager']
        self.gw = gw
        self.m = _fresh_manager()
        p = mock.patch.object(ml, 'get_model_lifecycle_manager', return_value=self.m)
        p.start()
        self.addCleanup(p.stop)
        self.stt = wt._stt_tool
        self.voice = gw.ToolWorker(tool_name='evict_skip_voice', tool_module='json',
                                   vram_budget='tts_f5', output_subdir='evict_skip_voice',
                                   engine='test', idle_timeout=0)
        self.free = [0.2]
        p2 = mock.patch.object(vm.vram_manager, 'get_free_vram', side_effect=lambda: self.free[0])
        p2.start()
        self.addCleanup(p2.stop)

    def _workers(self, *workers):
        """Whisper used longest ago, so least-recently-used order picks it first."""
        stopped = []
        for age, w in enumerate(reversed(workers)):
            # Patched, not set: Whisper's tool is the module's one instance.
            p = mock.patch.object(w, '_last_used', 1000.0 - age * 100.0)
            p.start()
            self.addCleanup(p.stop)

        def _stop_for(w):
            def _stop():
                stopped.append(w.tool_name)
                self.free[0] = 1.0
            return _stop
        for w in workers:
            p = mock.patch.object(w, 'stop', side_effect=_stop_for(w))
            p.start()
            self.addCleanup(p.stop)
            p = mock.patch.object(w, 'run_mode', None)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(self.gw, '_live_tool_workers', return_value=list(workers))
        p.start()
        self.addCleanup(p.stop)
        return stopped

    def _open_mic(self):
        guard = self.m.inference_guard(self.stt._lifecycle_name(), counts_as_use=False)
        guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)

    def test_an_open_mic_keeps_whisper_when_a_voice_needs_room(self):
        stopped = self._workers(self.stt, self.voice)
        self._open_mic()
        self.assertTrue(self.gw.try_free_vram(needed_gb=0.7, exclude_tool='mms_tts'))
        self.assertEqual(stopped, ['evict_skip_voice'])

    def test_with_only_whisper_to_stop_nothing_is_stopped(self):
        # The voice is not booked and its child places itself (mms_tts takes
        # the CPU: gpu_preferred_device); the person's words keep their GPU decode.
        stopped = self._workers(self.stt)
        self._open_mic()
        self.assertFalse(self.gw.try_free_vram(needed_gb=0.7, exclude_tool='mms_tts'))
        self.assertEqual(stopped, [])

    def test_a_closed_mic_leaves_whisper_to_the_eviction_as_before(self):
        stopped = self._workers(self.stt, self.voice)
        self.assertTrue(self.gw.try_free_vram(needed_gb=0.7, exclude_tool='mms_tts'))
        self.assertEqual(stopped, [self.stt.tool_name])

    def test_a_voice_pinned_before_it_is_tracked_is_not_stopped_for_room(self):
        """#242: Nunba pins its active voice at boot (set_pinned), before any
        synth registers it.  rv_hook23 reproduced make-room stopping that voice
        for another worker (the next Tamil reply started cold): the staged pin
        was read by holds() alone, not by pinned_or_in_use, which this asks."""
        r = self.m.set_pinned(self.voice._lifecycle_name(), True)
        self.assertFalse(r['tracked'])
        stopped = self._workers(self.voice, self.stt)   # the voice used longest ago
        self.assertTrue(self.gw.try_free_vram(needed_gb=0.7, exclude_tool='mms_tts'))
        self.assertEqual(stopped, [self.stt.tool_name])


class TheMicsHoldDoesNotKeepWhisperOnTheCPU(unittest.TestCase):
    """#333 (design rev 3): build #36, 8 Dec, Whisper ran on the CPU from 10:18
    to 16:56 IST under an open mic, at 5.3-21.8 s a decode.  The hold above
    keeps every eviction off Whisper.  A move to the GPU is not an eviction: the
    worker comes back within the same request, on the faster device, so the
    hold must not block it (nothing pins 'whisper' at runtime, rv_333 R3).

    Through the real _stt_call and the real ToolWorker; only the worker
    process, the ladder's answer and the booking are stood in for."""

    class _Process:
        """The worker process, as GPUWorker: it keeps the env its start gave it."""

        def __init__(self, name, module, startup_timeout=60.0, request_timeout=120.0,
                     python_exe=None, env=None, args=None):
            self.env = env or {}
            self.alive = False
            self.stops = 0

        def start(self):
            self.alive = True

        def is_alive(self):
            return self.alive

        def is_starting(self):
            # Its start is done at once: never a start left loading.
            return False

        def stop(self, timeout=5.0):
            self.stops += 1
            self.alive = False

        def call(self, request):
            return {'text': 'ok', 'language': 'en'}

    def setUp(self):
        from integrations.service_tools import gpu_worker as gw
        vm = sys.modules['integrations.service_tools.vram_manager']
        self.m = _fresh_manager()
        self.made = []
        self.ladder = ['cpu']
        made, base = self.made, self._Process

        class _Made(base):
            def __init__(self, **kw):
                super().__init__(**kw)
                made.append(self)

        self.tool = gw.ToolWorker(tool_name='whisper',
                                  tool_module='integrations.service_tools.whisper_tool',
                                  vram_budget='whisper_base', output_subdir='stt',
                                  engine='whisper', idle_timeout=0)
        for target, name, value in (
                (ml, 'get_model_lifecycle_manager', lambda: self.m),
                (vm.vram_manager, 'suggest_offload_mode', lambda *a, **k: self.ladder[0]),
                (gw, 'GPUWorker', _Made),
                (gw, '_resolve_backend_venv_python', lambda name: None),
                (self.tool, '_allocate_vram', lambda: True),
                (self.tool, '_ensure_vram_headroom', lambda: None),
                (wt, '_stt_tool', self.tool),
                (wt, '_stt_worker_size', None),
                (wt, '_stt_worker_cannot_start', None),
                (wt, 'faster_whisper_model_size', lambda: 'small')):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def test_whisper_moves_to_the_gpu_under_the_mics_hold(self):
        from core.subprocess_safe import NO_GPU
        wt._stt_call({'op': 'transcribe', 'audio_path': 'a.wav'})   # the ladder said 'cpu'
        cpu, = self.made
        self.assertEqual(cpu.env.get('CUDA_VISIBLE_DEVICES'), NO_GPU)
        guard = self.m.inference_guard(self.tool._lifecycle_name(), counts_as_use=False)
        guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)

        self.ladder[0] = 'gpu'
        out = wt._stt_call({'op': 'transcribe', 'audio_path': 'b.wav'})

        self.assertEqual(cpu.stops, 1, 'the open mic kept Whisper on the CPU')
        self.assertEqual(len(self.made), 2)
        self.assertNotIn('CUDA_VISIBLE_DEVICES', self.made[-1].env)
        self.assertEqual(out.get('text'), 'ok')


if __name__ == '__main__':
    unittest.main()
