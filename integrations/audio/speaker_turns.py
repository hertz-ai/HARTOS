"""Who spoke when: a streaming model that marks speech and tells voices apart.

Owner 2026-11-30: "remove all the frigging hand crafted filters which fails
and keep only the spkdn or the pipeline i gave" (AsrServe), then, quoting that
pipeline's own release note, "CAM++ is replaced by Nemotron-3-Diarization (up
to 8 speakers)"; "make sure it's language agnostic ... attend to persona
first"; "diarization responsibility is seperate sources but ingest each
seperated source so that the agent decides".

What this is: the binding to that model.  Audio goes in as it arrives; out
come segments ``(start_s, end_s, speaker)`` where ``speaker`` is a number that
holds for the life of one stream.  It knows no language and writes no words.
It names nobody: integrations/audio/voiceprint.py (the one speaker pipeline)
decides which of these numbers is the person the agent serves.

Measured 2026-11-30 on this desktop, CPU only: speech found in 60 of 60 room
clips at three loudness levels and in 0 of 24 windows of noise; labels trail
the audio by 0.60 s (median) and 1.12 s (worst); 7 x real time; about 155 MB
of RAM; no GPU memory.

Two things are fetched by model setup, on need, never by hand and never
bundled: the weights (one GGUF file from the model's own repository, trusted
by content) and NVIDIA's NeMo-Speech.cpp runtime for this platform (one
archive from that project's release, run only when its sha256 is pinned
here).  The runtime is a shared library called in this process, so there
is no extra server and no port.
"""
import ctypes
import hashlib
import logging
import os
import platform
import sys
import tarfile
import threading
import urllib.request
import zipfile
from pathlib import Path
from typing import List, Optional, Tuple

logger = logging.getLogger(__name__)

TURNS_MODEL_ID = 'speaker-turns-nemotron-3'
TURNS_REPO = 'nvidia/Nemotron-3-Diarization'
TURNS_FILE = 'Nemotron-3-Diarization.q8_0.gguf'
#: sha256 of the file model setup fetched 30 Nov 2026 (107,012,128 bytes).
TURNS_SHA256 = '08456d9e22cd9a323c0364d98375f3746d6e68507ebb705cd46438c534c7a3a1'
#: The weights' licence as their model card names it (OpenMDW-1.1).
TURNS_LICENSE = 'openmdw-1.1'
#: The runtime: NVIDIA/NeMo-Speech.cpp (Apache-2.0), one pinned release.
RUNTIME_VERSION = '0.3.0'
RUNTIME_RELEASE = ('https://github.com/NVIDIA/NeMo-Speech.cpp/releases/download/v%s/'
                   % RUNTIME_VERSION)
RUNTIME_LICENSE = 'apache-2.0'
#: The runtime is native code, so it is trusted by content like the weights:
#: an archive runs only when its sha256 is pinned here.  A checksum fetched
#: from the release beside the archive proves nothing about it (review
#: rv_36c0, F7).  A platform with no pin has no runtime, and says so
#: (runtime_asset is None), until its archive has been fetched and run here.
RUNTIME_SHA256 = {
    'nemo-speech-0.3.0-windows-x86_64-cpu.zip':
        '4ed9740e361e4653f56c3dce7d1e81883a1c8b831c1bd7d01567fff1130b5b05',
}
#: Every file beside the library, by content, per archive.  They are hashed
#: again before the library is opened (review rv_36c0, F7: files already on
#: disk were trusted unread).  A file that is not listed, or does not match,
#: and the library is not opened.
RUNTIME_FILES_SHA256 = {
    'nemo-speech-0.3.0-windows-x86_64-cpu.zip': {
        'concrt140.dll': '2405355f0a58067b258f8df33c327e3a3d716eaac5a3a5aebb757842d85bd376',
        'ggml-base.dll': '00b4c4100e4dffe140ed44e7bedb26530dc193b287b3b4a069375b4e94508edb',
        'ggml-cpu.dll': '41ca6a37696f60f49fdf4c0e3e09fef4311e12e69fa66478e211d1e376eed83d',
        'ggml.dll': 'ba225415e3fe7a398330cc0320ed9a4744ed5513a3a374a239830a41b46b5cff',
        'llama-common.dll': '6e1779b476e9046a7c93d775a1262d2b7ac90e0722cae5e360afde759fad79b1',
        'llama.dll': '58095f769eb05b97fbc07bb944662320c252f060e26614bd8f95846d278ab874',
        'msvcp140.dll': '0f885b509a685d2bbfa652fed26b5fb31d88fbdab0a978c641d1c7b8aa460aa9',
        'msvcp140_1.dll': 'bfad5aef4c63a669e3c140655cdfdf395b6c979b400a447bd5dcb65ed8826c3d',
        'msvcp140_2.dll': '3ea06f0ee098b4823cb79599df3780e7f23cce52c19aac31d2a0d47efe33a5e9',
        'msvcp140_atomic_wait.dll':
            '640b2aefced484d0368eea5bdd06addd0658a3a70a49256e560d6923b404a479',
        'msvcp140_codecvt_ids.dll':
            'f2069a52880ec885ee7f0511186100eb7fada0411a2b4948fafea7735b878a18',
        'nemo-speech.exe': '559ccf43f8fe97807ea92cf8ca2e5c0e158e0825071186536eaa3708b0581fef',
        'nemo_speech_asr.dll': '7ac6117c79c847c76a2117389b3d6087b489ffce36ab420bc1e8418e965a79ea',
        'nemo_speech_asr_c.dll':
            '8b4a693fc5e8641b85bcb471ffb58b15d7ee42c8a1e97aa30f63cbbdbf437fda',
        'nemo_speech_nmt.dll': '096a921e15a3c2fb10386a4eb9a5e0164a9cb19e3986cdaf3c0755d4b11377d8',
        'nemo_speech_nmt_c.dll':
            '794d270b323085cae27f00b8e47e265e21e4644a78b8f0ed892142c9b72b25f8',
        'nemo_speech_speechlm.dll':
            '3815041fc58a6c42b00db41cca09a29f3db240f739813697fcd76b03b06dd145',
        'nemo_speech_tts.dll': '573dd4ceac196ab7ab547d0f01c1471d883a5a5fa0a117c0045f45d7b048b29a',
        'vcomp140.dll': '55aba23cdcd6484fbb06f4155b8ca75adfce7a881f10afd0c49457165e677164',
        'vcruntime140.dll': 'd5e4d9a3e835fa679450145d6a7d94e36573a509317111904d9b3712c30d9066',
        'vcruntime140_1.dll': '1f2d41c4aa5db0bc33ebf7b66d72943a817d7ce6cbe880502a9403823633093f',
    },
}
#: The second reading of each label window, for this model build (rv_36c0 F2):
#: the library's default segmentation dropped a lone 0.12 to 0.18 s "s" or "m"
#: in every window.  Measured with phon_bench2.py (12-02) on rv_36c0's
#: phon_clips, Windows TTS voices David and Zira, not a real child, scoring the
#: sound's own span: every short sound labelled by at least 2 of 4 windows at
#: levels 1.0 and 0.3, in both a synthetic and a real quiet room; 0 s of 110 s
#: of quiet room called speech.  0.05 / 0.04 is the highest onset that keeps all
#: four.  Replayed with the default reading on the 699 s timeline
#: (replay_bench.py, ticks_dual_on005.json): 0 s of labelled speech lost, the
#: closest cut 2.68 s before a first label, 236.9 of 396 s of room sent to
#: Whisper (52.4 s more than the default alone), 2 room-only finals as before.
#: min_duration_sec: the runtime reads 0 as "use the library default", so a
#: true near-zero minimum is a tiny positive value.
LABEL_SENSITIVE_SEGMENTS = {'onset': 0.05, 'offset': 0.04, 'pad_onset_sec': 0.0,
                            'pad_offset_sec': 0.0, 'min_gap_sec': 0.0,
                            'min_duration_sec': 1e-6}
SAMPLE_RATE = 16000
#: The open mic's speech labels (design D10): every LABEL_STEP_SECONDS of
#: audio received, the last LABEL_WINDOW_SECONDS are labelled on their own by
#: the runtime's stateless offline call (speech_in).  Measured 12-01 on a 699 s
#: real-room timeline (window_bench.py, CPU, one thread): child 20/20, soft
#: 20/20, slow+fan+quiet 48/48 clips found; 2.9 s of 396 s of room called
#: speech; 0.34 CPU-seconds per audio second; 0.16 s per window (p95 0.25 s).
LABEL_WINDOW_SECONDS = 4.0
#: Stepping 2 s found soft speech in 19 of 20 clips instead of 20 (same bench).
LABEL_STEP_SECONDS = 1.0
#: The label worker's numeric pool: one OpenMP thread that sleeps when idle.
#: One thread labelled a window as fast as two (166 vs 175 ms, window_bench.py
#: 12-01).  An operator's own value wins (as hevolveai_supervisor.py does).
_LABEL_WORKER_ENV = {'OMP_NUM_THREADS': '1', 'OMP_WAIT_POLICY': 'PASSIVE'}

_lock = threading.Lock()
_lib = None
_model = None
#: The app's own record that model setup has the verified files on disk.
_fetched = False


def model_dir() -> Path:
    return Path.home() / '.hevolve' / 'models' / 'speaker-turns'


def model_path() -> Path:
    return model_dir() / TURNS_FILE


def runtime_asset() -> Optional[str]:
    """The release archive for this machine, or None when none is pinned
    for it (no speaker turns on that platform yet)."""
    system = {'win32': 'windows', 'linux': 'linux', 'darwin': 'macos'}.get(sys.platform)
    machine = {'amd64': 'x86_64', 'x86_64': 'x86_64',
               'arm64': 'aarch64', 'aarch64': 'aarch64'}.get(platform.machine().lower())
    if not system or not machine:
        return None
    suffix = 'zip' if system == 'windows' else 'tar.gz'
    asset = 'nemo-speech-%s-%s-%s-cpu.%s' % (RUNTIME_VERSION, system, machine, suffix)
    return asset if asset in RUNTIME_SHA256 else None


def runtime_dir() -> Path:
    return model_dir() / ('runtime-%s' % RUNTIME_VERSION)


def _library_path() -> Optional[Path]:
    name = {'win32': 'nemo_speech_asr_c.dll', 'darwin': 'libnemo_speech_asr_c.dylib'}.get(
        sys.platform, 'libnemo_speech_asr_c.so')
    found = sorted(runtime_dir().rglob(name)) if runtime_dir().is_dir() else []
    return found[0] if found else None


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def runtime_is_the_pinned_one() -> bool:
    """True when every file beside the library on disk is one pinned for this
    machine's archive, by content, and none is missing or extra."""
    asset, lib = runtime_asset(), _library_path()
    pins = RUNTIME_FILES_SHA256.get(asset or '')
    if not pins or lib is None:
        return False
    found = {f.name: f for f in lib.parent.iterdir() if f.is_file()}
    if set(found) != set(pins):
        logger.warning('speaker turns: the runtime folder does not hold the pinned files '
                       '(missing %s, not pinned %s); the library is not opened',
                       sorted(set(pins) - set(found)), sorted(set(found) - set(pins)))
        return False
    wrong = sorted(name for name, f in found.items() if _sha256(f) != pins[name])
    if wrong:
        logger.warning('speaker turns: %s differ from the pinned runtime; the library is '
                       'not opened', wrong)
        return False
    return True


def _fetch(url: str, to: Path) -> None:
    to.parent.mkdir(parents=True, exist_ok=True)
    part = to.with_name(to.name + '.part')
    with urllib.request.urlopen(url, timeout=60) as resp, open(part, 'wb') as f:
        for block in iter(lambda: resp.read(1 << 20), b''):
            f.write(block)
    os.replace(part, to)


def _unpack(archive: Path, into: Path) -> None:
    """Unpack, refusing any member that would land outside ``into``."""
    root = into.resolve()

    def _inside(name: str) -> bool:
        return root in (root / name).resolve().parents

    if archive.name.endswith('.zip'):
        with zipfile.ZipFile(archive) as z:
            names = [n for n in z.namelist() if _inside(n)]
            if len(names) != len(z.namelist()):
                raise RuntimeError('the runtime archive holds a path outside its folder')
            z.extractall(into)
    else:
        with tarfile.open(archive) as t:
            members = t.getmembers()
            if not all(_inside(m.name) and not (m.issym() or m.islnk()) or
                       (_inside(m.name) and _inside(os.path.join(os.path.dirname(m.name),
                                                               m.linkname)))
                       for m in members):
                raise RuntimeError('the runtime archive holds a path outside its folder')
            t.extractall(into)


def _fetch_runtime() -> bool:
    asset = runtime_asset()
    if not asset:
        logger.warning('speaker turns: no runtime is published for %s %s',
                       sys.platform, platform.machine())
        return False
    archive = model_dir() / asset
    try:
        _fetch(RUNTIME_RELEASE + asset, archive)
        got = _sha256(archive)
        if got != RUNTIME_SHA256[asset]:
            logger.warning('speaker turns: %s is not the pinned file (sha256 %s); '
                           'removed and not unpacked', asset, got)
            archive.unlink()
            return False
        _unpack(archive, runtime_dir())
        archive.unlink()
    except Exception:
        logger.warning('speaker turns: fetching the runtime %s failed', asset, exc_info=True)
        return False
    return _library_path() is not None


class _ModelConfig(ctypes.Structure):
    _fields_ = [('size', ctypes.c_size_t), ('model_path', ctypes.c_char_p),
                ('gpu', ctypes.c_int32), ('preset', ctypes.c_char_p),
                ('chunk_frames', ctypes.c_int32), ('right_context_frames', ctypes.c_int32),
                ('left_context_frames', ctypes.c_int32), ('fifo_frames', ctypes.c_int32),
                ('spkcache_frames', ctypes.c_int32), ('update_period_frames', ctypes.c_int32)]


class _Segment(ctypes.Structure):
    _fields_ = [('start_time', ctypes.c_double), ('end_time', ctypes.c_double),
                ('speaker', ctypes.c_int32)]


class _SegmentConfig(ctypes.Structure):
    """How nemo_speech_diar_segments turns frame probabilities into spans
    (its second argument; none is the library's default)."""
    _fields_ = [('size', ctypes.c_size_t), ('onset', ctypes.c_float),
                ('offset', ctypes.c_float), ('pad_onset_sec', ctypes.c_double),
                ('pad_offset_sec', ctypes.c_double), ('min_gap_sec', ctypes.c_double),
                ('min_duration_sec', ctypes.c_double)]


def _bind(path: Path):
    if hasattr(os, 'add_dll_directory'):
        os.add_dll_directory(str(path.parent))
    lib = ctypes.CDLL(str(path))
    p = ctypes.c_void_p
    lib.nemo_speech_asr_last_error.restype = ctypes.c_char_p
    lib.nemo_speech_diar_create.argtypes = [ctypes.POINTER(_ModelConfig), ctypes.POINTER(p)]
    lib.nemo_speech_diar_destroy.argtypes = [p]
    lib.nemo_speech_diar_stream_open.argtypes = [p, ctypes.POINTER(p)]
    lib.nemo_speech_diar_stream_push_f32.argtypes = [
        p, ctypes.POINTER(ctypes.c_float), ctypes.c_size_t, ctypes.c_int32]
    lib.nemo_speech_diar_stream_finish.argtypes = [p]
    lib.nemo_speech_diar_stream_close.argtypes = [p]
    # One window labelled on its own; its handle is read like a finished
    # stream's and closed the same way.
    lib.nemo_speech_diar_offline_f32.argtypes = [
        p, ctypes.POINTER(ctypes.c_float), ctypes.c_size_t, ctypes.c_int32, ctypes.POINTER(p)]
    lib.nemo_speech_diar_frame_count.restype = ctypes.c_int64
    lib.nemo_speech_diar_frame_count.argtypes = [p]
    lib.nemo_speech_diar_seconds_per_frame.restype = ctypes.c_double
    lib.nemo_speech_diar_seconds_per_frame.argtypes = [p]
    lib.nemo_speech_diar_segments.argtypes = [
        p, p, ctypes.POINTER(_Segment), ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
    return lib


def _check(lib, status: int, what: str) -> None:
    if status != 0:
        raise RuntimeError('speaker turns: %s failed (%s): %s' % (
            what, status, (lib.nemo_speech_asr_last_error() or b'').decode('utf-8', 'replace')))


def _segments_of(lib, handle, setting: Optional[dict] = None) -> List[Tuple[float, float, int]]:
    """Every stretch of speech a handle holds, as (start_s, end_s, speaker),
    in order: a stream's so far, or one labelled window's.  ``setting``: how
    the frame probabilities already computed are read into spans
    (_SegmentConfig's fields); none is the library's default."""
    config = (ctypes.byref(_SegmentConfig(size=ctypes.sizeof(_SegmentConfig), **setting))
              if setting is not None else None)
    n = ctypes.c_size_t(0)
    _check(lib, lib.nemo_speech_diar_segments(handle, config, None, 0, ctypes.byref(n)),
           'segments')
    if not n.value:
        return []
    out = (_Segment * n.value)()
    _check(lib, lib.nemo_speech_diar_segments(handle, config, out, n.value, ctypes.byref(n)),
           'segments')
    return [(s.start_time, s.end_time, int(s.speaker)) for s in out[:n.value]]


class Stream:
    """One microphone stream's speaker turns.  One thread at a time (the
    library's contract); the stream handler owns it."""

    def __init__(self, lib, model):
        self._lib = lib
        self._handle = ctypes.c_void_p()
        _check(lib, lib.nemo_speech_diar_stream_open(model, ctypes.byref(self._handle)), 'open')
        self._seconds_per_frame = lib.nemo_speech_diar_seconds_per_frame(model)
        self._pushed = 0

    def push(self, pcm: bytes) -> None:
        """Feed PCM16 mono 16 kHz, in whatever pieces the microphone sends."""
        if not self._handle or len(pcm) < 2:
            return
        import numpy as np
        samples = np.frombuffer(pcm[:len(pcm) - len(pcm) % 2], dtype='<i2').astype('float32') / 32768.0
        _check(self._lib, self._lib.nemo_speech_diar_stream_push_f32(
            self._handle, samples.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            len(samples), SAMPLE_RATE), 'push')
        self._pushed += len(samples)

    def heard_s(self) -> float:
        """Seconds of audio fed so far."""
        return self._pushed / float(SAMPLE_RATE)

    def labelled_s(self) -> float:
        """Seconds of audio the model has labelled so far (it trails heard_s)."""
        if not self._handle:
            return 0.0
        return self._lib.nemo_speech_diar_frame_count(self._handle) * self._seconds_per_frame

    def segments(self) -> List[Tuple[float, float, int]]:
        """Every stretch of speech so far as (start_s, end_s, speaker), in
        order; times count from the first sample fed.  Empty = nobody spoke."""
        if not self._handle:
            return []
        return _segments_of(self._lib, self._handle)

    def finish(self) -> None:
        """No more audio is coming: label the tail the model was still holding."""
        if self._handle:
            _check(self._lib, self._lib.nemo_speech_diar_stream_finish(self._handle), 'finish')

    def close(self) -> None:
        if self._handle:
            self._lib.nemo_speech_diar_stream_close(self._handle)
            self._handle = ctypes.c_void_p()


try:
    from integrations.service_tools.model_orchestrator import ModelLoader as _LoaderBase
except Exception:        # the orchestrator is optional in a bare test import
    _LoaderBase = object


class SpeakerTurnsLoader(_LoaderBase):
    """The model-setup loader for model_type 'speaker_turns'."""

    def is_downloaded(self, entry) -> bool:
        return (model_path().is_file() and model_path().stat().st_size > 0
                and _library_path() is not None)

    def download(self, entry) -> bool:
        if not (model_path().is_file() and model_path().stat().st_size > 0):
            try:
                from huggingface_hub import hf_hub_download
                model_dir().mkdir(parents=True, exist_ok=True)
                hf_hub_download(repo_id=TURNS_REPO, filename=TURNS_FILE,
                                local_dir=str(model_dir()))
            except Exception:
                logger.warning('speaker turns: fetching %s from %s failed', TURNS_FILE,
                               TURNS_REPO, exc_info=True)
                return False
        if not self._verified():
            return False
        return _library_path() is not None or _fetch_runtime()

    def _verified(self) -> bool:
        """True when the weights on disk are the pinned file; else removed."""
        if not model_path().is_file():
            return False
        got = _sha256(model_path())
        if got == TURNS_SHA256:
            return True
        logger.warning('speaker turns: %s is not the pinned file (sha256 %s); removed '
                       'and not loaded', model_path(), got)
        try:
            model_path().unlink()
        except OSError:
            logger.warning('speaker turns: the unpinned file could not be removed', exc_info=True)
        return False

    def load(self, entry, run_mode: str = 'cpu') -> bool:
        """Have the verified files on this machine.  That is all "loaded"
        means in the app: the native library is never opened in this
        process.  The process that decodes speech opens it (turns_in), so a
        fault in third-party native code ends that worker and not the app
        (hartos-91's review, 30 Nov 2026)."""
        global _fetched
        if not self.is_downloaded(entry) and not self.download(entry):
            return False
        if not self._verified():
            return False
        _fetched = True
        return True

    def unload(self, entry) -> None:
        global _fetched
        _fetched = False
        _close_native()

    def is_loaded(self, entry) -> bool:
        return _fetched

    def validate(self, entry) -> tuple:
        """The verified weights and this platform's library are on disk."""
        ok = self.is_downloaded(entry)
        return (ok, 'weights and runtime on disk' if ok else 'weights or runtime missing')


def _open_native() -> bool:
    """Open the library and the model in THIS process (the speech worker)."""
    global _lib, _model
    with _lock:
        if _model is not None:
            return True
        path = _library_path()
        if path is None or not model_path().is_file():
            return False
        if not runtime_is_the_pinned_one() or not SpeakerTurnsLoader()._verified():
            return False
        try:
            lib = _bind(path)
            cfg = _ModelConfig(size=ctypes.sizeof(_ModelConfig),
                               model_path=str(model_path()).encode('utf-8'), gpu=-1, preset=None)
            model = ctypes.c_void_p()
            _check(lib, lib.nemo_speech_diar_create(ctypes.byref(cfg), ctypes.byref(model)), 'load')
        except Exception:
            logger.warning('speaker turns: the model did not load', exc_info=True)
            return False
        _lib, _model = lib, model
        return True


def _close_native() -> None:
    global _lib, _model
    with _lock:
        lib, model, _lib, _model = _lib, _model, None, None
    if lib is not None and model:
        lib.nemo_speech_diar_destroy(model)


def ready() -> bool:
    """True when the files are on this machine.  When they are not, model
    setup is asked for them (on need, in the background) and this answers
    False, so speech goes on being decoded without speaker turns.

    Called once per open-mic stream through labels_ready().  A call asks
    model setup for the 107 MB weights every time they are missing; where no
    runtime is pinned for this platform it asks nothing and answers False,
    since the weights could never run there (review rv_36c0 of 27d5af136)."""
    if runtime_asset() is None:
        return False
    if _fetched or SpeakerTurnsLoader().is_downloaded(None):
        return True
    try:
        from integrations.service_tools.model_orchestrator import get_orchestrator
        get_orchestrator().ensure_loaded_async('speaker_turns', caller='speaker_turns')
    except Exception:
        logger.warning('speaker turns: model setup could not be asked for the model',
                       exc_info=True)
    return False


def _test_process() -> bool:
    """A test process never starts the real worker (core.platform_paths)."""
    try:
        from core.platform_paths import under_test
        return under_test()
    except Exception:
        logger.debug('speaker turns: could not tell a test process', exc_info=True)
        return False


#: The pin checks' last answer in this process, with the size and mtime of
#: every file they read.  They hash about 140 MB of runtime and weights (0.33
#: to 0.44 CPU-seconds warm, 3.7 s cold, review rv_f99d F3), so they run again
#: only when one of those files changed.
_pins_seen = {}
_pins_lock = threading.Lock()


def _pinned_files_stamp() -> tuple:
    """(path, size, mtime) of every file the pin checks read: each file in
    the runtime's folder, and the weights."""
    lib = _library_path()
    files = sorted(f for f in lib.parent.iterdir() if f.is_file()) if lib is not None else []
    stamp = []
    for f in files + [model_path()]:
        try:
            st = f.stat()
            stamp.append((str(f), st.st_size, st.st_mtime_ns))
        except OSError:
            stamp.append((str(f), None, None))
    return tuple(stamp)


def _on_an_event_loop() -> bool:
    import asyncio
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


def _pins_hold() -> bool:
    """runtime_is_the_pinned_one() and the weights' _verified(), answered
    from what was kept while no file changed.  Never hashed on a thread that
    runs an event loop (a stream's reader would stop reading): there only a
    kept answer is given, and otherwise no."""
    stamp = _pinned_files_stamp()
    with _pins_lock:
        if _pins_seen.get('files') == stamp:
            return _pins_seen['ok']
    if _on_an_event_loop():
        logger.warning('speaker turns: the pin checks were asked on an event loop and '
                       'nothing is kept; not hashed there, so no labels for this stream')
        return False
    ok = bool(runtime_is_the_pinned_one() and SpeakerTurnsLoader()._verified())
    # Kept only when no file changed while it was hashed (_verified removes
    # weights that are not the pinned file; the next check sees that).
    if _pinned_files_stamp() == stamp:
        with _pins_lock:
            _pins_seen['files'], _pins_seen['ok'] = stamp, ok
    return ok


def labels_ready() -> bool:
    """Once per open-mic stream (the STT stream handler, off its event loop):
    may this stream ask speech_in for labels?

    No in a test process, which never starts the real worker (asked first,
    so a test that wants no ready() call sees none); no where no runtime is
    pinned for this platform (nothing is asked of model setup); no while the
    files are not on this machine (ready() asks model setup for them); and no
    when the runtime or the weights on disk are not the pinned ones.  Those
    are the checks the worker's own start makes (_open_native), so a stream
    whose worker could not start never asks, and no worker is started again
    and again for it (design D10 v3, MUST 5).  They are hashed once per
    process and again only when a file changed (_pins_hold)."""
    if _test_process() or runtime_asset() is None:
        return False
    return bool(ready() and _pins_hold())


def speech_in(pcm: bytes) -> Optional[List[Tuple[float, float]]]:
    """Where speech is in one window of the microphone (PCM16 mono 16 kHz):
    ``[(start_s, end_s), ...]`` from the window's first sample, ``[]`` when
    the model heard nobody, None when there is no answer.  None in a test
    process, when the worker could not start (its start refuses a runtime
    or weights that are not the pinned ones), on an error, and when no
    answer came within the worker's request time.  The caller then goes on
    as if there were no labels.  An answer later than one label step is the
    caller's to count late; the worker is never restarted for being slow.

    For the app's process: the window goes to the speaker-turns worker, a
    process of its own (_worker); nothing native is opened here."""
    if _test_process():
        return None
    import base64
    try:
        answer = _worker().call({'op': 'label',
                                 'pcm': base64.b64encode(bytes(pcm)).decode('ascii')})
    except Exception:
        logger.warning('speaker turns: a window was not labelled', exc_info=True)
        return None
    speech = answer.get('speech') if isinstance(answer, dict) else None
    if not isinstance(speech, list) or answer.get('error'):
        logger.debug('speaker turns: no labels for a window: %s',
                     answer.get('error') if isinstance(answer, dict) else answer)
        return None
    try:
        return [(float(s), float(e)) for s, e in speech]
    except (TypeError, ValueError):
        logger.warning('speaker turns: the worker answered spans that are not numbers: %r',
                       speech[:3])
        return None


def turns_in(pcm: bytes) -> Optional[List[Tuple[float, float, int]]]:
    """Who spoke when in one whole utterance (PCM16 mono 16 kHz), labelled to
    its last sample: ``[]`` when nobody spoke, None when the model is not on
    this machine yet or failed (the caller then goes on as if it were absent).

    For the process that decodes speech (the STT worker): it loads the model
    from disk on first use and never asks for a download; model setup, in the
    app, does that.  It opens the native library in the process that calls
    it, so it is called from the speech worker only, never from the app."""
    if not _open_native():
        return None
    with _lock:
        lib, model = _lib, _model
    try:
        stream = Stream(lib, model)
    except Exception:
        logger.warning('speaker turns: a stream could not be opened', exc_info=True)
        return None
    try:
        stream.push(pcm)
        stream.finish()
        return stream.segments()
    except Exception:
        logger.warning('speaker turns: the utterance was not labelled', exc_info=True)
        return None
    finally:
        stream.close()


# ── The worker that owns the native library ─────────────────────────────────
#
# One process of its own (hartos-91's review of design D6, 30 Nov 2026): the
# STT worker decodes one request at a time, so frames pushed every quarter
# second would wait behind a decode, and it stops after five idle minutes,
# which would end every stream.  This worker keeps one Stream per microphone,
# built to be fed each frame once so the model always has what came before
# (NOT fed by anything today: the microphone stopped feeding it in 27d5af136
# for its CPU cost; see feed()).  The reason for one stream (a
# word at the first sample of a window fed alone was missed in 10 of 36
# cases; with 0.1 s in front, 0 of 36).  If it dies the streams are lost and
# its speaker numbers start again; nothing else is.
#
# The open mic's speech labels (design D10, owner 12-01) come through this
# worker too, as 'label' requests: one window at a time, labelled on its own
# with no stream state, so nothing grows with time.

_streams = {}


def _load():
    """Worker side: open the library and the model, once."""
    if not _open_native():
        raise RuntimeError('the speaker-turns runtime or weights are missing or not the '
                           'pinned ones')
    return True


def _label(pcm: bytes) -> List[List[float]]:
    """Worker side: where speech is in one window (PCM16 mono 16 kHz), as
    [[start_s, end_s], ...] from its first sample, labelled on its own by
    the runtime's stateless offline call with the model _open_native made
    (its left context as there).  No speaker numbers: they restart every
    window, and nothing reads them yet.

    The answer is read twice, with the library's default and with
    LABEL_SENSITIVE_SEGMENTS (the same frame probabilities, no second model
    call), and its speech is the union of the two (rv_36c0 F2).  So a short
    sound either reading hears is kept, and a pause can only start after the
    later of the two ends, never earlier than the default alone (what the
    union costs: LABEL_SENSITIVE_SEGMENTS)."""
    import numpy as np
    samples = np.frombuffer(pcm[:len(pcm) - len(pcm) % 2], dtype='<i2').astype('float32') / 32768.0
    if not len(samples):
        return []
    handle = ctypes.c_void_p()
    _check(_lib, _lib.nemo_speech_diar_offline_f32(
        _model_handle(), samples.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        len(samples), SAMPLE_RATE, ctypes.byref(handle)), 'label')
    try:
        heard = [(s, e) for s, e, _k in _segments_of(_lib, handle)]
        heard += [(s, e) for s, e, _k in _segments_of(_lib, handle, LABEL_SENSITIVE_SEGMENTS)]
    finally:
        _lib.nemo_speech_diar_stream_close(handle)
    union = []
    for s, e in sorted(heard):
        if union and s <= union[-1][1]:
            union[-1][1] = max(union[-1][1], e)
        else:
            union.append([s, e])
    return [[round(s, 3), round(e, 3)] for s, e in union]


def _synthesize(_model, req: dict) -> dict:
    """Worker side: label one window, push audio to a microphone's stream,
    read its turns, or close it."""
    import base64
    op, key = req.get('op'), str(req.get('stream') or '')
    if op == 'label':
        return {'speech': _label(base64.b64decode(req.get('pcm') or ''))}
    if not key:
        return {'error': 'no stream named'}
    if op == 'close':
        stream = _streams.pop(key, None)
        if stream is not None:
            stream.close()
        return {'closed': stream is not None}
    stream = _streams.get(key)
    if op == 'push':
        if stream is None:
            stream = _streams[key] = Stream(_lib, _model_handle())
        stream.push(base64.b64decode(req.get('pcm') or ''))
    elif op != 'turns':
        return {'error': 'unknown op: %s' % op}
    if stream is None:
        return {'turns': None}
    out = {'heard_s': round(stream.heard_s(), 3), 'labelled_s': round(stream.labelled_s(), 3)}
    if op == 'turns':
        a, b = float(req.get('from_s') or 0.0), float(req.get('to_s') or stream.heard_s())
        out['turns'] = [[round(s, 2), round(e, 2), k] for s, e, k in stream.segments()
                        if e > a and s < b]
    return out


def _model_handle():
    with _lock:
        return _model


_tool = None
_requests = None
_feeder = None


def _worker():
    """The parent's handle on the worker, made on first use."""
    global _tool
    if _tool is None:
        from integrations.service_tools.gpu_worker import ToolWorker
        _tool = ToolWorker(
            tool_name=TURNS_MODEL_ID,
            tool_module='integrations.audio.speaker_turns',
            vram_budget=TURNS_MODEL_ID,
            output_subdir=TURNS_MODEL_ID,   # not used: turns are answered, not written
            engine='nemotron-3-diarization',
            # The worker's normal request time.  A label takes 0.16 s (worst
            # 0.34 s, replay_bench.py 12-01); one later than a step is counted
            # late by the stream, which goes on as without labels meanwhile and
            # keeps the answer when it comes.  A request that runs out of its
            # time has its worker killed and started again, model and all, so
            # one step was too short a time (review rv_f99d F2).
            #
            # env: set before the worker imports anything, so its numeric pool
            # is sized from it; an operator's own value wins.
            env={var: os.environ.get(var, value) for var, value in _LABEL_WORKER_ENV.items()},
        )
    return _tool


def _feed_loop():
    """One thread sends every request, so a microphone's frames reach the
    worker in the order they came and a slow chunk never blocks the stream
    that is receiving audio."""
    while True:
        req, answer = _requests.get()
        try:
            result = _worker().call(req)
        except Exception as e:
            result = {'error': str(e)}
        if answer is not None:
            answer(result)


def _send(req: dict, answer=None) -> None:
    global _requests, _feeder
    with _lock:
        if _requests is None:
            import queue
            _requests = queue.Queue()
            _feeder = threading.Thread(target=_feed_loop, name='speaker-turns-feed',
                                       daemon=True)
            _feeder.start()
    _requests.put((req, answer))


class Feed:
    """One microphone's line to the worker.  ``push`` never waits, because
    the queue behind it has no bound; read feed()'s docstring before using
    this: nothing may feed the worker until its four known defects are
    fixed."""

    def __init__(self, key: str):
        self.key = str(key)

    def push(self, pcm: bytes) -> None:
        import base64
        if pcm:
            _send({'op': 'push', 'stream': self.key,
                   'pcm': base64.b64encode(bytes(pcm)).decode('ascii')})

    def turns(self, from_s: float, to_s: float) -> Optional[dict]:
        """What is labelled of a span right now: {'turns': [[start_s, end_s,
        speaker], ...], 'heard_s', 'labelled_s'}, or None.  Waits for the
        worker's answer, no longer than the worker's own request time: call
        it off the event loop."""
        done, box = threading.Event(), {}

        def _answer(result):
            box['result'] = result
            done.set()

        _send({'op': 'turns', 'stream': self.key, 'from_s': from_s, 'to_s': to_s}, _answer)
        if not done.wait(_worker().request_timeout):
            return None
        result = box.get('result') or {}
        return None if result.get('error') or result.get('turns') is None else result

    def close(self) -> None:
        _send({'op': 'close', 'stream': self.key})


def feed(key) -> Optional[Feed]:
    """A line to the worker for one microphone, or None: the files are not on
    this machine yet (model setup is asked for them) or this is a test
    process, which never starts the real worker.

    NOTHING CALLS THIS, AND IT IS NOT READY TO BE CALLED (review rv_36c0 of
    15aa7ffa1; the microphone stopped feeding it in 27d5af136).  Four known
    defects must be fixed before anything feeds it again:

    1. Cost: on a CPU the model uses about 2 CPU-seconds per second of audio
       (2.0, 2.1, 2.1, 1.9 at the library's own threads and at 1, 2, 4), and
       the microphone is always open (no push-to-talk).  So about two cores
       per open microphone.  Running it live needs the owner's yes.
    2. When the worker refuses to load (runtime or weights not the pinned
       ones, or a module it cannot import), gpu_worker's start back-off does
       not hold: about one new worker process every 0.8 s while frames come.
    3. The queue to the worker (_send) has no bound: about 160 MB an hour
       whenever the worker is slower than the microphone, and turns() waits
       behind it.
    4. ready() asks model setup for the 107 MB weights at every call while
       they are missing (no longer where no runtime is pinned: D10).
    """
    try:
        from core.platform_paths import under_test
        if under_test():
            return None
    except Exception:
        logger.debug('speaker turns: could not tell a test process', exc_info=True)
    return Feed(key) if ready() else None
