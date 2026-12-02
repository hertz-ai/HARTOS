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

Where the open mic's labeller runs is the one placement ladder's answer
(vram_manager.suggest_offload_mode, MODE_LADDER: owner 12-02 09:14 IST), asked
before every start of its worker and at each new open-mic connection:
'gpu' (NVIDIA through the Vulkan build, 0.014 s a window, 160 MiB), 'igpu'
(an integrated GPU through the Vulkan build, 0.13 s, from system RAM), 'cpu'
(the CPU build, only while it keeps real time), or 'cpu_only' (no labels: the
stream runs as before them).  The worker carries the answer out and decides
nothing (d10_placement_v3.md).

Two things are fetched by model setup, on need, never by hand and never
bundled: the weights (one GGUF file from the model's own repository, trusted
by content) and NVIDIA's NeMo-Speech.cpp runtime builds for this platform (one
archive per build from that project's release, run only when its sha256 is
pinned here).  The runtime is a shared library called in the worker's own
process, so there is no extra server and no port.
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
    # The Vulkan build of the same release (v0.3.0), for the integrated GPU
    # and NVIDIA: hashed 12-02 from the archive the 11-30 GPU bench fetched
    # (22,417,032 bytes; its 22 files below were hashed from inside it, and
    # match what that bench unpacked and ran).  The release's published
    # .sha256 beside it says the same digest.
    'nemo-speech-0.3.0-windows-x86_64-vulkan.zip':
        '72b3b8b41bfe2be0320eff4e9d310594e4f99deefcde4a157799a039656963ce',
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
    # 12 of these share a name with the CPU build's files and differ in
    # content, so each build has a folder of its own (runtime_dir).
    'nemo-speech-0.3.0-windows-x86_64-vulkan.zip': {
        'concrt140.dll': '2405355f0a58067b258f8df33c327e3a3d716eaac5a3a5aebb757842d85bd376',
        'ggml-base.dll': 'f758ab83389abadf33c1251d2bf2e9afc65cfeba2abd1366b8639d299ecffd92',
        'ggml-cpu.dll': '233097249cd70a2a918afd180d91b99d70f36a64cbcfe5398c872a93d217b872',
        'ggml-vulkan.dll': '159b0323b8542365069a35de2ac37fe5f30f4318d288a45f177b865bd047875f',
        'ggml.dll': '67ae1ffe9998dca5d33bbc6ee2f1b03745c2f3baad516f2b884a1517cdbd4f78',
        'llama-common.dll': 'ce3981e425f06ea5b98f94662e2870aa7ad77a49559a2001f10f9d6793e6b1a3',
        'llama.dll': 'f0c4fd5e8971121d5b13765083cdfd2da87589c6935d5040b0f48449814e8444',
        'msvcp140.dll': '0f885b509a685d2bbfa652fed26b5fb31d88fbdab0a978c641d1c7b8aa460aa9',
        'msvcp140_1.dll': 'bfad5aef4c63a669e3c140655cdfdf395b6c979b400a447bd5dcb65ed8826c3d',
        'msvcp140_2.dll': '3ea06f0ee098b4823cb79599df3780e7f23cce52c19aac31d2a0d47efe33a5e9',
        'msvcp140_atomic_wait.dll':
            '640b2aefced484d0368eea5bdd06addd0658a3a70a49256e560d6923b404a479',
        'msvcp140_codecvt_ids.dll':
            'f2069a52880ec885ee7f0511186100eb7fada0411a2b4948fafea7735b878a18',
        'nemo-speech.exe': 'bc0f3938f48bae0d744400e342fd90167cd2f770fef87c117e24a32201e1f775',
        'nemo_speech_asr.dll': '2ef4dda866b2d3b09a784b4fb5f687a0ea32a4d7cb6c41173baaa03e8221b590',
        'nemo_speech_asr_c.dll':
            '6cd9e60baa18668426a7f56a143c187278011609fe615914a1b6cd74483b3eb2',
        'nemo_speech_nmt.dll': 'fbde5f36512c5e9889ad72b8ac1fcd9b0055fbda877893c9f3a25a1b639caf21',
        'nemo_speech_nmt_c.dll':
            '84e90e179777a5765d8e20ba41e84602394628a79e04047a7395b9e051459452',
        'nemo_speech_speechlm.dll':
            'b5bcd31c9a36281b7e38f6f4d36161bce4bd8bb53ce1c88b81c6b5a560507674',
        'nemo_speech_tts.dll': '27966431f644da67ea2e490b1b467b61a40d327ac63a0c585d57563c15db5f59',
        'vcomp140.dll': '55aba23cdcd6484fbb06f4155b8ca75adfce7a881f10afd0c49457165e677164',
        'vcruntime140.dll': 'd5e4d9a3e835fa679450145d6a7d94e36573a509317111904d9b3712c30d9066',
        'vcruntime140_1.dll': '1f2d41c4aa5db0bc33ebf7b66d72943a817d7ce6cbe880502a9403823633093f',
    },
}
#: The runtime build each placement mode runs (vram_manager.MODE_LADDER for
#: TURNS_MODEL_ID): the CPU build on the CPU, the Vulkan build on a GPU.
RUNTIME_BUILDS = {'cpu': 'cpu', 'igpu': 'vulkan', 'gpu': 'vulkan'}
#: ggml's device kinds (ggml_backend_dev_type) each GPU mode runs on, as this
#: build reports them (b12_devices.json: the Intel iGPU 2, the RTX 1, CPU 0).
GGML_DEVICE_KINDS = {'gpu': 1, 'igpu': 2}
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
#: Who spoke when at an open-mic final (C3, diarize): one request over the
#: stream's history and the utterance, at most this long.  Gate 2 (12-02, one
#: 30 s two-voice request through the label op's offline call, in a process
#: of its own, the pinned builds): 0.03 to 0.045 s on NVIDIA (187 MiB held
#: after it), 0.36 to 0.40 s on the iGPU, 0.59 to 0.62 s on the CPU; through
#: the real CPU worker 0.60 s, 9 ms of it the pipe.
DIARIZE_MAX_SECONDS = 30.0
#: How long the stream waits for that answer before it hears the utterance
#: whole: one label step, which every mode's 30 s request ran under (gate 2).
DIARIZE_TIMEOUT_S = LABEL_STEP_SECONDS
#: The label worker's numeric pool: one OpenMP thread that sleeps when idle.
#: One thread labelled a window as fast as two (166 vs 175 ms, window_bench.py
#: 12-01).  An operator's own value wins (as hevolveai_supervisor.py does).
_LABEL_WORKER_ENV = {'OMP_NUM_THREADS': '1', 'OMP_WAIT_POLICY': 'PASSIVE'}

_lock = threading.Lock()
_lib = None
_model = None
#: Worker side: the mode the model was opened in (_open_native), and what
#: this process holds there once its start finished (_start), in GB.
_placed = None
_footprint = None
#: The app's own record that model setup has the verified files on disk.
_fetched = False


def model_dir() -> Path:
    return Path.home() / '.hevolve' / 'models' / 'speaker-turns'


def model_path() -> Path:
    return model_dir() / TURNS_FILE


def runtime_asset(mode: str = 'cpu') -> Optional[str]:
    """The release archive of ``mode``'s build (RUNTIME_BUILDS) for this
    machine, or None when none is pinned for it (no speaker turns in that
    mode on this platform yet)."""
    build = RUNTIME_BUILDS.get(mode)
    system = {'win32': 'windows', 'linux': 'linux', 'darwin': 'macos'}.get(sys.platform)
    machine = {'amd64': 'x86_64', 'x86_64': 'x86_64',
               'arm64': 'aarch64', 'aarch64': 'aarch64'}.get(platform.machine().lower())
    if not build or not system or not machine:
        return None
    suffix = 'zip' if system == 'windows' else 'tar.gz'
    asset = 'nemo-speech-%s-%s-%s-%s.%s' % (RUNTIME_VERSION, system, machine, build, suffix)
    return asset if asset in RUNTIME_SHA256 else None


def runtime_assets() -> List[str]:
    """Every build pinned for this machine, the CPU build first: what model
    setup fetches, so the files of whichever mode the ladder answers are
    here."""
    found = []
    for mode in RUNTIME_BUILDS:
        asset = runtime_asset(mode)
        if asset and asset not in found:
            found.append(asset)
    return found


def runtime_dir(asset: Optional[str] = None) -> Path:
    """Where ``asset`` (default: this machine's CPU build) is unpacked.  The
    CPU build keeps the folder installs already have (runtime-<version>), so
    none fetches it again; any other build has a folder named after its
    archive, since builds share file names and each is checked against its
    own pins only."""
    stem = asset or runtime_asset() or ''
    for suffix in ('.tar.gz', '.zip'):
        if stem.endswith(suffix):
            stem = stem[:-len(suffix)]
    if not stem or stem.endswith('-' + RUNTIME_BUILDS['cpu']):
        return model_dir() / ('runtime-%s' % RUNTIME_VERSION)
    return model_dir() / ('runtime-' + stem)


def _library_path(asset: Optional[str] = None) -> Optional[Path]:
    """The runtime library in ``asset``'s folder (default: the CPU build's)."""
    name = {'win32': 'nemo_speech_asr_c.dll', 'darwin': 'libnemo_speech_asr_c.dylib'}.get(
        sys.platform, 'libnemo_speech_asr_c.so')
    folder = runtime_dir(asset)
    found = sorted(folder.rglob(name)) if folder.is_dir() else []
    return found[0] if found else None


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def runtime_is_the_pinned_one(asset: Optional[str] = None) -> bool:
    """True when every file beside ``asset``'s library (default: the CPU
    build's) is one pinned for that archive, by content, and none is missing
    or extra.  A build's folder is checked against its own list only."""
    asset = asset or runtime_asset()
    lib = _library_path(asset)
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


def _fetch_runtime(asset: Optional[str] = None) -> bool:
    """Fetch, check and unpack ``asset`` (default: this machine's CPU build)
    into its own folder (runtime_dir)."""
    asset = asset or runtime_asset()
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
        _unpack(archive, runtime_dir(asset))
        archive.unlink()
    except Exception:
        logger.warning('speaker turns: fetching the runtime %s failed', asset, exc_info=True)
        return False
    return _library_path(asset) is not None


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
        """The weights and every runtime build pinned for this machine are on
        disk, so the files of whichever mode the ladder answers are here (an
        install that holds only the CPU build fetches the Vulkan one)."""
        assets = runtime_assets()
        return (model_path().is_file() and model_path().stat().st_size > 0
                and bool(assets) and all(_library_path(a) is not None for a in assets))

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
        assets = runtime_assets()
        if not assets:
            return _fetch_runtime()      # says no runtime is published here
        fetched = [_library_path(a) is not None or _fetch_runtime(a) for a in assets]
        return all(fetched)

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


class NoDeviceOfThatKind(RuntimeError):
    """A start in a GPU mode found no Vulkan device of the mode's kind on
    this machine (no integrated GPU for 'igpu').  The worker dies of it, and
    its type reaches the app as the refused start's 'died_of' field
    (gpu_worker's ToolWorker.call, read by _exception_type); the app then
    marks the mode absent for this Vulkan driver (H1, _mark_absent)."""


#: ggml's device calls _vulkan_device_index makes: (restype, argtypes).
_GGML_DEVICE_CALLS = {
    'ggml_backend_reg_by_name': (ctypes.c_void_p, [ctypes.c_char_p]),
    'ggml_backend_reg_dev_count': (ctypes.c_size_t, [ctypes.c_void_p]),
    'ggml_backend_reg_dev_get': (ctypes.c_void_p, [ctypes.c_void_p, ctypes.c_size_t]),
    'ggml_backend_dev_type': (ctypes.c_int, [ctypes.c_void_p]),
    'ggml_backend_dev_description': (ctypes.c_char_p, [ctypes.c_void_p]),
}


def _bind_ggml(folder: Path):
    """ggml and ggml-base from the runtime just bound (the same libraries its
    library loaded beside it), with their device calls typed: (ggml, base)."""
    names = {'win32': ('ggml.dll', 'ggml-base.dll'),
             'darwin': ('libggml.dylib', 'libggml-base.dylib')}.get(
        sys.platform, ('libggml.so', 'libggml-base.so'))
    libs = [ctypes.CDLL(str(folder / name)) for name in names]
    for call, (restype, argtypes) in _GGML_DEVICE_CALLS.items():
        for lib in libs:
            fn = getattr(lib, call, None)
            if fn is not None:
                fn.restype, fn.argtypes = restype, argtypes
    return libs[0], libs[1]


def _vulkan_device_index(ggml, base, placement: str, card: Optional[str] = None) -> int:
    """The index, in the Vulkan backend's own device list, of the device
    ``placement`` runs on: the device of ggml kind IGPU for 'igpu'; for 'gpu'
    the one device of kind GPU named ``card`` (the NVIDIA card detect_gpu
    reports, so the card the fit test measured is the card used).  The
    runtime's ``gpu`` index counts GPU devices in registration order, and
    Vulkan is this build's only GPU backend, so the two lists agree
    (b12_bench 12-02: gpu=0 ran on the Intel iGPU, gpu=1 on the RTX, by the
    NVIDIA memory used).  Read right after the runtime is bound, before the
    model is created (ggml_list_probe.py, 12-02).

    RuntimeError when the runtime has no Vulkan backend, for 'gpu' with no
    name or two cards of that name, and for any other placement.
    NoDeviceOfThatKind when the list holds no device of the kind (or none
    of that name): a machine without that device."""
    kind = GGML_DEVICE_KINDS.get(placement)
    if kind is None:
        raise RuntimeError('speaker turns: no Vulkan device runs the %r placement' % placement)
    if placement == 'gpu' and not card:
        raise RuntimeError('speaker turns: no NVIDIA card name to find the card by')

    def _call(name, *args):
        fn = getattr(ggml, name, None) or getattr(base, name)
        return fn(*args)
    reg = _call('ggml_backend_reg_by_name', b'Vulkan')
    if not reg:
        raise RuntimeError('speaker turns: the runtime has no Vulkan backend')
    found = []
    for i in range(int(_call('ggml_backend_reg_dev_count', reg))):
        dev = _call('ggml_backend_reg_dev_get', reg, i)
        if int(_call('ggml_backend_dev_type', dev)) != kind:
            continue
        name = (_call('ggml_backend_dev_description', dev) or b'').decode('utf-8', 'replace')
        if placement == 'gpu' and name.strip().lower() != card.strip().lower():
            continue
        found.append(i)
    if not found:
        raise NoDeviceOfThatKind('speaker turns: Vulkan lists no %s device here%s' % (
            placement, ' named %r' % card if placement == 'gpu' else ''))
    if placement == 'gpu' and len(found) > 1:
        raise RuntimeError('speaker turns: %d Vulkan cards are named %r; which one the fit '
                           'test measured is not known' % (len(found), card))
    return found[0]


def _nvidia_name() -> Optional[str]:
    """The NVIDIA card's name as detect_gpu reports it: the card the fit
    test measured."""
    from integrations.service_tools.vram_manager import vram_manager
    return (vram_manager.detect_gpu() or {}).get('name')


def _open_native(mode: str = 'cpu') -> bool:
    """Open the library and the model in THIS process (the speech worker), on
    ``mode``'s device: 'cpu' the CPU build on no GPU (gpu=-1), as always;
    'igpu' and 'gpu' the Vulkan build on the device of that kind
    (_vulkan_device_index).  A start where the Vulkan list holds no device of
    the kind raises NoDeviceOfThatKind, so the start is refused and says why;
    any other failure answers False."""
    global _lib, _model, _placed
    with _lock:
        if _model is not None:
            return True
        asset = runtime_asset(mode)
        path = _library_path(asset) if asset else None
        if path is None or not model_path().is_file():
            return False
        if not runtime_is_the_pinned_one(asset) or not SpeakerTurnsLoader()._verified():
            return False
        try:
            lib = _bind(path)
            gpu = -1
            if mode != 'cpu':
                ggml, base = _bind_ggml(path.parent)
                gpu = _vulkan_device_index(ggml, base, mode,
                                           _nvidia_name() if mode == 'gpu' else None)
            cfg = _ModelConfig(size=ctypes.sizeof(_ModelConfig),
                               model_path=str(model_path()).encode('utf-8'), gpu=gpu, preset=None)
            model = ctypes.c_void_p()
            _check(lib, lib.nemo_speech_diar_create(ctypes.byref(cfg), ctypes.byref(model)), 'load')
        except NoDeviceOfThatKind:
            raise
        except Exception:
            logger.warning('speaker turns: the model did not load', exc_info=True)
            return False
        _lib, _model, _placed = lib, model, mode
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


#: The pin checks' last answer in this process per build, with the size and
#: mtime of every file they read.  They hash about 140 MB of runtime and
#: weights (0.33 to 0.44 CPU-seconds warm, 3.7 s cold, review rv_f99d F3), so
#: they run again only when one of those files changed.
_pins_seen = {}
_pins_lock = threading.Lock()


def _pinned_files_stamp(asset: Optional[str] = None) -> tuple:
    """(path, size, mtime) of every file the pin checks read: each file in
    ``asset``'s folder (default: the CPU build's), and the weights."""
    lib = _library_path(asset)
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


def _pins_hold(asset: Optional[str] = None) -> bool:
    """runtime_is_the_pinned_one(asset) and the weights' _verified(),
    answered from what was kept for ``asset`` (default: the CPU build) while
    no file changed.  Never hashed on a thread that runs an event loop (a
    stream's reader would stop reading): there only a kept answer is given,
    and otherwise no."""
    asset = asset or runtime_asset()
    stamp = _pinned_files_stamp(asset)
    with _pins_lock:
        kept = _pins_seen.get(asset)
        if kept is not None and kept[0] == stamp:
            return kept[1]
    if _on_an_event_loop():
        logger.warning('speaker turns: the pin checks were asked on an event loop and '
                       'nothing is kept; not hashed there, so no labels for this stream')
        return False
    ok = bool(runtime_is_the_pinned_one(asset) and SpeakerTurnsLoader()._verified())
    # Kept only when no file changed while it was hashed (_verified removes
    # weights that are not the pinned file; the next check sees that).
    if _pinned_files_stamp(asset) == stamp:
        with _pins_lock:
            _pins_seen[asset] = (stamp, ok)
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
    process and again only when a file changed (_pins_hold).

    Where the worker runs is asked of the placement ladder here, once per
    connection (d10_placement_v3.md, "Moving back"): no when no mode of the
    labeller runs here now ('cpu_only'), and the stream is the one before
    labels; the pins checked are the answered mode's build; and an idle
    worker running in another mode is stopped, so it starts again in the
    answered one before this stream labels.  Nothing moves mid-stream."""
    if _test_process() or runtime_asset() is None:
        return False
    tool = _worker()
    mode = _ask_the_ladder(tool)
    if mode == 'cpu_only':
        if tool.is_alive():
            tool.stop()
        return False
    asset = runtime_asset(mode)
    if asset is None or not (ready() and _pins_hold(asset)):
        return False
    if tool.is_alive() and tool.run_mode != mode:
        logger.info('speaker turns: the labeller moves from %s to %s at this connection',
                    tool.run_mode, mode)
        tool.stop()
    _place(tool, mode)
    return True


#: Runs measured since the worker last started (_record_run): at most
#: vram_manager.RTF_SAMPLES per start, so a worker labelling every second
#: writes the measured store a few times, not once a second.
_runs_since_start = 0
_runs_lock = threading.Lock()


def _ask_the_ladder(tool) -> str:
    """Where the labeller runs now: the one placement ladder's answer for a
    live stream (vram_manager.suggest_offload_mode).  Its own booking counts
    back only while its process runs (d10 placement Rev 3)."""
    from integrations.service_tools.vram_manager import vram_manager
    return vram_manager.suggest_offload_mode(TURNS_MODEL_ID, need='live',
                                             running=tool.is_alive())


def _place(tool, mode: str) -> None:
    """Have ``tool``'s next start run in ``mode``: its run_mode (what the
    start books, and whether its process sees CUDA) and its variant (the
    worker's _load_<variant>; the CPU's is the plain _load).  A worker off
    NVIDIA ('igpu', 'cpu') books no VRAM and is never stopped to free it
    (gpu_worker's try_free_vram counts run_mode None as a GPU worker: build
    #20 stopped the labeller for whisper twice while it held none)."""
    tool.run_mode = mode
    tool.variant = None if mode == 'cpu' else mode


def _no_device_of_its_kind(answer, mode) -> bool:
    """The worker's start in 'igpu' was refused because the Vulkan list holds
    no integrated GPU: the type it died of (the refused start's 'died_of',
    from gpu_worker's own reading of it) is NoDeviceOfThatKind.  Never read
    from 'cause', which is worded for people and cut at 400 characters."""
    if mode != 'igpu' or not isinstance(answer, dict) or not answer.get('start_failed'):
        return False
    return answer.get('died_of') == NoDeviceOfThatKind.__name__.lower()


def _mark_absent(mode: str) -> None:
    """H1: this machine's Vulkan driver lists no device for ``mode``; the
    ladder passes it over until the driver changes (vram_manager's mode row,
    kept across restarts)."""
    from integrations.service_tools.vram_manager import vram_manager
    logger.info('speaker turns: Vulkan lists no device for %s here; that mode is passed over '
                'until the Vulkan driver changes', mode)
    vram_manager.record_mode_measurement(TURNS_MODEL_ID, mode, absent=True)


def _labelled(req: dict) -> Optional[dict]:
    """The worker's answer to one label request.  A worker that is not
    running is first placed where the ladder answers now, so every start asks
    (the first, after a crash, after an eviction) and a restart never keeps a
    mode the machine has no room for any more (hartos-91, d10 placement Rev 3
    point 2).  None when no mode runs here ('cpu_only': nothing is started).
    A start in 'igpu' refused for want of an integrated GPU marks the mode
    absent, and the ladder is asked again at once (H1)."""
    tool = _worker()
    answer = None
    for _attempt in range(2):
        if not tool.is_alive():
            mode = _ask_the_ladder(tool)
            if mode == 'cpu_only':
                return None
            _place(tool, mode)
        answer = tool.call(req)
        if not _no_device_of_its_kind(answer, tool.run_mode):
            return answer
        _mark_absent(tool.run_mode)
    return answer


def _record_run(answer: dict, pcm_bytes: int) -> None:
    """How fast one window was labelled, and where: its seconds over the
    model's own time (the worker loop's latency_ms, without the pipe) are
    kept as the speed of the mode the worker says it runs in, with what it
    holds there (vram_manager.record_mode_measurement).  The ladder reads
    them (_live_enough, cpu_keeps_up, _ram_covers, the 'gpu' booking).  At
    most RTF_SAMPLES runs per worker start.  Never raises."""
    global _runs_since_start
    mode, spent_ms = answer.get('mode'), answer.get('latency_ms')
    seconds = pcm_bytes / 2.0 / SAMPLE_RATE
    if not mode or not isinstance(spent_ms, (int, float)) or spent_ms <= 0 or not seconds:
        return
    try:
        from integrations.service_tools.vram_manager import RTF_SAMPLES, vram_manager
        with _runs_lock:
            if _runs_since_start >= RTF_SAMPLES:
                return
            _runs_since_start += 1
        vram_manager.record_mode_measurement(TURNS_MODEL_ID, mode, peak_gb=answer.get('peak_gb'),
                                             rtf=seconds / (spent_ms / 1000.0))
    except Exception:
        logger.debug('speaker turns: a label run was not measured', exc_info=True)


def _on_worker_event(_name: str, event: str) -> None:
    """A new worker process measures its own first runs (_record_run)."""
    global _runs_since_start
    if event == 'spawned':
        with _runs_lock:
            _runs_since_start = 0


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
    process of its own (_worker); nothing native is opened here.  A worker
    that is not running starts where the placement ladder answers now
    (_labelled); where no mode runs, nothing starts and the answer is None."""
    if _test_process():
        return None
    import base64
    try:
        answer = _labelled({'op': 'label',
                            'pcm': base64.b64encode(bytes(pcm)).decode('ascii')})
    except Exception:
        logger.warning('speaker turns: a window was not labelled', exc_info=True)
        return None
    if answer is None:
        return None
    speech = answer.get('speech') if isinstance(answer, dict) else None
    if not isinstance(speech, list) or answer.get('error'):
        logger.debug('speaker turns: no labels for a window: %s',
                     answer.get('error') if isinstance(answer, dict) else answer)
        return None
    try:
        spans = [(float(s), float(e)) for s, e in speech]
    except (TypeError, ValueError):
        logger.warning('speaker turns: the worker answered spans that are not numbers: %r',
                       speech[:3])
        return None
    _record_run(answer, len(pcm))
    return spans


def diarize(pcm: bytes) -> Optional[List[Tuple[float, float, int]]]:
    """Who spoke when in one stretch of the microphone (PCM16 mono 16 kHz, at
    most DIARIZE_MAX_SECONDS): ``[(start_s, end_s, speaker), ...]`` from its
    first sample, the speaker numbers holding within this one answer; ``[]``
    when the model heard nobody; None when there is no answer (a test
    process, no mode runs here, the worker could not start, an error).

    The labeller's own worker and its offline call (gate 2), placed by the
    ladder before any start exactly as a label is (_labelled).  Not counted
    as a label's speed (_record_run): a 30 s stretch is not a label window.
    The open mic bounds its own wait for this (DIARIZE_TIMEOUT_S); here the
    wait is the worker's request time."""
    if _test_process():
        return None
    import base64
    try:
        answer = _labelled({'op': 'diarize',
                            'pcm': base64.b64encode(bytes(pcm)).decode('ascii')})
    except Exception:
        logger.warning('speaker turns: a stretch was not diarized', exc_info=True)
        return None
    turns = answer.get('turns') if isinstance(answer, dict) else None
    if not isinstance(turns, list) or answer.get('error'):
        logger.debug('speaker turns: no turns for a stretch: %s',
                     answer.get('error') if isinstance(answer, dict) else answer)
        return None
    try:
        return [(float(s), float(e), int(k)) for s, e, k in turns]
    except (TypeError, ValueError):
        logger.warning('speaker turns: the worker answered turns that are not numbers: %r',
                       turns[:3])
        return None


def speaker_count(pcm: bytes) -> Optional[int]:
    """How many voices one clip holds (PCM16 mono 16 kHz, any length), or
    None when any part of it got no answer.  Asked in pieces of
    DIARIZE_MAX_SECONDS, the longest request the worker warms and the ladder
    has measured; speaker numbers restart in each piece, so the count is the
    most any one piece heard.  For the readers the pyannote sidecar served
    (gate 1, sidecar_list.md): Nunba's POST /voice/diarize and AudioProcessor."""
    piece = int(DIARIZE_MAX_SECONDS * SAMPLE_RATE) * 2
    most = 0
    for at in range(0, len(pcm), piece):
        turns = diarize(pcm[at:at + piece])
        if turns is None:
            return None
        most = max(most, len({k for _s, _e, k in turns}))
    return most


def readiness() -> str:
    """The /ready line for who spoke when: where the speaker-turns worker
    runs ('ready (igpu)'), or 'not running'.  Reads the app's handle only;
    it starts nothing and asks nothing."""
    tool = _tool
    if tool is None or not tool.is_alive():
        return 'not running'
    return 'ready (%s)' % (tool.run_mode or 'cpu')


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
# with no stream state, so nothing grows with time.  So does who spoke when at
# each open-mic final (C3), as one 'diarize' request over at most
# DIARIZE_MAX_SECONDS, sent only while no label is in flight (whisper_tool).

_streams = {}


def label_window_lengths() -> List[float]:
    """Every window length the open mic sends, in seconds: one label step,
    two, ... up to the window (a connection's first seconds, then whole
    windows; whisper_tool._SpeechLabels)."""
    steps = int(round(LABEL_WINDOW_SECONDS / LABEL_STEP_SECONDS))
    return [LABEL_STEP_SECONDS * k for k in range(1, steps + 1)]


def _start(mode: str) -> bool:
    """Worker side: open the model on ``mode``'s device (_open_native), label
    one silent window of each length the stream sends, and keep what this
    process then holds there (vram_manager.mode_footprint_gb), which each
    label answer reports.  The warm-up runs inside the start and off every
    stream: the iGPU's first window of a new length took 6.3 s (7b), and the
    stream reads "no labels" until the start is done.

    One window of DIARIZE_MAX_SECONDS is warmed too (C3): the longest
    request a final sends then never meets a cold length on a live stream,
    and what this process holds after it (gate 2: 187 MiB on NVIDIA) is what
    the label answers report, so _record_run keeps that peak for the ladder
    through record_mode_measurement."""
    global _footprint
    if not _open_native(mode):
        raise RuntimeError('the speaker-turns runtime or weights are missing or not the '
                           'pinned ones')
    for seconds in label_window_lengths() + [DIARIZE_MAX_SECONDS]:
        _label(bytes(2 * int(seconds * SAMPLE_RATE)))
    try:
        from integrations.service_tools.vram_manager import mode_footprint_gb
        _footprint = mode_footprint_gb(mode)
    except Exception:
        logger.debug('speaker turns: what the worker holds was not read', exc_info=True)
        _footprint = None
    return True


def _load():
    """Worker side, placed on the CPU (the dispatcher's plain _load): the CPU
    build on no GPU."""
    return _start('cpu')


def _load_igpu():
    """Worker side, placed on the integrated GPU (variant 'igpu')."""
    return _start('igpu')


def _load_gpu():
    """Worker side, placed on NVIDIA (variant 'gpu')."""
    return _start('gpu')


def _label(pcm: bytes, speakers: bool = False) -> List[List[float]]:
    """Worker side: where speech is in one window (PCM16 mono 16 kHz), as
    [[start_s, end_s], ...] from its first sample, labelled on its own by
    the runtime's stateless offline call with the model _open_native made
    (its left context as there).  No speaker numbers: they restart every
    window, and nothing reads them yet.

    ``speakers``: who spoke when instead (a 'diarize' request, C3), from the
    same one offline call: [[start_s, end_s, speaker], ...] in the library's
    default reading only, with the model's speaker numbers, which hold within
    this one call.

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
        if speakers:
            return [[round(s, 3), round(e, 3), k] for s, e, k in _segments_of(_lib, handle)]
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
    """Worker side: label one window, say who spoke when in one stretch
    ('diarize'), push audio to a microphone's stream, read its turns, or
    close it."""
    import base64
    op, key = req.get('op'), str(req.get('stream') or '')
    if op == 'diarize':
        return {'turns': _label(base64.b64decode(req.get('pcm') or ''), speakers=True)}
    if op == 'label':
        out = {'speech': _label(base64.b64decode(req.get('pcm') or ''))}
        if _placed:
            # Where this worker really runs, and what it holds there: the app
            # keeps them for the ladder (_record_run).
            out['mode'] = _placed
            if _footprint is not None:
                out['peak_gb'] = round(_footprint, 3)
        return out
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
        # Its device is the ladder's answer, set before each start
        # (labels_ready, _labelled); each new process measures its first runs.
        _tool.add_observer(_on_worker_event)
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
