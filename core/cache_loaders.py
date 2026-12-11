"""
Cache loaders for restorable TTLCache.

Each loader takes a cache key and returns the value from persistent storage,
or None if not found. These are used as TTLCache loader callbacks to
auto-restore evicted or expired entries from disk/Redis.
"""

import os
import sys
import json
import logging
import threading

logger = logging.getLogger('hevolve_core')

def _resolve_agent_data_dir():
    db_path = os.environ.get('HEVOLVE_DB_PATH', '')
    if db_path and db_path != ':memory:' and os.path.isabs(db_path):
        return os.path.join(os.path.dirname(db_path), 'agent_data')
    # Bundled/frozen mode: use cross-platform data dir (Program Files is read-only)
    if os.environ.get('NUNBA_BUNDLED') or getattr(sys, 'frozen', False):
        from core.platform_paths import get_agent_data_dir
        return get_agent_data_dir()
    return os.path.join(os.path.dirname(os.path.dirname(__file__)), 'agent_data')

AGENT_DATA_DIR = _resolve_agent_data_dir()

def _resolve_prompts_dir():
    """Single source — delegates to the canonical deployment-aware resolver so the
    recipe REUSE read dir (reuse_recipe.load_recipe → here) always matches the
    SAVE dir (helper.PROMPTS_DIR) and the daemon reuse-CHECK, in every mode.  See
    core.platform_paths.get_recipe_prompts_dir (bundled → user data dir; Docker &
    dev → code-relative /app/prompts or <repo>/prompts; no extra env)."""
    from core.platform_paths import get_recipe_prompts_dir
    return get_recipe_prompts_dir()

PROMPTS_DIR = _resolve_prompts_dir()


def is_safe_store_id(store_id) -> bool:
    """The one rule for an id that becomes a file name in AGENT_DATA_DIR or
    PROMPTS_DIR: letters, digits, '_' and '-' only, so no path traversal.
    core.agent_tools.person_store_id applies it to a person's memory id."""
    safe_id = str(store_id)
    return bool(safe_id) and safe_id.replace('_', '').replace('-', '').isalnum()


def _agent_data_path(store_id):
    """The file load_agent_data reads and save_agent_data writes for
    ``store_id``; None for an id that is_safe_store_id refuses (path
    traversal)."""
    safe_id = str(store_id)
    if not is_safe_store_id(safe_id):
        return None
    return os.path.join(AGENT_DATA_DIR, f"{safe_id}_agent_data.json")


def person_store_ids(user_id) -> list:
    """The ids of the stores this person's agents keep for them: every
    "<user_id>_<agent>" whose file is in AGENT_DATA_DIR, read from the file
    names (the ids core.agent_tools.person_store_for builds).  Memory is
    sealed per account: only names that start with this user's own id and
    hold exactly one more part are listed, so 1020 never lists 10202's and a
    file with more parts (a ledger, another kind of record) is not a store.
    A store whose id had to be hashed (person_store_id) carries no user id in
    its name and is not listed.  An id that is not safe as a file name, or a
    folder that cannot be read, lists nothing."""
    user = str(user_id) if user_id is not None else ''
    if not is_safe_store_id(user):
        return []
    prefix, suffix = f"{user}_", "_agent_data.json"
    try:
        names = os.listdir(AGENT_DATA_DIR)
    except OSError:
        return []
    ids = []
    for name in names:
        if not (name.startswith(prefix) and name.endswith(suffix)):
            continue
        agent = name[len(prefix):-len(suffix)]
        if agent and '_' not in agent and is_safe_store_id(agent):
            ids.append(prefix + agent)
    return ids


def load_agent_data(prompt_id):
    """Load agent_data from disk. Key is prompt_id (int or str)."""
    file_path = _agent_data_path(prompt_id)
    if file_path is None or not os.path.exists(file_path):
        return None

    try:
        # Try encrypted load first
        try:
            from security.crypto import decrypt_json_file
            loaded_data = decrypt_json_file(file_path)
            if loaded_data is None:
                return None
        except (ImportError, Exception):
            with open(file_path, 'r', encoding='utf-8') as f:
                loaded_data = json.load(f)

        # Extract actual data (skip metadata wrapper).  A read is logged at
        # DEBUG: speech narrowing reads every store a person has on each
        # decode (core.user_lang.stt_languages), and at INFO that was 35
        # lines a decode on the installed build (2026-12-11).
        if isinstance(loaded_data, dict) and 'data' in loaded_data:
            logger.debug(f"Restored agent_data for prompt_id={prompt_id} from disk")
            return loaded_data['data']
        else:
            logger.debug(f"Restored agent_data (old format) for prompt_id={prompt_id} from disk")
            return loaded_data
    except Exception as e:
        logger.debug(f"Failed to load agent_data for {prompt_id}: {e}")
        return None


def save_agent_data(prompt_id, data) -> bool:
    """Write ``data`` as agent_data for ``prompt_id``: the file
    ``load_agent_data`` above reads, in the format hartos.helper's
    save_agent_data_to_file writes ({prompt_id, saved_at, data}, encrypted
    when a key is configured), atomically (temp file, then os.replace).

    For core code that cannot import hartos.helper (core must not depend on
    the app package): the wire trim's ``elided`` namespace is written here and
    only here.  Never raises; False when nothing was written."""
    file_path = _agent_data_path(prompt_id)
    if file_path is None:
        return False
    try:
        from datetime import datetime
        os.makedirs(AGENT_DATA_DIR, exist_ok=True)
        record = {'prompt_id': str(prompt_id),
                  'saved_at': datetime.now().isoformat(),
                  'data': data}
        payload = json.dumps(record, ensure_ascii=False).encode('utf-8')
        try:
            from security.crypto import encrypt_data
            payload = encrypt_data(payload)
        except ImportError as e:
            logger.debug(f"agent_data saved unencrypted: {e}")
        tmp = f"{file_path}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            with open(tmp, 'wb') as f:
                f.write(payload)
            os.replace(tmp, file_path)
        except OSError:
            # On Windows os.replace fails while another handle has the
            # target open (WinError 5; the kids media route reads these
            # files on every cue), and the temp file was left behind
            # (review of fafa03c40, R3).
            try:
                os.remove(tmp)
            except OSError as cleanup_error:
                logger.debug(f"could not remove {tmp}: {cleanup_error}")
            raise
        return True
    except Exception as e:
        logger.warning(f"Failed to save agent_data for {prompt_id}: {e}")
        return False


def forget_cached_store(store_id) -> int:
    """After a store file is written outside the recipe pipelines' agent_data
    caches (create_recipe and reuse_recipe each hold one, restoring with
    load_agent_data above), every such cache drops its copy, so neither
    serves the old value or writes it back over the new one.  The caches
    key an agent by its prompt id as given, int or str, so both forms go.
    Returns how many entries were dropped."""
    from core.session_cache import TTLCache
    keys = {str(store_id)}
    if str(store_id).isdigit():
        keys.add(int(store_id))
    return sum(TTLCache.forget_everywhere(key, load_agent_data) for key in keys)


def set_agent_data_key(store_id, key, value) -> bool:
    """Set one key in ``store_id``'s agent_data and keep every other key:
    load, set, save, then forget_cached_store, the way the game-sound card
    saves a person's verdict.

    A store file that exists but did not load (half-written, zero bytes,
    written under another key) is left as it is and said: saving over it
    would replace everything the agent kept there with this one key, and,
    under encryption, for good (review of #348, F-C).  So is a store that
    loaded as something other than a dict.  True when the key holds
    ``value`` afterwards; False when nothing was written."""
    file_path = _agent_data_path(store_id)
    if file_path is None:
        return False
    store = load_agent_data(store_id)
    if store is None and os.path.exists(file_path):
        logger.warning("agent_data %s exists but could not be read; it is left as it is "
                       "and %r is not set", file_path, key)
        return False
    if store is None:
        store = {}
    if not isinstance(store, dict):
        logger.warning("agent_data %s holds a %s, not keys; it is left as it is and %r "
                       "is not set", file_path, type(store).__name__, key)
        return False
    if key in store and store[key] == value:
        return True
    store[key] = value
    if not save_agent_data(store_id, store):
        return False
    forget_cached_store(store_id)
    return True


def load_user_ledger(user_prompt):
    """Load SmartLedger from Redis/JSON. Key is user_prompt (e.g. '123_456')."""
    parts = str(user_prompt).split('_', 1)
    if len(parts) != 2:
        return None

    user_id, prompt_id = parts
    try:
        user_id_int = int(user_id)
        prompt_id_int = int(prompt_id)
    except (ValueError, TypeError):
        return None

    try:
        from hartos.helper_ledger import create_ledger_with_auto_backend
        ledger = create_ledger_with_auto_backend(user_id_int, prompt_id_int)
        if ledger and hasattr(ledger, 'tasks') and len(ledger.tasks) > 0:
            # Also restore action_states from this ledger
            try:
                from hartos.lifecycle_hooks import restore_action_states_from_ledger
                restored = restore_action_states_from_ledger(user_prompt, ledger)
                if restored > 0:
                    logger.info(f"Restored {restored} action states for {user_prompt}")
            except Exception as e:
                logger.debug(f"Could not restore action_states: {e}")
            logger.info(f"Restored ledger for {user_prompt} with {len(ledger.tasks)} tasks")
            return ledger
    except Exception as e:
        logger.debug(f"Failed to load ledger for {user_prompt}: {e}")

    return None


def load_recipe(user_prompt):
    """Load recipe from disk. Key is user_prompt (e.g. '123_456')."""
    parts = str(user_prompt).split('_', 1)
    if len(parts) != 2:
        return None

    _user_id, prompt_id = parts

    # Try flow 0 first (most common), then scan for any flow
    for flow_id in range(10):
        file_path = os.path.join(PROMPTS_DIR, f"{prompt_id}_{flow_id}_recipe.json")
        if os.path.exists(file_path):
            try:
                with open(file_path, 'r', encoding='utf-8') as f:
                    content = f.read()
                from hartos.helper import retrieve_json
                recipe = retrieve_json(content)
                if recipe:
                    logger.info(f"Restored recipe for {user_prompt} from {file_path}")
                    return recipe
            except Exception as e:
                logger.debug(f"Failed to load recipe from {file_path}: {e}")

    return None


# ── Agent config (prompts/{id}.json) — mtime-cached ("cache on set") ─────────
# The agent's DEFINITION (name, personality, goal, creator_user_id), used to
# colour the casual/fast-path identity prompt (agent_identity.build_identity_
# prompt).  Cached for the chat hot path (1.5s budget) but KEYED ON THE FILE'S
# mtime, so the cache refreshes the instant the config is written/edited — every
# "set" (the CREATE save, or an edit via the social / channels-admin APIs) bumps
# the mtime, so the next read reloads fresh.  No writer has to call us, and a
# stale persona can never be served after a creator edits their agent.  A cache
# HIT is one os.stat (microseconds).  prompts/{id}.json is plain JSON, never
# encrypted (cf. create_recipe.py:833, hart_intelligence_entry.py:9174).
_agent_config_cache = {}  # safe_id(str) -> (mtime, config_dict)
_agent_config_lock = threading.Lock()


def load_agent_config(prompt_id):
    """Return the agent's config dict from prompts/{prompt_id}.json, or None.

    mtime-cached + self-refreshing on write (see module note above).  Path-safe
    (same rule as load_agent_data — no traversal).  Returns None for autonomous
    agents that have no prompts/{id}.json, dropping any stale cache entry."""
    if prompt_id is None:
        return None
    safe_id = str(prompt_id)
    if not is_safe_store_id(safe_id):
        return None
    file_path = os.path.join(PROMPTS_DIR, f"{safe_id}.json")
    try:
        mtime = os.path.getmtime(file_path)
    except OSError:
        with _agent_config_lock:
            _agent_config_cache.pop(safe_id, None)
        return None
    with _agent_config_lock:
        cached = _agent_config_cache.get(safe_id)
        if cached is not None and cached[0] == mtime:
            return cached[1]
    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            config = json.load(f)
    except Exception as e:
        logger.debug(f"Failed to load agent config for {safe_id}: {e}")
        return None
    if not isinstance(config, dict):
        return None
    with _agent_config_lock:
        _agent_config_cache[safe_id] = (mtime, config)
    return config


# Terminal task statuses — duplicated from agent_ledger.core's
# _TERMINAL_TASK_STATUSES because importing core triggers a heavy
# dependency chain at cache-loader-import time (this module is imported
# during TTLCache construction in create_recipe.py).  The set is small
# and stable; sync any addition with agent_ledger.core's copy.
_TERMINAL_LEDGER_STATUSES = frozenset({
    "completed", "failed", "terminated", "user_stopped", "rolled_back",
})


def load_current_flow(user_prompt):
    """Restore the active flow index for ``user_prompt`` from the latest
    non-terminal ledger session — the canonical TTLCache loader pattern
    for ``recipe_for_persona`` (``create_recipe.py:4863``).

    Before this loader existed, ``recipe_for_persona`` was a bare
    ``TTLCache`` with no restoration callback; on Nunba restart (or
    2-hour idle eviction) the cache would miss and
    ``get_current_flow(user_prompt)`` would call
    ``initialise_current_flow_to_zero``, dropping a mid-execution agent
    back to flow 0 and re-running already-completed flows.  See
    ``docs/architecture/TASK_LEDGER_PERSISTENCE_PLAN.md`` §3 Phase 3
    for the rationale; mirrors ``load_user_ledger``'s pattern so the
    cache restoration story is uniform across all per-session caches.

    Resolution:
      1. Parse ``user_prompt = "{user_id}_{prompt_id}"``.
      2. Reuse ``SmartLedger.list_grouped_by_recipe_hierarchy`` (the
         Phase 1 canonical reader) — no parallel directory walk.
      3. Pick the newest session_id for this user (lexicographic
         descending — works for both legacy ``f"{user}_{prompt}"`` and
         new ``f"{user}_{prompt}_{ts_ms}"`` formats because the ms
         suffix collates after the bare form, and even within new
         sessions higher ts_ms sorts later).
      4. Within that session, return the highest flow_id with any
         non-terminal task (active flow); if every flow in that
         session is fully terminal, return the highest flow_id seen
         (the session's final state — keeps follow-up logic monotonic).
      5. If no ledger or no recognisable session exists, return 0 (a
         fresh user_prompt, same as ``initialise_current_flow_to_zero``).

    Returns:
        int flow_id, or None on parse failure (TTLCache treats None as
        a cache miss and falls through to the default-zero path).
    """
    parts = str(user_prompt).split('_', 1)
    if len(parts) != 2:
        return None
    user_id, prompt_id = parts

    try:
        from agent_ledger.core import SmartLedger, ledger_name_glob
        # Only this person's ledgers of this agent: the code below reads
        # nothing else, and the whole folder was 1,902 files on the owner's
        # desktop (22 Nov 2026), read on the first turn after a restart.
        groups = SmartLedger.list_grouped_by_recipe_hierarchy(
            AGENT_DATA_DIR, name_glob=ledger_name_glob(prompt_id, user_id))
    except Exception as e:
        logger.debug(f"load_current_flow: helper unavailable ({e})")
        return None

    sessions = groups.get(str(prompt_id), {})
    if not sessions:
        return 0

    user_prefix = f"{user_id}_"
    # Newest-first by session_id (works for both legacy and timestamped
    # forms because ts_ms suffix collates lexicographically after the
    # bare form for the same prefix).
    for session_id in sorted(sessions.keys(), reverse=True):
        if not session_id.startswith(user_prefix):
            continue
        flows_in_session = sessions[session_id]
        if not flows_in_session:
            continue
        flow_ids_sorted_desc = sorted(flows_in_session.keys(), reverse=True)
        for fid in flow_ids_sorted_desc:
            tasks = flows_in_session[fid]
            for _aid, task_dict in tasks:
                status = str(task_dict.get('status') or '').lower()
                if status and status not in _TERMINAL_LEDGER_STATUSES:
                    return fid
        # Every flow terminal — return the highest flow_id seen.
        return flow_ids_sorted_desc[0]

    return 0


def load_user_simplemem(user_prompt):
    """Load SimpleMem store. Key is user_prompt (e.g. '123_456')."""
    try:
        from core.platform_paths import get_simplemem_dir
        simplemem_dir = get_simplemem_dir(str(user_prompt))
    except ImportError:
        simplemem_dir = os.path.join('.', 'simplemem_db', str(user_prompt))
    if not os.path.exists(simplemem_dir):
        return None

    try:
        from integrations.channels.memory.simplemem_store import SimpleMemStore, SimpleMemConfig
        config = SimpleMemConfig()
        store = SimpleMemStore(config)
        logger.info(f"Restored SimpleMem store for {user_prompt}")
        return store
    except (ImportError, Exception) as e:
        logger.debug(f"Failed to load SimpleMem for {user_prompt}: {e}")
        return None
