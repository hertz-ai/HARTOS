"""The speaker-turns worker carries out the placement it is given and
decides nothing (d10_placement_v3.md, section 3; owner 12-02 09:14 IST:
NVIDIA when its free VRAM covers the model, then the iGPU, then the CPU).

What the worker's process does with the mode the one placement ladder
answered (vram_manager.suggest_offload_mode, asked by the app before the
start):
  * 'cpu': the pinned CPU build, in the folder installs already have
    (runtime-0.3.0), on gpu=-1, exactly as before;
  * 'igpu' and 'gpu': the pinned Vulkan build of the same release, in a
    folder of its own with its own sha256 pins, on the device ggml's Vulkan
    backend lists with kind IGPU (2), or kind GPU (1) under the NVIDIA name
    the fit test measured;
  * one window of each length the stream sends is labelled inside the start
    (the iGPU's first window of a new length took 6.3 s, 7b);
  * a start in 'igpu' on a machine whose Vulkan list holds no IGPU device
    is refused with NoDeviceOfThatKind, which the app reads to mark the mode
    absent (H1).

Nothing native is opened: the runtime, ggml's device calls and the files'
pins are stood in for.  vulkan_present() is a file check and is run against
a folder of our own.

This file replaces the catalog-rows version written for the paused design
(d10_placement_design.md): its row, orchestrator and priority classes are
gone, because v3 places the labeller through the ladder, with no catalog
rows (plan.md Q16).
"""
import ctypes
import hashlib
import importlib
import os
import sys
import tempfile
import traceback
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from integrations.audio import speaker_turns as st  # noqa: E402
from integrations.service_tools import gpu_worker as gw  # noqa: E402

# The module itself: the package exports the VRAMManager singleton under this name.
vm_mod = importlib.import_module('integrations.service_tools.vram_manager')

CPU_ZIP = 'nemo-speech-0.3.0-windows-x86_64-cpu.zip'
VULKAN_ZIP = 'nemo-speech-0.3.0-windows-x86_64-vulkan.zip'
RTX_NAME = 'NVIDIA GeForce RTX 3070 Laptop GPU'


def _sha(data):
    return hashlib.sha256(data).hexdigest()


# ── The pinned Vulkan runtime (v3 section 3, "Runtime folders") ──────────────

class TheVulkanRuntimeIsPinned(unittest.TestCase):

    def test_the_vulkan_archive_and_its_files_are_pinned_from_the_file_benched(self):
        # Hashed 12-02 from the archive the 11-30 GPU bench fetched
        # (nemo_speech_dl); the release's .sha256 beside it says the same
        # digest, which alone would prove nothing (rv_36c0 F7).
        self.assertEqual(st.RUNTIME_SHA256[VULKAN_ZIP],
                         '72b3b8b41bfe2be0320eff4e9d310594e4f99deefcde4a157799a039656963ce')
        files = st.RUNTIME_FILES_SHA256[VULKAN_ZIP]
        self.assertEqual(len(files), 22)
        self.assertEqual(files['ggml-vulkan.dll'],
                         '159b0323b8542365069a35de2ac37fe5f30f4318d288a45f177b865bd047875f')
        self.assertEqual(set(files) - {'ggml-vulkan.dll'}, set(st.RUNTIME_FILES_SHA256[CPU_ZIP]))
        for name, digest in files.items():
            self.assertRegex(digest, r'^[0-9a-f]{64}$', name)

    def test_both_builds_come_from_the_one_pinned_release(self):
        for asset in (CPU_ZIP, VULKAN_ZIP):
            self.assertIn('-%s-' % st.RUNTIME_VERSION, asset)
        # The CPU build installs already hold is pinned as before.
        self.assertEqual(st.RUNTIME_SHA256[CPU_ZIP],
                         '4ed9740e361e4653f56c3dce7d1e81883a1c8b831c1bd7d01567fff1130b5b05')

    def test_each_mode_names_its_build(self):
        with mock.patch.object(st.sys, 'platform', 'win32'), \
                mock.patch.object(st.platform, 'machine', lambda: 'AMD64'):
            self.assertEqual(st.runtime_asset('cpu'), CPU_ZIP)
            self.assertEqual(st.runtime_asset(), CPU_ZIP)
            self.assertEqual(st.runtime_asset('igpu'), VULKAN_ZIP)
            self.assertEqual(st.runtime_asset('gpu'), VULKAN_ZIP)

    def test_each_archive_unpacks_into_a_folder_of_its_own(self):
        # 12 of the 22 files share a name with the CPU build and differ in
        # content: one folder would mix the builds and fail both pin lists.
        self.assertNotEqual(st.runtime_dir(CPU_ZIP), st.runtime_dir(VULKAN_ZIP))
        # The CPU build stays where installs already have it: no fetch again.
        self.assertEqual(st.runtime_dir(CPU_ZIP), st.model_dir() / ('runtime-%s' % st.RUNTIME_VERSION))
        self.assertIn('vulkan', st.runtime_dir(VULKAN_ZIP).name)


class APinListIsCheckedOnlyAgainstItsOwnFolder(unittest.TestCase):
    """Small stand-in archives with the same shape: shared names whose content
    differs between the builds, and one file only the Vulkan build has."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.cpu_files = {'nemo_speech_asr_c.dll': b'cpu library', 'ggml.dll': b'cpu ggml'}
        self.vk_files = {'nemo_speech_asr_c.dll': b'vk library', 'ggml.dll': b'vk ggml',
                         'ggml-vulkan.dll': b'vulkan backend'}
        pins = {CPU_ZIP: {n: _sha(d) for n, d in self.cpu_files.items()},
                VULKAN_ZIP: {n: _sha(d) for n, d in self.vk_files.items()}}
        for p in (mock.patch.object(st, 'model_dir', lambda: self.root),
                  mock.patch.dict(st.RUNTIME_FILES_SHA256, pins),
                  mock.patch.object(st, '_pins_seen', {})):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self._remove)
        # The stand-in files carry the Windows build's names (the only build
        # pinned), so the library is looked up by its Windows name on every
        # OS, as test_model_setup_has_the_files_only_when_every_pinned_build_
        # is_on_disk does: on Linux _library_path looked for
        # libnemo_speech_asr_c.so and found nothing.  Started after _remove is
        # registered, so the folder is removed on the real platform.
        p = mock.patch.object(st.sys, 'platform', 'win32')
        p.start()
        self.addCleanup(p.stop)

    def _remove(self):
        for f in sorted(self.root.rglob('*'), key=lambda p: len(p.parts), reverse=True):
            f.unlink() if f.is_file() else f.rmdir()
        self.root.rmdir()

    def _unpack(self, asset, files):
        folder = st.runtime_dir(asset) / 'bin'
        folder.mkdir(parents=True, exist_ok=True)
        for name, data in files.items():
            (folder / name).write_bytes(data)

    def test_each_build_passes_its_own_list_in_its_own_folder(self):
        self._unpack(CPU_ZIP, self.cpu_files)
        self._unpack(VULKAN_ZIP, self.vk_files)
        self.assertTrue(st.runtime_is_the_pinned_one(CPU_ZIP))
        self.assertTrue(st.runtime_is_the_pinned_one(VULKAN_ZIP))
        self.assertEqual(st._library_path(VULKAN_ZIP).parent, st.runtime_dir(VULKAN_ZIP) / 'bin')

    def test_a_cpu_folder_never_satisfies_the_vulkan_list(self):
        self._unpack(CPU_ZIP, self.cpu_files)
        self.assertFalse(st.runtime_is_the_pinned_one(VULKAN_ZIP))
        # Even the CPU files copied into the Vulkan folder do not.
        self._unpack(VULKAN_ZIP, self.cpu_files)
        self.assertFalse(st.runtime_is_the_pinned_one(VULKAN_ZIP))

    def test_a_changed_or_unpinned_vulkan_backend_is_not_opened(self):
        self._unpack(VULKAN_ZIP, dict(self.vk_files, **{'ggml-vulkan.dll': b'swapped'}))
        self.assertFalse(st.runtime_is_the_pinned_one(VULKAN_ZIP))
        self._unpack(VULKAN_ZIP, dict(self.vk_files, **{'planted.dll': b'x'}))
        self.assertFalse(st.runtime_is_the_pinned_one(VULKAN_ZIP))

    def test_model_setup_has_the_files_only_when_every_pinned_build_is_on_disk(self):
        # So model setup fetches the Vulkan build an install is missing,
        # beside the CPU build it already holds.
        (self.root / st.TURNS_FILE).write_bytes(b'weights')
        loader = st.SpeakerTurnsLoader()
        with mock.patch.object(st.sys, 'platform', 'win32'), \
                mock.patch.object(st.platform, 'machine', lambda: 'AMD64'):
            self._unpack(CPU_ZIP, self.cpu_files)
            self.assertFalse(loader.is_downloaded(None), 'the Vulkan build is not here yet')
            self._unpack(VULKAN_ZIP, self.vk_files)
            self.assertTrue(loader.is_downloaded(None))


# ── vram_manager.vulkan_present (a driver installed Vulkan; nothing loaded) ──

class AVulkanDriverIsAFileOnDisk(unittest.TestCase):

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        (self.root / 'System32').mkdir()
        self.addCleanup(self._remove)
        self.manager = vm_mod.VRAMManager()
        for p in (mock.patch.dict(os.environ, {'SystemRoot': str(self.root)}),
                  mock.patch.object(vm_mod.sys, 'platform', 'win32'),
                  mock.patch.object(ctypes, 'WinDLL', side_effect=AssertionError('loaded'),
                                    create=True),
                  mock.patch.object(ctypes, 'CDLL', side_effect=AssertionError('loaded'))):
            p.start()
            self.addCleanup(p.stop)

    def _remove(self):
        for f in (self.root / 'System32').iterdir():
            f.unlink()
        (self.root / 'System32').rmdir()
        self.root.rmdir()

    def test_the_vulkan_loader_present_is_yes_and_nothing_is_loaded(self):
        (self.root / 'System32' / 'vulkan-1.dll').write_bytes(b'x')
        self.assertTrue(self.manager.vulkan_present())

    def test_its_answer_is_the_loaders_stamp_so_a_driver_update_changes_it(self):
        loader = self.root / 'System32' / 'vulkan-1.dll'
        loader.write_bytes(b'x')
        first = self.manager.vulkan_present()
        self.assertEqual(tuple(first), (1, loader.stat().st_mtime_ns))
        loader.write_bytes(b'xy')
        self.assertNotEqual(self.manager.vulkan_present(), first)

    def test_no_vulkan_loader_is_no_for_the_life_of_the_process(self):
        self.assertFalse(self.manager.vulkan_present())
        (self.root / 'System32' / 'vulkan-1.dll').write_bytes(b'x')
        self.assertFalse(self.manager.vulkan_present(), 'the negative was not latched')

    def test_a_mac_has_no_vulkan_loader(self):
        with mock.patch.object(vm_mod.sys, 'platform', 'darwin'):
            self.assertIsNone(vm_mod.VRAMManager().vulkan_present())


# ── The worker picks its device by kind or by name, never by index alone ─────

class _Ggml:
    """ggml.dll and ggml-base.dll's device calls, over a list of
    (kind, description); kinds as this build reports them (b12_devices.json:
    IGPU 2, GPU 1, CPU 0)."""

    def __init__(self, devices, backend='Vulkan'):
        self.devices = list(devices)
        self.backend = backend

    def ggml_backend_reg_by_name(self, name):
        return 'reg' if self.backend and name == self.backend.encode() else None

    def ggml_backend_reg_dev_count(self, reg):
        return len(self.devices)

    def ggml_backend_reg_dev_get(self, reg, i):
        return i

    def ggml_backend_dev_type(self, dev):
        return self.devices[dev][0]

    def ggml_backend_dev_description(self, dev):
        return self.devices[dev][1].encode()


INTEL = (2, 'Intel(R) UHD Graphics')
RTX = (1, RTX_NAME)
LLVMPIPE = (0, 'llvmpipe (LLVM 15.0.7, 256 bits)')


class TheWorkerPicksItsDeviceByKindOrName(unittest.TestCase):

    def _pick(self, devices, placement, card=None, **kw):
        g = _Ggml(devices, **kw)
        return st._vulkan_device_index(g, g, placement, card)

    def test_the_integrated_gpu_wherever_it_is_listed(self):
        self.assertEqual(self._pick([INTEL, RTX], 'igpu'), 0)
        self.assertEqual(self._pick([RTX, INTEL], 'igpu'), 1)

    def test_nvidia_by_the_name_the_fit_test_measured(self):
        other = (1, 'NVIDIA GeForce RTX 4090')
        self.assertEqual(self._pick([INTEL, other, RTX], 'gpu', RTX[1]), 2)

    def test_none_of_that_kind_is_refused_as_no_device_of_that_kind(self):
        with self.assertRaises(st.NoDeviceOfThatKind):
            self._pick([RTX], 'igpu')
        with self.assertRaises(st.NoDeviceOfThatKind):
            self._pick([INTEL], 'gpu', RTX[1])

    def test_a_software_device_is_never_taken(self):
        with self.assertRaises(RuntimeError):
            self._pick([LLVMPIPE], 'igpu')
        with self.assertRaises(RuntimeError):
            self._pick([LLVMPIPE], 'gpu', LLVMPIPE[1])

    def test_two_cards_of_the_same_name_are_refused(self):
        with self.assertRaises(RuntimeError):
            self._pick([RTX, RTX], 'gpu', RTX[1])

    def test_no_name_no_card(self):
        with self.assertRaises(RuntimeError):
            self._pick([RTX], 'gpu', None)

    def test_a_runtime_with_no_vulkan_backend_is_refused_but_not_as_no_device(self):
        # A broken runtime is not a machine without an iGPU: no absent mark.
        with self.assertRaises(RuntimeError) as caught:
            self._pick([INTEL], 'igpu', backend=None)
        self.assertNotIsInstance(caught.exception, st.NoDeviceOfThatKind)

    def test_the_cpu_is_never_an_answer(self):
        for placement in ('cpu', 'gpu', 'igpu'):
            with self.assertRaises(RuntimeError):
                self._pick([(0, 'CPU')], placement, 'CPU')


# ── The warm-up window lengths come from the label geometry ──────────────────

class TheWarmUpLengthsAreTheStreamsWindowLengths(unittest.TestCase):
    # 7b: the iGPU's first window of a length it has not seen took 6.3 s; the
    # stream sends windows of every step up to the window (the connection's
    # first seconds, then full windows), so each is built once at load.

    def test_one_of_each_length_up_to_the_window(self):
        self.assertEqual(st.label_window_lengths(),
                         [st.LABEL_STEP_SECONDS * k for k in
                          range(1, int(st.LABEL_WINDOW_SECONDS / st.LABEL_STEP_SECONDS) + 1)])
        self.assertEqual(st.label_window_lengths(), [1.0, 2.0, 3.0, 4.0])

    def test_they_follow_the_geometry(self):
        with mock.patch.object(st, 'LABEL_WINDOW_SECONDS', 6.0), \
                mock.patch.object(st, 'LABEL_STEP_SECONDS', 2.0):
            self.assertEqual(st.label_window_lengths(), [2.0, 4.0, 6.0])


# ── The worker's start in each mode (its own process; native code stood in) ──

class _Runtime:
    """nemo_speech_asr_c's calls a start and a label make, answered in
    Python: the model is created on the ``gpu`` index asked for, and a
    window is labelled as one span per run of samples at or over ``line``."""

    def __init__(self, line=200):
        self.line = line
        self.created, self.windows, self.handles = [], [], {}

    def nemo_speech_diar_create(self, cfg, model_ref):
        self.created.append(cfg._obj.gpu)
        model_ref._obj.value = 1
        return 0

    def nemo_speech_diar_destroy(self, model):
        pass

    def nemo_speech_diar_offline_f32(self, model, samples, n, rate, handle_ref):
        import numpy as np
        x = np.ctypeslib.as_array(samples, shape=(n,)).copy() if n else np.zeros(0, 'float32')
        self.windows.append(n / float(rate))
        handle_ref._obj.value = len(self.windows)
        self.handles[len(self.windows)] = x
        return 0

    def nemo_speech_diar_segments(self, handle, config, out, cap, n_ref):
        import numpy as np
        x = self.handles[handle.value]
        loud = (np.abs(x) >= self.line / 32768.0).astype(np.int8)
        edges = np.flatnonzero(np.diff(np.concatenate(([0], loud, [0]))))
        spans = [(s / 16000.0, e / 16000.0) for s, e in zip(edges[::2], edges[1::2])]
        n_ref._obj.value = len(spans)
        if out is not None:
            for i, (s, e) in enumerate(spans[:cap]):
                out[i].start_time, out[i].end_time, out[i].speaker = s, e, 0
        return 0

    def nemo_speech_diar_stream_close(self, handle):
        self.handles.pop(handle.value, None)

    def nemo_speech_asr_last_error(self):
        return b''


class AMachine:
    """One machine's native side for the worker's start: the runtime, its
    Vulkan device list and the NVIDIA name detect_gpu reports.  Stands in for
    _bind, _bind_ggml, the files' pins, the NVIDIA name and vram_manager's
    footprint reading, and records what was bound and created."""

    def __init__(self, devices=(INTEL, RTX), nvidia=RTX_NAME, footprint=0.41):
        self.devices, self.nvidia, self.footprint = list(devices), nvidia, footprint
        self.runtime = _Runtime()
        self.bound, self.ggml_folders = [], []

    def patches(self, test):
        weights = Path(tempfile.mkdtemp()) / st.TURNS_FILE
        weights.write_bytes(b'w')
        test.addCleanup(lambda: (weights.unlink(), weights.parent.rmdir()))

        def _library_path(asset=None):
            return Path('runtimes') / str(asset) / 'bin' / 'nemo_speech_asr_c.dll'

        for p in (
                mock.patch.object(st, 'runtime_asset',
                                  lambda mode='cpu': CPU_ZIP if mode == 'cpu' else VULKAN_ZIP),
                mock.patch.object(st, '_library_path', _library_path),
                mock.patch.object(st, 'model_path', lambda: weights),
                mock.patch.object(st, 'runtime_is_the_pinned_one', lambda *a: True),
                mock.patch.object(st.SpeakerTurnsLoader, '_verified', lambda self: True),
                mock.patch.object(st, '_bind', lambda path: self.bound.append(path) or self.runtime),
                mock.patch.object(st, '_bind_ggml',
                                  lambda folder: self.ggml_folders.append(folder) or
                                  (_Ggml(self.devices),) * 2, create=True),
                mock.patch.object(st, '_nvidia_name', lambda: self.nvidia, create=True),
                mock.patch.object(vm_mod, 'mode_footprint_gb',
                                  lambda mode, pid=None: self.footprint, create=True),
                # A new worker process: nothing opened yet.
                mock.patch.object(st, '_lib', None),
                mock.patch.object(st, '_model', None),
                mock.patch.object(st, '_placed', None, create=True),
                mock.patch.object(st, '_footprint', None, create=True)):
            p.start()
            test.addCleanup(p.stop)
        return self


def _load(mode):
    """What the dispatcher runs in the worker for ``variant``: _load_<mode>,
    or the plain _load for the CPU (gpu_worker._dispatch_and_run)."""
    return getattr(st, '_load_%s' % mode, None) if mode != 'cpu' else st._load


class TheWorkerOpensTheModelOnItsModesDevice(unittest.TestCase):

    def test_the_cpu_opens_the_cpu_build_on_no_gpu_and_looks_for_none(self):
        m = AMachine().patches(self)
        with mock.patch.object(st, '_vulkan_device_index',
                               side_effect=AssertionError('a GPU was looked for'), create=True):
            st._load()
        self.assertEqual(m.runtime.created, [-1])
        self.assertEqual([p.parts[1] for p in m.bound], [CPU_ZIP])
        self.assertEqual(m.ggml_folders, [])

    def test_the_igpu_opens_the_vulkan_build_on_the_device_of_kind_igpu(self):
        m = AMachine(devices=[RTX, INTEL]).patches(self)
        self.assertIsNotNone(_load('igpu'), 'no _load_igpu')
        _load('igpu')()
        self.assertEqual(m.runtime.created, [1])
        self.assertEqual([p.parts[1] for p in m.bound], [VULKAN_ZIP])
        self.assertEqual(m.ggml_folders, [m.bound[0].parent])

    def test_nvidia_opens_the_vulkan_build_on_the_card_detect_gpu_names(self):
        m = AMachine(devices=[INTEL, (1, 'NVIDIA GeForce RTX 4090'), RTX]).patches(self)
        self.assertIsNotNone(_load('gpu'), 'no _load_gpu')
        _load('gpu')()
        self.assertEqual(m.runtime.created, [2])
        self.assertEqual([p.parts[1] for p in m.bound], [VULKAN_ZIP])

    def test_the_nvidia_name_is_the_one_detect_gpu_reports(self):
        with mock.patch.object(vm_mod.vram_manager, 'detect_gpu',
                               lambda: {'name': RTX_NAME, 'cuda_available': True}):
            self.assertEqual(st._nvidia_name(), RTX_NAME)

    def test_an_igpu_start_with_no_igpu_device_is_refused_and_creates_nothing(self):
        m = AMachine(devices=[RTX]).patches(self)
        self.assertIsNotNone(_load('igpu'), 'no _load_igpu')
        with self.assertRaises(st.NoDeviceOfThatKind):
            _load('igpu')()
        self.assertEqual(m.runtime.created, [])

    def test_the_start_labels_one_window_of_each_length_before_it_is_ready(self):
        # And one of the diarization cap's length (C3): its first run and its
        # memory peak belong to the start, not to a live final.
        m = AMachine().patches(self)
        for mode in ('cpu', 'igpu', 'gpu'):
            m.runtime.windows.clear()
            st._lib = st._model = None
            self.assertIsNotNone(_load(mode), mode)
            _load(mode)()
            self.assertEqual(sorted(m.runtime.windows),
                             st.label_window_lengths() + [st.DIARIZE_MAX_SECONDS], mode)

    def test_a_label_answer_says_where_the_worker_runs_and_what_it_holds(self):
        import base64
        AMachine(devices=[INTEL], footprint=0.41).patches(self)
        _load('igpu')()
        out = st._synthesize(None, {'op': 'label',
                                    'pcm': base64.b64encode(b'\x00\x10' * 1600).decode('ascii')})
        self.assertEqual(out['speech'], [[0.0, 0.1]])
        self.assertEqual((out.get('mode'), out.get('peak_gb')), ('igpu', 0.41))


# ── The worker's process boundary, for the app-side tests ────────────────────

class LabellerProcess:
    """gpu_worker.GPUWorker for the speaker-turns worker: the boundary between
    the app and the worker's own process.  Its start does what the child does
    (the dispatcher's _load_<variant>, in fresh worker globals, on AMachine's
    native stand-ins); a refused start dies as a child does, with its
    traceback in the stderr the parent reads; a request is answered by the
    real worker-side _synthesize, with the worker loop's latency_ms.

    ``start_s``: how long each start takes (the gap a restart leaves).
    ``label_ms``: the model's own time per label, as the worker loop reports
    it (7b: the iGPU's p50, 0.13 s)."""

    started = []          # (variant, env) of every start, in order
    start_s = 0.0
    label_ms = 130.0

    def __init__(self, name=None, module=None, startup_timeout=None, request_timeout=None,
                 python_exe=None, args=None, env=None):
        self.args, self.env = list(args or []), dict(env or {})
        self.alive = False

    def start(self):
        import time
        variant = self.args[1] if len(self.args) > 1 else None
        type(self).started.append((variant, self.env))
        if type(self).start_s:
            time.sleep(type(self).start_s)
        st._lib = st._model = None
        st._placed = st._footprint = None
        load = getattr(st, '_load_%s' % variant, None) if variant else st._load
        try:
            load()
        except Exception as e:
            crash = gw.WorkerCrash('worker died during startup (exit=2)')
            crash.stderr_tail = '[speaker_turns_%s] load failed: %s\n%s' % (
                variant, e, ''.join(traceback.format_exception(type(e), e, e.__traceback__)))
            raise crash
        self.alive = True

    def is_alive(self):
        return self.alive

    def is_starting(self):
        # Its start loads in the call and returns ready or raises: never a
        # start left loading after a timeout (GPUWorker.is_starting).
        return False

    def stop(self):
        self.alive = False

    def call(self, request):
        if not self.alive:
            raise gw.WorkerNotReady('not started')
        out = st._synthesize(None, request)
        out.setdefault('latency_ms', type(self).label_ms)
        return out


if __name__ == '__main__':
    unittest.main()
