"""Speech or not, for the words Whisper writes that NeMo's labels leave
undecided (C13, identity design 12-03, review F6).

Owner 12-03, on such words: "based on cross modal confidence in realtime ...
we can do adaptive confidence tuning realtime".  The review ruled a learner
built in HARTOS a parallel path (F6; hartos-91 11-27; owner 11-27: such
learners "shd be part of hevolveai"), so nothing is learned in this file.  It
holds ONE of HevolveAI's RealityDiscriminator (C303: an online
real-versus-generated scorer, numpy only) for this device, imported through
the one loader, security.native_hive_loader.try_import_hevolveai (the armor
hook first, then the plain package).

A word is described by what Whisper's one decode already says of it
(SIGNALS): its own probability, and its segment's no-speech probability and
average log probability (KEPT_WORDS rows [start, end, word, probability,
no_speech_prob, avg_logprob]).  REAL is speech; GENERATED is text Whisper
wrote where nobody spoke.  Nothing about where NeMo placed speech is a
signal: NeMo is a teacher, and a teacher's own verdict as a feature would
be learned back as a rule.

The discriminator's two rules hold as it states them: a word is scored
BEFORE anything teaches it, and only trusted evidence teaches.  The teachers
(whisper_tool._speech_or_not and _taught_by_sight):
  * NeMo's verdict on every final: a word in labelled speech is REAL, a word
    in audio the labels settled as silent, with no speech near, is GENERATED;
  * the camera, where an agent already has it on: one of the agent's personas
    seen talking over a word NeMo left undecided is REAL, someone seen and
    nobody talking is GENERATED (ResonanceIdentifier.talking_by_sight).
Its own reading never teaches it.

Only the words NeMo leaves undecided are judged: a word near labelled speech
but not in it, or in audio too few label windows have answered over yet.
A word is dropped when the reading says generated (log-odds under 0; a tie
keeps, owner 11-30).  With no reading it is kept, as today: the module
cannot be imported, a class has fewer samples than it needs (ready()), the
word has no Whisper signals, or the import is still running.  So a fresh
install, or a build without the module, behaves exactly as before C13.

Its state is the device's, kept the way HevolveAI's learner checkpoint keeps
its discriminators (state_dict under 'reality_discriminators', restored by
RealityDiscriminator(dim) and load_state_dict), in one JSON file in the data
directory, written atomically.  It holds class statistics of three numbers,
never audio or words.
"""

import logging
import math
import os
import threading

logger = logging.getLogger(__name__)

#: Where HevolveAI keeps it.
DISCRIMINATOR_MODULE = 'hevolveai.embodied_ai.learning.reality_discriminator'

#: What a word is scored by, in this order: KEPT_WORDS row fields 3, 4 and 5.
SIGNALS = ('word_probability', 'no_speech_prob', 'avg_logprob')

#: Its key under 'reality_discriminators', as the learner keys one per kind.
STATE_KEY = 'speech'

#: The device's file, in the data directory.
STATE_FILE = 'speech_confidence.json'

REAL, GENERATED = 'real', 'generated'

_lock = threading.Lock()          # the discriminator's statistics
_import_lock = threading.Lock()   # the one import
_held = None                      # the device's RealityDiscriminator, once made
_labels = None                    # its own (REAL, GENERATED) labels
_tried = False                    # the import ran (one WARNING when it failed)


def state_path() -> str:
    """The device's file, in the data directory (core.platform_paths)."""
    from core.platform_paths import get_data_dir
    return os.path.join(get_data_dir(), STATE_FILE)


def _why_not() -> str:
    """Which loader path failed, for the one warning: whether the armor hook
    was installed, and whether the plain hevolveai package loaded (and from
    where) without this module."""
    try:
        from security import native_hive_loader as loader
    except Exception as e:
        return 'the loader itself could not be imported (%s)' % e
    armor = ('the armor hook is installed' if getattr(loader, '_armor_install_ok', False)
             else 'no armor hook (no armored bundle or no key)')
    package = getattr(loader, '_cython_module', None)
    if package is None:
        return '%s, and the plain hevolveai package did not load' % armor
    return '%s; hevolveai loaded (%s, from %s) without this module' % (
        armor, getattr(loader, '_load_method', None) or 'unknown',
        getattr(package, '__file__', None) or '<armored>')


def _load():
    """Import HevolveAI's RealityDiscriminator and make the device's, its
    state restored from the device.  Runs once per process; a failed import
    is said in ONE WARNING naming the loader path, and words are then kept
    as today for the life of the process."""
    global _held, _labels, _tried
    with _import_lock:
        if _tried:
            return
        try:
            from security.native_hive_loader import try_import_hevolveai
            module = try_import_hevolveai(DISCRIMINATOR_MODULE)
        except Exception as e:
            logger.debug('speech or not: the loader raised: %s', e)
            module = None
        cls = getattr(module, 'RealityDiscriminator', None) if module is not None else None
        if cls is None:
            logger.warning(
                "speech or not: HevolveAI's RealityDiscriminator (%s) cannot be imported "
                "through try_import_hevolveai: %s. Words Whisper writes that NeMo's labels "
                "leave undecided are kept, as before C13", DISCRIMINATOR_MODULE, _why_not())
            _tried = True
            return
        real = getattr(module, 'REAL', REAL)
        generated = getattr(module, 'GENERATED', GENERATED)
        held = cls(dim=len(SIGNALS))
        path = state_path()
        try:
            if os.path.isfile(path):
                import json
                with open(path, 'r', encoding='utf-8') as f:
                    saved = (json.load(f).get('reality_discriminators') or {}).get(STATE_KEY)
                if saved:
                    held.load_state_dict(saved)
                    logger.info('speech or not: restored from %s (real %d, generated %d)',
                                path, held.count(real), held.count(generated))
        except Exception:
            # A file that cannot be read starts the device afresh: no reading
            # keeps every undecided word until both classes hold enough again.
            logger.warning('speech or not: the saved state at %s was not restored', path,
                           exc_info=True)
            held = cls(dim=len(SIGNALS))
        with _lock:
            _held, _labels = held, (real, generated)
        _tried = True


def _discriminator():
    """The device's RealityDiscriminator, or None: not importable, or its
    import still running.  Never waits on the import: the first caller
    starts it on its own thread, and a final in the meantime goes as today."""
    if _held is not None or _tried:
        return _held
    if not _import_lock.locked():
        threading.Thread(target=_load, name='speech-confidence-load', daemon=True).start()
    return None


def signals(row):
    """SIGNALS for one KEPT_WORDS ``row`` [start, end, word, probability,
    no_speech_prob, avg_logprob], or None when the row carries none (an engine
    or a worker that gives only times) or one is not a finite number: no
    reading, nothing taught."""
    if row is None or len(row) < 3 + len(SIGNALS):
        return None
    try:
        x = [float(v) for v in row[3:3 + len(SIGNALS)]]
    except (TypeError, ValueError):
        return None
    return x if all(math.isfinite(v) for v in x) else None


def judge(x):
    """Whether the undecided word described by ``x`` (signals) is speech, as
    the device's discriminator reads it now, before anything teaches it:
    True (log-odds at or over 0: a tie keeps), False (under 0), or None (no
    reading: no discriminator, not ready, or no signals), which keeps it."""
    if x is None:
        return None
    held = _discriminator()
    if held is None:
        return None
    with _lock:
        reading = held.score(x)
    if reading is None:
        return None
    return reading['log_odds'] >= 0


def teach(lessons) -> int:
    """Teach the device's discriminator the words a trusted source vouched
    for: ``lessons`` is [(signals, 'real' | 'generated'), ...].  Each is
    observed (scored, then learned).  Words with no signals are skipped.  The
    state is saved when anything was learned.  How many were learned."""
    held = _discriminator()
    if held is None:
        return 0
    learned = 0
    with _lock:
        real, generated = _labels
        for x, taught in lessons:
            if x is None:
                continue
            try:
                held.observe(x, real if taught == REAL else generated)
            except ValueError:
                logger.warning('speech or not: a word with unusable signals did not teach',
                               exc_info=True)
                continue
            learned += 1
    if learned:
        save()
    return learned


def state() -> str:
    """For the per-final log line: 'none' (no discriminator), 'learning'
    (a class has fewer samples than it needs) or 'ready'."""
    held = _held
    if held is None:
        return 'none'
    with _lock:
        return 'ready' if held.ready() else 'learning'


def save() -> None:
    """Keep the device's state, as the learner checkpoint keeps it, in
    state_path(), written atomically.  A failed write is logged and the
    state stays in memory."""
    held = _held
    if held is None:
        return
    with _lock:
        kept = held.state_dict()
    try:
        from core.file_cache import atomic_json_write
        atomic_json_write(state_path(), {'reality_discriminators': {STATE_KEY: kept}})
    except Exception:
        logger.warning('speech or not: the state was not kept', exc_info=True)
