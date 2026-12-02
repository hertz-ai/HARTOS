"""A speech labeller evicted mid-stream restarts where it fits now, and a
machine where no mode of it runs streams exactly as without labels
(d10_placement_v3.md, Rev 3: try_free_vram stopping the labeller mid-stream;
hartos-91 point 2; section 1, 'cpu_only').

The one move that happens mid-stream is caused by an eviction, not by the
per-connection re-ask: another GPU worker's start needs room and gpu_worker's
try_free_vram stops the 'gpu' labeller, which gives its booking back on stop
(gpu_worker.py:1802).  The next label call starts it again, and the mode is
asked at that start.  On a card that is now short the answer is not 'gpu', so
the restart books nothing and evicts nothing, and the two workers cannot keep
evicting each other.  While it starts the stream gets no answers: those
seconds read as labels-off, and no word is lost.

Through the real stream handler (_stt_stream_handler), the real labels_ready
and speech_in, the real ToolWorker and try_free_vram, and the real ladder.
The worker's process is LabellerProcess (the child's real start and label op
on native stand-ins); Whisper is the stand-in decode every stream test uses.
"""
import contextlib
import importlib
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from integrations.audio import speaker_turns as st  # noqa: E402
from integrations.service_tools import gpu_worker as gw  # noqa: E402
from integrations.service_tools import whisper_tool as wt  # noqa: E402
from tests.unit.test_the_desktop_mic_stream_stays_alive import (  # noqa: E402
    CONTINUOUS, RATE, ROOM, SAID, VOICE, _frames, _serve)
from tests.unit.test_the_open_mic_keeps_what_the_labels_call_speech import (  # noqa: E402
    _Mic, _loud, _transcriber)
from tests.unit.test_speaker_turns_are_placed_by_the_orchestrator import (  # noqa: E402
    LabellerProcess)
from tests.unit.test_speaker_turns_take_the_device_the_ladder_answers import (  # noqa: E402
    STAMP, Machine, _started, app)

vm = importlib.import_module('integrations.service_tools.vram_manager')

TURNS = st.TURNS_MODEL_ID
FRAME_SAMPLES = 4096
#: How long the restarted worker's start takes, in real seconds.  The paced
#: microphone sends a 0.256 s frame every 0.01 s, so this is about 4 s of the
#: stream's audio with no labels.
RESTART_S = 0.15


def _world(test, **machine):
    """The app on ``machine`` with the files on disk and pinned (their checks
    are pinned elsewhere): returns the Machine and the ladder's asks."""
    m = Machine(test, manager=vm.vram_manager, **machine)
    asks = app(test, m)
    for p in (mock.patch.object(st, 'ready', lambda *a, **k: True),
              mock.patch.object(st, '_pins_hold', lambda *a, **k: True)):
        p.start()
        test.addCleanup(p.stop)
    return m, asks


def _stream(messages, labels=True, after=None):
    """``messages`` through the real handler.  ``labels=False``: the stream as
    it is without speech labels (the once-per-stream check says no).
    Returns (socket, decodes)."""
    decodes = []
    socket = _Mic(messages, after=after)
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(wt, '_transcribe_buffer', _transcriber(decodes)))
        stack.enter_context(mock.patch.object(wt, '_maybe_ingest_audio_sensor'))
        if not labels:
            stack.enter_context(mock.patch.object(st, 'labels_ready', lambda: False))
        _serve(socket)
    return socket, decodes


def _finals(socket):
    """Every final the page was sent, whole."""
    return [m for m in socket.sent if m.get('is_final')]


def _final_audio(decodes):
    """What each final's decode was handed: (kind, bytes)."""
    return [(k, d) for k, d in decodes if k != 'interim']


class AnEvictionMidStream(unittest.TestCase):
    """A short card mid-stream: another GPU worker's start evicts the 'gpu'
    labeller; the restart asks the ladder and comes up off NVIDIA."""

    MESSAGES = [CONTINUOUS, *_frames(6.0, ROOM), *_frames(2.0, VOICE), *_frames(6.0, ROOM)]
    #: The voice's first frame: the card goes short as the person speaks.
    EVICT_AT = 1 + int(6.0 * RATE / FRAME_SAMPLES)

    def _evicted(self, **machine):
        m, asks = _world(self, cuda_free=2.0, **machine)
        other = gw.ToolWorker(tool_name='another-gpu-tool', tool_module='tests.another_tool',
                              vram_budget='phonetic-pasketti', output_subdir='another',
                              engine='test', idle_timeout=0.0)
        other.run_mode = 'gpu'
        self.addCleanup(other.stop)
        seen = {}

        def _evict():
            seen['before'] = (list(_started()), dict(m.manager.get_allocations()))
            m.state['free'] = 0.05               # the card is short now
            LabellerProcess.start_s = RESTART_S  # and the next start takes a while
            other._get_or_start()                # needs 0.65 GB: try_free_vram stops the LRU 'gpu' worker
            seen['after'] = (st._tool.is_alive(), dict(m.manager.get_allocations()))
        socket, decodes = _stream(self.MESSAGES, after={self.EVICT_AT: _evict})
        return m, asks, other, seen, socket, decodes

    def _check(self, restarted_in):
        m, asks, other, seen, socket, decodes = self._evicted(
            vulkan=STAMP if restarted_in == 'igpu' else None)
        # Before: the labeller ran on NVIDIA, booked by its measured 160 MiB.
        self.assertEqual(seen['before'][0], ['gpu'])
        self.assertAlmostEqual(seen['before'][1].get(TURNS), 160 / 1024)
        # The eviction stopped it and its booking went with it (gpu_worker.py:1802).
        self.assertEqual(seen['after'][0], False, 'the labeller was not evicted')
        self.assertNotIn(TURNS, seen['after'][1])
        # The restart asked the ladder and came up off NVIDIA, booking nothing.
        self.assertEqual(_started(), ['gpu', None if restarted_in == 'cpu' else restarted_in])
        self.assertEqual([k.get('running') for _a, k in asks], [False, False, False])
        self.assertNotIn(TURNS, m.manager.get_allocations())
        # So the worker that took the room is never evicted in turn.
        self.assertTrue(other.is_alive())
        self.assertEqual(other._worker.stops, 0)
        # The gap read as labels-off: the same finals, and every voice sample
        # in the one decode that heard it.
        off, _off_decodes = _stream(self.MESSAGES, labels=False)
        self.assertEqual(_finals(socket), _finals(off))
        self.assertEqual(socket.finals(), [SAID])
        heard = [d for _k, d in _final_audio(decodes) if len(_loud(d))]
        self.assertEqual(len(heard), 1)
        self.assertEqual(len(_loud(heard[0])), int(2.0 * RATE), 'speech was lost in the gap')

    def test_a_restart_with_an_igpu_comes_up_on_the_igpu(self):
        """RED at c928d52ff: the restart asked nothing and kept no mode (it
        booked as a GPU tool and opened the CPU build)."""
        self._check('igpu')

    def test_a_restart_with_no_igpu_comes_up_on_the_cpu(self):
        self._check('cpu')


class AnEvictionForAnotherTool(unittest.TestCase):
    """Live on build #20 (09:44:22 and 09:50:18 IST): try_free_vram stopped
    the speaker-turns worker "to free memory for whisper" though it held no
    NVIDIA memory, and each stop restarted it mid-stream.  Its ToolWorker's
    run_mode was never set, so it stayed None, and the eviction counts None as
    a GPU worker (gpu_worker.py:399).  A worker placed off NVIDIA holds no
    VRAM to free; on NVIDIA it does, and is evicted as before.

    Through the real speech_in start and the real try_free_vram, for the
    tool the live log named."""

    def _labeller_then_whisper_needs_room(self, mode, **machine):
        m, _asks = _world(self, **machine)
        self.assertEqual(st.speech_in(b'\x00\x10' * st.SAMPLE_RATE), [(0.0, 1.0)])
        labeller = st._tool
        self.assertEqual((_started(), labeller.is_alive()), ([mode], True))
        m.state['free'] = 0.05                   # whisper's start finds the card short
        gw.try_free_vram(needed_gb=2.0, exclude_tool='whisper')
        return m, labeller

    def test_a_labeller_on_the_igpu_is_never_stopped_for_another_tool(self):
        """RED with run_mode left None (as at c928d52ff)."""
        _m, labeller = self._labeller_then_whisper_needs_room('igpu', cuda_free=0.05)
        self.assertTrue(labeller.is_alive(), 'an iGPU labeller was evicted for whisper')

    def test_a_labeller_on_the_cpu_is_never_stopped_for_another_tool(self):
        """RED with run_mode left None (as at c928d52ff)."""
        _m, labeller = self._labeller_then_whisper_needs_room(None, cuda_free=0.05, vulkan=None)
        self.assertTrue(labeller.is_alive(), 'a CPU labeller was evicted for whisper')

    def test_its_nvidia_twin_is_still_evicted_and_gives_its_booking_back(self):
        """GUARD: a 'gpu' labeller holds 160 MiB, which the eviction frees."""
        m, labeller = self._labeller_then_whisper_needs_room('gpu', cuda_free=2.0)
        self.assertFalse(labeller.is_alive(), 'an NVIDIA labeller was not evicted')
        self.assertNotIn(TURNS, m.manager.get_allocations())


class NoModeRunsHere(unittest.TestCase):

    def test_the_finals_are_byte_identical_to_a_stream_without_labels(self):
        """v3 section 1 and owner 11-29 ("our filtering must never lose a word
        the ASR model would get"): 'cpu_only' starts no worker, and the
        stream is the one before D10.  RED at c928d52ff: the check said yes
        with no device to run on, a worker was started, and labels cut the
        room."""
        _world(self, cuda_free=None, vulkan=None, ram_free_gb=0.1)
        messages = [CONTINUOUS, *_frames(8.0, ROOM), *_frames(1.5, VOICE), *_frames(62.0, ROOM)]
        on, on_decodes = _stream(messages)
        self.assertEqual(_started(), [], 'a worker was started where no mode runs')
        off, off_decodes = _stream(messages, labels=False)
        self.assertEqual(_finals(on), _finals(off))
        self.assertEqual(_final_audio(on_decodes), _final_audio(off_decodes))


if __name__ == '__main__':
    unittest.main()
