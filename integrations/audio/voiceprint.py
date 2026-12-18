"""Speaker voiceprints: which voice said each thing the person's device heard.

Owner 2026-11-19: "the agent should be able to differentiate a child's voice and
pay attention and hear properly in a multi user real world environment", and
"HARTOS can use models as tools, don't bundle is the only rule".  So this is a
model used as a tool:

  * the weights are a model-catalog row (SPEAKER_MODEL_ID, model_type 'speaker')
    that model setup fetches on need through the orchestrator's 'speaker'
    loader (SpeakerLoader below); nothing is bundled and nothing is downloaded
    by hand (owner: "nothing shd be bespoke all only via hartos and nunba
    autosetup");
  * ONE place for speaker identity: core.resonance_identifier calls this, and
    the transcribe route calls ResonanceIdentifier (hartos-52's review: no
    second speaker pipeline);
  * voices are told apart.  Each utterance's voiceprint is matched against
    the voices this person's device heard in the session ("voice A",
    "voice B"); the window that rides into the agent's turn says which voice
    said what, and the agent works out who voice A is from the conversation
    (the user's ruling of 19 Nov: the agent understands the context).  A
    voice that matches one of the person's current agent's persona profiles
    is named by that persona instead ("Child"; C9, identity design 12-03);
  * memory only, but for a persona's profile.  Voiceprints and the window
    live in this process; nothing but the weights is written to disk (owner:
    session consent covers it, child audio retention N days still pending),
    except a persona's voice profile, which is kept in the person's
    flow_progress record for the agent with their mic consent, so it is named
    again after a restart (C10, identity design 12-03).  Never audio;
  * a hint to the model, never a gate: no consent, permission, payment or flow
    move may read a voice letter (hartos-52's review, point 6).
"""
import logging
import threading
import time
from collections import deque
from pathlib import Path
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

SPEAKER_MODEL_ID = 'speaker-campplus-zh-en'
SPEAKER_REPO = 'csukuangfj/speaker-embedding-models'
SPEAKER_FILE = '3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx'
#: The one file trusted, by content: the mirror is one person's account, so the
#: org is NOT put on the hub allowlist (that would trust every repo it ever
#: publishes); this exact file is (hartos-52's review).  sha256 of the copy
#: model setup fetched 19 Nov 2026.  Weights licence: Apache License 2.0 on the
#: weights' own card (ModelScope iic/speech_campplus_sv_zh_en_16k-common_advanced).
SPEAKER_SHA256 = '53cab20ba8f2eb2f6e2d89ecc18e88ef3222169b61b4419cbc13666744a4574b'
SPEAKER_LICENSE = 'apache-2.0'
SAMPLE_RATE = 16000
#: Cosine similarity at or above which two utterances are the same voice.  Not
#: measured on children yet; below it the voice is a new letter, so a doubt
#: reads as "another voice" (hartos-52's review, point c).
SAME_VOICE = 0.6
#: The window the turn reads: who spoke in the last WINDOW_S seconds.
WINDOW_S = 120
MAX_VOICES = 8
MAX_HEARD = 20
#: People remembered at once (the key is the signed-in person, not the device);
#: the one heard longest ago is dropped first, so a long-running node never
#: grows without bound (hartos-52's review, point 4).
MAX_PERSONS = 64
#: A person silent this long starts a fresh set of voices.
IDLE_S = 1800
#: Shorter audio than this carries no usable voiceprint.
MIN_SECONDS = 0.5

_lock = threading.Lock()
_extractor = None
_voices: Dict[str, List[dict]] = {}
_heard: Dict[str, deque] = {}
_last_seen: Dict[str, float] = {}
#: One voice profile per (account, agent, persona) (C9, identity design
#: 12-03): {(person, agent): {persona: {'emb', 'n', 'at'}}}.  Apart from the
#: letters, so neither the IDLE_S wipe nor the MAX_PERSONS eviction touches
#: it.  A profile is bound by sight (C11) and kept on the device (C10).
_profiles: Dict[tuple, Dict[str, dict]] = {}
#: The (person, agent) pairs whose kept profiles have been read from the
#: device into _profiles (C10): once, at the first hear with that agent while
#: the person's mic consent holds.
_loaded: set = set()


def model_dir() -> Path:
    return Path.home() / '.hevolve' / 'models' / 'speaker'


def model_path() -> Path:
    return model_dir() / SPEAKER_FILE


def _build_extractor(path: Path):
    import sherpa_onnx
    config = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
        model=str(path), num_threads=1, provider='cpu')
    if not config.validate():
        raise RuntimeError(f'speaker model config is not valid: {path}')
    return sherpa_onnx.SpeakerEmbeddingExtractor(config)


def _embed_samples(extractor, samples) -> Optional[List[float]]:
    stream = extractor.create_stream()
    stream.accept_waveform(SAMPLE_RATE, samples)
    stream.input_finished()
    if not extractor.is_ready(stream):
        return None
    return list(extractor.compute(stream))


def read_audio(path):
    """16 kHz mono float32 samples of the file, or None.  ``path`` may also
    be the raw PCM16 16 kHz mono bytes of a live mic utterance (the desktop
    stream's final), read in memory so no copy of the voice is written.

    The one reader of a clip for a voice question: any channel count is
    mixed down and any rate goes to 16 kHz.  Public since 12-02 (rv_c3 F6,
    N-R1): Nunba's /voice/diarize counts a clip's voices with it."""
    import numpy as np
    if isinstance(path, (bytes, bytearray)):
        usable = len(path) - len(path) % 2
        return np.frombuffer(bytes(path[:usable]), dtype='<i2').astype('float32') / 32768.0
    import soundfile as sf
    data, rate = sf.read(str(path), dtype='float32', always_2d=True)
    samples = data.mean(axis=1)
    if rate != SAMPLE_RATE and len(samples):
        n = int(round(len(samples) * SAMPLE_RATE / rate))
        samples = np.interp(np.linspace(0, len(samples) - 1, n),
                            np.arange(len(samples)), samples).astype('float32')
    return samples


try:
    from integrations.service_tools.model_orchestrator import ModelLoader as _LoaderBase
except Exception:        # the orchestrator is optional in a bare test import
    _LoaderBase = object


class SpeakerLoader(_LoaderBase):
    """The model-setup loader for model_type 'speaker' (the orchestrator calls
    download / load / validate; see ModelOrchestrator.register_loader)."""

    def is_downloaded(self, entry) -> bool:
        return model_path().is_file() and model_path().stat().st_size > 0

    def download(self, entry) -> bool:
        """Fetch the pinned file.  Trust is the file's content (SPEAKER_SHA256);
        a file whose hash is not the pin, fetched or already on disk, is
        deleted and refused."""
        if self.is_downloaded(entry):
            return self._verified()
        try:
            from huggingface_hub import hf_hub_download
            model_dir().mkdir(parents=True, exist_ok=True)
            hf_hub_download(repo_id=SPEAKER_REPO, filename=SPEAKER_FILE,
                            local_dir=str(model_dir()))
        except Exception:
            logger.warning('voiceprint: fetching %s from %s failed', SPEAKER_FILE,
                           SPEAKER_REPO, exc_info=True)
            return False
        return self._verified()

    def _verified(self) -> bool:
        """True when the file on disk is the pinned one; else it is removed."""
        if not self.is_downloaded(None):
            return False
        import hashlib
        h = hashlib.sha256()
        with open(model_path(), 'rb') as f:
            for block in iter(lambda: f.read(1 << 20), b''):
                h.update(block)
        if h.hexdigest() == SPEAKER_SHA256:
            return True
        logger.warning('voiceprint: %s is not the pinned speaker model (sha256 %s); '
                       'removed and not loaded', model_path(), h.hexdigest())
        try:
            model_path().unlink()
        except OSError:
            logger.warning('voiceprint: the unpinned file could not be removed', exc_info=True)
        return False

    def load(self, entry, run_mode: str = 'cpu') -> bool:
        global _extractor
        if not self.is_downloaded(entry) and not self.download(entry):
            return False
        if not self._verified():
            return False
        try:
            extractor = _build_extractor(model_path())
        except Exception:
            logger.warning('voiceprint: the speaker model did not load', exc_info=True)
            return False
        with _lock:
            _extractor = extractor
        return True

    def unload(self, entry) -> None:
        global _extractor
        with _lock:
            _extractor = None

    def is_loaded(self, entry) -> bool:
        return _extractor is not None

    def validate(self, entry) -> tuple:
        """A fixed one-second tone must give a voiceprint."""
        import numpy as np
        if _extractor is None:
            return (False, 'speaker model not loaded')
        t = np.arange(SAMPLE_RATE, dtype='float32') / SAMPLE_RATE
        emb = _embed_samples(_extractor, (0.1 * np.sin(2 * np.pi * 220 * t)).astype('float32'))
        return (bool(emb), f'voiceprint of {len(emb or [])} values')


def ready() -> bool:
    """True when the speaker model is loaded.  When it is not, model setup is
    asked for it (on need, in the background) and this answers False, so the
    turn goes on with no voice window, as before."""
    if _extractor is not None:
        return True
    try:
        from integrations.service_tools.model_orchestrator import get_orchestrator
        get_orchestrator().ensure_loaded_async('speaker', caller='voiceprint')
    except Exception:
        logger.warning('voiceprint: model setup could not be asked for the speaker model',
                       exc_info=True)
    return False


def _phones_wanted(person) -> bool:
    """phonetic_tool.phones_wanted, read through one guard: a failure means
    no phones, never a failed hear."""
    try:
        from integrations.service_tools.phonetic_tool import phones_wanted
        return phones_wanted(person)
    except Exception:
        logger.warning('voiceprint: could not tell whether phones are wanted',
                       exc_info=True)
        return False


def _cosine(a, b) -> float:
    import numpy as np
    a, b = np.asarray(a, dtype='float32'), np.asarray(b, dtype='float32')
    d = float(np.linalg.norm(a) * np.linalg.norm(b))
    return float(a @ b / d) if d else 0.0


def _consented(person) -> bool:
    """The person's mic consent, the one check the mic path uses
    (whisper_tool._mic_learning_consented, without filing an ask).  Any
    failure is a no, as that check fails closed."""
    try:
        from integrations.service_tools.whisper_tool import _mic_learning_consented
        return bool(_mic_learning_consented(person, ask=False))
    except Exception:
        logger.warning('voiceprint: the mic consent could not be read', exc_info=True)
        return False


def _load(person, agent) -> None:
    """Read the persona profiles ``person``'s flow_progress record keeps for
    ``agent`` into _profiles, once (C10).  A profile already in memory stays
    as it is: it is the newer.  A failed read is logged and tried again at
    the next hear."""
    try:
        from core.flow_progress import sight_personas, voices
        # A profile kept under an agent's only persona is not read
        # (sight_personas): it stays on the device as it is and names nothing.
        kept = voices(person, agent, [p['name'] for p in sight_personas(agent)])
    except Exception:
        logger.warning('voiceprint: the kept voice profiles could not be read', exc_info=True)
        return
    with _lock:
        profiles = _profiles.setdefault((person, str(agent)), {})
        for persona, profile in kept.items():
            profiles.setdefault(persona, profile)
        _loaded.add((person, str(agent)))


def _keep(person, agent, persona) -> None:
    """Save ``persona``'s profile for ``agent``, as it stands now, in
    ``person``'s flow_progress record (C10): its mean voiceprint, count and
    time, never audio.  flow_progress.set_voice refuses a name that is not
    one of the agent's personas.  A failed save is logged; the profile stays
    in memory."""
    with _lock:
        profile = (_profiles.get((person, str(agent))) or {}).get(persona)
        kept = (None if profile is None else
                {'emb': list(profile['emb']), 'n': profile['n'], 'at': profile['at']})
    if kept is None:
        return
    try:
        from core.flow_progress import set_voice, sight_personas
        set_voice(person, agent, persona, kept, [p['name'] for p in sight_personas(agent)])
    except Exception:
        logger.warning('voiceprint: the voice profile of %s was not kept', persona, exc_info=True)


def bound(person, agent) -> set:
    """The personas of ``agent`` that ``person``'s device holds a voice
    profile for (C9, read from the device by C10)."""
    with _lock:
        return set(_profiles.get((person, str(agent))) or {})


def bind(person: str, agent, persona: str, voiced) -> bool:
    """The first voice profile of ``agent``'s ``persona`` on ``person``'s
    device, from ``voiced``: the PCM16 of the speech NeMo labelled in one
    final (C8), when the camera saw that persona talking in it (C11, identity
    design 12-03; ResonanceIdentifier.bind_by_sight is the one caller).  One
    off (owner 12-03): a persona that has a profile is never bound again; it
    only grows as hear matches it.  Kept on the device as hear keeps a grown
    one (C10), with the person's mic consent.  True when bound."""
    if not person or not agent or not persona or not ready():
        return False
    try:
        samples = read_audio(voiced)
    except Exception:
        logger.warning('voiceprint: the audio to bind could not be read', exc_info=True)
        return False
    if samples is None or len(samples) < MIN_SECONDS * SAMPLE_RATE:
        return False
    try:
        emb = _embed_samples(_extractor, samples)
    except Exception:
        logger.warning('voiceprint: no voiceprint to bind', exc_info=True)
        return False
    if not emb:
        return False
    with _lock:
        profiles = _profiles.setdefault((person, str(agent)), {})
        if persona in profiles:
            return False
        profiles[persona] = {'emb': list(emb), 'n': 1, 'at': time.time()}
    if _consented(person):
        _keep(person, agent, persona)
    return True


def _embedded(samples):
    """CAM++'s voiceprint of ``samples`` (SAMPLE_RATE mono floats), its use
    stamped on the speaker model's lifecycle record (review of 5ecf725e8:
    nothing stamped use, so it read as idle); None when it gives none or
    fails.  _hear's one embed."""
    try:
        emb = _embed_samples(_extractor, samples)
    except Exception:
        logger.warning('voiceprint: no voiceprint for this audio', exc_info=True)
        return None
    if emb:
        try:
            from integrations.service_tools.model_lifecycle import (
                get_model_lifecycle_manager)
            get_model_lifecycle_manager().notify_access(SPEAKER_MODEL_ID)
        except Exception:
            logger.debug('voiceprint: the use was not stamped', exc_info=True)
    return emb or None


def _best_persona(person, agent, emb):
    """The persona of ``agent`` whose profile on ``person``'s device is
    nearest ``emb``, and its score; (None, -1.0) with none.  Under _lock."""
    named, named_score = None, -1.0
    for persona, profile in (_profiles.get((person, str(agent))) or {}).items():
        s = _cosine(emb, profile['emb'])
        if s > named_score:
            named, named_score = persona, s
    return named, named_score


def hear(person: str, audio_path, words: str = '', voiced=None,
         agent=None) -> Optional[dict]:
    """Which voice said ``words`` in ``audio_path`` on ``person``'s device
    (_hear), with ``agent``'s persona profiles kept on the device (C10,
    identity design 12-03; owner 12-03: "save and reuse aacross app
    rstarts").

    The first hear with an agent reads the profiles the person's
    flow_progress record keeps for it (_load); after a hear names a voice by
    a persona, that profile, grown, is saved back (_keep).  Both run on this
    thread, outside the lock.  One rule for every persona: the consent the
    mic path uses (_consented).  Without it nothing is read or written, and
    the profiles live in memory only, as before C10."""
    if not person or not agent:
        return _hear(person, audio_path, words, voiced, agent)
    consented = None
    if (person, str(agent)) not in _loaded:
        consented = _consented(person)
        if consented:
            _load(person, agent)
    told = _hear(person, audio_path, words, voiced, agent)
    if told and told.get('persona'):
        if consented is None:
            consented = _consented(person)
        if consented:
            _keep(person, agent, told['voice'])
    return told


def _hear(person: str, audio_path, words: str = '', voiced=None,
          agent=None) -> Optional[dict]:
    """Which voice said ``words`` in ``audio_path`` on ``person``'s device:
    {'voice': 'A', 'score': 0.83, 'new': False}, or None (no voice placed: no
    model yet, audio too short or unreadable, no person).  ``score`` is the
    match against the nearest voice already known, also for a voice that is
    new (then it is under SAME_VOICE); None only when none was known.  For a person whose
    current agent works on speech, while the phonetic model is loaded, the
    line also keeps the sounds heard (phonetic_tool.phones).  Memory only.

    ``voiced``: the PCM16 of the speech NeMo labelled in the audio (an open
    mic's final; C8, identity design 12-03).  Given, the voiceprint is taken
    from it alone, never from the room around it, while the phones still
    hear the whole audio; b'' (no labelled speech) gives no voiceprint.
    None: the whole audio, as the phone's clip and a final with no labels
    are heard.

    ``agent``: the prompt_id of the agent the person's own latest turn was
    with (ResonanceIdentifier.hear_voice reads it; S0), or None.  With it,
    the agent's persona profiles (_profiles) are matched first: a voice at
    or above SAME_VOICE to one is named by the persona, {'voice': 'Child',
    'persona': True, ...}, and that profile's mean grows (C9).  A line with
    no words that holds labelled speech is heard for a stream with an agent
    even with no sounds: its voice's profile grows from vocal sound with or
    without words (owner 11-30).

    The sounds are heard first.  When the speaker part cannot place the voice
    (its model not loaded, a clip under MIN_SECONDS, no voiceprint), they
    still reach the window on a line marked '?', and this returns None as it
    did: a short child sound or a missing speaker model never hides them
    (design asr_nothing_missed v3, B2).  A line with no words is kept only
    when there are sounds, and it never moves a voiceprint: it may name a
    voice already known, never adds or averages into one, so noise the word
    model dropped cannot show up as a second speaker (B1, B4)."""
    if not person:
        return None
    speaker = ready()
    if not speaker and not _phones_wanted(person):
        return None
    try:
        samples = read_audio(audio_path)
    except Exception:
        logger.warning('voiceprint: the audio could not be read', exc_info=True)
        return None
    if samples is None:
        return None
    # The sounds this voice made, for a person whose current agent works on
    # speech, while the phonetic model is loaded.  A hint like the letter: a
    # failure leaves the letter without them.
    try:
        from integrations.service_tools.phonetic_tool import phones
        said = phones(person, samples)
    except Exception:
        logger.warning('voiceprint: no phones for this audio', exc_info=True)
        said = ''
    words = str(words or '')
    spoken = bool(words.strip())
    if not spoken and not said and not (voiced and agent):
        return None
    # The voiceprint's audio: the labelled speech when the caller has it.
    voice = samples if voiced is None else read_audio(voiced)
    emb = None
    if speaker and len(voice) >= MIN_SECONDS * SAMPLE_RATE:
        emb = _embedded(voice)
    if not emb and not said:
        return None
    now = time.time()
    with _lock:
        if now - _last_seen.get(person, now) > IDLE_S:
            _voices.pop(person, None)
            _heard.pop(person, None)
        _last_seen[person] = now
        while len(_last_seen) > MAX_PERSONS:
            oldest = min(_last_seen, key=_last_seen.get)
            for store in (_voices, _heard, _last_seen):
                store.pop(oldest, None)
        if emb and agent:
            # C9: the agent's persona profiles first.  The best at or above
            # SAME_VOICE names the voice by its persona and its mean grows as
            # a letter's does, words or not; no letter is added or moved.
            profiles = _profiles.get((person, str(agent))) or {}
            named, named_score = _best_persona(person, agent, emb)
            if named is not None and named_score >= SAME_VOICE:
                profile = profiles[named]
                n = profile['n']
                profile['emb'] = [(x * n + y) / (n + 1) for x, y in zip(profile['emb'], emb)]
                profile['n'] = n + 1
                profile['at'] = now
                if spoken or said:
                    heard = _heard.setdefault(person, deque(maxlen=MAX_HEARD))
                    heard.append((now, named, round(named_score, 2), words[:200], said, True))
                return {'voice': named, 'persona': True, 'score': round(named_score, 2),
                        'new': False}
        voices = _voices.setdefault(person, [])
        best, best_score = None, -1.0
        for v in (voices if emb else ()):
            s = _cosine(emb, v['emb'])
            if s > best_score:
                best, best_score = v, s
        new = best is None or best_score < SAME_VOICE
        # The score against the nearest voice already known, read before a
        # new voice takes ``best``: None only when no voice was known.
        nearest = round(best_score, 2) if best is not None else None
        if not emb or (not spoken and new):
            # The voice is not placed: sounds with no voiceprint, or a line
            # with no words that matches no known voice.  Its sounds are kept
            # under '?', no voice is added (B2, B4).
            if said:
                heard = _heard.setdefault(person, deque(maxlen=MAX_HEARD))
                heard.append((now, '?', 0.0, words[:200], said))
            return None
        if not spoken:
            # A line with no words names the known voice it matches and moves
            # nothing: no averaging, no clock (B4).  Kept only with sounds.
            if said:
                heard = _heard.setdefault(person, deque(maxlen=MAX_HEARD))
                heard.append((now, best['letter'], round(best_score, 2), '', said))
            return {'voice': best['letter'], 'score': round(best_score, 2), 'new': False}
        if new:
            # A ninth voice drops the one heard longest ago and frees its
            # letter, so the 2-minute window can rarely show two voices under
            # one letter.
            if len(voices) >= MAX_VOICES:
                voices.sort(key=lambda v: v['last'])
                voices.pop(0)
            used = {v['letter'] for v in voices}
            letter = next(c for c in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ' if c not in used)
            best = {'letter': letter, 'emb': emb, 'n': 1, 'last': now}
            voices.append(best)
        else:
            n = best['n']
            best['emb'] = [(x * n + y) / (n + 1) for x, y in zip(best['emb'], emb)]
            best['n'] = n + 1
            best['last'] = now
        heard = _heard.setdefault(person, deque(maxlen=MAX_HEARD))
        heard.append((now, best['letter'], round(best_score if not new else 1.0, 2),
                      str(words or '')[:200], said))
    return {'voice': best['letter'], 'score': nearest, 'new': new}


class _Unsent(tuple):
    """A _heard row of words the microphone heard that were not sent as the
    person's message (heard_unsent).  It has the five fields of any row, so
    whatever reads a row reads it as one; it is told apart by its type, never
    by a field (a sixth field means a persona)."""
    __slots__ = ()


def heard_unsent(person: str, words: str) -> None:
    """Keep ``words`` in ``person``'s voice window as heard and not sent: the
    words an open mic's final decoded and did not send as the person's
    message (whisper_tool._speech_or_not; owner 2026-12-17: the room is
    transcribed word for word; owner 2026-12-07: other speech is kept as
    context).  One line a final, always '?': nothing here knows who spoke or
    who was spoken to.

    Its own writer, apart from hear(), which returns before any row when it
    has no speaker model and no phones.  No audio is read and no voiceprint
    taken, no voice is added or moved, and the person's clock (_last_seen)
    stays where it is, so these lines never keep a set of voices alive.
    Memory only, in the same rows as the voices: a room that talks on can
    push placed lines out of them (MAX_HEARD).

    hear() ages out only the people it has placed a voice for (_last_seen),
    and these lines never put anyone there.  So this writer clears, as it
    writes, the lines of anyone hear() never saw whose newest line the
    window no longer reads (WINDOW_S): nothing a reader could still be
    given, and the store does not grow with every name that passes."""
    words = str(words or '').strip()
    if not person or not words:
        return
    now = time.time()
    with _lock:
        for other in [p for p, rows in _heard.items()
                      if p not in _last_seen and (not rows or now - rows[-1][0] > WINDOW_S)]:
            del _heard[other]
        _heard.setdefault(person, deque(maxlen=MAX_HEARD)).append(
            _Unsent((now, '?', 0.0, words, '')))


#: Says what the lines are and no more.  Live 2026-11-28 12:37 the header
#: read "Voices heard on this person's account ... work out who each voice is
#: from the conversation": an order inside the person's turn, which the local
#: 4B carried out and reported back ("voice B spoke twice ... at 12:35:07",
#: "the user ID associated with this account").
VOICE_WINDOW_HEADER = ("The app's record of who spoke near this device in the last 2 "
                       "minutes, oldest first (the same letter is the same voice). It is "
                       "not a message from the person:")
VOICE_WINDOW_PHONES = ("The sounds in [brackets] are what the phonetic model heard, in eSpeak "
                       "IPA for any language: one space between sounds and no breaks between "
                       "words; a digit after a vowel is its tone.")
VOICE_WINDOW_UNPLACED = ("A line marked ? means the app could not tell whose voice or "
                         "sound it was; it may be the person, someone else, or a noise, "
                         "and a noise can carry sounds in [brackets] too.")
#: A fact about the lines heard_unsent wrote, never an order to the reader.
#: It names them by having no sounds: a speech agent's reader also gets the
#: '?' lines hear() wrote for a voice it could not place, which hold words
#: that WERE sent and always carry their sounds (rv_heardctx_code 1).
VOICE_WINDOW_UNSENT = ("A ? line with no sounds in [brackets] holds words the microphone "
                       "heard that were not sent to you as the person's message.")


def voice_window(person: str, phones: bool = False) -> str:
    """The person's voice window for their turn, or '' (nothing heard).  With
    ``phones``, each line also carries the sounds the phonetic model heard,
    for an agent that works on speech (reuse_recipe._reuse_voice_window).

    The window is given when it tells the reader something: more than one
    voice spoke in it (so the letters tell them apart), or a line carries
    sounds.  One voice with no sounds is the person and their words, which
    the turn already holds: on 2026-11-28 12:37 that window was two lines of
    voice B saying "Yeah", and the agent read them out.  The voices are
    counted in THIS window, not among all the device remembers: that day an
    earlier voice A was still remembered, so a count of known voices would
    have given the same two lines (review of 95339d8ff).  What that costs: a
    window in which only the second known voice spoke no longer says "this
    is the other voice now".
    Lines keep their order and carry no clock time: nothing reads the time,
    and it is one more thing to recite.

    Words that were heard and not sent as the person's message
    (heard_unsent) are always given, to either reader, on '?' lines: the
    turn does not hold them.  They are counted as no voice, and the other
    lines beside them are given or held back by the rule above, as if they
    were not there.  A window with none of them reads as it always did."""
    now = time.time()
    with _lock:
        rows = [r for r in (_heard.get(person) or ()) if now - r[0] <= WINDOW_S]
    unsent = [r for r in rows if isinstance(r, _Unsent)]
    rows = [r for r in rows if not isinstance(r, _Unsent)]
    if not phones:
        # A reader without sounds (the open-mic judge) sees only lines with
        # words from a placed voice: a line kept for its sounds alone says
        # nothing to it, and a '?' must not read as another speaker (v3, B4).
        rows = [r for r in rows if r[1] != '?' and str(r[3]).strip()]
    if (len({row[1] for row in rows}) < 2
            and not (phones and any(row[4] for row in rows))):
        rows = []
    if unsent:
        rows = sorted(rows + unsent, key=lambda row: row[0])
    if not rows:
        return ''
    # A voice that matched one of the agent's personas is named by it (C9);
    # its row carries a sixth field.
    lines = [(who if persona else f"voice {who}") + f": \"{words}\""
             + (f" [{said}]" if phones and said else '')
             for _at, who, _score, words, said, *persona in rows]
    header = VOICE_WINDOW_HEADER
    if phones and any(row[4] for row in rows):
        header += '\n' + VOICE_WINDOW_PHONES
    if unsent or (phones and any(row[1] == '?' for row in rows)):
        header += '\n' + VOICE_WINDOW_UNPLACED
    if unsent:
        header += '\n' + VOICE_WINDOW_UNSENT
    return header + '\n' + '\n'.join(lines)


def forget(person: str) -> None:
    """Drop everything heard on this person's device (tests, sign-out)."""
    with _lock:
        _voices.pop(person, None)
        _heard.pop(person, None)
        _last_seen.pop(person, None)
