"""core.user_lang — canonical read/write for the user's preferred language.

Before this module existed, the preferred-language signal leaked across
five unsynchronised readers:
  1. llama_config._read_preferred_lang()        (boot: reads JSON file)
  2. /chat request body data.get('preferred_lang')   (per-turn override)
  3. HART_USER_LANGUAGE env var                 (headless/CI override)
  4. hart_onboarding.get_onboarding_identity()  (first-run onboarding)
  5. user_context.py cloud profile               (cross-device sync)

And a single writer (hart_intelligence_entry._persist_language) with
three buggy guards that caused "hart_language.json stuck at first value
ever written" (see commit ef674b7).

This module owns BOTH sides:

  get_preferred_lang(request_override=None, *, user_id=None, prompt_id=None) -> str
      Narrowest scope first, like a CSS cascade (owner 2026-12-06, #348):
      the person in the agent > request > hart_language.json > env >
      node_identity > 'en'.  The file read is cached by mtime.

  set_preferred_lang(lang, *, user_id=None, prompt_id=None, if_unset=False,
                     from_client=False) -> bool
      With both ids: the person's store for that agent, and the device
      only when it has no language yet.  Without: the device, atomic
      tmp+os.replace+fsync; with ``if_unset`` only when it has none.
      ``from_client`` (a client's saved language): only when it has none,
      marked so speech is not heard in it.
      Idempotent (skips write if current value matches).

  on_lang_change(callback) -> None
      Subscribe to transition events.  Callback receives (old, new).
      Fires in a daemon thread so /chat hot path isn't stalled.

The intent each of the 5 sources served is preserved:
  - Request override  → honored by `request_override` param.
  - File (boot)       → is the persisted value; read by this module.
  - Env override      → headless deployments; still respected.
  - node_identity     → read once at onboarding; written into the file.
  - Cloud profile     → still read by user_context.py for LLM prompt
                        string (cross-device), unchanged.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from typing import Callable, List, Optional

from core.constants import SUPPORTED_LANG_DICT
from core.platform_paths import get_db_path, legacy_documents_db_path

logger = logging.getLogger(__name__)


# <data root>/data/hart_language.json.  On Windows that is the same
# ~/Documents/Nunba/data file as before; on macOS / Linux it now follows the
# data root like every other file (it used to be the one file left in
# ~/Documents/Nunba there; _adopt_legacy_file carries a saved preference
# over), and under pytest it is a temp file.
_HART_LANG_PATH = get_db_path('hart_language.json')

# Where the file lived before 8bbe771c4 routed it through the data root
# (~/Documents/Nunba/data on every OS).  Read once, copied, never changed.
_LEGACY_LANG_PATH = legacy_documents_db_path('hart_language.json')
_legacy_checked = False
_legacy_lock = threading.Lock()


def _names_a_supported_language(data) -> bool:
    lang = data.get('language') if isinstance(data, dict) else None
    return bool(lang) and isinstance(lang, str) and lang[:2] in SUPPORTED_LANG_DICT


def _adopt_legacy_file() -> None:
    """One-time, non-destructive carry-over of a preference saved at the old
    place, through the shared core.file_cache.adopt_legacy_json_once (the
    admin config's pattern): the old file is never changed or deleted, a
    file already at the new path is never overwritten, an old file that
    does not parse or names no supported language is left, not copied, and
    once the new path is in use a marker (hart_language.migrated.json) keeps
    it that way, so deleting hart_language.json and restarting does not
    bring the old preference back.  Asked once per process, on the first
    read (the /chat hot path), whether or not the new file exists: that is
    what marks an install that moved before the marker did.  On Windows the
    two paths are the same file and it does nothing."""
    global _legacy_checked
    with _legacy_lock:
        if _legacy_checked:
            return
        _legacy_checked = True
        from core.file_cache import adopt_legacy_json_once
        adopt_legacy_json_once(_HART_LANG_PATH, _LEGACY_LANG_PATH,
                               what='Language preference',
                               accept=_names_a_supported_language, indent=None)


# ── Read-side cache (mtime-invalidated) ─────────────────────────────

# 'from_client': the file's value came from a client's turn (set_preferred_lang
# from_client), read with the value; _global_lang(chosen=True) skips it.
_cache: dict = {'value': None, 'mtime': 0, 'from_client': False}
_cache_lock = threading.Lock()


def _load_from_file() -> Optional[str]:
    """Read `hart_language.json` with mtime caching.  Returns None if
    file missing / unreadable / invalid — callers fall back to env or
    default.  The first read in a process settles the pre-move file
    (_adopt_legacy_file): copied if the new one is missing, marked if not."""
    if not _legacy_checked:
        _adopt_legacy_file()
    try:
        st = os.stat(_HART_LANG_PATH)
    except OSError:
        return None
    with _cache_lock:
        if _cache['value'] is not None and _cache['mtime'] == st.st_mtime_ns:
            return _cache['value']
    try:
        with open(_HART_LANG_PATH, encoding='utf-8') as f:
            data = json.load(f) or {}
        lang = data.get('language')
        if not lang or lang[:2] not in SUPPORTED_LANG_DICT:
            return None
        with _cache_lock:
            _cache['value'] = lang
            _cache['mtime'] = st.st_mtime_ns
            _cache['from_client'] = data.get('from_client') is True
        return lang
    except Exception:
        return None


def _load_from_env() -> Optional[str]:
    v = os.environ.get('HART_USER_LANGUAGE', '').strip()
    if v and v[:2] in SUPPORTED_LANG_DICT:
        return v
    return None


def _load_from_node_identity() -> Optional[str]:
    """Last-resort read of the onboarding-time language choice.
    Best-effort — returns None on any import/file failure rather than
    exploding a chat request."""
    try:
        from hartos.hart_onboarding import get_onboarding_identity
        v = (get_onboarding_identity() or {}).get('language', '')
        if v and v[:2] in SUPPORTED_LANG_DICT:
            return v
    except Exception:
        pass
    return None


def _global_lang(*, chosen: bool = False) -> Optional[str]:
    """The device's language: hart_language.json, then HART_USER_LANGUAGE,
    then the onboarding answer, the order get_preferred_lang reads them in.
    None when none of the three holds one: only then is the device's
    language unset (review of #348, F1).

    ``chosen``: only a language chosen on purpose.  A file value a client's
    turn filled in (set_preferred_lang from_client) is skipped; the
    environment and the onboarding answer still count (owner 2026-12-08
    ~20:05 IST, "browser language isn't a speech pref"; stt_languages)."""
    lang = _load_from_file()
    if chosen and lang is not None:
        with _cache_lock:
            if _cache.get('value') == lang and _cache.get('from_client') is True:
                lang = None
    return lang or _load_from_env() or _load_from_node_identity()


def _person_lang(user_id, prompt_id) -> Optional[str]:
    """The language chosen for this person in this agent: `preferred_language`
    as the agent reads this person's memory (core.agent_tools.memory_view:
    their own store for it, person_store_for, over the agent's store, which
    a creator's for_everyone save and anything saved before the per-person
    ruling live in), the narrowest scope (#348).  Their own value wins.
    Only that key: a language being learned, or a home language saved
    earlier, is not the reply language (review of #348, F2); stt_languages
    still hears them all.  None without both ids, without a value that
    names a language, or when the stores cannot be read (logged)."""
    if not (user_id and prompt_id):
        return None
    try:
        from core.agent_tools import memory_view, person_store_for
        from core.cache_loaders import load_agent_data
        own_key = person_store_for(user_id, prompt_id)
        stores = {prompt_id: load_agent_data(prompt_id) or {},
                  own_key: load_agent_data(own_key) or {}}
        value = memory_view(stores, prompt_id, f'{user_id}_{prompt_id}').get(
            'preferred_language')
    except Exception:
        logger.warning("The language chosen for this person in this agent could not be "
                       "read; the wider scopes apply", exc_info=True)
        return None
    # language_codes gives base codes, so each is looked up whole: a
    # two-letter prefix test drops 'doi', 'mni', 'mai' and 'brx' (review of
    # #348, F-F).
    codes = [code for code in language_codes(value) if code in SUPPORTED_LANG_DICT]
    return codes[0] if codes else None


def get_preferred_lang(request_override: Optional[str] = None, *,
                       user_id=None, prompt_id=None) -> str:
    """Resolve the user's preferred language, narrowest scope first, like a
    CSS cascade (owner 2026-12-06, #348).

    Precedence (first match wins):
      1. The person in this agent: `preferred_language` in their store for
         ``prompt_id`` (_person_lang), when both ids are given.
      2. `request_override`: the language the client sends with the turn
         (/chat passes `data.get('preferred_lang')`).  It is the client's
         own language, so a choice made for this person in this agent
         outranks it (review of #348, F3).
      3. `hart_language.json` on disk — persisted across boots.
      4. `HART_USER_LANGUAGE` env var — headless / CI override.
      5. hart_onboarding node identity — first-run onboarding answer.
      6. Hard default `'en'`.

    Never raises — always returns a valid ISO 639-1 from
    SUPPORTED_LANG_DICT.
    """
    v = _person_lang(user_id, prompt_id)
    if v:
        return v
    if request_override:
        code = request_override[:2] if len(request_override) >= 2 else request_override
        if code in SUPPORTED_LANG_DICT:
            return request_override
    return _global_lang() or 'en'


# ── The languages speech is heard in ────────────────────────────────

def _is_language_key(key) -> bool:
    """A key an agent saved a language under: its name says so (the speech
    agent's home_language, a preferred_language, a learning_language, a
    target_lang).  The agent chooses the name (owner 2026-12-05 ~14:30 IST:
    "agents shd have control over this"); the value must still name a
    language (language_codes) to count."""
    return isinstance(key, str) and 'lang' in key.lower()


def _agent_set_languages(store) -> List[str]:
    """Every language this person's agent saved for them, in the store's
    order and once each: under a key whose name says language, at the top of
    the store or one level inside a saved object (the speech agent saved
    {"child_name": ..., "home_language": "Tamil"} as one value)."""
    codes: List[str] = []
    if not isinstance(store, dict):
        return codes
    for key, value in store.items():
        if _is_language_key(key):
            found = language_codes(list(value.values()) if isinstance(value, dict) else value)
        elif isinstance(value, dict):
            found = [code for inner_key, inner in value.items() if _is_language_key(inner_key)
                     for code in language_codes(inner)]
        else:
            continue
        for code in found:
            if code not in codes:
                codes.append(code)
    return codes


def _agent_stated_languages(prompt_id) -> List[str]:
    """The languages the agent's own definition states (owner 2026-12-08 ~20:05
    IST, "an agent's stated language counts"; Rumi: "a warm, Tamil-speaking
    companion"): a key that says language, read as saved answers are
    (_agent_set_languages), then the language names in what it says it is: its
    goal, its personality's identity and its personas' descriptions, not its
    flows (its tasks).  The text is split on white space and each piece is
    looked up as a name only: a code is an English word too ('hi', 'it', 'or',
    'my'), also before a hyphen ('hi-five')."""
    from core.cache_loaders import load_agent_config
    config = load_agent_config(prompt_id) if prompt_id else None
    if not isinstance(config, dict):
        return []
    personality, personas = config.get('personality'), config.get('personas')
    texts = [config.get('goal'), personality.get('identity') if isinstance(personality, dict) else None]
    texts += [p.get('description') for p in personas if isinstance(p, dict)] if isinstance(personas, list) else []
    code_keys = {key.lower() for key in SUPPORTED_LANG_DICT} | {key.split('-', 1)[0].lower() for key in SUPPORTED_LANG_DICT}
    names = {key: code for key, code in _language_names().items() if key not in code_keys}
    codes = _agent_set_languages(config)
    for piece in (p for text in texts if isinstance(text, str) for p in text.split()):
        key = piece.strip('.,;:!?"\'()[]{}').lower()
        code = names.get(key) or names.get(key.split('(', 1)[0]) or names.get(key.split('-', 1)[0])
        if code and code not in codes:
            codes.append(code)
    return codes


_language_names_cache: Optional[dict] = None


def _language_names() -> dict:
    """Lower-cased language name, native name or code -> base ISO 639-1 code,
    from the two language tables core.constants already keeps
    (SUPPORTED_LANG_DICT's English names, NON_LATIN_SCRIPT_NAMES' native ones
    in brackets)."""
    global _language_names_cache
    if _language_names_cache is None:
        from core.constants import NON_LATIN_SCRIPT_NAMES
        names = {}
        for code, name in SUPPORTED_LANG_DICT.items():
            base = code.split('-', 1)[0].lower()
            names.setdefault(code.lower(), base)
            names.setdefault(name.lower(), base)
        for code, name in NON_LATIN_SCRIPT_NAMES.items():
            native = name.split('(', 1)[1].rstrip(')').strip() if '(' in name else ''
            if native:
                names.setdefault(native.lower(), code.split('-', 1)[0].lower())
        _language_names_cache = names
    return _language_names_cache


def language_codes(value) -> List[str]:
    """The languages a saved answer names, as base ISO 639-1 codes, in its
    order and once each: a code ('ta', 'ta-IN'), a name ('Tamil'), a native
    name ('தமிழ்'), a name with a note ('Chinese (Mandarin)'), or several
    ('Tamil and English').  [] for an answer that names no language (True,
    'Okay', '<home_language>'): the next source applies (owner 2026-12-05)."""
    import re
    parts = value if isinstance(value, (list, tuple)) else [value]
    names = _language_names()
    codes: List[str] = []
    for part in parts:
        if not isinstance(part, str):
            continue
        # 'or' separates only as a spaced word ('Tamil or English'): alone it
        # is Odia's own code ('or', 'or-IN'), which a bare \bor\b split away
        # (rv_L2 N1 on f96478f58).
        for piece in re.split(r'[,/&+;]|\band\b|\s+or\s+', part, flags=re.IGNORECASE):
            key = piece.strip().strip('.').strip().lower()
            code = (names.get(key) or names.get(key.split('(', 1)[0].strip())
                    or names.get(key.replace('_', '-').split('-', 1)[0]))
            if code and code not in codes:
                codes.append(code)
    return codes


def stt_languages(user_id, prompt_id=None) -> List[str]:
    """The languages a window of this person's own mic is decoded in when
    Whisper is unsure of its guess: every language their current agent
    (``prompt_id``) saved for them, then every language their other agents
    saved for them, their preferred language, and English.

    The agent has control (owner 2026-12-05 ~14:30 IST: "agents shd have
    control over this (the agent set preferred language I already
    mentioned)"): the language its own ask saved, a mid-conversation change,
    and a language the person is learning all count, under whatever key the
    agent named for it (_agent_set_languages).  The device's language
    (hart_language.json, env, onboarding) is always in when chosen on purpose,
    so a language being learned never pushes out the one the person already
    speaks, and the learned one is never narrowed away (owner, same hour:
    "the language narrower shd not penalise the new language the user is
    learning while biased towards the language he already speaks as well").
    A saved answer that names no language is skipped.  The agent's languages
    first, then the languages its own definition states
    (_agent_stated_languages, owner 2026-12-08), then the device's language
    when it was chosen on purpose (_global_lang(chosen=True): a language a
    client's turn filled in is not a speech language, owner 2026-12-08),
    'en' last.  Never raises: a store that cannot be read leaves the
    preferred language and English."""
    codes: List[str] = []
    if user_id:
        # The current agent's store first, then the stores this person's other
        # agents keep for them: a language any of their own agents saved is one
        # they speak or learn, in every agent (owner 2026-12-11 ~00:20 IST,
        # "nothing is hardcoded to any agent"; live on build #41 a Tamil
        # sentence to an agent that had saved nothing was guessed 'ta' 0.42 and
        # decoded in English, the only language in the set).  Each store is
        # read on its own: one that cannot be read leaves the others.
        from core import cache_loaders
        try:
            from core.agent_tools import person_store_for
            own = person_store_for(user_id, prompt_id) if prompt_id else None
        except Exception:
            logger.warning("stt_languages: the current agent's store could not be "
                           "named; the person's other agents' languages apply",
                           exc_info=True)
            own = None
        try:
            others = [sid for sid in cache_loaders.person_store_ids(user_id) if sid != own]
        except Exception:
            logger.warning("stt_languages: the person's other stores could not be "
                           "listed; their current agent's languages apply", exc_info=True)
            others = []
        for store_id in ([own] if own else []) + others:
            try:
                saved = _agent_set_languages(cache_loaders.load_agent_data(store_id))
            except Exception:
                logger.warning("stt_languages: the languages one of the person's agents "
                               "saved could not be read; the rest apply", exc_info=True)
                continue
            for code in saved:
                if code not in codes:
                    codes.append(code)
    for code in _agent_stated_languages(prompt_id) + language_codes(_global_lang(chosen=True)):
        if code not in codes:
            codes.append(code)
    return [code for code in codes if code != 'en'] + ['en']


# ── Write-side + on-change subscriber bus ───────────────────────────

_listeners: List[Callable[[Optional[str], str], None]] = []
_listeners_lock = threading.Lock()


def on_lang_change(callback: Callable[[Optional[str], str], None]) -> None:
    """Register a callback for (old_lang, new_lang) transitions.
    Callback fires in a daemon thread; exceptions are swallowed.
    No-ops on `set_preferred_lang(x)` when x is already current."""
    with _listeners_lock:
        _listeners.append(callback)


def _fire_listeners(old: Optional[str], new: str) -> None:
    with _listeners_lock:
        snapshot = list(_listeners)

    def _run():
        for cb in snapshot:
            try:
                cb(old, new)
            except Exception as e:
                logger.warning(f"on_lang_change listener {cb!r} failed: {e}")

    threading.Thread(
        target=_run, daemon=True, name='user-lang-change',
    ).start()


def _save_person_lang(lang: str, user_id, prompt_id) -> bool:
    """Save ``lang`` as `preferred_language` in the person's store for this
    agent (person_store_for), the narrowest scope (#348), keeping every
    other key there (cache_loaders.set_agent_data_key, which also leaves a
    store it cannot read as it is: review of #348, F-C).  False when it was
    not saved (logged)."""
    try:
        from core.agent_tools import person_store_for
        from core.cache_loaders import set_agent_data_key
        return set_agent_data_key(person_store_for(user_id, prompt_id),
                                  'preferred_language', lang)
    except Exception:
        logger.warning("The language chosen for this person in this agent could not be "
                       "saved", exc_info=True)
        return False


def set_preferred_lang(lang: Optional[str], *, user_id=None, prompt_id=None,
                       if_unset: bool = False, from_client: bool = False) -> bool:
    """Persist a language choice at the scope the caller names, like a CSS
    cascade (owner 2026-12-06, #348: "set it globally when nothing was set
    earlier").

      * With ``user_id`` and ``prompt_id`` (a turn): `preferred_language` in
        the person's store for that agent, and `hart_language.json` only
        when the device has no language yet (_global_lang None).
      * Without them (the settings page, onboarding): `hart_language.json`;
        with ``if_unset`` only when the device has no language yet.  A
        client's own saved language comes as ``from_client`` (below).
      * ``from_client``: the value is the client's own saved language (the
        desktop page's localStorage, sent with /chat and /api/ai/bootstrap),
        not a choice made here.  It only fills a device with no language
        (#348 F3), and the file records it ('from_client': true), so speech
        is not heard in it (_global_lang(chosen=True); owner 2026-12-08
        ~20:05 IST, "browser language isn't a speech pref").  Any other
        device write leaves no mark.

    The device write is atomic and fires the `on_lang_change` listeners on
    a transition; a write to the person's store fires none.

    Idempotent — if the current on-disk value equals `lang`, with the same
    mark, no write occurs, no listeners fire, returns True.  A choice made
    on purpose of the language a client filled in rewrites it unmarked,
    firing nothing: the language did not change.

    Returns False on:
      * invalid `lang` (not in SUPPORTED_LANG_DICT)
      * write failure (disk full, permission denied) — original file
        stays intact because we write to .tmp then atomically replace.
    True otherwise, including when the device kept the language it has.
    """
    if not lang:
        return False
    code = lang[:2] if len(lang) >= 2 else lang
    if code not in SUPPORTED_LANG_DICT:
        return False

    scoped = bool(user_id and prompt_id)
    saved = _save_person_lang(lang, user_id, prompt_id) if scoped else True
    if (scoped or if_unset or from_client) and _global_lang():
        return saved  # the device keeps the language it has

    # Read current (skip if unchanged)
    current = _load_from_file()
    with _cache_lock:
        current_from_client = current is not None and _cache.get('from_client') is True
    if current == lang and current_from_client == from_client:
        return saved  # idempotent — no write, no listener fire

    tmp = _HART_LANG_PATH + '.tmp'
    try:
        os.makedirs(os.path.dirname(_HART_LANG_PATH), exist_ok=True)
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump({'language': lang, 'from_client': True} if from_client
                      else {'language': lang}, f)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp, _HART_LANG_PATH)
    except OSError as e:
        # Clean up tmp and leave original file intact
        try:
            if os.path.isfile(tmp):
                os.remove(tmp)
        except OSError:
            pass
        logger.warning(f"set_preferred_lang({lang!r}) failed: {e}")
        return False

    # Invalidate cache so next get_preferred_lang sees the new value
    with _cache_lock:
        _cache['value'] = lang
        _cache['from_client'] = from_client
        try:
            _cache['mtime'] = os.stat(_HART_LANG_PATH).st_mtime_ns
        except OSError:
            _cache['mtime'] = 0

    if current != lang:
        _fire_listeners(current, lang)
    return saved


def switch_in_chat(said: str, *, user_id=None, prompt_id=None) -> str:
    """A person asks in chat to talk in another language (the casual chat's
    Change_Language tool): save the one language ``said`` names (a code, an
    English or a native name: language_codes) the way the draft's
    language_change is saved in /chat, set_preferred_lang with the turn's ids
    and ``if_unset``.  So with both ids it stays with this person in this
    agent, and the device's language changes only if it has none (#348).

    Under 10 GB there is no draft call (review of HARTOS #165, 22 Dec), so a
    turn reaches the casual chat without the draft's language_change; this is
    how that chat does the same switch.

    Returns what the model is told, saying whether the switch holds for
    later replies or only for this one: after the write, whether
    get_preferred_lang reads this language for the next turn of this person
    in this agent (with no agent on the turn and a device set to another
    language, nothing is saved)."""
    codes = [code for code in language_codes(said or '') if code in SUPPORTED_LANG_DICT]
    if len(codes) != 1:
        return ("No language was changed: name the one language to switch to "
                "(for example 'Tamil' or 'ta').")
    code = codes[0]
    name = SUPPORTED_LANG_DICT[code]
    if not set_preferred_lang(code, user_id=user_id, prompt_id=prompt_id, if_unset=True):
        return (f"The switch to {name} could not be saved; write this reply in "
                f"{name} anyway.")
    if get_preferred_lang(user_id=user_id, prompt_id=prompt_id) == code:
        return f"Switched to {name}: write this reply, and the ones after it, in {name}."
    return (f"Write this reply in {name}. It is not saved for later replies: this "
            f"device keeps its language, which the app's language setting changes.")


__all__ = [
    'get_preferred_lang',
    'set_preferred_lang',
    'switch_in_chat',
    'on_lang_change',
]
