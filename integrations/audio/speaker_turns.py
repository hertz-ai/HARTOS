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
SAMPLE_RATE = 16000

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
        n = ctypes.c_size_t(0)
        _check(self._lib, self._lib.nemo_speech_diar_segments(
            self._handle, None, None, 0, ctypes.byref(n)), 'segments')
        if not n.value:
            return []
        out = (_Segment * n.value)()
        _check(self._lib, self._lib.nemo_speech_diar_segments(
            self._handle, None, out, n.value, ctypes.byref(n)), 'segments')
        return [(s.start_time, s.end_time, int(s.speaker)) for s in out[:n.value]]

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
    False, so speech goes on being decoded without speaker turns."""
    if _fetched or SpeakerTurnsLoader().is_downloaded(None):
        return True
    try:
        from integrations.service_tools.model_orchestrator import get_orchestrator
        get_orchestrator().ensure_loaded_async('speaker_turns', caller='speaker_turns')
    except Exception:
        logger.warning('speaker turns: model setup could not be asked for the model',
                       exc_info=True)
    return False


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
