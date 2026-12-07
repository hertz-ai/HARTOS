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


if __name__ == '__main__':
    unittest.main()
