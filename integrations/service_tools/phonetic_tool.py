"""Phonetic transcription: the sounds a person made, in IPA, beside Whisper's words.

Owner 2026-11-25: "a catalog entry, a tool that runs it alongside multilingual
Whisper, and lifecycle registration so it can borrow GPU memory and give it
back".  Design note design_1125, section C:

  * the weights are a model-catalog row (PHONETIC_MODEL_ID, its own
    model_type 'phonetic', so no speech-to-text pick can take it) that model
    setup fetches on need through the orchestrator's 'phonetic' loader
    (PhoneticLoader below), from one repo at one pinned revision;
  * it runs in its own worker subprocess (gpu_worker), on the device the
    orchestrator decided;
  * an agent that works on how speech sounds (needs_phones) asks for it on
    its person's turn; while it is loaded, each utterance heard on the
    person's device gets its phones in the voice window
    (integrations/audio/voiceprint.py).  A hint for the agent, never a gate.

The model since 2026-12-08 (owner: "phonetic engine shd be language agnotic
if we are using one", then "Swap to XLSR-53"): facebook/wav2vec2-xlsr-53-
espeak-cv-ft, wav2vec2 XLSR-53 fine-tuned on CommonVoice for eSpeak phonemes,
so it writes the sounds of any language (Tamil's retroflex consonants as
themselves), one space between sounds and no breaks between words.  Measured
on the owner's own Tamil and English speech: 5.0 phones a second, where the
English-only On Top of Pasketti model it replaced heard 0.2.  The cost he was
shown: on 20 known English room lines it got 2 lines exactly right, Pasketti 8
(phone errors 24% vs 28%).  Design and review:
claude_scratch\\66e67cad\\phonetic_xlsr_1208 (design.md, rv_design.md).
"""
import base64
import json
import logging
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from integrations.audio.voiceprint import IDLE_S
from integrations.service_tools.gpu_worker import ToolWorker
from integrations.service_tools.model_orchestrator import ModelLoader

logger = logging.getLogger(__name__)

PHONETIC_MODEL_ID = 'phonetic-xlsr53'
#: The row the Pasketti model had until 2026-12-08: an installed catalog may
#: still hold it, and the populator retires it (model_catalog).
RETIRED_MODEL_ID = 'phonetic-pasketti'
PHONETIC_REPO = 'facebook/wav2vec2-xlsr-53-espeak-cv-ft'
#: The one revision fetched: the hub's own safetensors conversion of this
#: repo (refs/pr/7, opened by SFconvertbot 2023-03-19), read from the hub's
#: model API on 2026-12-08.  The repo's main branch holds only
#: pytorch_model.bin, a pickle; this commit holds model.safetensors beside it,
#: and only the files below are ever fetched.
PHONETIC_REVISION = '3e836924cfd3b858a0bbdbc1f7ef412105d00446'
PHONETIC_WEIGHTS = 'model.safetensors'
#: The files model setup fetches at that revision, with their sizes in bytes
#: from the same listing.  A file is on disk only at exactly its size.
PHONETIC_FILES = {
    PHONETIC_WEIGHTS: 1263414648,
    'config.json': 1856,
    'preprocessor_config.json': 212,
    'vocab.json': 4637,
    'tokenizer_config.json': 412,
    'special_tokens_map.json': 85,
}
#: The weights' licence as the model card names it.  The repo's tokenizer
#: class (Wav2Vec2PhonemeCTCTokenizer) would start the phonemizer package and
#: its espeak-ng backend (GPL-3); it is never built here (_load).
PHONETIC_LICENSE = 'apache-2.0'
SAMPLE_RATE = 16000
#: The longest clip one call hears: 60 s (the worker holds one clip's
#: activations at once; a longer utterance gets no phones).
MAX_SECONDS = 60
#: A fetch starts only when what it still needs is at most this share of the
#: free disk where it lands: an older hub writes a cache copy beside the
#: file, so a fetch can need twice its size.
FETCH_FREE_SHARE = 0.5
#: Words that mark an agent working on how speech sounds (design 1125 v3 N1).
#: Only the voice window reads them; tool loading never does.
PHONES_WORDS = ('speech therapy', 'speech delay', 'articulation', 'phonetic')

#: Each person's own latest turn: (when it was, its agent's prompt_id, whether
#: that agent works on speech).  Phones are worked out only for persons whose
#: turn says so, for the speaker's session window: the phone's transcribe
#: route hears inside its request, so phones for everyone made every
#: transcription wait (review of 5ecf725e8).  The agent is who the person is
#: talking to now (current_agent), read by both hearing routes through the
#: one speaker place (S0, identity design 12-03, review F1).
_wanted = {}
_wanted_lock = threading.Lock()


def model_dir():
    """Where model setup puts the files: this row's folder under the model
    storage root."""
    from integrations.service_tools.model_storage import model_storage
    return model_storage.get_tool_dir(PHONETIC_MODEL_ID)


# ── Worker side (inside the subprocess) ──────────────────────────

def _load():
    """Load the pinned model: fp16 on the GPU, fp32 on the CPU.  The device is
    the orchestrator's: the parent hides the GPU from a worker it put on the CPU
    (ToolWorker.run_mode), so a GPU seen here is one the orchestrator chose, and a
    worker moved to the CPU because the GPU was full loads fp32.  Never builds an
    orchestrator: lifecycle registration is the parent's.

    Only the safetensors weights are read (use_safetensors=True): the pinned
    commit also holds pytorch_model.bin, a pickle, which is never fetched
    (PHONETIC_FILES) and never loaded.

    The decode table is the model's own: vocab.json (token id to phone), the
    blank (config.pad_token_id) and special_tokens_map.json.  Not the repo's
    Wav2Vec2PhonemeCTCTokenizer: its constructor starts the phonemizer package
    with the espeak-ng backend (text to phones, GPL-3), which reading phones out
    never needs; and its decode, when told to skip special tokens, drops the
    blank before it groups repeats, so 'a <blank> a' would come out as one 'a'
    (rv_design S2).  _phones_of decodes instead."""
    import torch
    from transformers import Wav2Vec2FeatureExtractor, Wav2Vec2ForCTC
    device = 'cuda' if torch.cuda.is_available() else 'cpu'
    dtype = torch.float16 if device == 'cuda' else torch.float32
    folder = Path(model_dir())
    extractor = Wav2Vec2FeatureExtractor.from_pretrained(str(folder))
    model = Wav2Vec2ForCTC.from_pretrained(str(folder), use_safetensors=True)
    model = model.to(device=device, dtype=dtype).eval()
    vocab = json.loads((folder / 'vocab.json').read_text(encoding='utf-8'))
    specials = json.loads((folder / 'special_tokens_map.json').read_text(encoding='utf-8'))
    skip = {vocab[name] for name in specials.values() if isinstance(name, str) and name in vocab}
    blank = getattr(model.config, 'pad_token_id', None)
    if blank is not None:
        skip.add(int(blank))
    return SimpleNamespace(extractor=extractor, model=model, device=device, dtype=dtype,
                           tokens={int(i): t for t, i in vocab.items()}, skip=frozenset(skip))


def _phones_of(ids, tokens, skip) -> str:
    """Greedy CTC: one phone per run of the same token id, the blank and the
    special tokens dropped, the phones joined by one space (one phone is often
    the start of another, 'ɑ' and 'ɑː', so they are never run together).  The
    same phone on both sides of a blank is two phones."""
    phones, last = [], None
    for token in ids:
        if token != last and token not in skip:
            phone = tokens.get(token)
            if phone:
                phones.append(phone)
        last = token
    return ' '.join(phones)


def _synthesize(state, req: dict) -> dict:
    """op 'phones': the eSpeak IPA of one clip ('pcm16': base64 of 16-bit
    little-endian mono samples at SAMPLE_RATE), one space between sounds."""
    if req.get('op') != 'phones':
        return {'error': f"Unknown op: {req.get('op')}"}
    import numpy as np
    import torch
    raw = base64.b64decode(req.get('pcm16') or '')
    samples = np.frombuffer(raw[:len(raw) - len(raw) % 2], dtype='<i2').astype('float32') / 32768.0
    if not len(samples):
        return {'phones': '', 'device': state.device}
    inputs = state.extractor(samples, sampling_rate=SAMPLE_RATE, return_tensors='pt')
    with torch.no_grad():
        logits = state.model(inputs.input_values.to(state.device, dtype=state.dtype)).logits
    ids = torch.argmax(logits, dim=-1)[0].tolist()
    out = {'phones': _phones_of(ids, state.tokens, state.skip), 'device': state.device}
    if state.device == 'cuda':
        # The run's CUDA peak in the load-time marker's unit (gpu_worker: torch's allocator,
        # GiB), so the parent books what a clip really takes (vram_manager.get_effective_budget).
        out['cuda_peak_gb'] = round(torch.cuda.max_memory_allocated() / (1024 ** 3), 3)
    return out


# ── Parent side ──────────────────────────────────────────────────

_tool = ToolWorker(
    tool_name=PHONETIC_MODEL_ID,
    tool_module='integrations.service_tools.phonetic_tool',
    vram_budget=PHONETIC_MODEL_ID,
    output_subdir=PHONETIC_MODEL_ID,   # not used: phones are answered, not written
    engine='xlsr53',
    startup_timeout=120.0,   # 1.26 GB of fp32 weights read from disk
    request_timeout=120.0,   # a 60 s clip on a slow CPU
)


def _missing() -> dict:
    """The pinned files not on disk at their pinned size: {name: bytes}."""
    folder = model_dir()
    missing = {}
    for name, size in PHONETIC_FILES.items():
        try:
            if (folder / name).stat().st_size == size:
                continue
        except OSError as e:
            logger.debug('phonetic file %s not on disk: %s', name, e)
        missing[name] = size
    return missing


class PhoneticLoader(ModelLoader):
    """The model-setup loader for model_type 'phonetic' (registered by
    model_orchestrator.register_hartos_loaders)."""

    def is_downloaded(self, entry) -> bool:
        return not _missing()

    def download(self, entry) -> bool:
        """Fetch the pinned files from PHONETIC_REPO at PHONETIC_REVISION,
        through model storage, when what is missing fits FETCH_FREE_SHARE of
        the free disk where it goes."""
        need = sum(_missing().values())
        if not need:
            return True
        from core.platform_paths import free_bytes
        try:
            free = free_bytes(model_dir())
        except OSError:
            logger.warning('phonetic: the free disk at %s could not be read', model_dir(),
                           exc_info=True)
            return False
        if need > free * FETCH_FREE_SHARE:
            logger.warning('phonetic: the model needs %.2f GB and %.2f GB is free where it '
                           'goes; a fetch may take %.0f%% of the free disk, so it is not '
                           'fetched', need / 1e9, free / 1e9, FETCH_FREE_SHARE * 100)
            return False
        from integrations.service_tools.model_storage import model_storage
        model_storage.download_hf_model(PHONETIC_MODEL_ID, PHONETIC_REPO,
                                        revision=PHONETIC_REVISION,
                                        allow_patterns=sorted(PHONETIC_FILES))
        return self.is_downloaded(entry)

    def load(self, entry, run_mode: str = 'cpu') -> bool:
        """Start the worker on the device the orchestrator decided, then set
        the row's idle timeout (the session window), so its timer runs from
        the start.

        The start is the worker's own request path (ToolWorker.call, with an
        empty clip), never its private start: a start that fails is then
        answered with what the child died of, and one the worker reads as
        passing by itself is held back by the worker and not started again
        at once.  Live, build #39, 2026-12-10 13:12 IST: the child died
        while it loaded on the CPU (exit 3221225477, nothing on stderr) and
        no such answer was made, because the start was called directly
        here.  That death is not one the worker holds back today; what this
        gives it is the cause in the log line."""
        if not self.is_downloaded(entry) and not self.download(entry):
            return False
        _tool.run_mode = run_mode
        started = _tool.call({'op': 'phones', 'pcm16': ''})
        if started.get('error'):
            # Any error: a start that failed, or a child that started and
            # died on this first call (answered without start_failed).  The
            # words are the worker's own cause, nothing read into it.
            logger.warning("phonetic: the worker's start failed: %s",
                           started.get('cause') or started.get('error'))
            return False
        if run_mode == 'gpu' and started.get('device') != 'cuda':
            # The GPU was picked by free memory, but this torch has no CUDA
            # (the installed python-embed is a CPU build): the worker runs on
            # the CPU, so its booking is given back and a restart books none.
            logger.info('phonetic: torch here has no CUDA, so the model runs on the CPU')
            _tool.run_mode = 'cpu'
            from integrations.service_tools.vram_manager import vram_manager
            vram_manager.release(PHONETIC_MODEL_ID)
        idle_s = getattr(entry, 'idle_timeout_s', None)
        if idle_s is not None:
            _tool.set_idle_timeout(float(idle_s))
        return True

    def unload(self, entry) -> None:
        _tool.stop()

    def is_loaded(self, entry) -> bool:
        return _tool.is_alive()


def ready() -> bool:
    """True when the model is loaded.  When it is not, model setup is asked
    for it (on need, in the background) and this answers False: no phones on
    this turn, and the turn goes on."""
    if _tool.is_alive():
        return True
    try:
        from integrations.service_tools.model_orchestrator import get_orchestrator
        get_orchestrator().ensure_loaded_async('phonetic', caller='phonetic')
    except Exception:
        logger.warning('phonetic: model setup could not be asked for the phonetic model',
                       exc_info=True)
    return False


def want_phones(person: str, wanted: bool, agent=None) -> None:
    """The person's own turn says which agent they are talking to
    (``agent``, its prompt_id) and whether it works on speech
    (reuse_recipe._reuse_agent_hears_phones); their latest turn decides.
    Marks older than the session window are forgotten here."""
    now = time.time()
    with _wanted_lock:
        for gone in [p for p, mark in _wanted.items() if now - mark[0] > IDLE_S]:
            del _wanted[gone]
        _wanted[str(person)] = (now, None if agent is None else str(agent), bool(wanted))


def _mark(person):
    """The person's latest turn's mark within the session window, or None."""
    with _wanted_lock:
        mark = _wanted.get(str(person))
    return mark if mark is not None and time.time() - mark[0] <= IDLE_S else None


def _is_wanted(person) -> bool:
    mark = _mark(person)
    return bool(mark and mark[2])


def current_agent(person):
    """The prompt_id of the agent ``person``'s own latest turn was with,
    within the session window, or None (no turn yet, or an older one): whose
    persona voice profiles a voice heard on their device is matched against
    (S0, identity design 12-03).  Read by ResonanceIdentifier.hear_voice for
    both hearing routes.  A hint, never a gate: it authorises nothing."""
    mark = _mark(person)
    return mark[1] if mark else None


def phones_wanted(person) -> bool:
    """True when ``person``'s current agent works on speech (want_phones) and
    the phonetic model is loaded.  The one check both hearing routes read
    (whisper_tool's stream finals, the phone's transcribe route): while it
    holds, a finished utterance goes to phones() even when Whisper wrote no
    words for it, so a soft or short child sound the word model dropped still
    reaches the agent as sounds.  Never starts the model (ready does that)."""
    return _is_wanted(person) and _tool.is_alive()


def _record_run(seconds, spent_ms, device, peak_gb) -> None:
    """How fast one clip was heard, and where.  Its seconds over the model's own time (the
    worker loop's latency_ms, without the pipe) are kept as the speed of the mode it ran in
    ('gpu' on cuda, else 'cpu'; vram_manager.record_mode_measurement), with the run's CUDA peak
    on the GPU.  The catalog's fit reads the speed (cpu_keeps_up) and the GPU booking reads the
    peak (get_effective_budget).  Nothing timed, nothing kept.  Never raises."""
    if not seconds or not spent_ms or not device:
        return
    try:
        from integrations.service_tools.vram_manager import vram_manager
        vram_manager.record_mode_measurement(
            PHONETIC_MODEL_ID, 'gpu' if device == 'cuda' else 'cpu',
            peak_gb=peak_gb, rtf=seconds / (spent_ms / 1000.0))
    except Exception:
        logger.debug('phonetic: the run was not measured', exc_info=True)


def phones(person, samples) -> str:
    """The IPA the model heard in one clip of SAMPLE_RATE mono float samples,
    for a person whose current agent works on speech (want_phones), or ''
    (not wanted, not loaded, no clip, a clip longer than MAX_SECONDS, or a
    worker error).  Never starts the model: only the turn of an agent that
    needs phones asks for it (ready).  Each use is stamped on the model's
    lifecycle record, so a model in use never reads as idle."""
    if samples is None or not _is_wanted(person) or not _tool.is_alive():
        return ''
    if not 0 < len(samples) <= MAX_SECONDS * SAMPLE_RATE:
        return ''
    import numpy as np
    pcm = (np.clip(np.asarray(samples, dtype='float32'), -1.0, 1.0) * 32767).astype('<i2')
    got = _tool.call({'op': 'phones',
                      'pcm16': base64.b64encode(pcm.tobytes()).decode('ascii')})
    if not isinstance(got, dict) or got.get('error'):
        logger.warning('phonetic: no phones for this clip: %s',
                       got.get('error') if isinstance(got, dict) else got)
        return ''
    _record_run(len(pcm) / SAMPLE_RATE, float(got.get('latency_ms') or 0.0),
                got.get('device'), got.get('cuda_peak_gb'))
    try:
        from integrations.service_tools.model_lifecycle import get_model_lifecycle_manager
        get_model_lifecycle_manager().notify_access(PHONETIC_MODEL_ID)
    except Exception:
        logger.debug('phonetic: the use was not stamped', exc_info=True)
    heard = str(got.get('phones') or '').strip()
    if heard:
        # Counts only, so a live run can be read from the log: who, how many
        # sounds, how long.  Never the sounds: they are what the person said.
        logger.info('phonetic: phones for %s: %d sounds in %.0f ms',
                    person, len(heard.split()), float(got.get('latency_ms') or 0.0))
    return heard


def needs_phones(stored_tags, goal_text) -> bool:
    """True when an agent works on how speech sounds: one of its stored goal
    tags or its own goal text names one of PHONES_WORDS.  A stored value that
    is not a list of tags reads as none (the record is user-writable JSON)."""
    if not isinstance(stored_tags, (list, tuple, set, frozenset)):
        stored_tags = ()
    texts = [t for t in stored_tags if isinstance(t, str)] + [str(goal_text or '')]
    for text in texts:
        flat = text.lower().replace('_', ' ').replace('-', ' ')
        if any(word in flat for word in PHONES_WORDS):
            return True
    return False


# NOTE: no `if __name__ == '__main__':` block; the gpu_worker dispatcher
# resolves `_load` / `_synthesize` by convention.
