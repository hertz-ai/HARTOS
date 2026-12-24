"""The speech labeller takes the device the one placement ladder answers, in
the owner's 12-02 09:14 order (d10_placement_v3.md, the note at the top):
NVIDIA when its free VRAM covers the model's measured need, then the iGPU when
the running system's RAM leaves room for its footprint, then the CPU only if
it keeps real time.  Ladder row: ('gpu', 'igpu', 'cpu'), asked with
need='live'.

From the draft tests_draft_ladder.py (12-02), with the v3 list and its Rev 3
notes:
  * every machine in the design, hartos-91's (a) and (b), and the absent mark
    (H1) with its stamp, kept across a reload;
  * a running 'gpu' labeller counts its own booking (Q); a face that is not
    running does not count a leftover one (avatar-lowvram);
  * the face's answers are unchanged on four machines, and its and phonetic's
    speed retries keep their windows while the labeller's are per mode;
  * the worker asks the ladder before ANY start (first, crash, eviction) and
    at each new open-mic connection (hartos-91's (c)); 'cpu_only' starts
    nothing.

Real: VRAMManager's ladder, fit rules and measured store; the catalog's
speaker-turns row; speaker_turns' labels_ready and speech_in; the ToolWorker.
Stood in for: the GPU reading, the Vulkan loader's file stamp, free system
RAM, and the worker's process (LabellerProcess: the child's real start and
label op over native stand-ins).  Nothing native is loaded.
"""
import importlib
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from integrations.audio import speaker_turns as st  # noqa: E402
from integrations.service_tools import gpu_worker as gw  # noqa: E402
from tests.unit.test_speaker_turns_are_placed_by_the_orchestrator import (  # noqa: E402
    INTEL, RTX, RTX_NAME, AMachine, LabellerProcess)

# The modules themselves: the package exports instances under some of these names.
vm = importlib.import_module('integrations.service_tools.vram_manager')
mc = importlib.import_module('integrations.service_tools.model_catalog')

TURNS = st.TURNS_MODEL_ID
GIB = 1024 ** 3
MIB_160 = 160 / 1024
STAMP = (1234567, 1700000000)
VULKAN_ZIP = 'nemo-speech-0.3.0-windows-x86_64-vulkan.zip'
# One second of a voice, as the stand-in runtime hears it: one span.
VOICE_1S = b'\x00\x10' * st.SAMPLE_RATE


def _remove(root):
    """rmtree by hand (this venv's shutil.rmtree fails on Windows)."""
    for f in sorted(Path(root).rglob('*'), key=lambda p: len(p.parts), reverse=True):
        f.unlink() if f.is_file() else f.rmdir()
    Path(root).rmdir()


class Machine:
    """A machine as the ladder reads it: CUDA with ``cuda_free`` GB measured
    free (None: no CUDA), a Vulkan loader whose stamp is ``vulkan`` (None: no
    loader), and ``ram_free_gb`` of system RAM free.  On ``manager``: a fresh
    VRAMManager by default; vram_manager's singleton when speaker_turns must
    read the same answers.  Its measured store is empty and lives in a folder
    of the test's own (``fresh=False``: keep what the manager loaded), and the
    catalog holds the real speaker-turns row."""

    def __init__(self, test, cuda_free=2.0, vulkan=STAMP, ram_free_gb=8.0, manager=None,
                 fresh=True):
        self.state = {'free': cuda_free, 'vulkan': vulkan, 'ram': ram_free_gb}
        tmp = Path(tempfile.mkdtemp())
        test.addCleanup(_remove, tmp)
        if manager is None:
            with mock.patch.object(vm.VRAMManager, '_resolve_measured_path',
                                   staticmethod(lambda: tmp / 'vram_measured.json')):
                manager = vm.VRAMManager()
        self.manager = manager
        catalog = mc.ModelCatalog(catalog_path=str(tmp / 'model_catalog.json'))
        catalog._populate_speaker_turns_models()
        patches = [('detect_gpu', self._gpu),
                   ('free_vram_for', lambda tool: self._free()),
                   ('get_free_vram', lambda: self._free()),
                   ('vulkan_present', lambda: self.state['vulkan']),
                   ('_allocations', vm._AllocationLedger()),
                   ('_speed_probes', {})]
        if fresh:
            patches += [('_modes', {}), ('_measured', {}), ('_measured_declared', {}),
                        ('_measured_path', tmp / 'vram_measured.json')]
        for name, value in patches:
            p = mock.patch.object(manager, name, value, create=True)
            p.start()
            test.addCleanup(p.stop)
        for p in (mock.patch('psutil.virtual_memory', lambda: types.SimpleNamespace(
                    available=int(self.state['ram'] * GIB), total=int(16 * GIB), percent=50.0)),
                  mock.patch.object(mc, '_catalog_instance', catalog)):
            p.start()
            test.addCleanup(p.stop)

    def _gpu(self):
        if self.state['free'] is None:
            return {'name': None, 'total_gb': 0.0, 'free_gb': 0.0, 'cuda_available': False}
        return {'name': RTX_NAME, 'total_gb': 8.0, 'free_gb': self.state['free'],
                'cuda_available': True}

    def _free(self):
        return self.state['free'] or 0.0

    def ask(self, tool=TURNS, need='live', **kw):
        return self.manager.suggest_offload_mode(tool, need=need, **kw)


def _this_laptop(manager):
    """The face's measured modes on the RTX 3070 laptop (2026-11-26)."""
    manager.record_mode_measurement('avatarforcing', 'gpu', peak_gb=0.535, rtf=1.46)
    manager.record_mode_measurement('avatarforcing', 'cpu_audio', peak_gb=0.450, rtf=0.40)
    manager.record_mode_measurement('avatarforcing', 'cpu_audio_ft_int8', peak_gb=0.272, rtf=0.30)


def _slow(manager, tool, mode, runs=(0.5, 0.6, 0.55)):
    for r in runs:
        manager.record_mode_measurement(tool, mode, rtf=r)


def _retry_just_closed(manager, tool, mode):
    """A speed retry was opened and its window has passed: the next is an hour away."""
    manager._speed_probes[(tool, mode)] = time.time() - vm.SPEED_PROBE_WINDOW_S - 1


# ── The row ──────────────────────────────────────────────────────────────────

class TheLadderRow(unittest.TestCase):

    def test_is_nvidia_then_the_igpu_then_the_cpu(self):
        """RED at c928d52ff: there is no row (vram_manager.py:34-36)."""
        self.assertEqual(vm.MODE_LADDER.get(TURNS), ('gpu', 'igpu', 'cpu'))

    def test_nvidia_books_the_measured_160_mib(self):
        """b12_vk1 / 7b: the label op on the RTX 3070 through Vulkan peaked at
        160 MiB of dedicated memory, the whole process.  RED: (0.0, 0.0)."""
        self.assertEqual(vm.VRAM_BUDGETS[TURNS], (MIB_160, MIB_160))

    def test_the_labeller_is_never_a_runtime_manager_sidecar(self):
        """GUARD (avatar-lowvram hazard 2): RTM never starts it and
        model_lifecycle's dead-process restart never sees it, so their
        'cpu_only' readers need no change."""
        rm = importlib.import_module('integrations.service_tools.runtime_manager')
        self.assertNotIn(TURNS, rm.TOOL_CONFIGS)


# ── The ladder on each machine (the 12-02 order) ─────────────────────────────

class NvidiaFirstThenTheIgpuThenTheCpu(unittest.TestCase):

    def test_a_cuda_card_with_room_and_an_igpu_present_answer_gpu(self):
        """hartos-91 (a).  The plain rule happens to answer 'gpu' here too at
        c928d52ff, so the row is checked first."""
        self.assertIn(TURNS, vm.MODE_LADDER, 'no ladder row: the plain rule answered')
        self.assertEqual(Machine(self, cuda_free=2.0).ask(), 'gpu')

    def test_a_short_cuda_card_and_an_igpu_present_answer_igpu(self):
        """hartos-91 (b).  RED at c928d52ff: booked at (0.0, 0.0), 50 MB
        'fits'.  Now 'gpu' needs the measured 160 MiB, and the iGPU is next:
        Vulkan is present, not marked absent, free RAM covers its declared
        footprint, and an unmeasured 'igpu' passes for 'live'."""
        self.assertEqual(Machine(self, cuda_free=0.05).ask(), 'igpu')

    def test_cuda_with_room_and_no_igpu_is_nvidia_booked_at_160_mib(self):
        m = Machine(self, cuda_free=2.0, vulkan=None)
        self.assertEqual(m.ask(), 'gpu')
        self.assertTrue(m.manager.allocate(TURNS))
        self.assertAlmostEqual(m.manager.get_allocations()[TURNS], MIB_160)

    def test_an_igpu_only_machine_unmeasured_is_igpu(self):
        """hartos-84 point 1: an unmeasured iGPU passes, its runs measure it.
        RED: no CUDA answered 'cpu_only' before any mode was tried."""
        self.assertEqual(Machine(self, cuda_free=None).ask(), 'igpu')

    def test_a_short_card_no_igpu_and_a_cpu_that_keeps_up_is_the_cpu_with_nothing_unloaded(self):
        m = Machine(self, cuda_free=0.05, vulkan=None)
        with mock.patch.object(gw, 'try_free_vram',
                               side_effect=AssertionError('something was unloaded')):
            self.assertEqual(m.ask(), 'cpu')
        self.assertEqual(m.manager.get_allocations(), {})

    def test_a_short_card_no_igpu_and_a_slow_cpu_is_no_labels(self):
        """Owner 11-30: CPU only when it keeps real time."""
        m = Machine(self, cuda_free=0.05, vulkan=None)
        _slow(m.manager, TURNS, 'cpu')
        _retry_just_closed(m.manager, TURNS, 'cpu')
        self.assertEqual(m.ask(), 'cpu_only')

    def test_no_gpu_and_ram_short_is_no_labels(self):
        """GUARD at c928d52ff (no CUDA was 'cpu_only' there).  With a Vulkan
        loader too: the iGPU's memory is the system's RAM."""
        self.assertEqual(Machine(self, cuda_free=None, vulkan=None, ram_free_gb=0.1).ask(),
                         'cpu_only')
        self.assertEqual(Machine(self, cuda_free=None, ram_free_gb=0.1).ask(), 'cpu_only')

    def test_an_unmeasured_ram_mode_needs_the_rows_declared_ram(self):
        """The catalog row's ram_gb (0.2) plus MODE_HEADROOM_GB: nothing
        guessed."""
        m = Machine(self, cuda_free=None)
        declared = mc.get_catalog().get(TURNS).ram_gb
        self.assertEqual(declared, 0.2)
        m.state['ram'] = declared + vm.MODE_HEADROOM_GB - 0.05
        self.assertEqual(m.ask(), 'cpu_only')
        m.state['ram'] = declared + vm.MODE_HEADROOM_GB + 0.05
        self.assertEqual(m.ask(), 'igpu')

    def test_the_igpus_measured_footprint_over_free_ram_passes_to_the_cpu(self):
        """09:14: the iGPU only when the running system leaves room for its
        measured footprint (7b: 280 MiB working set + 129 MiB shared)."""
        m = Machine(self, cuda_free=None, ram_free_gb=0.6)
        m.manager.record_mode_measurement(TURNS, 'igpu', peak_gb=0.41)
        m.manager.record_mode_measurement(TURNS, 'cpu', peak_gb=0.18)
        self.assertEqual(m.ask(), 'cpu')
        m.state['ram'] = 0.75
        self.assertEqual(m.ask(), 'igpu')

    def test_an_igpu_measured_under_real_time_is_passed_over(self):
        m = Machine(self, cuda_free=None)
        _slow(m.manager, TURNS, 'igpu')
        _retry_just_closed(m.manager, TURNS, 'igpu')
        self.assertEqual(m.ask(), 'cpu')


class TheIgpuMissIsRemembered(unittest.TestCase):
    """H1: a start in 'igpu' that finds no ggml device of kind IGPU writes
    the mark, with the Vulkan loader's stamp, into the mode row."""

    def test_marked_absent_under_the_same_loader_the_next_mode_is_asked(self):
        m = Machine(self, cuda_free=None)
        m.manager.record_mode_measurement(TURNS, 'igpu', absent=True)
        self.assertEqual(m.ask(), 'cpu')

    def test_a_changed_loader_stamp_tries_the_igpu_again(self):
        m = Machine(self, cuda_free=None)
        m.manager.record_mode_measurement(TURNS, 'igpu', absent=True)
        m.state['vulkan'] = (STAMP[0] + 4096, STAMP[1] + 60)   # a driver update
        self.assertEqual(m.ask(), 'igpu')

    def test_a_run_there_clears_the_mark(self):
        m = Machine(self, cuda_free=None)
        m.manager.record_mode_measurement(TURNS, 'igpu', absent=True)
        m.manager.record_mode_measurement(TURNS, 'igpu', peak_gb=0.41, rtf=30.0)
        self.assertEqual(m.ask(), 'igpu')

    def test_the_mark_survives_a_reload_of_the_store(self):
        """hartos-91 Rev 3 point 1: _load_measured rebuilt each row from
        peak_gb, rtf and declared only, so a restart dropped the mark and
        cost one more refused start."""
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(_remove, tmp)
        path = tmp / 'vram_measured.json'
        with mock.patch.object(vm.VRAMManager, '_resolve_measured_path',
                               staticmethod(lambda: path)):
            first = vm.VRAMManager()
            with mock.patch.object(first, 'vulkan_present', lambda: STAMP, create=True):
                first.record_mode_measurement(TURNS, 'igpu', absent=True)
            again = vm.VRAMManager()
        m = Machine(self, cuda_free=None, manager=again, fresh=False)
        self.assertEqual(m.ask(), 'cpu')


class AWorkerOnNvidiaIsNotMovedByItsOwnBooking(unittest.TestCase):
    """Q (hartos-84, hartos-91; Rev 3, avatar-lowvram): measured free memory
    already lacks a running worker's own 160 MiB."""

    def test_a_running_gpu_labeller_on_a_tight_card_stays_on_nvidia(self):
        m = Machine(self, cuda_free=0.05)
        m.manager._allocations[TURNS] = MIB_160
        self.assertEqual(m.ask(running=True), 'gpu')

    def test_a_booking_without_a_running_process_counts_for_nothing(self):
        m = Machine(self, cuda_free=0.05)
        m.manager._allocations[TURNS] = MIB_160
        self.assertEqual(m.ask(running=False), 'igpu')
        self.assertEqual(m.ask(), 'igpu')

    def test_a_face_not_running_with_a_leftover_booking_on_a_short_card_is_cpu_only(self):
        """GUARD (avatar-lowvram, Rev 3): the face asks only when it has no
        port, so a booking it holds then is a dead process's."""
        m = Machine(self, cuda_free=0.5)
        _this_laptop(m.manager)
        m.manager._allocations['avatarforcing'] = 1.0
        self.assertEqual(m.ask('avatarforcing'), 'cpu_only')


class TheFaceIsAnsweredAsBefore(unittest.TestCase):
    """GUARDS: avatarforcing's ladder has no 'igpu' and no 'cpu', so a Vulkan
    loader or free RAM change none of its answers."""

    MACHINES = (
        ('CUDA with room and a Vulkan loader', dict(cuda_free=2.0), 'gpu', 'gpu'),
        ('a short CUDA card and a Vulkan loader', dict(cuda_free=0.6),
         'cpu_only', 'cpu_audio_ft_int8'),
        ('an iGPU laptop: a Vulkan loader, no CUDA', dict(cuda_free=None), 'cpu_only', 'cpu_only'),
        ('no GPU at all', dict(cuda_free=None, vulkan=None), 'cpu_only', 'cpu_only'),
    )

    def test_on_four_machines(self):
        for label, machine, live, later in self.MACHINES:
            with self.subTest(label):
                m = Machine(self, **machine)
                _this_laptop(m.manager)
                self.assertEqual((m.ask('avatarforcing'), m.ask('avatarforcing', need='async')),
                                 (live, later))
                m.state['ram'] = 0.01
                self.assertEqual(m.ask('avatarforcing'), live)

    def test_vulkan_present_with_no_cuda_room_is_cpu_only(self):
        """avatar-lowvram hazard 1."""
        m = Machine(self, cuda_free=0.2)
        _this_laptop(m.manager)
        self.assertEqual(m.ask('avatarforcing'), 'cpu_only')
        self.assertEqual(m.ask('avatarforcing', need='async'), 'cpu_only')


class TheSpeedRetryIsKeptPerMode(unittest.TestCase):
    """hartos-84 point 1, Rev 3: the retry was keyed by tool ("each tool
    retries one mode"); the labeller retries up to three."""

    def test_the_labellers_igpu_retry_is_a_window_of_its_own(self):
        """RED at c928d52ff: no row (the plain rule answers 'gpu'); keyed by
        tool, the closed 'gpu' window closed the iGPU's too."""
        m = Machine(self, cuda_free=2.0)
        _slow(m.manager, TURNS, 'gpu')
        _slow(m.manager, TURNS, 'igpu')
        now = [1_000_000.0]
        with mock.patch.object(time, 'time', lambda: now[0]):
            self.assertEqual(m.ask(), 'gpu')            # its NVIDIA retry opens
            now[0] += vm.SPEED_PROBE_WINDOW_S + 1
            self.assertEqual(m.ask(), 'igpu')           # that one is over; the iGPU's opens
            now[0] += 60
            self.assertEqual(m.ask(), 'igpu')           # the same window
            now[0] += vm.SPEED_PROBE_WINDOW_S
            self.assertEqual(m.ask(), 'cpu')            # both over: the CPU, unmeasured

    def test_the_faces_and_phonetics_windows_are_as_before(self):
        """GUARD: the face retries only 'gpu' and phonetic only 'cpu'."""
        m = Machine(self, cuda_free=4.0)
        phonetic = 'phonetic-xlsr53'
        for r in (0.7, 0.8, 0.75):
            m.manager.record_mode_measurement('avatarforcing', 'gpu', peak_gb=0.535, rtf=r)
            m.manager.record_mode_measurement(phonetic, 'cpu', rtf=r)
        now = [1_000_000.0]

        def _both():
            return m.ask('avatarforcing'), m.manager.cpu_keeps_up(phonetic)
        with mock.patch.object(time, 'time', lambda: now[0]):
            self.assertEqual(_both(), ('gpu', True))
            now[0] += 60
            self.assertEqual(_both(), ('gpu', True))
            now[0] += vm.SPEED_PROBE_WINDOW_S
            self.assertEqual(_both(), ('cpu_only', False))
            now[0] += vm.SPEED_PROBE_EVERY_S
            self.assertEqual(_both(), ('gpu', True))


# ── The worker asks before ANY start (speech_in) ─────────────────────────────

def _process_for(name=None, module=None, args=None, **kw):
    """gw.GPUWorker as a ToolWorker builds it: the speaker-turns worker's
    process, or a plain one for any other tool."""
    if args and args[0] == 'integrations.audio.speaker_turns':
        return LabellerProcess(name=name, module=module, args=args, **kw)
    return PlainProcess(name=name, module=module, args=args, **kw)


class PlainProcess:
    """Another tool's worker process: starts, answers, stops."""

    def __init__(self, **kw):
        self.alive, self.stops = False, 0

    def start(self):
        self.alive = True

    def is_alive(self):
        return self.alive

    def is_starting(self):
        # Its start is done at once: never a start left loading.
        return False

    def stop(self):
        self.alive = False
        self.stops += 1

    def call(self, request):
        return {'ok': True}


def app(test, machine, devices=(INTEL, RTX)):
    """The app side as it runs: speaker_turns' real ToolWorker, started at the
    process boundary (LabellerProcess on AMachine's native stand-ins), placed
    by the real ladder on ``machine`` (whose manager is the singleton).
    Returns the ladder's asks, each (args, kwargs)."""
    AMachine(devices=devices).patches(test)
    LabellerProcess.started, LabellerProcess.start_s = [], 0.0
    asks = []
    real = machine.manager.suggest_offload_mode

    def _ask(*a, **k):
        asks.append((a, k))
        return real(*a, **k)
    for p in (mock.patch.object(gw, 'GPUWorker', _process_for),
              mock.patch.object(st, '_tool', None),
              mock.patch('core.platform_paths.under_test', lambda: False),
              mock.patch.object(machine.manager, 'suggest_offload_mode', _ask)):
        p.start()
        test.addCleanup(p.stop)
    test.addCleanup(lambda: st._tool is not None and st._tool.stop())
    return asks


def _started():
    return [variant for variant, _env in LabellerProcess.started]


class TheWorkerAsksTheLadderBeforeAnyStart(unittest.TestCase):

    def _machine(self, **kw):
        return Machine(self, manager=vm.vram_manager, **kw)

    def test_a_first_start_is_in_the_mode_the_ladder_answers(self):
        """RED at c928d52ff: speech_in started the worker with no mode (it
        booked as a GPU tool and opened the CPU build)."""
        m = self._machine(cuda_free=0.05)
        asks = app(self, m)
        self.assertEqual(st.speech_in(VOICE_1S), [(0.0, 1.0)])
        self.assertEqual(len(asks), 1, asks)
        (args, kwargs), = asks
        self.assertEqual((args[0] if args else kwargs.get('tool_name')), TURNS)
        self.assertEqual((kwargs.get('need'), kwargs.get('running')), ('live', False))
        self.assertEqual(_started(), ['igpu'])
        self.assertEqual(LabellerProcess.started[0][1].get('CUDA_VISIBLE_DEVICES'), gw.NO_GPU)
        self.assertNotIn(TURNS, m.manager.get_allocations(), 'the iGPU booked NVIDIA memory')

    def test_on_nvidia_the_start_books_its_160_mib(self):
        m = self._machine(cuda_free=2.0)
        app(self, m)
        self.assertEqual(st.speech_in(VOICE_1S), [(0.0, 1.0)])
        self.assertEqual(_started(), ['gpu'])
        self.assertAlmostEqual(m.manager.get_allocations().get(TURNS), MIB_160)

    def test_a_running_worker_is_asked_nothing_per_window(self):
        asks = app(self, self._machine(cuda_free=0.05))
        st.speech_in(VOICE_1S)
        st.speech_in(VOICE_1S)
        self.assertEqual((len(asks), len(_started())), (1, 1))

    def test_cpu_only_starts_nothing_and_gives_no_labels(self):
        """RED at c928d52ff: the worker was started whatever the machine."""
        app(self, self._machine(cuda_free=None, vulkan=None, ram_free_gb=0.1))
        self.assertIsNone(st.speech_in(VOICE_1S))
        self.assertEqual(_started(), [])

    def test_a_worker_that_died_restarts_where_the_ladder_answers_now(self):
        """hartos-91 Rev 3 point 2: a lazy restart kept the old mode, so a
        'gpu' labeller came back on 'gpu' on a card that was now short."""
        m = self._machine(cuda_free=2.0)
        asks = app(self, m)
        st.speech_in(VOICE_1S)
        st._tool._worker.alive = False          # it crashed
        m.state['free'] = 0.05                   # and the card is short now
        self.assertEqual(st.speech_in(VOICE_1S), [(0.0, 1.0)])
        self.assertEqual(_started(), ['gpu', 'igpu'])
        # Asked as not running: a crashed worker's booking (a crash releases
        # none; a stop does, gpu_worker.py:1802) is never counted back.
        self.assertEqual(asks[-1][1].get('running'), False)

    def test_an_igpu_start_with_no_igpu_device_is_marked_and_the_cpu_starts(self):
        """H1 on an NVIDIA-only desktop (its driver installs vulkan-1.dll): one
        refused start per machine, once per driver version."""
        m = self._machine(cuda_free=None)
        app(self, m, devices=[RTX])
        self.assertEqual(st.speech_in(VOICE_1S), [(0.0, 1.0)])
        self.assertEqual(_started(), ['igpu', None])
        self.assertEqual(m.manager._modes['%s@igpu' % TURNS].get('absent'), list(STAMP))
        self.assertEqual(m.ask(), 'cpu')

    def test_the_miss_is_read_from_the_type_not_the_words_of_the_cause(self):
        """rv_b1c6 F1: the refused start's 'cause' is written for people and
        cut at 400 characters (gpu_worker._start_cause).  Reworded or cut,
        the mark is still written: the app reads the type the worker died of
        (the answer's died_of), so an NVIDIA-only desktop with a short card
        does not start a dying 'igpu' worker at every label step."""
        real = gw._start_cause
        for label, worded in (('reworded', lambda e: 'the speech worker could not start'),
                              ('trimmed', lambda e: real(e)[:10])):
            with self.subTest(label):
                m = self._machine(cuda_free=None)
                app(self, m, devices=[RTX])
                with mock.patch.object(gw, '_start_cause', worded):
                    self.assertEqual(st.speech_in(VOICE_1S), [(0.0, 1.0)])
                self.assertEqual(_started(), ['igpu', None])
                self.assertEqual(m.manager._modes['%s@igpu' % TURNS].get('absent'),
                                 list(STAMP))
                st._tool.stop()

    def test_a_few_runs_per_start_are_kept_under_the_mode_the_worker_reports(self):
        m = self._machine(cuda_free=None)
        app(self, m)
        kept = []
        real = m.manager.record_mode_measurement

        def _kept(*a, **k):
            kept.append((a, k))
            return real(*a, **k)
        with mock.patch.object(m.manager, 'record_mode_measurement', _kept):
            for _ in range(vm.RTF_SAMPLES + 3):
                st.speech_in(VOICE_1S)
        self.assertEqual(len(kept), vm.RTF_SAMPLES)
        peak, rtf = m.manager.mode_measurement(TURNS, 'igpu')
        self.assertEqual(peak, 0.41)
        self.assertGreater(rtf, 0)


# ── The ladder is asked again at each new connection (hartos-91's (c)) ───────

class _RunningLabeller:
    """speaker_turns' ToolWorker handle for a labeller already running."""

    def __init__(self, mode):
        self.run_mode = self.variant = mode
        self.alive = True
        self.stops = 0
        self.request_timeout = 2.0
        self.vram_budget = TURNS

    def is_alive(self):
        return self.alive

    def stop(self, *a, **k):
        self.stops += 1
        self.alive = False


class ALabellerMovesAtTheNextConnection(unittest.TestCase):
    """v3 section 3 "Moving back (B2)": the answer is asked again at each new
    open-mic connection, in the once-per-connection labels_ready; when it
    differs from the running worker's mode, the idle worker restarts in the
    new mode before the stream labels.  Nothing moves mid-stream."""

    def _connect(self, labeller, **machine):
        Machine(self, manager=vm.vram_manager, **machine)
        real = vm.vram_manager.suggest_offload_mode
        asked = []

        def _ask(*a, **k):
            asked.append((a, k))
            return real(*a, **k)
        with mock.patch.object(st, '_tool', labeller), \
                mock.patch.object(st, '_test_process', lambda: False), \
                mock.patch.object(st, 'runtime_asset', lambda *a, **k: VULKAN_ZIP), \
                mock.patch.object(st, 'ready', lambda *a, **k: True), \
                mock.patch.object(st, '_pins_hold', lambda *a, **k: True), \
                mock.patch.object(vm.vram_manager, 'suggest_offload_mode', _ask):
            ok = st.labels_ready()
        return ok, asked

    def test_a_running_igpu_labeller_moves_to_nvidia_once_there_is_room(self):
        """(c).  RED at c928d52ff: labels_ready() never asks the ladder, so
        the labeller stays on the iGPU."""
        labeller = _RunningLabeller('igpu')
        ok, asked = self._connect(labeller, cuda_free=2.0)
        self.assertTrue(asked, 'the connection never asked the ladder')
        args, kwargs = asked[0]
        self.assertEqual((args[0] if args else kwargs.get('tool_name')), TURNS)
        self.assertEqual(kwargs.get('need'), 'live')
        self.assertIs(kwargs.get('running'), True, 'its own process was not said to be running')
        self.assertEqual(labeller.stops, 1, 'the idle worker was not restarted')
        self.assertEqual((labeller.run_mode, labeller.variant), ('gpu', 'gpu'))
        self.assertTrue(ok)

    def test_guard_the_same_answer_leaves_the_running_labeller_alone(self):
        """GUARD, green at c928d52ff (nothing is ever moved there): a labeller
        already where the ladder answers is not restarted."""
        labeller = _RunningLabeller('gpu')
        self._connect(labeller, cuda_free=2.0)
        self.assertEqual(labeller.stops, 0)
        self.assertEqual(labeller.run_mode, 'gpu')

    def test_a_connection_where_no_mode_runs_gets_no_labels(self):
        """RED at c928d52ff: labels_ready() said yes with no device to run on."""
        labeller = _RunningLabeller('cpu')
        ok, _asked = self._connect(labeller, cuda_free=None, vulkan=None, ram_free_gb=0.1)
        self.assertFalse(ok)
        self.assertEqual(labeller.stops, 1, 'a worker no mode allows kept running')


if __name__ == '__main__':
    unittest.main()
